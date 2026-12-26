"""Критерии этапа 2 на поддельных биржах: без дублей, пропуски видны, сбои изолированы."""

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from decimal import Decimal as D
from pathlib import Path

import pytest
from helpers import BASE, FakeClock

from arb_scanner.analysis.coverage import build_report, coverage, suspicious_pairs
from arb_scanner.collector import backfill_window, build_jobs, forward_window
from arb_scanner.core import db, store
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.core.errors import UnavailableError
from arb_scanner.core.market import HOUR_MS, Candle, FundingPoint, PerpQuote
from arb_scanner.core.orderbook import Book, make_book
from arb_scanner.core.runner import JobResult, run_cycle

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"
SLOT = 300_000


class FakeVenue:
    candle_page = 10
    page_hours = 24

    def __init__(self, name: str, clock: FakeClock, prices: dict[str, str]) -> None:
        self.name = name
        self.clock = clock
        self.prices = prices  # имя монеты на бирже -> цена
        self.rfq: set[str] = set()
        self.broken = False
        self.listed_hours = 60  # сколько часов истории есть у биржи
        self.book_calls: list[str] = []
        self.funding_calls = 0

    async def quotes(self) -> list[PerpQuote]:
        if self.broken:
            raise UnavailableError(self.name, "HTTP 503")
        return [
            PerpQuote(
                symbol=symbol,
                venue_ref=symbol,
                name=symbol,
                rfq=symbol in self.rfq,
                maintenance_margin=D("0.01"),
                funding_1h=D("0.0000125"),
                mark_px=D(price),
                index_px=D(price),
                open_interest_usd=D(1000),
                volume_24h_usd=D(2000),
                observed_at=self.clock.utc(),
            )
            for symbol, price in self.prices.items()
        ]

    async def book(self, symbol: str, venue_ref: str) -> Book:
        self.book_calls.append(symbol)
        price = D(self.prices[symbol])
        return make_book(
            [(price * D("0.999"), D(10_000_000) / price)],
            [(price * D("1.001"), D(10_000_000) / price)],
        )

    async def candles(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        raise AssertionError("сбор не запрашивает свечи")

    async def funding(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[FundingPoint]:
        self.funding_calls += 1
        now_hour = to_ms(self.clock.utc()) // HOUR_MS * HOUR_MS
        oldest = to_ms(BASE) - self.listed_hours * HOUR_MS
        first = max(start_ms // HOUR_MS * HOUR_MS, oldest)
        return [
            FundingPoint(hour + 74, D("0.00001"))  # биржи ставят метку чуть позже часа
            for hour in range(first, min(end_ms, now_hour) + 1, HOUR_MS)
            if start_ms <= hour + 74 <= end_ms
        ]


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = db.connect(tmp_path / "test.db")
    db.migrate(conn, now=BASE)
    yield conn
    conn.close()


@pytest.fixture
def config() -> Config:
    loaded = load_config(CONFIG_PATH)
    return loaded.model_copy(
        update={"collection": loaded.collection.model_copy(update={"history_days": 2})}
    )


def count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def cycle(
    connection: sqlite3.Connection, config: Config, venues: list[FakeVenue], clock: FakeClock
) -> dict[str, JobResult]:
    async def scenario() -> list[JobResult]:
        jobs = build_jobs(config, connection, venues, now=clock.utc)
        return await run_cycle(jobs, connection, timeout_s=5, interval_s=300, now=clock.utc)

    return {result.source: result for result in asyncio.run(scenario())}


def make_venues(clock: FakeClock) -> list[FakeVenue]:
    first = FakeVenue("hyperliquid", clock, {"BTC": "50000", "kPEPE": "0.01", "ONLYHL": "1"})
    second = FakeVenue("lighter", clock, {"BTC": "50010", "1000PEPE": "0.01001"})
    return [first, second]


def test_rerun_in_the_same_slot_creates_no_duplicates(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    results = cycle(connection, config, venues, clock)
    assert all(result.ok for result in results.values())
    tables = ("perp_snapshots", "book_snapshots", "funding_history", "markets", "pair_checks")
    before = {table: count(connection, table) for table in tables}
    samples = connection.execute("SELECT sum(samples) FROM pair_checks").fetchone()[0]

    clock.seconds += 60  # то же пятиминутное окно
    again = cycle(connection, config, venues, clock)
    assert {table: count(connection, table) for table in tables} == before
    assert again["hyperliquid"].rows_written == 0
    assert connection.execute("SELECT sum(samples) FROM pair_checks").fetchone()[0] == samples


def test_books_only_for_coins_on_two_venues_and_never_for_rfq(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    venues[1].rfq = {"BTC"}
    cycle(connection, config, venues, clock)
    assert sorted(venues[0].book_calls) == ["BTC", "kPEPE"]  # ONLYHL сравнивать не с чем
    assert venues[1].book_calls == ["1000PEPE"]
    row = connection.execute(
        "SELECT slippage FROM book_snapshots WHERE symbol = 'kPEPE'"
    ).fetchone()
    table = json.loads(row[0])
    assert table["1000"] == {"buy": "0.00100000", "sell": "0.00100000"}


def test_broken_venue_does_not_stop_the_others(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    venues[1].broken = True
    results = cycle(connection, config, venues, clock)
    assert results["lighter"].error and "UnavailableError" in results["lighter"].error
    assert results["hyperliquid"].ok
    assert count(connection, "perp_snapshots") == 3


def test_price_mismatch_blocks_the_pair_until_checked_by_hand(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    venues[1].prices["BTC"] = "52000"  # 4% против порога 2%
    cycle(connection, config, venues, clock)
    venues[1].prices["BTC"] = "50000"
    clock.seconds += 300
    cycle(connection, config, venues, clock)

    pairs = {pair.coin: pair for pair in suspicious_pairs(connection)}
    assert pairs["BTC"].blocked and pairs["BTC"].breaches == 1 and pairs["BTC"].samples == 2
    assert not pairs["PEPE"].blocked  # kPEPE и 1000PEPE это одна цена за монету
    assert suspicious_pairs(connection)[0].coin == "BTC"

    funding = config.funding.model_copy(update={"unblocked_coins": ["BTC"]})
    clock.seconds += 300
    cycle(connection, config.model_copy(update={"funding": funding}), venues, clock)
    assert not any(pair.blocked for pair in suspicious_pairs(connection))


def test_history_is_loaded_back_and_then_forward(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    cycle(connection, config, venues, clock)
    hours = (
        "SELECT count(*), count(DISTINCT hour_ms) FROM funding_history WHERE symbol = 'BTC' "
        "AND venue = 'hyperliquid'"
    )
    # 12:00 минус запас на публикацию: последний час 11:00, двое суток это 49 часов выплат.
    assert tuple(connection.execute(hours).fetchone()) == (49, 49)
    assert not connection.execute(
        "SELECT 1 FROM funding_history WHERE symbol = 'ONLYHL'"
    ).fetchone()

    calls = venues[0].funding_calls
    clock.seconds += 3600
    cycle(connection, config, venues, clock)
    assert connection.execute(hours).fetchone()[0] == 50
    assert venues[0].funding_calls == calls + 2  # по одному запросу на общий рынок


def test_short_history_is_not_requested_again_for_a_day(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    for venue in venues:
        venue.listed_hours = 10  # новый рынок: двух суток у биржи нет
    cycle(connection, config, venues, clock)
    calls = venues[0].funding_calls
    clock.seconds += 60  # новых часов выплат ещё нет
    cycle(connection, config, venues, clock)
    assert venues[0].funding_calls == calls
    assert count(connection, "history_state") == 4


def test_history_windows() -> None:
    last = 100 * HOUR_MS
    empty = store.HistoryBounds()
    window = backfill_window(empty, last, 10 * HOUR_MS, 24, now_ms=last)
    assert window is not None and (window.first_hour, window.last_hour) == (77 * HOUR_MS, last)
    loaded = store.HistoryBounds(min_hour=20 * HOUR_MS, max_hour=90 * HOUR_MS)
    older = backfill_window(loaded, last, 10 * HOUR_MS, 24, now_ms=last)
    assert older is not None
    assert (older.first_hour, older.last_hour) == (10 * HOUR_MS, 19 * HOUR_MS)
    newer = forward_window(loaded, last, 24)
    assert newer is not None
    assert (newer.first_hour, newer.last_hour) == (91 * HOUR_MS, last)
    assert forward_window(store.HistoryBounds(10 * HOUR_MS, last), last, 24) is None
    done = store.HistoryBounds(min_hour=10 * HOUR_MS, max_hour=last)
    assert backfill_window(done, last, 10 * HOUR_MS, 24, now_ms=last) is None


def test_missed_cycles_are_counted_as_gaps(connection: sqlite3.Connection, config: Config) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    cycle(connection, config, venues, clock)
    clock.seconds += 900  # два окна пропущены: сканер не работал
    cycle(connection, config, venues, clock)
    first, last = to_ms(BASE), to_ms(BASE) + 3 * SLOT
    snapshots = coverage(connection, "perp_snapshots", "hyperliquid", first, last, SLOT)
    assert (snapshots.expected, snapshots.actual, snapshots.gap) == (12, 6, 0.5)
    books = coverage(connection, "book_snapshots", "lighter", first, last, SLOT)
    assert (books.expected, books.actual) == (8, 4)

    clock.seconds += 600
    report = build_report(connection, config, now=clock.utc(), hours=24)
    assert "рано судить" in report and "пропусков 60.00%" in report  # ещё одно пустое окно
    assert "BTC" in report and "lighter_history" in report


def test_delisted_market_stops_being_expected(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    cycle(connection, config, venues, clock)
    del venues[0].prices["ONLYHL"]
    clock.seconds += 300
    cycle(connection, config, venues, clock)
    item = coverage(
        connection, "perp_snapshots", "hyperliquid", to_ms(BASE), to_ms(BASE) + SLOT, SLOT
    )
    assert (item.expected, item.actual, item.gap) == (5, 5, 0)


def test_old_snapshots_are_folded_into_hours(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    venues = make_venues(clock)
    cycle(connection, config, venues, clock)
    clock.seconds += 300
    cycle(connection, config, venues, clock)
    assert store.compact(connection, to_ms(BASE)) == 0  # час ещё не старый
    folded = store.compact(connection, to_ms(BASE) + HOUR_MS)
    assert folded == 10 + 8
    assert count(connection, "perp_snapshots") == 0 and count(connection, "book_snapshots") == 0
    row = connection.execute(
        "SELECT * FROM perp_hourly WHERE venue = 'hyperliquid' AND symbol = 'BTC'"
    ).fetchone()
    assert (row["samples"], row["book_samples"]) == (2, 2)
    assert D(row["funding_1h_avg"]) == D("0.0000125")
    assert D(json.loads(row["slippage_avg"])["1000"]["buy"]) == D("0.001")
