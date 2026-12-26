"""Разовая загрузка истории свечей для бэктеста. Повторный запуск докачивает только новое."""

import asyncio
import logging
import sqlite3
from collections.abc import Sequence

from arb_scanner.core import store
from arb_scanner.core.clock import to_ms, utc_now
from arb_scanner.core.config import Config
from arb_scanner.core.errors import SourceError
from arb_scanner.core.market import CANDLE_MS, HOUR_MS, Candle, Venue
from arb_scanner.core.runner import Now

log = logging.getLogger(__name__)

PROGRESS_EVERY = 20


async def fetch_range(
    venue: Venue, market: store.MarketRef, start_ms: int, end_ms: int
) -> list[Candle]:
    """Свечи с началом в [start_ms, end_ms), страницами от новых к старым."""
    found: dict[int, Candle] = {}
    end = end_ms
    while end > start_ms:
        first = max(start_ms, end - venue.candle_page * CANDLE_MS)
        page = await venue.candles(market.symbol, market.venue_ref, first, end)
        rows = [candle for candle in page if start_ms <= candle.open_ms < end]
        if not rows:
            break  # раньше биржа ничего не отдаёт
        found.update({candle.open_ms: candle for candle in rows})
        end = min(candle.open_ms for candle in rows)
    return [found[key] for key in sorted(found)]


async def download_venue(
    venue: Venue, connection: sqlite3.Connection, start_ms: int, end_ms: int
) -> tuple[int, int]:
    """(новых свечей, рынков с ошибкой)."""
    markets = store.book_markets(connection, venue.name)
    written = failed = 0
    for number, market in enumerate(markets, 1):
        bounds = store.candle_bounds(connection, venue.name, market.symbol)
        if bounds is None:
            windows = [(start_ms, end_ms)]
        else:
            first, last = bounds
            windows = [(last + CANDLE_MS, end_ms), (start_ms, first)]
        try:
            for low, high in windows:
                # Отрезок записывается целиком: прерванная загрузка не оставит дыр.
                rows = await fetch_range(venue, market, low, high) if low < high else []
                written += store.save_candles(connection, venue.name, market.symbol, rows)
        except SourceError as error:
            failed += 1
            log.warning("%s %s: свечи не получены: %s", venue.name, market.symbol, error)
        if number % PROGRESS_EVERY == 0 or number == len(markets):
            log.info("%s: рынков %d из %d", venue.name, number, len(markets))
    return written, failed


async def download(
    config: Config,
    connection: sqlite3.Connection,
    venues: Sequence[Venue],
    *,
    now: Now = utc_now,
) -> tuple[int, int]:
    """Свечи за history_days по всем рынкам со стаканом. Незакрытая свеча не берётся."""
    end_ms = to_ms(now()) // CANDLE_MS * CANDLE_MS
    start_ms = (end_ms // HOUR_MS - (config.collection.history_days + 1) * 24) * HOUR_MS
    results = await asyncio.gather(
        *(download_venue(venue, connection, start_ms, end_ms) for venue in venues)
    )
    return sum(r[0] for r in results), sum(r[1] for r in results)
