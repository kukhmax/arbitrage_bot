"""Этап 7: курсы погашения, котировки и очереди LST. Запуск: python3.15 scripts/probe_stage7.py

Только чтение: eth_call, getAccountInfo и котировка Jupiter без taker (такой запрос не
возвращает транзакцию). Ответы идут в tests/fixtures/*/s7_*.json.
"""

from __future__ import annotations

import base64
import os
import sys
import time
from typing import Any

from probe import HL, fetch

RPC_ETH = "https://ethereum-rpc.publicnode.com"
RPC_SOL = "https://api.mainnet-beta.solana.com"
JUPITER = "https://api.jup.ag/swap/v2/order"
LIDO = "https://wq-api.lido.fi/v2/request-time/calculate"
SIZE_USD = 1000

# Адреса: docs.lido.fi/deployed-contracts, репозиторий rocket-pool/docs.rocketpool.net,
# @uniswap/sdk-core (quoterAddress), пул Curve stETH проверен на этапе 0.
WSTETH = "0x7f39C581F595B53c5cb19bD0b3f8dA6c935E2Ca0"
RETH = "0xae78736Cd615f374D3085123A210448E74Fc6393"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
QUOTER = "0xb27308f9F90D607463bb33eA1BeBb41C27CE5AB6"
CURVE_STETH = "0xDC24316b9AE028F1497c275EB9192a3Ea0f67022"
LIDO_QUEUE = "0x889edC2eDab5f40e902b864aD4d7AdE8E412F9B1"

SOL_MINT = "So11111111111111111111111111111111111111112"
MINTS = {
    "jitosol": "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",
    "jupsol": "jupSoLaHXQiZZTSfEWMTRRgpnyFm8f6sZdosWBjx93v",
    "msol": "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
}
# Jito: www.jito.network/docs; Marinade: marinade-ts-sdk; jupSOL проверяется по pool_mint.
ACCOUNTS = [
    "Jito4APyf642JPZPx3hGc6WWJ8zPKtRbRs4P815Awbb",
    "8VpRhuxa7sUUepdY3kQiTmX9rS5vx4WgaXiAnXq4KCtr",
    "8szGkuLTAux9XMgZ2vtY39jVSowEcpBfFfD8hXSEqdGC",
]
ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def base58(data: bytes) -> str:
    number, text = int.from_bytes(data, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        text = ALPHABET[rest] + text
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + text


def word(value: int) -> str:
    return f"{value:064x}"


def address(value: str) -> str:
    return word(int(value, 16))


def call(number: int, to: str, data: str, block: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": number,
        "method": "eth_call",
        "params": [{"to": to, "data": data}, block],
    }


def quote(token: str, fee: int, amount: int) -> str:
    """quoteExactInputSingle(tokenIn, tokenOut, fee, amountIn, sqrtPriceLimitX96)."""
    return "0xf7729d43" + address(WETH) + address(token) + word(fee) + word(amount) + word(0)


def probe_eth(eth_price: float) -> None:
    amount = int(SIZE_USD / eth_price * 10**18)
    head = fetch(
        "ethereum",
        "s7_block",
        RPC_ETH,
        {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
    )
    block = head["result"]
    calls = [
        (WSTETH, "0x035faf82"),  # stEthPerToken()
        (RETH, "0xe6aa216c"),  # getExchangeRate()
        (RETH, "0xd6eb5910"),  # getTotalCollateral()
        (LIDO_QUEUE, "0xb187bd26"),  # isPaused()
        (LIDO_QUEUE, "0x2b95b781"),  # isBunkerModeActive()
        (LIDO_QUEUE, "0xd0fb84e8"),  # unfinalizedStETH()
        (QUOTER, quote(WSTETH, 100, amount)),
        (QUOTER, quote(WSTETH, 500, amount)),
        (QUOTER, quote(RETH, 100, amount)),
        (QUOTER, quote(RETH, 500, amount)),
        # get_dy(i=0 ETH, j=1 stETH, dx)
        (CURVE_STETH, "0x5e0d443f" + word(0) + word(1) + word(amount)),
    ]
    batch = [call(i, to, data, block) for i, (to, data) in enumerate(calls)]
    batch.append({"jsonrpc": "2.0", "id": len(batch), "method": "eth_gasPrice", "params": []})
    fetch("ethereum", "s7_lst_batch", RPC_ETH, batch)


def probe_sol() -> None:
    epoch = {"jsonrpc": "2.0", "id": 1, "method": "getEpochInfo"}
    samples = {"jsonrpc": "2.0", "id": 2, "method": "getRecentPerformanceSamples", "params": [10]}
    pools = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "getMultipleAccounts",
        "params": [ACCOUNTS, {"encoding": "base64"}],
    }
    found = fetch("solana", "s7_pools", RPC_SOL, [epoch, samples, pools])
    answers = {item["id"]: item["result"] for item in found}
    reserves = [
        base58(base64.b64decode(account["data"][0])[130:162])  # StakePool.reserveStake
        for account in answers[3]["value"][:2]
    ]
    time.sleep(1)
    fetch(
        "solana",
        "s7_reserves",
        RPC_SOL,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getMultipleAccounts",
            "params": [reserves, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}],
        },
    )


def probe_quotes(sol_price: float, eth_price: float) -> None:
    key = os.environ.get("JUPITER_API_KEY")
    headers = {"x-api-key": key} if key else None
    amount = int(SIZE_USD / sol_price * 10**9)
    for name, mint in MINTS.items():
        time.sleep(2.5)
        fetch(
            "jupiter",
            f"s7_order_{name}",
            f"{JUPITER}?inputMint={SOL_MINT}&outputMint={mint}&amount={amount}",
            headers=headers,
        )
    fetch("lido", "s7_request_time", f"{LIDO}?amount={SIZE_USD / eth_price:.4f}")


def main() -> int:
    mids = fetch("hyperliquid", "s7_mids", HL, {"type": "allMids"})
    eth_price, sol_price = float(mids["ETH"]), float(mids["SOL"])
    probe_eth(eth_price)
    probe_sol()
    probe_quotes(sol_price, eth_price)
    return 0


if __name__ == "__main__":
    sys.exit(main())
