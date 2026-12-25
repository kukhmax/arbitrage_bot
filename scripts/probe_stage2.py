"""Этап 2: параметры, не проверенные на этапе 0. Окна истории, глубина стакана, RFQ Extended.

Запуск: python3.15 scripts/probe_stage2.py
"""

from __future__ import annotations

import sys

from probe import EXTENDED, HL, LIGHTER, NOW, fetch

HOUR = 3_600
LIGHTER_BTC = 1


def main() -> int:
    start = NOW - 90 * 24 * HOUR
    fetch(
        "hyperliquid",
        "fundingHistory_window_BTC",
        HL,
        {
            "type": "fundingHistory",
            "coin": "BTC",
            "startTime": start * 1000,
            "endTime": (start + 10 * HOUR) * 1000,
        },
    )
    end = NOW - 750 * HOUR
    fetch(
        "lighter",
        "fundings_page_BTC",
        f"{LIGHTER}/fundings?market_id={LIGHTER_BTC}&resolution=1h"
        f"&start_timestamp={end - 24 * HOUR}&end_timestamp={end}&count_back=0",
    )
    fetch(
        "lighter",
        "orderBookOrders_250_BTC",
        f"{LIGHTER}/orderBookOrders?market_id={LIGHTER_BTC}&limit=250",
    )
    fetch(
        "extended",
        "funding_rfq_kBOME",
        f"{EXTENDED}/info/kBOME-USD/funding"
        f"?startTime={(NOW - 24 * HOUR) * 1000}&endTime={NOW * 1000}",
    )
    fetch("extended", "orderbook_rfq_kBOME", f"{EXTENDED}/info/markets/kBOME-USD/orderbook")
    return 0


if __name__ == "__main__":
    sys.exit(main())
