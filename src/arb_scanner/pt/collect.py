"""Задачи сбора модуля B: Pendle, Morpho, Aave и цена газа раз в час, расчёт каждый цикл.

Сбой по одному рынку не отменяет остальные: его значения просто не появляются и в расчёт не
идут. Задача считается неудачной, только если не удалось ничего.
"""

import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.errors import SourceError
from arb_scanner.core.runner import Cycle, Job, Now
from arb_scanner.core.store import transaction
from arb_scanner.pt import paper, signals, store
from arb_scanner.sources import aave, ethereum, morpho, pendle

log = logging.getLogger(__name__)

HOUR_MS = 3_600_000
HISTORY_EVERY_MS = 20 * HOUR_MS  # история доходности рынка: раз в сутки
WAIT_S = 240.0


@dataclass(frozen=True)
class Apis:
    pendle: pendle.Pendle
    morpho: morpho.Morpho
    aave: aave.Aave
    rpc: ethereum.EthereumRpc


def is_due(connection: sqlite3.Connection, key: str, now_ms: int, config: Config) -> bool:
    last = store.get_state(connection, key)
    # Половина цикла в запас, чтобы часовой опрос не сползал к 65 минутам.
    wait_ms = config.pt_carry.interval_min * 60_000 - config.collection.interval_s * 500
    return last is None or now_ms - int(last) >= wait_ms


def watched(
    markets: Iterable[tuple[Decimal | None, int]], config: Config, now_ms: int
) -> list[int]:
    """Номера рынков (ликвидность, погашение), которые считаются для обзора."""
    return [
        i
        for i, (liquidity, expiry_ms) in enumerate(markets)
        if liquidity is not None
        and liquidity >= config.pt_carry.watch_liquidity_usd
        and expiry_ms > now_ms
    ]


def _open_trades(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM pt_trades WHERE state IN ('pending', 'open')"
    ).fetchall()


async def _each[T](items: list[T], action: Callable[[T], Awaitable[int]], what: str) -> int:
    """Выполнить по очереди; одиночный сбой записать в журнал и идти дальше."""
    done, errors = 0, []
    for item in items:
        try:
            done += await action(item)
        except SourceError as error:
            errors.append(error)
    if errors:
        if len(errors) == len(items):
            raise errors[0]
        log.warning(
            "%s: не удалось %d из %d, например %s", what, len(errors), len(items), errors[0]
        )
    return done


async def collect_pendle(
    api: pendle.Pendle, connection: sqlite3.Connection, config: Config, now_ms: int
) -> int:
    markets = await api.markets()
    rows = store.save_markets(connection, now_ms, markets)
    options = await api.loan_options()
    rows += store.save_oracles(connection, now_ms, options)

    chosen = [
        markets[i]
        for i in watched([(m.liquidity_usd, m.expiry_ms) for m in markets], config, now_ms)
    ]
    trades = _open_trades(connection)
    loans = store.latest_loans(connection, now_ms, 24 * HOUR_MS)
    borrowable = {(x.chain_id, x.pt) for x in options} | {(x["chain_id"], x["pt"]) for x in loans}
    traded = {(t["chain_id"], t["market"]) for t in trades}

    tokens = {(m.chain_id, m.accounting) for m in chosen}
    tokens |= {(t["chain_id"], t["accounting"]) for t in trades}
    tokens |= {(t["chain_id"], t["debt_token"]) for t in trades}
    tokens |= {(x["chain_id"], x["debt_token"]) for x in loans}
    pts = {(m.chain_id, m.pt) for m in chosen}
    tokens |= {(x.chain_id, x.debt_token) for x in options if (x.chain_id, x.pt) in pts}
    prices = await api.prices(sorted(tokens | {signals.WETH}))
    with transaction(connection):
        store.save_prices(connection, now_ms, prices)
    rows += len(prices)

    candidates = [
        m
        for m in markets
        if (m.chain_id, m.market) in traded or (m in chosen and (m.chain_id, m.pt) in borrowable)
    ]
    unknown = sorted(
        (m.chain_id, m.pt) for m in candidates if store.token(connection, m.chain_id, m.pt) is None
    )
    if unknown:
        found = await api.decimals(unknown)
        with transaction(connection):
            for (chain, address), decimals in found.items():
                store.save_token(connection, chain, address, None, decimals)

    async def quote(market: pendle.Market) -> int:
        cost = await api.side_cost(market.chain_id, market.market)
        known = store.token(connection, market.chain_id, market.pt)
        book = (
            None
            if known is None
            else await api.book(market.chain_id, market.market, known["decimals"])
        )
        with transaction(connection):
            store.save_quote(connection, market.chain_id, market.market, now_ms, cost, book)
        fetched = store.yield_fetched_ms(connection, market.chain_id, market.market)
        if now_ms - fetched < HISTORY_EVERY_MS:
            return 1
        days = await api.history(market.chain_id, market.market)
        with transaction(connection):
            store.save_yield_days(connection, now_ms, market.chain_id, market.market, days)
        return 1 + len(days)

    return rows + await _each(candidates, quote, "pendle")


def _watched_pts(
    connection: sqlite3.Connection, config: Config, now_ms: int
) -> dict[int, list[str]]:
    """PT, под которые искать займ: по сетям, из последних данных Pendle и открытых сделок."""
    max_age_ms = config.pt_carry.max_age_min * 60_000
    rows = store.latest_markets(connection, now_ms, max_age_ms)
    keys = [(store.dec(r["liquidity_usd"]), r["expiry_ms"]) for r in rows]
    found = {(rows[i]["chain_id"], rows[i]["pt"]) for i in watched(keys, config, now_ms)}
    found |= {(t["chain_id"], t["pt"]) for t in _open_trades(connection)}
    chains: dict[int, list[str]] = {}
    for chain, pt in sorted(found):
        chains.setdefault(chain, []).append(pt)
    return chains


async def collect_morpho(
    api: morpho.Morpho, connection: sqlite3.Connection, config: Config, now_ms: int
) -> int:
    pts = _watched_pts(connection, config, now_ms)
    if not pts:
        raise SourceError("morpho", "нет свежего списка рынков Pendle")
    markets = []
    for chain, addresses in pts.items():
        markets += await api.markets(chain, addresses)

    async def one(market: morpho.Market) -> int:
        chain, key, debt = market.chain_id, market.market_id, market.debt_token
        rates = await api.rates(chain, key)
        known = store.token(connection, chain, debt)
        max_age_ms = config.pt_carry.max_age_min * 60_000
        price = store.price(connection, chain, debt, now_ms, max_age_ms)
        free = None
        if rates.free is not None and known is not None and price is not None:
            free = rates.free / Decimal(10) ** known["decimals"] * price
        with transaction(connection):
            store.save_loan(
                connection,
                now_ms,
                chain_id=chain,
                pt=market.pt,
                protocol="morpho",
                option=key,
                debt_token=debt,
                debt_symbol=None if known is None else known["symbol"],
                lltv=market.lltv,
                borrow_now=rates.now,
                borrow_7d=rates.week,
                borrow_max_30d=rates.max_30d,
                free_usd=free,
            )
            store.save_borrow_days(connection, now_ms, chain, "morpho", key, rates.days)
        return 1

    return await _each(markets, one, "morpho")


async def collect_aave(
    api: aave.Aave, connection: sqlite3.Connection, config: Config, now_ms: int
) -> int:
    pts = _watched_pts(connection, config, now_ms)
    if not pts:
        raise SourceError("aave", "нет свежего списка рынков Pendle")
    supported = await api.chains()
    wanted = {(chain, pt) for chain, items in pts.items() for pt in items if chain in supported}
    found = await api.markets(sorted({chain for chain, _ in wanted} | {1}), wanted)
    with transaction(connection):
        if found.usdc_supply_apy is not None:
            store.save_rate(connection, "usdc_supply_apy", now_ms, found.usdc_supply_apy)
        for option in found.options:
            if option.debt_price_usd is not None:
                key = (option.chain_id, option.debt_token)
                store.save_prices(connection, now_ms, {key: option.debt_price_usd})

    async def one(option: aave.Option) -> int:
        chain, pool, debt = option.chain_id, option.pool, option.debt_token
        week = await api.borrow_days(chain, pool, debt, "LAST_WEEK")
        month = await api.borrow_days(chain, pool, debt, "LAST_MONTH")
        key = f"{pool}:{debt}"
        with transaction(connection):
            store.save_loan(
                connection,
                now_ms,
                chain_id=chain,
                pt=option.pt,
                protocol="aave",
                option=key,
                debt_token=debt,
                debt_symbol=option.debt_symbol,
                lltv=option.lltv,
                borrow_now=option.borrow_now,
                borrow_7d=sum((r for _, r in week), Decimal(0)) / len(week) if week else None,
                borrow_max_30d=max((r for _, r in month), default=None),
                free_usd=option.free_usd,
                supply_capped=option.supply_capped,
            )
            store.save_borrow_days(connection, now_ms, chain, "aave", key, month)
        return 1

    return await _each(found.options, one, "aave")


async def collect_gas(
    api: ethereum.EthereumRpc, connection: sqlite3.Connection, now_ms: int
) -> int:
    price = await api.gas_price_wei()
    with transaction(connection):
        store.save_rate(connection, "gas_price_wei", now_ms, price)
    return 1


def build_jobs(
    config: Config, connection: sqlite3.Connection, apis: Apis, *, now: Now
) -> list[Job]:
    steps = {
        "pendle": lambda t: collect_pendle(apis.pendle, connection, config, t),
        "morpho": lambda t: collect_morpho(apis.morpho, connection, config, t),
        "aave": lambda t: collect_aave(apis.aave, connection, config, t),
        "ethereum_rpc": lambda t: collect_gas(apis.rpc, connection, t),
    }
    needs_markets = ("morpho", "aave")

    def source_job(name: str) -> Job:
        async def collect(cycle: Cycle) -> int:
            try:
                if name in needs_markets:
                    await cycle.wait("pt:pendle", WAIT_S)
                now_ms = to_ms(now())
                if not is_due(connection, f"{name}_ms", now_ms, config):
                    return 0
                rows = await steps[name](now_ms)
                with transaction(connection):
                    store.set_state(connection, f"{name}_ms", str(now_ms))
                return rows
            finally:
                cycle.finish(f"pt:{name}")

        return Job(name, collect, timeout_s=config.collection.history_timeout_s)

    async def calculate(cycle: Cycle) -> int:
        """Сигналы и виртуальные сделки по тому, что уже записано."""
        for name in steps:
            await cycle.wait(f"pt:{name}", WAIT_S)
        now_ms = to_ms(now())
        found = signals.build(connection, config, now_ms=now_ms)
        signals.save(connection, now_ms, found)
        changes = paper.step(connection, config, now_ms=now_ms, assessments=found)
        store.compact(connection, now_ms - config.collection.raw_retention_days * store.DAY_MS)
        return len(found) + changes

    jobs = [source_job(name) for name in steps]
    jobs.append(Job("pt", calculate, timeout_s=config.collection.history_timeout_s))
    return jobs
