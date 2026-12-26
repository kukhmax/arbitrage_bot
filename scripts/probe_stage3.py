"""Этап 3: свечи для учёта разницы цен. Запуск: python3.15 scripts/probe_stage3.py

Берётся несколько часов по BTC. Lighter может отдать больше, чем просили: тогда в фикстуре
остаются последние строки, а полное число записывается в поле truncated_from.
"""

from __future__ import annotations

import json
import sys

from probe import EXTENDED, FIXTURES, HL, LIGHTER, NOW, fetch

HOUR = 3_600
LIGHTER_BTC = 1
KEEP = 8


def trim(source: str, name: str, *path: str) -> None:
    file = FIXTURES / source / f"{name}.json"
    record = json.loads(file.read_text(encoding="utf-8"))
    node = record["response"]
    for key in path[:-1]:
        node = node[key]
    rows = node[path[-1]]
    if len(rows) > KEEP:
        record["truncated_from"] = len(rows)
        node[path[-1]] = rows[-KEEP:]
        file.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    end = NOW // 1800 * 1800
    start = end - 3 * HOUR
    body = {
        "type": "candleSnapshot",
        "req": {"coin": "BTC", "interval": "30m", "startTime": start * 1000, "endTime": end * 1000},
    }
    fetch("hyperliquid", "candleSnapshot_30m_BTC", HL, body)
    fetch(
        "lighter",
        "markPriceCandles_30m_BTC",
        f"{LIGHTER}/markPriceCandles?market_id={LIGHTER_BTC}&resolution=30m"
        f"&start_timestamp={start * 1000}&end_timestamp={end * 1000}&count_back=6",
    )
    trim("lighter", "markPriceCandles_30m_BTC", "c")
    fetch(
        "extended",
        "candles_mark_30m_BTC",
        f"{EXTENDED}/info/candles/BTC-USD/mark-prices?interval=PT30M&limit=6&endTime={end * 1000}",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
