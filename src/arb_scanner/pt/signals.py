"""Расчёт по всем парам «PT и заём под него» на момент now по тому, что уже лежит в базе."""

import sqlite3
from collections.abc import Sequence
from decimal import Decimal

from arb_scanner.core.config import Config
from arb_scanner.core.store import transaction
from arb_scanner.pt import store
from arb_scanner.strategies import pt_carry as p

WETH = (1, "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2")  # цена ETH для газа
WEI = Decimal(10) ** 18


def settings_from(config: Config) -> p.Settings:
    c = config.pt_carry
    return p.Settings(
        leverage=c.max_leverage,
        min_hf=c.min_hf,
        min_edge=c.min_net_edge_over_unlevered,
        min_liquidity_usd=c.min_pool_liquidity_usd,
        days_min=c.days_to_expiry[0],
        days_max=c.days_to_expiry[1],
        capital_usd=config.paper_size_usd,
        free_borrow_multiple=c.free_borrow_multiple,
        yield_shocks=c.yield_shocks,
        depegs=c.depegs,
        borrow_multiplier=c.borrow_multiplier,
    )


def max_age_ms(config: Config) -> int:
    return config.pt_carry.max_age_min * 60_000


def gas_usd(
    connection: sqlite3.Connection, config: Config, chain_id: int, now_ms: int
) -> Decimal | None:
    """Цена газа одного входа или выхода. Для других сетей это допущение из конфига."""
    if chain_id != 1:
        return config.pt_carry.gas_usd_other_chains
    age = max_age_ms(config)
    wei = store.rate(connection, "gas_price_wei", now_ms, age)
    eth = store.price(connection, *WETH, now_ms, age)
    if wei is None or eth is None:
        return None
    return wei * config.pt_carry.gas_units_per_side / WEI * eth


def borrow_peak(loan: sqlite3.Row) -> Decimal | None:
    """Ставка для стресса. Суточные точки Morpho сглажены и бывают ниже среднего за 7 дней
    и текущей ставки, поэтому берётся наибольшее из трёх.
    """
    peak = store.dec(loan["borrow_max_30d"])
    if peak is None:
        return None
    others = (store.dec(loan["borrow_7d"]), store.dec(loan["borrow_now"]))
    return max([peak, *(rate for rate in others if rate is not None)])


def inputs(
    connection: sqlite3.Connection,
    config: Config,
    market: sqlite3.Row,
    loan: sqlite3.Row,
    now_ms: int,
) -> p.Inputs:
    chain, age = market["chain_id"], max_age_ms(config)
    leverage = config.pt_carry.max_leverage
    days = Decimal(market["expiry_ms"] - now_ms) / store.DAY_MS
    implied = store.dec(market["implied_apy"])
    quote = store.latest_quote(connection, chain, market["market"], now_ms, age)
    asset_usd = store.price(connection, chain, market["accounting"], now_ms, age)
    buy = None if quote is None else store.levels(quote["buy"])
    sell = None if quote is None else store.levels(quote["sell"])

    impact = fall = size = None
    if implied is not None and days > 0:
        if buy is not None and asset_usd is not None:
            amount = config.paper_size_usd * leverage / (asset_usd * p.pt_price(implied, days))
            impact = p.price_impact(buy, implied, days, amount)
        if sell is not None:
            fall = p.max_pool_drop(sell, implied, days)
            drop = p.drop_to_liquidation(leverage, Decimal(loan["lltv"]))
            if drop is not None:
                size = p.size_to_drop(sell, implied, days, drop)

    oracle = store.oracle(connection, chain, market["pt"], loan["protocol"], loan["debt_token"])
    return p.Inputs(
        chain_id=chain,
        market=market["market"],
        name=market["name"],
        pt=market["pt"],
        accounting=market["accounting"],
        debt_token=loan["debt_token"],
        expiry_ms=market["expiry_ms"],
        protocol=loan["protocol"],
        option=loan["option"],
        debt_symbol=loan["debt_symbol"] or loan["debt_token"][:8],
        lltv=Decimal(loan["lltv"]),
        oracle_pt=None if oracle is None else oracle["oracle_pt"],
        oracle_underlying=None if oracle is None else oracle["oracle_underlying"],
        days=days,
        implied_apy=implied,
        underlying_apy=store.dec(market["underlying_apy"]),
        liquidity_usd=store.dec(market["liquidity_usd"]),
        borrow_now=store.dec(loan["borrow_now"]),
        borrow_7d=store.dec(loan["borrow_7d"]),
        borrow_max_30d=borrow_peak(loan),
        free_usd=store.dec(loan["free_usd"]),
        side_cost=None if quote is None else store.dec(quote["side_cost"]),
        impact=impact,
        gas_usd=gas_usd(connection, config, chain, now_ms),
        usdc_supply_apy=store.rate(connection, "usdc_supply_apy", now_ms, age),
        max_pool_drop=fall,
        liquidation_size_pt=size,
        supply_capped=bool(loan["supply_capped"]),
        data_ms=min(market["observed_at_ms"], loan["observed_at_ms"]),
    )


def rank(item: p.Assessment) -> tuple[bool, Decimal]:
    value = item.net_levered
    return (not item.passes, Decimal(10**9) if value is None else -value)


def build(connection: sqlite3.Connection, config: Config, *, now_ms: int) -> list[p.Assessment]:
    """Пары по рынкам с заметным пулом; прошедшие пороги и самые доходные первыми."""
    settings, age = settings_from(config), max_age_ms(config)
    loans: dict[tuple[int, str], list[sqlite3.Row]] = {}
    for loan in store.latest_loans(connection, now_ms, age):
        loans.setdefault((loan["chain_id"], loan["pt"]), []).append(loan)

    found = []
    for market in store.latest_markets(connection, now_ms, age):
        liquidity = store.dec(market["liquidity_usd"])
        if liquidity is None or liquidity < config.pt_carry.watch_liquidity_usd:
            continue
        if market["expiry_ms"] <= now_ms:
            continue
        for loan in loans.get((market["chain_id"], market["pt"]), []):
            found.append(p.assess(inputs(connection, config, market, loan, now_ms), settings))
    return sorted(found, key=rank)


def best_by_market(items: Sequence[p.Assessment]) -> dict[tuple[int, str], p.Assessment]:
    """Для каждого рынка лучший прошедший пороги вариант займа."""
    best: dict[tuple[int, str], p.Assessment] = {}
    for item in sorted(items, key=rank):
        if item.passes:
            best.setdefault((item.inputs.chain_id, item.inputs.market), item)
    return best


def save(connection: sqlite3.Connection, computed_ms: int, items: Sequence[p.Assessment]) -> None:
    with transaction(connection):
        connection.execute("DELETE FROM pt_assessments")
        connection.executemany(
            "INSERT INTO pt_assessments VALUES (?, ?)",
            [(item.key, item.model_dump_json()) for item in items],
        )
        store.set_state(connection, "signals_ms", str(computed_ms))


def load(connection: sqlite3.Connection) -> tuple[int | None, list[p.Assessment]]:
    """(когда посчитано, расчёты). None: расчёта ещё не было."""
    computed = store.get_state(connection, "signals_ms")
    items = [
        p.Assessment.model_validate_json(row[0])
        for row in connection.execute("SELECT data FROM pt_assessments")
    ]
    return None if computed is None else int(computed), sorted(items, key=rank)
