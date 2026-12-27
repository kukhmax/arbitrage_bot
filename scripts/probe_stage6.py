"""Этап 6: ответы Pendle, Morpho, Aave и Ethereum RPC. Запуск: python3.15 scripts/probe_stage6.py

Только чтение. Полные ответы остаются в data/raw/, в фикстуры идут только нужные записи:
рынок PT-reUSD (Ethereum, заём на Morpho) и PT-sUSDE (Plasma, заём на Aave).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any

from probe import AAVE, FIXTURES, MORPHO, PENDLE, RAW, fetch

RPC_ETH = "https://ethereum-rpc.publicnode.com"
REUSD_MARKET = "0x081e16e607d66c87066ec56aa82dc98844bcb411"
REUSD_PT = "0x5fa2b8e778eefc416811cd13322fac6eb36f29e0"
REUSD_USDC = "0x3db97ef6275e32389d0b6fb5d342e8c1d04b6bd867d99cb8bdcef177a8dc5b3b"
PLASMA_NAMES = {(1, "reUSD"), (9745, "sUSDe")}
AAVE_PLASMA = "0x925a2A7214Ed92428B5b1B090F80b25700095e12"
USDT0 = "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb"
TOKENS = (
    "1-0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # USDC
    "1-0xdac17f958d2ee523a2206206994597c13d831ec7",  # USDT
    f"1-{REUSD_PT}",
    "1-0xae8fc9288685516d2eca717056ca69303b348752",  # расчётный актив PT-reUSD
)

AAVE_MARKETS = """query($chains: [ChainId!]!) { markets(request: {chainIds: $chains}) {
  name address chain { chainId }
  eModeCategories { label maxLTV { value } liquidationThreshold { value }
    reserves { underlyingToken { address symbol } canBeCollateral canBeBorrowed } }
  reserves { underlyingToken { address symbol decimals } isFrozen isPaused usdExchangeRate
    supplyInfo { apy { value } maxLTV { value } liquidationThreshold { value }
      canBeCollateral supplyCapReached }
    borrowInfo { apy { value } availableLiquidity { usd } borrowCapReached } } } }"""
AAVE_HISTORY = """query($request: BorrowAPYHistoryRequest!) {
  borrowAPYHistory(request: $request) { date avgRate { value } } }"""


def keep(source: str, name: str, edit: Callable[[Any], Any]) -> None:
    """Отобрать записи из полного ответа: в фикстуре длинные списки уже обрезаны."""
    file = FIXTURES / source / f"{name}.json"
    record = json.loads((RAW / source / f"{name}.json").read_text(encoding="utf-8"))
    record["response"] = edit(record["response"])
    record["filtered"] = True
    file.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def wanted_markets(response: Any) -> Any:
    rows = [m for m in response["results"] if (m["chainId"], m["name"]) in PLASMA_NAMES]
    for row in rows:  # в расчёте эти поля не участвуют, а занимают почти весь ответ
        for key in list(row):
            if key.endswith(("Breakdown", "Protocols")) or key in ("icon", "points"):
                del row[key]
    return response | {"results": rows}


def wanted_loops(response: Any) -> Any:
    rows = [r for r in response["results"] if r["ptAddress"].lower() == REUSD_PT]
    for row in rows:
        for option in row["info"]["options"]:
            option["data"].pop("borrowRateCurve", None)
            for key in ("iconUrl", "description"):
                option.pop(key, None)
            option["risks"].pop("description", None)
            option.pop("healthFactorBands", None)
    return response | {"results": rows}


def wanted_reserves(response: Any) -> Any:
    markets = []
    for market in response["data"]["markets"]:
        if market["name"] not in ("AaveV3Plasma", "AaveV3Ethereum"):
            continue
        modes = [m for m in market["eModeCategories"] if "PT_sUSDe_28JAN2027" in m["label"]]
        tokens = {r["underlyingToken"]["address"] for m in modes for r in m["reserves"]}
        market["eModeCategories"] = modes
        market["reserves"] = [
            r
            for r in market["reserves"]
            if r["underlyingToken"]["address"] in tokens or r["underlyingToken"]["symbol"] == "USDC"
        ]
        markets.append(market)
    return {"data": {"markets": markets}}


def main() -> int:
    fetch("pendle", "s6_markets_active", f"{PENDLE}/v2/markets/all?isActive=true&limit=100")
    keep("pendle", "s6_markets_active", wanted_markets)
    fetch("pendle", "s6_loops", f"{PENDLE}/v2/pt-looping/loop/pts/looping?chainId=1")
    keep("pendle", "s6_loops", wanted_loops)
    fetch("pendle", "s6_prices", f"{PENDLE}/v1/prices/assets?ids={','.join(TOKENS)}")
    fetch("pendle", "s6_assets", f"{PENDLE}/v1/assets/all?ids=1-{REUSD_PT}")
    fetch("pendle", "s6_swap_reusd", f"{PENDLE}/v1/sdk/1/markets/{REUSD_MARKET}/swapping-prices")
    fetch(
        "pendle",
        "s6_book_reusd",
        f"{PENDLE}/v2/limit-orders/book/1?market={REUSD_MARKET}"
        "&precisionDecimal=0&includeAmm=true&limit=50",
    )
    fetch(
        "pendle",
        "s6_history_reusd",
        f"{PENDLE}/v3/1/markets/{REUSD_MARKET}/historical-data"
        "?time_frame=day&fields=timestamp,impliedApy",
    )
    fetch(
        "morpho",
        "s6_markets_by_collateral",
        f"{MORPHO}/markets?chain_id=1&listed=true&limit=100&collateral_tokens={REUSD_PT}",
    )
    market = f"{MORPHO}/markets/1:{REUSD_USDC}"
    fetch("morpho", "s6_apy_averages", f"{market}/apy-averages")
    fetch("morpho", "s6_liquidity", f"{market}/liquidity")
    fetch("morpho", "s6_apy_history", f"{market}/apy/history?lookback=thirty_days")
    fetch("aave", "s6_markets", AAVE, {"query": AAVE_MARKETS, "variables": {"chains": [1, 9745]}})
    keep("aave", "s6_markets", wanted_reserves)
    request = {
        "chainId": 9745,
        "market": AAVE_PLASMA,
        "underlyingToken": USDT0,
        "window": "LAST_WEEK",
    }
    fetch(
        "aave",
        "s6_borrow_history",
        AAVE,
        {"query": AAVE_HISTORY, "variables": {"request": request}},
    )
    fetch(
        "ethereum",
        "s6_gas_price",
        RPC_ETH,
        {"jsonrpc": "2.0", "id": 1, "method": "eth_gasPrice", "params": []},
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
