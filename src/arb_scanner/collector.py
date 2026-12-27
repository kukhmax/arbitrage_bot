"""Задачи сбора модуля A: снимки и стаканы, история фандинга, сверка цен, хранение."""

import asyncio
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from arb_scanner.core import store
from arb_scanner.core.clock import to_ms, utc_now
from arb_scanner.core.config import Config
from arb_scanner.core.errors import RateLimitedError, SourceError
from arb_scanner.core.market import HOUR_MS, FundingPoint, Venue
from arb_scanner.core.runner import Cycle, Job, Now
from arb_scanner.paper import engine
from arb_scanner.paper import signals as paper_signals

log = logging.getLogger(__name__)

DAY_MS = 24 * HOUR_MS
QUOTES_WAIT_S = 45.0  # сколько ждать список рынков соседней биржи перед стаканами
PUBLISH_GRACE_MS = 120_000  # биржа публикует ставку часа не мгновенно
EDGE_MS = 60_000  # метки бирж идут чуть позже ровного часа
RECENT_MS = DAY_MS  # рынок считается живым, если виден за последние сутки


@dataclass(frozen=True)
class Window:
    """Часы выплат, которые надо запросить, включая оба края."""

    first_hour: int
    last_hour: int


def forward_window(bounds: store.HistoryBounds, last_hour: int, page_hours: int) -> Window | None:
    """Новые часы после уже загруженных."""
    if bounds.max_hour is None or bounds.max_hour >= last_hour:
        return None
    first = bounds.max_hour + HOUR_MS
    return Window(first, min(last_hour, first + (page_hours - 1) * HOUR_MS))


def backfill_window(
    bounds: store.HistoryBounds, last_hour: int, target_hour: int, page_hours: int, now_ms: int
) -> Window | None:
    """Очередная порция в прошлое, пока не дойдём до target_hour."""
    if bounds.exhausted_at_ms is not None and now_ms - bounds.exhausted_at_ms < DAY_MS:
        return None
    end = last_hour if bounds.min_hour is None else bounds.min_hour - HOUR_MS
    if end < target_hour:
        return None
    return Window(max(target_hour, end - (page_hours - 1) * HOUR_MS), end)


class PerpCollector:
    def __init__(
        self,
        venue: Venue,
        connection: sqlite3.Connection,
        config: Config,
        other_venues: Sequence[str],
        *,
        now: Now = utc_now,
    ) -> None:
        self.venue = venue
        self.name = venue.name
        self._connection = connection
        self._config = config
        self._others = tuple(other_venues)
        self._now = now

    async def snapshot(self, cycle: Cycle) -> int:
        """Ставки, цены, открытый интерес, затем стаканы общих монет."""
        try:
            try:
                quotes = await self.venue.quotes()
                written = store.save_quotes(
                    self._connection,
                    self.name,
                    cycle.slot_ms,
                    quotes,
                    self._config.funding.ticker_aliases,
                )
            finally:
                cycle.finish(f"quotes:{self.name}")
            for other in self._others:
                await cycle.wait(f"quotes:{other}", QUOTES_WAIT_S)
            return written + await self._books(cycle)
        finally:
            cycle.finish(f"snapshot:{self.name}")

    async def _books(self, cycle: Cycle) -> int:
        include_rfq = self._config.collection.extended_rfq_books
        markets = [
            market
            for market in store.common_markets(
                self._connection, self.name, since_ms=cycle.slot_ms - RECENT_MS
            )
            if include_rfq or not market.rfq  # стакан RFQ индикативный: по нему не исполнить
        ]
        store.set_book_markets(
            self._connection, self.name, {m.symbol for m in markets}, cycle.slot_ms
        )
        semaphore = asyncio.Semaphore(self._config.collection.book_concurrency)
        failures: list[SourceError] = []
        blocked: list[RateLimitedError] = []

        async def fetch(market: store.MarketRef) -> int:
            async with semaphore:
                if blocked:
                    return 0
                try:
                    book = await self.venue.book(market.symbol, market.venue_ref)
                except RateLimitedError as error:
                    blocked.append(error)  # остальные не запрашиваем
                    return 0
                except SourceError as error:
                    failures.append(error)
                    return 0
                return store.save_book(
                    self._connection,
                    self.name,
                    market.symbol,
                    cycle.slot_ms,
                    to_ms(self._now()),
                    book,
                    self._config.funding.notional_sizes_usd,
                )

        written = sum(await asyncio.gather(*(fetch(market) for market in markets)))
        if blocked:
            raise blocked[0]
        if failures:
            log.warning(
                "%s: стаканы не получены для %d из %d рынков, первая ошибка: %s",
                self.name,
                len(failures),
                len(markets),
                failures[0],
            )
            if len(failures) * 2 > len(markets):
                raise failures[0]
        return written

    async def history(self, cycle: Cycle) -> int:
        """История фандинга в свободное от снимков время: сначала свежие часы, потом старые."""
        await cycle.wait(f"snapshot:{self.name}", self._config.collection.job_timeout_s)
        now = self._now()
        elapsed = (now - cycle.started_at).total_seconds()
        remaining = self._config.collection.history_deadline_s - elapsed
        if remaining <= 0:
            return 0
        now_ms = to_ms(now)
        last_hour = (now_ms - PUBLISH_GRACE_MS) // HOUR_MS * HOUR_MS
        target_hour = last_hour - self._config.collection.history_days * DAY_MS
        markets = store.common_markets(
            self._connection, self.name, since_ms=cycle.slot_ms - RECENT_MS
        )
        bounds = store.history_bounds(self._connection, self.name)
        written = 0
        errors: list[SourceError] = []

        async def load(market: store.MarketRef, window: Window) -> list[FundingPoint] | None:
            nonlocal written
            try:
                points = await self.venue.funding(
                    market.symbol,
                    market.venue_ref,
                    window.first_hour - EDGE_MS,
                    window.last_hour + EDGE_MS,
                )
            except RateLimitedError:
                raise
            except SourceError as error:
                errors.append(error)
                return None
            written += store.save_funding(
                self._connection, self.name, market.symbol, points, to_ms(self._now())
            )
            return points

        try:
            async with asyncio.timeout(remaining):
                for market in markets:
                    known = bounds.setdefault(market.symbol, store.HistoryBounds())
                    if window := forward_window(known, last_hour, self.venue.page_hours):
                        await load(market, window)
                pending = list(markets)
                while pending:  # по одной порции на рынок за круг
                    still_pending = []
                    for market in pending:
                        known = bounds.setdefault(market.symbol, store.HistoryBounds())
                        window = backfill_window(
                            known, last_hour, target_hour, self.venue.page_hours, now_ms
                        )
                        if window is None:
                            continue
                        points = await load(market, window)
                        if points is None:
                            continue  # ошибка: вернёмся в следующем цикле
                        hours = [store.nearest_hour(p.time_ms) for p in points]
                        older = [h for h in hours if known.min_hour is None or h < known.min_hour]
                        if not older:  # раньше биржа ничего не отдаёт
                            store.mark_exhausted(self._connection, self.name, market.symbol, now_ms)
                            continue
                        known.min_hour = min(older)
                        still_pending.append(market)
                    pending = still_pending
        except TimeoutError:
            log.info("%s: время на историю вышло, продолжим в следующем цикле", self.name)
        if errors:
            log.warning("%s: история, ошибок запросов: %d, %s", self.name, len(errors), errors[0])
            if not written:
                raise errors[0]
        return written


def build_jobs(
    config: Config,
    connection: sqlite3.Connection,
    venues: Sequence[Venue],
    *,
    now: Now = utc_now,
) -> list[Job]:
    names = [venue.name for venue in venues]
    jobs = []
    for venue in venues:
        others = [name for name in names if name != venue.name]
        collector = PerpCollector(venue, connection, config, others, now=now)
        jobs.append(Job(venue.name, collector.snapshot))
        jobs.append(
            Job(
                f"{venue.name}_history",
                collector.history,
                timeout_s=config.collection.history_timeout_s,
            )
        )

    async def matching(cycle: Cycle) -> int:
        for name in names:
            await cycle.wait(f"quotes:{name}", QUOTES_WAIT_S)
        return store.check_pairs(
            connection,
            cycle.slot_ms,
            max_mismatch=config.funding.max_price_mismatch,
            unblocked_coins=config.funding.unblocked_coins,
        )

    async def paper(cycle: Cycle) -> int:
        """Сигналы и виртуальные сделки, когда снимки и стаканы всех бирж уже записаны."""
        for name in names:
            await cycle.wait(f"snapshot:{name}", config.collection.job_timeout_s)
        now_ms = to_ms(now())
        found = paper_signals.build(connection, config, now_ms=now_ms)
        paper_signals.save(connection, now_ms, found)
        changes = engine.step(
            connection, config, slot_ms=cycle.slot_ms, now_ms=now_ms, signals=found
        )
        return len(found) + changes

    async def retention(cycle: Cycle) -> int:
        cutoff = cycle.slot_ms - config.collection.raw_retention_days * DAY_MS
        return store.compact(connection, cutoff)

    jobs.append(Job("matching", matching))
    jobs.append(Job("paper", paper, timeout_s=config.collection.history_timeout_s))
    jobs.append(Job("retention", retention))
    return jobs
