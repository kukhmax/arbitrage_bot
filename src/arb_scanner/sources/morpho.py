"""Morpho Blue, REST v0: рынки займа под PT, ставки и свободная ликвидность.

APY это доли за год; lltv_wad в масштабе 1e18; ликвидность в минимальных единицах токена займа.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from arb_scanner.core.errors import HttpStatusError
from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import number, parsing, required
from arb_scanner.sources.pendle import address

NAME = "morpho"
WAD = Decimal(10) ** 18


@dataclass(frozen=True)
class Market:
    chain_id: int
    market_id: str
    debt_token: str
    pt: str
    lltv: Decimal


@dataclass(frozen=True)
class Rates:
    now: Decimal | None  # среднее за 6 часов
    week: Decimal | None
    max_30d: Decimal | None
    free: Decimal | None  # минимальные единицы токена займа
    days: tuple[tuple[int, Decimal], ...]  # (начало суток, мс; ставка)


def market_id(value: Any) -> str:
    text = str(value).lower()
    if not (text.startswith("0x") and len(text) == 66 and int(text, 16) >= 0):
        raise ValueError(f"не идентификатор рынка: {value!r}")
    return text


def parse_markets(payload: Any) -> tuple[str | None, list[Market]]:
    with parsing(NAME):
        markets = [
            Market(
                chain_id=int(row["chain_id"]),
                market_id=market_id(row["market_id"]),
                debt_token=address(row["loan_token"]),
                pt=address(row["collateral_token"]),
                lltv=required(row["lltv_wad"]) / WAD,
            )
            for row in payload["data"]
        ]
        return payload.get("cursor"), markets


def parse_averages(payload: Any) -> tuple[Decimal | None, Decimal | None]:
    with parsing(NAME):
        rates = payload["data"]["borrow_apy_averages"]
        return number(rates.get("6h")), number(rates.get("7d"))


def parse_free(payload: Any) -> Decimal | None:
    with parsing(NAME):
        return number(payload["data"]["market_liquidity"])


def parse_days(payload: Any) -> tuple[tuple[int, Decimal], ...]:
    with parsing(NAME):
        return tuple(
            (int(row["timestamp"]) * 1000, required(row["borrow_apy"]))
            for row in payload["data"]
            if row.get("borrow_apy") is not None
        )


class Morpho:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def markets(self, chain_id: int, collaterals: Sequence[str]) -> list[Market]:
        """Зарегистрированные рынки с этими PT в залоге. Незнакомая сеть: пусто."""
        found: list[Market] = []
        params: dict[str, str | int] = {
            "chain_id": int(chain_id),
            "listed": "true",
            "limit": 100,
            "collateral_tokens": ",".join(collaterals),
        }
        while True:
            try:
                payload = await self._client.get_json("v0/blue/markets", params=params)
            except HttpStatusError as error:
                if error.status == 400:  # «Unsupported chain_id»
                    return found
                raise
            cursor, page = parse_markets(payload)
            found += page
            if not cursor or not page:
                return found
            params = params | {"cursor": cursor}

    async def rates(self, chain_id: int, market: str) -> Rates:
        base = f"v0/blue/markets/{int(chain_id)}:{market_id(market)}"
        now, week = parse_averages(await self._client.get_json(f"{base}/apy-averages"))
        free = parse_free(await self._client.get_json(f"{base}/liquidity"))
        days = parse_days(
            await self._client.get_json(f"{base}/apy/history", params={"lookback": "thirty_days"})
        )
        peak = max((rate for _, rate in days), default=None)
        return Rates(now=now, week=week, max_30d=peak, free=free, days=days)
