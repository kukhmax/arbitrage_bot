"""Extended. fundingRate и f это доля за час; openInterest уже в USD."""

from datetime import datetime
from typing import Any

from arb_scanner.core.clock import utc_now
from arb_scanner.core.http import SourceClient
from arb_scanner.core.market import FundingPoint, PerpQuote
from arb_scanner.core.orderbook import Book, make_book
from arb_scanner.sources.base import (
    Now,
    VenueBase,
    checked_symbol,
    number,
    parsing,
    required,
)

NAME = "extended"


def _data(payload: Any) -> Any:
    if payload["status"] != "OK":
        raise ValueError(f"status={payload['status']!r}")
    return payload["data"]


def parse_quotes(payload: Any, observed_at: datetime) -> list[PerpQuote]:
    with parsing(NAME):
        quotes = []
        for market in _data(payload):
            if (
                market["category"] != "Crypto"
                or market["type"] != "PERPETUAL"
                or market["status"] != "ACTIVE"
            ):
                continue
            symbol = checked_symbol(market["name"])
            stats = market["marketStats"]
            tiers = market["tradingConfig"]["riskFactorConfig"]
            risk = number(tiers[0]["riskFactor"]) if tiers else None
            quotes.append(
                PerpQuote(
                    symbol=symbol,
                    venue_ref=symbol,
                    name=market["assetName"],
                    rfq=bool(market["isRfq"]),
                    # Половина начальной маржи первой ступени.
                    maintenance_margin=None if risk is None else risk / 2,
                    funding_1h=number(stats["fundingRate"]),
                    mark_px=number(stats["markPrice"]),
                    index_px=number(stats["indexPrice"]),
                    open_interest_usd=number(stats["openInterest"]),
                    volume_24h_usd=number(stats["dailyVolume"]),
                    observed_at=observed_at,
                )
            )
        return quotes


def parse_book(payload: Any) -> Book:
    with parsing(NAME):
        data = _data(payload)
        return make_book(
            ((required(x["price"]), required(x["qty"])) for x in data["bid"]),
            ((required(x["price"]), required(x["qty"])) for x in data["ask"]),
        )


def parse_funding(payload: Any) -> list[FundingPoint]:
    with parsing(NAME):
        return [FundingPoint(int(x["T"]), required(x["f"])) for x in _data(payload)]


class Extended(VenueBase):
    name = NAME
    page_hours = 5000  # ответ не длиннее 10 000 строк

    def __init__(self, client: SourceClient, now: Now = utc_now) -> None:
        super().__init__(now)
        self._client = client

    async def quotes(self) -> list[PerpQuote]:
        payload = await self._client.get_json("info/markets")
        return parse_quotes(payload, self._now())

    async def book(self, symbol: str, venue_ref: str) -> Book:
        return parse_book(await self._client.get_json(f"info/markets/{symbol}/orderbook"))

    async def funding(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[FundingPoint]:
        params: dict[str, str | int] = {"startTime": start_ms, "endTime": end_ms}
        return parse_funding(await self._client.get_json(f"info/{symbol}/funding", params=params))
