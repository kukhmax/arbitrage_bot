"""Модели перп-рынков, общие для источников, хранилища и сборщика."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from arb_scanner.core.orderbook import Book

HOUR_MS = 3_600_000
CANDLE_MS = HOUR_MS // 2  # свечи 30 минут: 5-минутных за 90 дней Hyperliquid не отдаёт


@dataclass(frozen=True)
class PerpQuote:
    """Текущее состояние одного рынка. None означает «биржа не дала значения»."""

    symbol: str
    venue_ref: str
    name: str  # имя монеты на бирже, до приведения тикера
    rfq: bool
    maintenance_margin: Decimal | None  # доля
    funding_1h: Decimal | None  # доля за час, плюс: платит лонг
    mark_px: Decimal | None
    index_px: Decimal | None
    open_interest_usd: Decimal | None
    volume_24h_usd: Decimal | None
    observed_at: datetime


@dataclass(frozen=True)
class FundingPoint:
    time_ms: int
    rate_1h: Decimal  # доля за час, плюс: платит лонг


@dataclass(frozen=True)
class Candle:
    open_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class Venue(Protocol):
    name: str
    page_hours: int  # сколько часов истории помещается в один запрос
    candle_page: int  # сколько свечей отдаётся одним запросом

    async def quotes(self) -> list[PerpQuote]: ...

    async def book(self, symbol: str, venue_ref: str) -> Book: ...

    async def funding(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[FundingPoint]:
        """Ставки за [start_ms, end_ms]; окно не длиннее page_hours."""
        ...

    async def candles(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        """Свечи CANDLE_MS с началом в [start_ms, end_ms); не больше candle_page штук."""
        ...
