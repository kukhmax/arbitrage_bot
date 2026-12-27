"""Aave V3, GraphQL только на чтение: что можно занять под PT, ставки и ставка вклада USDC.

Все APY и пороги это доли строками. Залог PT обычно разрешён только внутри E-Mode.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from arb_scanner.core.clock import to_ms
from arb_scanner.core.http import SourceClient
from arb_scanner.sources.base import number, parsing, required
from arb_scanner.sources.pendle import address

NAME = "aave"
DAY_MS = 86_400_000
CORE_MARKET = "AaveV3Ethereum"  # с его USDC сравниваются доходности

MARKETS_QUERY = """query($chains: [ChainId!]!) { markets(request: {chainIds: $chains}) {
  name address chain { chainId }
  eModeCategories { label maxLTV { value } liquidationThreshold { value }
    reserves { underlyingToken { address symbol } canBeCollateral canBeBorrowed } }
  reserves { underlyingToken { address symbol decimals } isFrozen isPaused usdExchangeRate
    supplyInfo { apy { value } maxLTV { value } liquidationThreshold { value }
      canBeCollateral supplyCapReached }
    borrowInfo { apy { value } availableLiquidity { usd } borrowCapReached } } } }"""
CHAINS_QUERY = "{ chains { chainId isTestnet } }"
HISTORY_QUERY = """query($request: BorrowAPYHistoryRequest!) {
  borrowAPYHistory(request: $request) { date avgRate { value } } }"""


@dataclass(frozen=True)
class Option:
    """Под PT можно занять debt_token в этом пуле Aave."""

    chain_id: int
    pool: str
    pt: str
    debt_token: str
    debt_symbol: str
    lltv: Decimal
    borrow_now: Decimal
    free_usd: Decimal
    debt_price_usd: Decimal | None
    supply_capped: bool


@dataclass(frozen=True)
class Markets:
    options: list[Option]
    usdc_supply_apy: Decimal | None


def _data(payload: Any) -> Any:
    if payload.get("errors"):
        raise ValueError(f"GraphQL: {str(payload['errors'])[:200]}")
    return payload["data"]


def _value(node: Any) -> Decimal | None:
    return None if node is None else number(node["value"])


def parse_markets(payload: Any, pts: set[tuple[int, str]]) -> Markets:
    with parsing(NAME):
        options: dict[tuple[int, str, str, str], Option] = {}
        usdc = None
        for market in _data(payload)["markets"]:
            chain, pool = int(market["chain"]["chainId"]), address(market["address"])
            reserves = {address(r["underlyingToken"]["address"]): r for r in market["reserves"]}
            if market["name"] == CORE_MARKET:
                for reserve in reserves.values():
                    if reserve["underlyingToken"]["symbol"] == "USDC":
                        usdc = _value(reserve["supplyInfo"]["apy"])
            for mode in market["eModeCategories"]:
                threshold = _value(mode["liquidationThreshold"])
                members = {address(r["underlyingToken"]["address"]): r for r in mode["reserves"]}
                for pt, member in members.items():
                    collateral = reserves.get(pt)
                    if not (member["canBeCollateral"] and (chain, pt) in pts and collateral):
                        continue
                    for debt, other in members.items():
                        borrowed = reserves.get(debt)
                        if not (other["canBeBorrowed"] and borrowed and borrowed["borrowInfo"]):
                            continue
                        if threshold is None or threshold <= 0:
                            continue
                        info = borrowed["borrowInfo"]
                        closed = (
                            borrowed["isFrozen"] or borrowed["isPaused"] or info["borrowCapReached"]
                        )
                        option = Option(
                            chain_id=chain,
                            pool=pool,
                            pt=pt,
                            debt_token=debt,
                            debt_symbol=str(borrowed["underlyingToken"]["symbol"])[:20],
                            lltv=threshold,
                            borrow_now=required(info["apy"]["value"]),
                            free_usd=Decimal(0)
                            if closed
                            else required(info["availableLiquidity"]["usd"]),
                            debt_price_usd=number(borrowed.get("usdExchangeRate")),
                            supply_capped=bool(
                                collateral["isFrozen"]
                                or collateral["isPaused"]
                                or collateral["supplyInfo"]["supplyCapReached"]
                            ),
                        )
                        key = (chain, pool, pt, debt)
                        if key not in options or option.lltv > options[key].lltv:
                            options[key] = option
        return Markets(list(options.values()), usdc)


def parse_chains(payload: Any) -> set[int]:
    with parsing(NAME):
        return {int(c["chainId"]) for c in _data(payload)["chains"] if not c["isTestnet"]}


def parse_history(payload: Any) -> list[tuple[int, Decimal]]:
    """Почасовые точки сведены в средние по суткам UTC."""
    with parsing(NAME):
        days: dict[int, list[Decimal]] = {}
        for row in _data(payload)["borrowAPYHistory"]:
            moment = to_ms(datetime.fromisoformat(row["date"].replace("Z", "+00:00")))
            days.setdefault(moment // DAY_MS * DAY_MS, []).append(required(row["avgRate"]["value"]))
        return sorted((day, sum(values, Decimal(0)) / len(values)) for day, values in days.items())


class Aave:
    def __init__(self, client: SourceClient) -> None:
        self._client = client

    async def chains(self) -> set[int]:
        """Сети, где есть Aave: запрос с незнакомой сетью отклоняется целиком."""
        return parse_chains(await self._client.post_json("graphql", {"query": CHAINS_QUERY}))

    async def markets(self, chains: Sequence[int], pts: set[tuple[int, str]]) -> Markets:
        body = {"query": MARKETS_QUERY, "variables": {"chains": sorted(chains)}}
        return parse_markets(await self._client.post_json("graphql", body), pts)

    async def borrow_days(
        self, chain_id: int, pool: str, token: str, window: str
    ) -> list[tuple[int, Decimal]]:
        request = {
            "chainId": int(chain_id),
            "market": address(pool),
            "underlyingToken": address(token),
            "window": window,  # LAST_WEEK или LAST_MONTH
        }
        body = {"query": HISTORY_QUERY, "variables": {"request": request}}
        return parse_history(await self._client.post_json("graphql", body))
