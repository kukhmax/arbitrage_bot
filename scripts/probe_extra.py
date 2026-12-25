"""Этап 0: глубина истории, полные списки рынков, Aave и курсы LST из цепочки."""

from __future__ import annotations

import sys
import time
from typing import Any

from probe import AAVE, EXTENDED, HL, LIGHTER, MORPHO, NOW, PENDLE, fetch

DAY = 86_400
ETH_RPC = "https://ethereum-rpc.publicnode.com"
SOL_RPC = "https://api.mainnet-beta.solana.com"

# Адреса: docs.lido.fi/deployed-contracts, репозиторий rocket-pool/docs.rocketpool.net,
# Uniswap/v3-periphery deploys.md.
WSTETH = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
RETH = "0xae78736Cd615f374D3085123A210448E74Fc6393"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
UNISWAP_QUOTER = "0xb27308f9F90D607463bb33eA1BeBb41C27CE5AB6"
CURVE_STETH = "0xDC24316b9AE028F1497c275EB9192a3Ea0f67022"

# Jito: www.jito.network/docs; Marinade: marinade-ts-sdk; jupSOL: проверяется по pool_mint.
SOL_ACCOUNTS = {
    "jito_stake_pool": "Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb",
    "jupsol_stake_pool": "8VpRhuxa7sUUepdY3kQiTmX9rS5vx4WgaXiAnXq4KCtr",
    "marinade_state": "8szGkuLTAux9XMgZ2vtY39jVSowEcpBfFfD8hXSEqdGC",
}
MINTS = {
    "jitosol": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
    "jupsol": "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v",
    "msol": "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
}
SOL_MINT = "So11111111111111111111111111111111111111112"

AAVE_QUERY = """
query($chainIds: [ChainId!]!) {
  markets(request: { chainIds: $chainIds }) {
    name
    chain { chainId }
    eModeCategories {
      label
      maxLTV { value }
      liquidationThreshold { value }
      reserves { underlyingToken { symbol address } canBeCollateral canBeBorrowed }
    }
    reserves {
      underlyingToken { symbol address decimals }
      isFrozen
      isPaused
      supplyInfo {
        apy { value }
        maxLTV { value }
        liquidationThreshold { value }
        canBeCollateral
        supplyCapReached
      }
      borrowInfo {
        apy { value }
        availableLiquidity { amount { value } usd }
        borrowCapReached
      }
    }
  }
}
"""


def word(value: int) -> str:
    return f"{value:064x}"


def eth_call(name: str, to: str, data: str) -> None:
    fetch(
        "ethereum",
        name,
        ETH_RPC,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": to, "data": data}, "latest"],
        },
    )
    time.sleep(0.3)


def probe_history() -> None:
    for days in (90, 1000):
        start = NOW - days * DAY
        fetch(
            "hyperliquid",
            f"history_{days}d_BTC",
            HL,
            {"type": "fundingHistory", "coin": "BTC", "startTime": start * 1000},
        )
        time.sleep(3)
        fetch(
            "lighter",
            f"history_{days}d_BTC",
            f"{LIGHTER}/fundings?market_id=1&resolution=1h&start_timestamp={start}"
            f"&end_timestamp={NOW}&count_back=0",
        )
        fetch(
            "extended",
            f"history_{days}d_BTC",
            f"{EXTENDED}/info/BTC-USD/funding?startTime={start * 1000}&endTime={NOW * 1000}",
        )
    for coin in ("BTC", "ETH"):
        time.sleep(10)
        fetch("hyperliquid", f"l2Book_{coin}", HL, {"type": "l2Book", "coin": coin})


def probe_pendle_all() -> None:
    skip, total = 0, 1
    while skip < total:
        page = fetch(
            "pendle", f"markets_page_{skip:04d}", f"{PENDLE}/v2/markets/all?limit=100&skip={skip}"
        )
        if page is None:
            break
        total, skip = page["total"], skip + 100
        time.sleep(2)


def probe_morpho_all() -> None:
    cursor, page_no = "", 0
    while True:
        suffix = f"&cursor={cursor}" if cursor else ""
        page = fetch(
            "morpho",
            f"markets_listed_{page_no:03d}",
            f"{MORPHO}/markets?listed=true&limit=100{suffix}",
        )
        if page is None or not page.get("cursor") or page_no > 60:
            break
        cursor, page_no = page["cursor"], page_no + 1
        time.sleep(0.2)


def probe_aave_markets() -> None:
    chains = fetch("aave", "chains", AAVE, {"query": "{ chains { name chainId isTestnet } }"})
    ids = [c["chainId"] for c in chains["data"]["chains"] if not c["isTestnet"]]
    fetch("aave", "markets", AAVE, {"query": AAVE_QUERY, "variables": {"chainIds": ids}})


def probe_lst_eth() -> None:
    fetch(
        "lido",
        "request-time-calculate",
        "https://wq-api.lido.fi/v2/request-time/calculate?amount=1",
    )
    one = 10**18
    eth_call("wsteth_stEthPerToken", WSTETH, "0x035faf82")
    eth_call("reth_getExchangeRate", RETH, "0xe6aa216c")
    # Curve: get_dy(i=1 stETH, j=0 ETH, dx=1e18)
    eth_call("curve_steth_to_eth", CURVE_STETH, "0x5e0d443f" + word(1) + word(0) + word(one))
    # Uniswap V3 Quoter: quoteExactInputSingle(tokenIn, tokenOut, fee, amountIn, 0)
    for name, token in (("wsteth", WSTETH), ("reth", RETH)):
        for fee in (100, 500):
            data = "0xf7729d43" + word(int(token, 16)) + word(int(WETH, 16))
            eth_call(
                f"uniswap_{name}_weth_{fee}", UNISWAP_QUOTER, data + word(fee) + word(one) + word(0)
            )


def probe_lst_sol() -> None:
    for name, address in SOL_ACCOUNTS.items():
        fetch(
            "solana",
            name,
            SOL_RPC,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getAccountInfo",
                "params": [address, {"encoding": "base64"}],
            },
        )
        time.sleep(1)
    for name, mint in MINTS.items():  # продаём SOL, покупаем LST на 1 SOL
        fetch(
            "jupiter",
            f"order_sol_{name}",
            "https://api.jup.ag/swap/v2/order"
            f"?inputMint={SOL_MINT}&outputMint={mint}&amount={10**9}",
        )
        time.sleep(2.5)


# Образец рынка PT-reUSD: Morpho (Ethereum) и соответствующий рынок Pendle.
MORPHO_SAMPLE = "1:0x3db97ef6275e32389d0b6fb5d342e8c1d04b6bd867d99cb8bdcef177a8dc5b3b"
PT_REUSD = "0x5fa2b8E778eefC416811cD13322faC6eB36f29E0"


def probe_samples() -> None:
    url = f"{MORPHO}/markets/{MORPHO_SAMPLE}"
    for part in ("", "/state", "/apy-averages", "/liquidity"):
        fetch("morpho", f"market{part.replace('/', '_') or '_info'}", url + part)
    for part in ("state", "apy"):
        fetch("morpho", f"market_{part}_history", f"{url}/{part}/history?lookback=thirty_days")
    page = fetch("pendle", "markets_reusd_lookup", f"{PENDLE}/v2/markets/all?limit=100&skip=0")
    skip = 0
    while page is not None:
        for market in page["results"]:
            if market["pt"].lower() == f"1-{PT_REUSD}".lower():
                fetch(
                    "pendle",
                    "history_reusd",
                    f"{PENDLE}/v3/1/markets/{market['address']}/historical-data",
                )
                return
        skip += 100
        if skip >= page["total"]:
            return
        page = fetch(
            "pendle", "markets_reusd_lookup", f"{PENDLE}/v2/markets/all?limit=100&skip={skip}"
        )


def probe_lighter_sign() -> None:
    details = fetch("lighter", "orderBookDetails", f"{LIGHTER}/orderBookDetails")
    for market in (details or {}).get("order_book_details", []):
        if market["symbol"] in ("AAVE", "ONDO"):
            fetch(
                "lighter",
                f"fundings_sign_{market['symbol']}",
                f"{LIGHTER}/fundings?market_id={market['market_id']}&resolution=1h"
                f"&start_timestamp={NOW - 6 * 3600}&end_timestamp={NOW}&count_back=0",
            )
    fetch("lighter", "funding-rates", f"{LIGHTER}/funding-rates")
    fetch(
        "hyperliquid",
        "history_from_zero_BTC",
        HL,
        {"type": "fundingHistory", "coin": "BTC", "startTime": 0},
    )


PROBES: dict[str, Any] = {
    "samples": probe_samples,
    "lighter_sign": probe_lighter_sign,
    "history": probe_history,
    "pendle": probe_pendle_all,
    "morpho": probe_morpho_all,
    "aave": probe_aave_markets,
    "lst_eth": probe_lst_eth,
    "lst_sol": probe_lst_sol,
}


def main(argv: list[str]) -> int:
    for name in argv or list(PROBES):
        try:
            PROBES[name]()
        except Exception as error:  # разведка: одна проверка не должна ронять остальные
            print(f"{name:12} ОШИБКА {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
