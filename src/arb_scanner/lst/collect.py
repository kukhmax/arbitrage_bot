"""Сбор модуля C: очередь Lido, курсы и котировки, путь погашения, расчёт и виртуальные сделки.

Размер котировки это paper_size_usd в ETH или SOL по цене из снимков Hyperliquid. Курс
погашения и котировка берутся подряд, их время пишется рядом (раздел 5.3: не больше 60 с).
"""

import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from arb_scanner.collector import QUOTES_WAIT_S
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.errors import SourceError, UnavailableError
from arb_scanner.core.runner import Cycle, Job, Now
from arb_scanner.core.store import transaction
from arb_scanner.lst import BY_KEY, TOKENS, Token, paper, signals, store
from arb_scanner.sources import solana
from arb_scanner.sources.ethereum import EthereumRpc, EthLst
from arb_scanner.sources.jupiter import Jupiter
from arb_scanner.sources.lido import Lido

log = logging.getLogger(__name__)

SOURCES = ("lido", "lst_eth", "lst_sol")
JOBS = (*SOURCES, "lst")
WAIT_S = 200.0
WEI = Decimal(10) ** 18
LAMPORTS = Decimal(10) ** 9
RESERVE_MARGIN = Decimal(1)  # SOL в резерве сверх нашей суммы: часть резерва неснимаема


@dataclass(frozen=True)
class Apis:
    lido: Lido
    jupiter: Jupiter
    rpc: EthereumRpc
    solana: solana.SolanaRpc


@dataclass(frozen=True)
class Redemption:
    route: str | None
    fee: Decimal | None
    wait_s: int | None
    stress_fee: Decimal | None
    stress_wait_s: int | None
    note: str | None = None


def base_price(connection: sqlite3.Connection, config: Config, base: str, now_ms: int) -> Decimal:
    price = store.perp_mark(connection, base, now_ms, config.lst.max_age_min * 60_000)
    if price is None or price <= 0:
        raise UnavailableError(store.HEDGE_VENUE, f"нет свежей цены {base} для размера котировки")
    return price


def size_in_base(config: Config, price_usd: Decimal) -> Decimal:
    return (config.paper_size_usd / price_usd).quantize(Decimal("1e-9"), ROUND_DOWN)


def lido_wait(connection: sqlite3.Connection, config: Config, now_ms: int) -> int | None:
    state = store.get_state(connection, "lido_wait")
    if state is None:
        return None
    at_ms, wait_s = json.loads(state)
    fresh = now_ms - at_ms <= config.lst.max_age_min * 60_000
    return int(wait_s) if fresh and wait_s is not None else None


def wsteth_redemption(chain: EthLst, wait_s: int | None) -> Redemption:
    if chain.queue_paused:
        return Redemption(None, None, None, None, None, "вывод из Lido на паузе")
    zero = Decimal(0)
    return Redemption("queue", zero, wait_s, zero, wait_s)


def reth_redemption(chain: EthLst, need_eth: Decimal) -> Redemption:
    if chain.reth_collateral >= need_eth:
        return Redemption("burn", Decimal(0), 0, None, None)  # в одной транзакции
    note = "погасить сейчас нельзя: в контракте rETH нет ETH, только продажа на рынке"
    return Redemption(None, None, None, None, None, note)


def pool_redemption(
    pool: solana.StakePool, reserve_sol: Decimal, need_sol: Decimal, epoch: solana.Epoch
) -> Redemption:
    """Из резерва пула сразу, иначе стейк-счётом с ожиданием конца эпохи."""
    slow_fee, slow_wait = pool.stake_withdrawal_fee, epoch.remaining_s
    if pool.sol_withdraw_open and reserve_sol >= need_sol + RESERVE_MARGIN:
        return Redemption("reserve", pool.sol_withdrawal_fee, 0, slow_fee, slow_wait)
    return Redemption("stake", slow_fee, slow_wait, slow_fee, slow_wait)


def marinade_redemption(
    state: solana.Marinade, need_sol: Decimal, epoch: solana.Epoch, buffer_h: int
) -> Redemption:
    """Отложенный вывод: заявка, выдача после конца эпохи."""
    if state.paused:
        return Redemption(None, None, None, None, None, "Marinade на паузе")
    if need_sol < state.min_withdraw:
        return Redemption(None, None, None, None, None, "сумма меньше минимальной у Marinade")
    buffer_s = buffer_h * 3600
    wait = epoch.remaining_s + buffer_s
    if epoch.remaining_s < buffer_s:  # под конец эпохи выдают эпохой позже
        wait += epoch.length_s
    fee = state.delayed_unstake_fee
    return Redemption("delayed", fee, wait, fee, wait)


def observation(
    token: Token,
    observed_at_ms: int,
    fair_at_ms: int,
    fair: Decimal,
    size: Decimal,
    received: Decimal | None,
    venue: str | None,
    redemption: Redemption,
    gas_base: Decimal,
    price_usd: Decimal,
    details: dict[str, str],
) -> store.Observation:
    return store.Observation(
        token=token.key,
        observed_at_ms=observed_at_ms,
        fair_at_ms=fair_at_ms,
        fair=fair,
        price=None if received is None else size / received,
        size_base=size,
        received=received,
        venue=venue,
        route=redemption.route,
        fee=redemption.fee,
        wait_s=redemption.wait_s,
        stress_fee=redemption.stress_fee,
        stress_wait_s=redemption.stress_wait_s,
        gas_base=gas_base,
        price_usd=price_usd,
        note=redemption.note,
        details=details,
    )


async def collect_lido(
    api: Lido, connection: sqlite3.Connection, config: Config, now_ms: int
) -> int:
    size = size_in_base(config, base_price(connection, config, "ETH", now_ms))
    wait_s = await api.wait_s(size)
    with transaction(connection):
        store.set_state(connection, "lido_wait", json.dumps([now_ms, wait_s]))
    return 1


async def collect_eth(
    api: EthereumRpc, connection: sqlite3.Connection, config: Config, now: Now
) -> int:
    price_usd = base_price(connection, config, "ETH", to_ms(now()))
    size = size_in_base(config, price_usd)
    chain = await api.lst(int(size * WEI))
    at_ms = to_ms(now())  # курс и котировки в одном пакете по одному блоку
    wait_s = lido_wait(connection, config, at_ms)
    found = []
    for key, fair, units in (
        ("wsteth", chain.steth_per_wsteth, config.lst.gas_units_wsteth),
        ("reth", chain.eth_per_reth, config.lst.gas_units_reth),
    ):
        quote = chain.quotes.get(key)
        received = None if quote is None else quote[0]
        if key == "wsteth":
            redemption = wsteth_redemption(chain, wait_s)
            details = {"unfinalized_steth": f"{chain.unfinalized_steth:.0f}"}
            if chain.bunker:
                details["bunker"] = "1"
        else:
            need = size if received is None else received * fair
            redemption = reth_redemption(chain, need)
            details = {"collateral_eth": f"{chain.reth_collateral:.4f}"}
        found.append(
            observation(
                BY_KEY[key],
                at_ms,
                at_ms,
                fair,
                size,
                received,
                None if quote is None else quote[1],
                redemption,
                Decimal(units * chain.gas_price_wei) / WEI,
                price_usd,
                details,
            )
        )
    return store.save(connection, found)


async def collect_sol(
    api: solana.SolanaRpc,
    jupiter: Jupiter,
    connection: sqlite3.Connection,
    config: Config,
    now: Now,
) -> int:
    price_usd = base_price(connection, config, "SOL", to_ms(now()))
    size = size_in_base(config, price_usd)
    tokens = [token for token in TOKENS if token.base == "SOL"]
    accounts = [token.account for token in tokens if token.account is not None]
    epoch, data = await api.state(accounts)
    states: dict[str, solana.StakePool | solana.Marinade] = {}
    for token, raw in zip(tokens, data, strict=True):
        assert token.mint is not None
        parse = solana.parse_marinade if token.key == "msol" else solana.parse_stake_pool
        states[token.key] = parse(raw, token.mint)
    pools = {key: s for key, s in states.items() if isinstance(s, solana.StakePool)}
    reserves = await api.lamports([pool.reserve for pool in pools.values()])
    fair_at_ms = to_ms(now())
    reserve_sol = {
        key: Decimal(value) / LAMPORTS for key, value in zip(pools, reserves, strict=True)
    }

    found, errors = [], []
    for token in tokens:
        assert token.mint is not None
        state = states[token.key]
        received = None
        try:
            received = Decimal(await jupiter.buy(token.mint, int(size * LAMPORTS))) / LAMPORTS
        except SourceError as error:  # без котировки пишем курс: он тоже нужен истории
            errors.append(error)
        at_ms = to_ms(now())
        need = size if received is None else received * state.rate
        details = {"epoch": str(epoch.number), "epoch_left_s": str(epoch.remaining_s)}
        if isinstance(state, solana.StakePool):
            redemption = pool_redemption(state, reserve_sol[token.key], need, epoch)
            details["reserve_sol"] = f"{reserve_sol[token.key]:.0f}"
            if state.last_update_epoch < epoch.number:
                details["pool_stale"] = "1"
        else:
            redemption = marinade_redemption(state, need, epoch, config.lst.marinade_buffer_h)
        found.append(
            observation(
                token,
                at_ms,
                fair_at_ms,
                state.rate,
                size,
                received,
                "Jupiter",
                redemption,
                config.lst.gas_sol,
                price_usd,
                details,
            )
        )
    store.save(connection, found)
    if len(errors) == len(tokens):
        raise errors[0]
    if errors:
        log.warning("jupiter: нет котировок: %d из %d, %s", len(errors), len(tokens), errors[0])
    return len(found)


def build_jobs(
    config: Config, connection: sqlite3.Connection, apis: Apis, *, now: Now
) -> list[Job]:
    steps: dict[str, Callable[[], Awaitable[int]]] = {
        "lido": lambda: collect_lido(apis.lido, connection, config, to_ms(now())),
        "lst_eth": lambda: collect_eth(apis.rpc, connection, config, now),
        "lst_sol": lambda: collect_sol(apis.solana, apis.jupiter, connection, config, now),
    }

    def source_job(name: str) -> Job:
        async def collect(cycle: Cycle) -> int:
            try:
                await cycle.wait(f"quotes:{store.HEDGE_VENUE}", QUOTES_WAIT_S)  # цены ETH и SOL
                if name == "lst_eth":
                    await cycle.wait("lst:lido", WAIT_S)
                return await steps[name]()
            finally:
                cycle.finish(f"lst:{name}")

        return Job(name, collect)

    async def calculate(cycle: Cycle) -> int:
        """Сигналы и виртуальные сделки по тому, что уже записано."""
        for name in SOURCES:
            await cycle.wait(f"lst:{name}", WAIT_S)
        now_ms = to_ms(now())
        found = signals.build(connection, config, now_ms=now_ms)
        signals.save(connection, now_ms, found)
        changes = paper.step(connection, config, now_ms=now_ms, assessments=found)
        store.compact(connection, now_ms - config.collection.raw_retention_days * store.DAY_MS)
        return len(found) + changes

    return [*(source_job(name) for name in SOURCES), Job("lst", calculate)]
