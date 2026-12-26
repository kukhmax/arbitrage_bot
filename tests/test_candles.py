"""Свечи: разбор настоящих ответов, постраничная загрузка и докачка."""

import asyncio
import json
import sqlite3
from collections.abc import Iterator
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from helpers import BASE

from arb_scanner import candles
from arb_scanner.core import db, store
from arb_scanner.core.clock import to_ms
from arb_scanner.core.market import CANDLE_MS, Candle
from arb_scanner.sources import extended, hyperliquid, lighter

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    opened = db.connect(tmp_path / "test.db")
    db.migrate(opened, now=BASE)
    yield opened
    opened.close()


def response(name: str) -> Any:
    record = json.loads((FIXTURES / f"{name}.json").read_text(), parse_float=D)
    assert record["status"] == 200
    return record["response"]


@pytest.mark.parametrize(
    ("parser", "name"),
    [
        (hyperliquid.parse_candles, "hyperliquid/candleSnapshot_30m_BTC"),
        (lighter.parse_candles, "lighter/markPriceCandles_30m_BTC"),
        (extended.parse_candles, "extended/candles_mark_30m_BTC"),
    ],
)
def test_real_candles_are_half_hour_opens(parser: Any, name: str) -> None:
    rows = parser(response(name))
    assert len(rows) >= 6
    for candle in rows:
        assert candle.open_ms % CANDLE_MS == 0  # метка это начало свечи
        assert candle.low <= candle.open <= candle.high
        assert candle.low <= candle.close <= candle.high
        assert D(10_000) < candle.open < D(1_000_000)  # цена BTC, а не в тиках


class FakeVenue:
    """Отдаёт свечи с начала listed_ms, не больше candle_page за запрос, новые первыми."""

    name = "lighter"
    candle_page = 10

    def __init__(self, listed_ms: int) -> None:
        self.listed_ms = listed_ms
        self.windows: list[tuple[int, int]] = []

    async def candles(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        self.windows.append((start_ms, end_ms))
        first = max(start_ms, self.listed_ms)
        opens = range(end_ms - CANDLE_MS, first - 1, -CANDLE_MS)
        return [Candle(ms, D(1), D(1), D(1), D(1)) for ms in opens][: self.candle_page]


MARKET = store.MarketRef("BTC", "1", "BTC", False)


def test_pages_go_back_until_the_listing() -> None:
    venue = FakeVenue(listed_ms=5 * CANDLE_MS)
    rows = asyncio.run(candles.fetch_range(venue, MARKET, 0, 40 * CANDLE_MS))  # type: ignore[arg-type]
    assert [c.open_ms // CANDLE_MS for c in rows] == list(range(5, 40))
    assert all(end - start <= 10 * CANDLE_MS for start, end in venue.windows)


def test_download_resumes_and_skips_the_open_candle(connection: sqlite3.Connection) -> None:
    now = to_ms(BASE)
    connection.execute(
        "INSERT INTO markets (venue, symbol, venue_ref, coin, multiplier, rfq, "
        "first_seen_ms, last_seen_ms) VALUES ('lighter', 'BTC', '1', 'BTC', 1, 0, 0, 0)"
    )
    connection.execute(
        "INSERT INTO book_snapshots VALUES ('lighter', 'BTC', 0, 0, NULL, NULL, '{}')"
    )
    venue = FakeVenue(listed_ms=now - 100 * CANDLE_MS)

    def load() -> int:
        start, end = now - 200 * CANDLE_MS, now // CANDLE_MS * CANDLE_MS
        return asyncio.run(candles.download_venue(venue, connection, start, end))[0]  # type: ignore[arg-type]

    assert load() == 100
    bounds = store.candle_bounds(connection, "lighter", "BTC")
    assert bounds == (now - 100 * CANDLE_MS, now - CANDLE_MS)  # свеча с началом в now не взята
    assert load() == 0
    now += 3 * CANDLE_MS
    assert load() == 3
