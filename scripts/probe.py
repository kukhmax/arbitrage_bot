"""Этап 0: разведка источников. Только чтение, только стандартная библиотека.

Запуск: python3.15 scripts/probe.py [источник ...]
Полные ответы пишутся в data/raw/, копии (большие списки обрезаются) в tests/fixtures/.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
FIXTURES = ROOT / "tests" / "fixtures"
USER_AGENT = "arb-scanner-probe/0.1"
MAX_FIXTURE_BYTES = 200_000
FIXTURE_LIST_ITEMS = 5

HL = "https://api.hyperliquid.xyz/info"
LIGHTER = "https://mainnet.zklighter.elliot.ai/api/v1"
EXTENDED = "https://api.starknet.extended.exchange/api/v1"
PENDLE = "https://api-v2.pendle.finance/core"
MORPHO = "https://api.morpho.org/v0/blue"
AAVE = "https://api.v3.aave.com/graphql"

NOW = int(time.time())
DAY_AGO = NOW - 86_400


def fetch(
    source: str,
    name: str,
    url: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Один запрос. Ошибка записывается в фикстуру и не останавливает остальные."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method="GET" if data is None else "POST")
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)

    for attempt in range(4):
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, raw, resp_headers = response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            status, raw, resp_headers = error.code, error.read(), dict(error.headers)
        except (urllib.error.URLError, TimeoutError) as error:
            status, raw, resp_headers = 0, str(error).encode(), {}
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if status != 429 or attempt == 3:
            break
        time.sleep(5 * 2**attempt)

    try:
        payload: Any = json.loads(raw, parse_float=str)  # строки, чтобы не терять точность
    except ValueError:
        payload = {"_non_json": raw.decode(errors="replace")[:2000]}

    record = {
        "request": {"url": url, "body": body},
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "status": status,
        "elapsed_ms": elapsed_ms,
        "bytes": len(raw),
        "rate_limit_headers": {
            k: v
            for k, v in resp_headers.items()
            if "ratelimit" in k.lower()
            or "rate-limit" in k.lower()
            or k.lower() in ("retry-after", "x-computing-unit")
        },
        "response": payload,
    }
    save(source, name, record)
    print(f"{source:12} {name:28} HTTP {status} {len(raw):>10} байт {elapsed_ms:>6} мс")
    return payload if status == 200 else None


def trim(value: Any) -> Any:
    if isinstance(value, list):
        return [trim(item) for item in value[:FIXTURE_LIST_ITEMS]]
    if isinstance(value, dict):
        return {key: trim(item) for key, item in value.items()}
    return value


def save(source: str, name: str, record: dict[str, Any]) -> None:
    full = json.dumps(record, ensure_ascii=False, indent=1)
    for base in (RAW, FIXTURES):
        path = base / source / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        text = full
        if base == FIXTURES and len(full.encode()) > MAX_FIXTURE_BYTES:
            text = json.dumps(
                record | {"trimmed": True, "response": trim(record["response"])},
                ensure_ascii=False,
                indent=1,
            )
        path.write_text(text, encoding="utf-8")


def probe_hyperliquid() -> None:
    fetch("hyperliquid", "metaAndAssetCtxs", HL, {"type": "metaAndAssetCtxs"})
    fetch("hyperliquid", "predictedFundings", HL, {"type": "predictedFundings"})
    for coin in ("BTC", "ETH"):
        start_ms = DAY_AGO * 1000
        fetch(
            "hyperliquid",
            f"fundingHistory_{coin}",
            HL,
            {"type": "fundingHistory", "coin": coin, "startTime": start_ms},
        )
        fetch("hyperliquid", f"l2Book_{coin}", HL, {"type": "l2Book", "coin": coin})


def probe_lighter() -> None:
    fetch("lighter", "funding-rates", f"{LIGHTER}/funding-rates")
    details = fetch("lighter", "orderBookDetails", f"{LIGHTER}/orderBookDetails")
    markets = (details or {}).get("order_book_details", [])
    ids = {m.get("symbol"): m.get("market_id") for m in markets}
    for coin in ("BTC", "ETH"):
        market_id = ids.get(coin)
        if market_id is None:
            print(f"lighter      {coin}: market_id не найден, пропуск")
            continue
        fetch(
            "lighter",
            f"fundings_{coin}",
            f"{LIGHTER}/fundings?market_id={market_id}&resolution=1h"
            f"&start_timestamp={DAY_AGO}&end_timestamp={NOW}&count_back=24",
        )
        fetch(
            "lighter",
            f"orderBookOrders_{coin}",
            f"{LIGHTER}/orderBookOrders?market_id={market_id}&limit=50",
        )


def probe_extended() -> None:
    fetch("extended", "markets", f"{EXTENDED}/info/markets")
    for coin in ("BTC", "ETH"):
        market = f"{coin}-USD"
        fetch(
            "extended",
            f"funding_{coin}",
            f"{EXTENDED}/info/{market}/funding?startTime={DAY_AGO * 1000}&endTime={NOW * 1000}",
        )
        fetch("extended", f"orderbook_{coin}", f"{EXTENDED}/info/markets/{market}/orderbook")


def probe_pendle() -> None:
    fetch("pendle", "markets_all", f"{PENDLE}/v2/markets/all?limit=100&skip=0")


def probe_morpho() -> None:
    fetch("morpho", "markets_chain1", f"{MORPHO}/markets?chain_id=1&listed=true")


def probe_aave() -> None:
    fetch("aave", "chains", AAVE, {"query": "{ chains { name chainId } }"})


def probe_jupiter() -> None:
    sol = "So11111111111111111111111111111111111111112"
    jitosol = "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn"
    headers = {"x-api-key": key} if (key := os.environ.get("JUPITER_API_KEY")) else None
    # Без параметра taker ответ содержит только котировку, транзакция не строится.
    fetch(
        "jupiter",
        "order_v2_sol_jitosol",
        f"https://api.jup.ag/swap/v2/order?inputMint={sol}&outputMint={jitosol}&amount={10**9}",
        headers=headers,
    )


PROBES = {
    "hyperliquid": probe_hyperliquid,
    "lighter": probe_lighter,
    "extended": probe_extended,
    "pendle": probe_pendle,
    "morpho": probe_morpho,
    "aave": probe_aave,
    "jupiter": probe_jupiter,
}


def main(argv: list[str]) -> int:
    for source in argv or list(PROBES):
        try:
            PROBES[source]()
        except Exception as error:  # разведка: один источник не должен ронять остальные
            print(f"{source:12} ОШИБКА {type(error).__name__}: {error}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
