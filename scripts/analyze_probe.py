"""Этап 0: цифры для docs/DATA_SOURCES.md из сохранённых ответов data/raw/."""

from __future__ import annotations

import base64
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

RAW = Path(__file__).resolve().parent.parent / "data" / "raw"
BASE_HOURLY = Decimal("0.0001") / 8  # базовая ставка 0,01% за 8 часов
MAX_PRICE_DIFF = Decimal("0.02")


def load(name: str) -> Any:
    return json.loads((RAW / f"{name}.json").read_text(encoding="utf-8"))["response"]


def pages(pattern: str, key: str) -> list[Any]:
    return [
        item
        for path in sorted(RAW.glob(pattern))
        for item in json.loads(path.read_text(encoding="utf-8"))["response"][key]
    ]


def when(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def utc(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%d.%m.%Y %H:%M")


def stats(values: list[Decimal]) -> str:
    mean = sum(values, Decimal(0)) / len(values)
    return f"n={len(values)} среднее={mean:.10f} мин={min(values):f} макс={max(values):f}"


def lighter_signed(row: dict[str, str]) -> Decimal:
    """rate у Lighter: проценты за час без знака, знак задаёт direction."""
    sign = 1 if row["direction"] == "long" else -1
    return sign * Decimal(row["rate"]) / 100


def units() -> None:
    print("\n=== Единицы фандинга (доля за час), базовая", f"{BASE_HOURLY:f}")
    meta, ctxs = load("hyperliquid/metaAndAssetCtxs")
    names = [item["name"] for item in meta["universe"]]
    current = {
        (r["exchange"], r["symbol"]): Decimal(str(r["rate"]))
        for r in load("lighter/funding-rates")["funding_rates"]
    }
    extended = {m["name"]: m for m in load("extended/markets")["data"]}
    details = load("lighter/orderBookDetails")["order_book_details"]
    for coin in ("BTC", "ETH"):
        hl = [Decimal(r["fundingRate"]) for r in load(f"hyperliquid/fundingHistory_{coin}")]
        rows = load(f"lighter/fundings_{coin}")["fundings"]
        ex = [Decimal(r["f"]) for r in load(f"extended/funding_{coin}")["data"]]
        index = next(Decimal(m["index_price"]) for m in details if m["symbol"] == coin)
        print(f"{coin} Hyperliquid сейчас={ctxs[names.index(coin)]['funding']} 24ч: {stats(hl)}")
        print(
            f"{coin} Lighter funding-rates={current['lighter', coin]:f} (за 8 ч) "
            f"/8={current['lighter', coin] / 8:f}"
        )
        print(
            f"{coin} Lighter 24ч: {stats([lighter_signed(r) for r in rows])}; "
            f"value/index={Decimal(rows[-1]['value']) / index:.8f}"
        )
        print(
            f"{coin} Extended сейчас={extended[coin + '-USD']['marketStats']['fundingRate']} "
            f"24ч: {stats(ex)}"
        )
    for coin in ("AAVE", "ONDO"):
        row = load(f"lighter/fundings_sign_{coin}")["fundings"][-1]
        print(
            f"знак {coin}: funding-rates={current['lighter', coin]:f} "
            f"история rate={row['rate']} direction={row['direction']}"
        )


def history() -> None:
    print("\n=== Глубина истории за один запрос (BTC)")
    for days in ("90d", "1000d"):
        hl = load(f"hyperliquid/history_{days}_BTC")
        li = load(f"lighter/history_{days}_BTC")["fundings"]
        ex = load(f"extended/history_{days}_BTC")["data"]
        print(f"{days:>5} HL {len(hl)} {utc(hl[0]['time'] / 1000)} - {utc(hl[-1]['time'] / 1000)}")
        print(f"{days:>5} LI {len(li)} {utc(li[0]['timestamp'])} - {utc(li[-1]['timestamp'])}")
        print(f"{days:>5} EX {len(ex)} {utc(ex[-1]['T'] / 1000)} - {utc(ex[0]['T'] / 1000)}")
    first = load("hyperliquid/history_from_zero_BTC")
    print("HL первая запись", utc(first[0]["time"] / 1000))


def split_multiplier(symbol: str) -> tuple[str, int]:
    for prefix, factor in (("1000000", 10**6), ("1000", 1000), ("1M", 10**6), ("k", 1000)):
        rest = symbol.removeprefix(prefix)
        if rest != symbol and rest.isupper():
            return rest, factor
    return symbol, 1


def funding_markets() -> None:
    print("\n=== Модуль A: крипто-перпетуалы и общие монеты")
    meta, ctxs = load("hyperliquid/metaAndAssetCtxs")
    extended = [
        m
        for m in load("extended/markets")["data"]
        if m["category"] == "Crypto" and m["status"] == "ACTIVE" and m["type"] == "PERPETUAL"
    ]
    lighter = [
        m
        for m in load("lighter/orderBookDetails")["order_book_details"]
        if m["status"] == "active" and m["strategy_index"] in (2, 7)
    ]
    raw = {
        "HL": {
            u["name"]: c["markPx"]
            for u, c in zip(meta["universe"], ctxs, strict=True)
            if not u.get("isDelisted")
        },
        "LI": {m["symbol"]: m["mark_price"] for m in lighter},
        "EX": {m["assetName"]: m["marketStats"]["markPrice"] for m in extended},
    }
    table = {
        venue: {
            split_multiplier(s)[0]: (s, Decimal(p) / split_multiplier(s)[1])
            for s, p in prices.items()
        }
        for venue, prices in raw.items()
    }
    book = {split_multiplier(m["assetName"])[0] for m in extended if not m["isRfq"]}
    print(
        {venue: len(rows) for venue, rows in table.items()},
        f"Extended: стакан={len(book)} RFQ={len(extended) - len(book)}",
    )
    for a, b in (("HL", "LI"), ("HL", "EX"), ("LI", "EX")):
        common = set(table[a]) & set(table[b])
        diffs = sorted(
            (
                (abs(table[a][c][1] - table[b][c][1]) / min(table[a][c][1], table[b][c][1]), c)
                for c in common
            ),
            reverse=True,
        )
        blocked = [f"{c} ({d:.0%})" for d, c in diffs if d > MAX_PRICE_DIFF]
        extra = f", из них Extended со стаканом={len(common & book)}" if "EX" in (a, b) else ""
        print(f"{a}-{b}: общих={len(common)} заблокировано={blocked}{extra}")
    print("на всех трёх:", len(set(table["HL"]) & set(table["LI"]) & set(table["EX"])))


def pt_markets() -> None:
    print("\n=== Модуль B: PT в залоге")
    now = datetime.now(UTC)
    pendle = pages("pendle/markets_page_*.json", "results")
    active = {m["pt"].lower(): m for m in pendle if when(m["expiry"]) > now}
    morpho: dict[str, int] = Counter(
        f"{m['chain_id']}-{m['collateral_token']}".lower()
        for m in pages("morpho/markets_listed_*.json", "data")
    )
    aave: set[str] = set()
    for market in load("aave/markets")["data"]["markets"]:
        emode = {
            r["underlyingToken"]["address"].lower()
            for e in market["eModeCategories"]
            for r in e["reserves"]
            if r["canBeCollateral"]
        }
        for reserve in market["reserves"]:
            address = reserve["underlyingToken"]["address"].lower()
            usable = not reserve["isFrozen"] and not reserve["isPaused"]
            if usable and (reserve["supplyInfo"]["canBeCollateral"] or address in emode):
                aave.add(f"{market['chain']['chainId']}-{address}")
        if market["chain"]["chainId"] == 1:
            for reserve in market["reserves"]:
                if reserve["underlyingToken"]["symbol"] == "USDC":
                    print(
                        f"Aave {market['name']}: supply USDC "
                        f"{Decimal(reserve['supplyInfo']['apy']['value']):.4%}"
                    )
    on_morpho, on_aave = set(active) & set(morpho), set(active) & aave
    both = on_morpho | on_aave
    print(f"Pendle всего={len(pendle)} активных={len(active)}")
    print(f"PT в залоге: Morpho={len(on_morpho)} Aave={len(on_aave)} всего={len(both)}")

    def days(key: str) -> int:
        return (when(active[key]["expiry"]) - now).days

    def liquidity(key: str) -> Decimal:
        return Decimal(str(active[key]["details"].get("liquidity") or 0))

    in_range = {k for k in both if 14 <= days(k) <= 180}
    print(
        f"срок 14-180 дней={len(in_range)}; из них ликвидность >= 1M: "
        f"{sum(liquidity(k) >= 10**6 for k in in_range)}, >= 5M: "
        f"{sum(liquidity(k) >= 5 * 10**6 for k in in_range)}"
    )
    for key in sorted(both, key=liquidity, reverse=True)[:6]:
        m = active[key]
        print(
            f"  chain {m['chainId']:>5} {m['name']:8} дней={days(key):>3} "
            f"ликвидность={liquidity(key):>12,.0f} impliedApy="
            f"{Decimal(str(m['details']['impliedApy'])):.2%}"
        )


def base58(data: bytes) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number, out = int.from_bytes(data, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        out = alphabet[rest] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def u64(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 8], "little")


def lst() -> None:
    print("\n=== Модуль C: курс погашения и котировка на 1 ETH / 1 SOL")

    def call(name: str) -> Decimal:
        return Decimal(int(load(f"ethereum/{name}")["result"], 16)) / 10**18

    fair = {"wsteth": call("wsteth_stEthPerToken"), "reth": call("reth_getExchangeRate")}
    for coin, rate in fair.items():
        for fee in (100, 500):  # котировка продажи LST за WETH
            market = call(f"uniswap_{coin}_weth_{fee}")
            print(
                f"{coin:8} курс={rate:.6f} Uniswap fee={fee}: {market:.6f} "
                f"разница={1 - market / rate:.3%}"
            )
    print(f"stETH->ETH Curve: {call('curve_steth_to_eth'):.6f}")
    lido = load("lido/request-time-calculate")["requestInfo"]
    print(f"очередь Lido: {Decimal(lido['finalizationIn']) / 86_400_000:.1f} дней")
    pools = {"jitosol": "jito_stake_pool", "jupsol": "jupsol_stake_pool", "msol": "marinade_state"}
    for coin, account in pools.items():
        value = load(f"solana/{account}")["result"]["value"]
        data = base64.b64decode(value["data"][0])
        if coin == "msol":  # Marinade State: msol_price (u64, масштаб 2^32), смещение из IDL
            mint, rate = base58(data[8:40]), Decimal(u64(data, 512)) / 2**32
        else:  # SPL StakePool: pool_mint, total_lamports, pool_token_supply
            mint, rate = base58(data[162:194]), Decimal(u64(data, 258)) / u64(data, 266)
        quote = load(f"jupiter/order_sol_{coin}")
        price = Decimal(quote["inAmount"]) / Decimal(quote["outAmount"])
        print(
            f"{coin:8} курс={rate:.6f} цена покупки={price:.6f} дисконт={1 - price / rate:.3%} "
            f"mint={mint[:8]} owner={value['owner'][:8]}"
        )


if __name__ == "__main__":
    print("Расчёт по data/raw, сейчас", utc(datetime.now(UTC).timestamp()), "UTC")
    for section in (units, history, funding_markets, pt_markets, lst):
        section()
