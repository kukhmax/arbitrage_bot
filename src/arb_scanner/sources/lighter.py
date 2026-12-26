"""Lighter. Две разные единицы ставки:

funding-rates: доля за 8 часов со знаком;
fundings: проценты за час без знака, знак в поле direction.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from arb_scanner.core.clock import utc_now
from arb_scanner.core.errors import SourceError
from arb_scanner.core.http import SourceClient
from arb_scanner.core.market import CANDLE_MS, Candle, FundingPoint, PerpQuote
from arb_scanner.core.orderbook import Book, make_book
from arb_scanner.sources.base import (
    Now,
    VenueBase,
    checked_symbol,
    number,
    parsing,
    required,
)

log = logging.getLogger(__name__)

NAME = "lighter"
# Поля категории нет: 2 это крипто, 7 смешанные (наблюдение этапа 0). Акции из группы 7
# отсекаются сопоставлением: на других биржах берётся только крипто.
CRYPTO_STRATEGIES = frozenset({2, 7})
BOOK_LIMIT = 250  # больше биржа не принимает
DIRECTIONS = {"long": 1, "short": -1}  # кто платит


def parse_current_rates(payload: Any) -> dict[int, Decimal]:
    """market_id -> доля за час. Чужие биржи из ответа отбрасываются."""
    with parsing(NAME):
        return {
            int(x["market_id"]): required(x["rate"]) / 8
            for x in payload["funding_rates"]
            if x["exchange"] == "lighter"
        }


def parse_quotes(
    payload: Any, rates: Mapping[int, Decimal], observed_at: datetime
) -> list[PerpQuote]:
    with parsing(NAME):
        quotes = []
        for market in payload["order_book_details"]:
            if (
                market["status"] != "active"
                or market["market_type"] != "perp"
                or market["strategy_index"] not in CRYPTO_STRATEGIES
            ):
                continue
            symbol = checked_symbol(market["symbol"])
            market_id = int(market["market_id"])
            mark = number(market["mark_price"])
            open_interest = number(market["open_interest"])
            margin = number(market["maintenance_margin_fraction"])
            quotes.append(
                PerpQuote(
                    symbol=symbol,
                    venue_ref=str(market_id),
                    name=symbol,
                    rfq=False,
                    maintenance_margin=None if margin is None else margin / 10_000,
                    funding_1h=rates.get(market_id),
                    mark_px=mark,
                    index_px=number(market["index_price"]),
                    # Поле open_interest_usd вдвое больше (считает обе стороны), не берём.
                    open_interest_usd=(
                        None if mark is None or open_interest is None else open_interest * mark
                    ),
                    volume_24h_usd=number(market["daily_quote_token_volume"]),
                    observed_at=observed_at,
                )
            )
        return quotes


def parse_book(payload: Any) -> Book:
    with parsing(NAME):
        return make_book(
            ((required(x["price"]), required(x["remaining_base_amount"])) for x in payload["bids"]),
            ((required(x["price"]), required(x["remaining_base_amount"])) for x in payload["asks"]),
        )


def parse_funding(payload: Any) -> list[FundingPoint]:
    with parsing(NAME):
        points = []
        for row in payload["fundings"]:
            percent = required(row["rate"])
            if percent < 0:
                raise ValueError("ставка fundings ожидается без знака")
            rate = percent / 100 * DIRECTIONS[row["direction"]]
            points.append(FundingPoint(int(row["timestamp"]) * 1000, rate))
        return points


def parse_candles(payload: Any) -> list[Candle]:
    with parsing(NAME):
        return [
            Candle(int(x["t"]), *(required(x[key]) for key in ("o", "h", "l", "c")))
            for x in payload["c"]
        ]


class Lighter(VenueBase):
    name = NAME
    page_hours = 720  # ответ не длиннее 750 строк
    candle_page = 500

    def __init__(self, client: SourceClient, now: Now = utc_now) -> None:
        super().__init__(now)
        self._client = client

    async def quotes(self) -> list[PerpQuote]:
        details = await self._client.get_json("orderBookDetails")
        observed_at = self._now()
        try:
            rates = parse_current_rates(await self._client.get_json("funding-rates"))
        except SourceError as error:
            log.error("lighter: текущих ставок нет: %s", error)
            rates = {}  # цены всё равно полезны, ставка останется пустой
        return parse_quotes(details, rates, observed_at)

    async def book(self, symbol: str, venue_ref: str) -> Book:
        params: dict[str, str | int] = {"market_id": int(venue_ref), "limit": BOOK_LIMIT}
        return parse_book(await self._client.get_json("orderBookOrders", params=params))

    async def funding(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[FundingPoint]:
        params: dict[str, str | int] = {
            "market_id": int(venue_ref),
            "resolution": "1h",
            "start_timestamp": start_ms // 1000,
            "end_timestamp": end_ms // 1000,
            "count_back": 0,
        }
        return parse_funding(await self._client.get_json("fundings", params=params))

    async def candles(
        self, symbol: str, venue_ref: str, start_ms: int, end_ms: int
    ) -> list[Candle]:
        # Сколько строк вернуть, решает count_back: начало окна биржа соблюдает не всегда.
        params: dict[str, str | int] = {
            "market_id": int(venue_ref),
            "resolution": "30m",
            "start_timestamp": start_ms,
            "end_timestamp": end_ms,
            "count_back": min(self.candle_page, (end_ms - start_ms) // CANDLE_MS),
        }
        return parse_candles(await self._client.get_json("markPriceCandles", params=params))
