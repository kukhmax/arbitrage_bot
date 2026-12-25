"""Hyperliquid: POST /info. funding уже за час, openInterest в монетах."""

import math
from datetime import datetime
from typing import Any

from arb_scanner.core.clock import utc_now
from arb_scanner.core.http import SourceClient
from arb_scanner.core.market import HOUR_MS, FundingPoint, PerpQuote
from arb_scanner.core.orderbook import Book, make_book
from arb_scanner.sources.base import (
    Now,
    VenueBase,
    checked_symbol,
    number,
    parsing,
    required,
)

NAME = "hyperliquid"


def parse_quotes(payload: Any, observed_at: datetime) -> list[PerpQuote]:
    with parsing(NAME):
        meta, contexts = payload
        universe = meta["universe"]
        if len(universe) != len(contexts):
            raise ValueError("списки universe и contexts разной длины")
        quotes = []
        for market, context in zip(universe, contexts, strict=True):
            if market.get("isDelisted"):
                continue
            symbol = checked_symbol(market["name"])
            mark = number(context["markPx"])
            open_interest = number(context["openInterest"])
            max_leverage = number(market["maxLeverage"])
            quotes.append(
                PerpQuote(
                    symbol=symbol,
                    venue_ref=symbol,
                    name=symbol,
                    rfq=False,
                    # Половина начальной маржи при максимальном плече (первая ступень).
                    maintenance_margin=None if not max_leverage else 1 / (2 * max_leverage),
                    funding_1h=number(context["funding"]),
                    mark_px=mark,
                    index_px=number(context["oraclePx"]),
                    open_interest_usd=(
                        None if mark is None or open_interest is None else open_interest * mark
                    ),
                    volume_24h_usd=number(context["dayNtlVlm"]),
                    observed_at=observed_at,
                )
            )
        return quotes


def parse_book(payload: Any) -> Book:
    with parsing(NAME):
        bids, asks = payload["levels"]
        return make_book(
            ((required(x["px"]), required(x["sz"])) for x in bids),
            ((required(x["px"]), required(x["sz"])) for x in asks),
        )


def parse_funding(payload: Any) -> list[FundingPoint]:
    with parsing(NAME):
        return [FundingPoint(int(x["time"]), required(x["fundingRate"])) for x in payload]


class Hyperliquid(VenueBase):
    name = NAME
    page_hours = 480  # ответ не длиннее 500 строк

    def __init__(self, client: SourceClient, now: Now = utc_now) -> None:
        super().__init__(now)
        self._client = client

    async def quotes(self) -> list[PerpQuote]:
        payload = await self._client.post_json("info", {"type": "metaAndAssetCtxs"}, weight=20)
        return parse_quotes(payload, self._now())

    async def book(self, symbol: str, venue_ref: str) -> Book:
        body = {"type": "l2Book", "coin": symbol}
        return parse_book(await self._client.post_json("info", body, weight=2))

    async def funding(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[FundingPoint]:
        rows = math.ceil((end_ms - start_ms) / HOUR_MS) + 1
        body = {"type": "fundingHistory", "coin": symbol, "startTime": start_ms, "endTime": end_ms}
        # Вес запроса: 20 и ещё по единице за каждые 20 строк ответа.
        payload = await self._client.post_json("info", body, weight=20 + math.ceil(rows / 20))
        return parse_funding(payload)
