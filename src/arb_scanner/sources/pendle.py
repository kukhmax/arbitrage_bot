"""Pendle: PT-рынки, цены, котировка, стакан, история доходности и каталог займов под PT.

Доходности и ликвидность приходят числами или строками, доли за год. Объёмы в стакане это
минимальные единицы PT (проверено по состоянию пула в блокчейне, docs/DATA_SOURCES.md).
Вес запроса равен его стоимости в CU из заголовка x-computing-unit.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from arb_scanner.core.clock import to_ms
from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import number, parsing, required
from arb_scanner.strategies.pt_carry import Level

NAME = "pendle"
PAGE = 100
IDS_PER_CALL = 20
BOOK_LEVELS = 50  # больше при includeAmm сервер не отдаёт


def address(value: Any) -> str:
    """«1-0xAbc…» или «0xAbc…» в нижнем регистре; мусор в путь запроса не попадёт."""
    text = str(value).rsplit("-", 1)[-1].lower()
    if not (text.startswith("0x") and len(text) == 42 and int(text, 16) >= 0):
        raise ValueError(f"не адрес: {value!r}")
    return text


def iso_ms(value: str) -> int:
    return to_ms(datetime.fromisoformat(value.replace("Z", "+00:00")))


@dataclass(frozen=True)
class Market:
    chain_id: int
    market: str
    name: str
    pt: str
    accounting: str
    underlying: str
    expiry_ms: int
    implied_apy: Decimal | None
    underlying_apy: Decimal | None
    liquidity_usd: Decimal | None
    fee_rate: Decimal | None
    total_pt: Decimal | None


@dataclass(frozen=True)
class LoanOption:
    """Строка каталога Pendle: под этот PT можно занять. Нужна ради типа оракула."""

    chain_id: int
    pt: str
    protocol: str  # morpho | aave
    debt_token: str
    debt_symbol: str
    debt_decimals: int
    morpho_market: str | None  # хвост ссылки на рынок Morpho
    oracle_pt: str | None
    oracle_underlying: str | None


@dataclass(frozen=True)
class Book:
    buy: tuple[Level, ...]  # покупка PT: доходность идёт вниз
    sell: tuple[Level, ...]  # продажа PT: доходность идёт вверх


def parse_markets(payload: Any) -> tuple[int, list[Market]]:
    with parsing(NAME):
        markets = []
        for row in payload["results"]:
            details = row.get("details") or {}
            markets.append(
                Market(
                    chain_id=int(row["chainId"]),
                    market=address(row["address"]),
                    name=str(row["name"])[:40],
                    pt=address(row["pt"]),
                    accounting=address(row["accountingAsset"]),
                    underlying=address(row["underlyingAsset"]),
                    expiry_ms=iso_ms(row["expiry"]),
                    implied_apy=number(details.get("impliedApy")),
                    underlying_apy=number(details.get("underlyingApy")),
                    liquidity_usd=number(details.get("liquidity")),
                    fee_rate=number(details.get("feeRate")),
                    total_pt=number(details.get("totalPt")),
                )
            )
        return int(payload["total"]), markets


def parse_prices(payload: Any) -> dict[tuple[int, str], Decimal]:
    with parsing(NAME):
        return {
            (int(key.split("-", 1)[0]), address(key)): price
            for key, value in payload["prices"].items()
            if (price := number(value)) is not None and price > 0
        }


def parse_decimals(payload: Any) -> dict[tuple[int, str], int]:
    with parsing(NAME):
        return {
            (int(a["chainId"]), address(a["address"])): int(a["decimals"])
            for a in payload["assets"]
        }


def parse_swap(payload: Any) -> Decimal | None:
    """Комиссия и спред в одну сторону: половина разницы цен покупки и продажи 1 PT."""
    with parsing(NAME):
        got = number(payload["underlyingTokenToPtRate"])
        sell = number(payload["ptToUnderlyingTokenRate"])
        if got is None or sell is None or got <= 0 or sell <= 0:
            return None
        buy = Decimal(1) / got
        return max(Decimal(0), (buy - sell) / (buy + sell))


def parse_book(payload: Any, pt_decimals: int) -> Book:
    unit = Decimal(10) ** pt_decimals
    with parsing(NAME):

        def side(name: str) -> tuple[Level, ...]:
            return tuple(
                Level(
                    apy=required(x["impliedApy"]),
                    amm=required(x.get("ammSize") or 0) / unit,
                    limit=required(x.get("limitOrderSize") or 0) / unit,
                )
                for x in payload[name]
            )

        # Названия в ответе от лица покупателя YT: его покупка это продажа PT и наоборот,
        # но по факту доходность растёт в shortYieldEntries (проверено по пулу).
        return Book(buy=side("longYieldEntries"), sell=side("shortYieldEntries"))


def parse_history(payload: Any) -> list[tuple[int, Decimal]]:
    with parsing(NAME):
        return [
            (iso_ms(row["timestamp"]), required(row["impliedApy"]))
            for row in payload["results"]
            if row.get("impliedApy") is not None
        ]


def parse_loops(payload: Any) -> list[LoanOption]:
    with parsing(NAME):
        options = []
        for row in payload["results"]:
            for option in row["info"]["options"]:
                protocol = str(option["protocol"]).lower()
                if protocol not in ("morpho", "aave"):
                    continue
                if option.get("debtAsset") is None or option.get("debtDecimals") is None:
                    continue  # без токена и его разрядов строка бесполезна
                titles = {
                    item["name"]: (item.get("detail") or {}).get("title")
                    for item in (option.get("risks") or {}).get("items", [])
                }
                tail = str(option.get("marketUrl") or "").rsplit("/", 1)[-1].lower()
                options.append(
                    LoanOption(
                        chain_id=int(row["chainId"]),
                        pt=address(row["ptAddress"]),
                        protocol=protocol,
                        debt_token=address(option["debtAsset"]),
                        debt_symbol=str(option["debtSymbol"])[:20],
                        debt_decimals=int(option["debtDecimals"]),
                        morpho_market=tail if len(tail) == 66 else None,
                        oracle_pt=titles.get("PT Price"),
                        oracle_underlying=titles.get("Underlying Price"),
                    )
                )
        return options


class Pendle:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def markets(self) -> list[Market]:
        found: list[Market] = []
        while True:
            total, page = parse_markets(
                await self._client.get_json(
                    "v2/markets/all",
                    params={"isActive": "true", "limit": PAGE, "skip": len(found)},
                    weight=2,
                )
            )
            found += page
            if len(found) >= total or not page:
                return found

    async def loan_options(self) -> list[LoanOption]:
        return parse_loops(await self._client.get_json("v2/pt-looping/loop/pts/looping", weight=2))

    async def prices(self, tokens: Sequence[tuple[int, str]]) -> dict[tuple[int, str], Decimal]:
        found: dict[tuple[int, str], Decimal] = {}
        for start in range(0, len(tokens), IDS_PER_CALL):
            ids = ",".join(f"{c}-{a}" for c, a in tokens[start : start + IDS_PER_CALL])
            found |= parse_prices(
                await self._client.get_json("v1/prices/assets", params={"ids": ids})
            )
        return found

    async def decimals(self, tokens: Sequence[tuple[int, str]]) -> dict[tuple[int, str], int]:
        found: dict[tuple[int, str], int] = {}
        for start in range(0, len(tokens), IDS_PER_CALL):
            ids = ",".join(f"{c}-{a}" for c, a in tokens[start : start + IDS_PER_CALL])
            found |= parse_decimals(
                await self._client.get_json("v1/assets/all", params={"ids": ids})
            )
        return found

    async def side_cost(self, chain_id: int, market: str) -> Decimal | None:
        path = f"v1/sdk/{int(chain_id)}/markets/{address(market)}/swapping-prices"
        return parse_swap(await self._client.get_json(path))

    async def book(self, chain_id: int, market: str, pt_decimals: int) -> Book:
        payload = await self._client.get_json(
            f"v2/limit-orders/book/{int(chain_id)}",
            params={
                "market": address(market),
                "precisionDecimal": 0,  # шаг 1% доходности: покрывает весь пул
                "includeAmm": "true",
                "limit": BOOK_LEVELS,
            },
            weight=5,
        )
        return parse_book(payload, pt_decimals)

    async def history(self, chain_id: int, market: str) -> list[tuple[int, Decimal]]:
        return parse_history(
            await self._client.get_json(
                f"v3/{int(chain_id)}/markets/{address(market)}/historical-data",
                params={"time_frame": "day", "fields": "timestamp,impliedApy"},
            )
        )
