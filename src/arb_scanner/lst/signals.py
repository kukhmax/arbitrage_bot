"""Расчёт по всем токенам на момент now по тому, что уже лежит в базе."""

import json
import sqlite3
import statistics
from collections.abc import Sequence
from decimal import Decimal

from arb_scanner.analysis import backtest as bt
from arb_scanner.core.config import Config
from arb_scanner.core.store import transaction
from arb_scanner.lst import TOKENS, Token, store
from arb_scanner.paper.signals import recent_books
from arb_scanner.strategies import lst_discount as p

FAIR_AGO_MS = (24 * store.HOUR_MS, 26 * store.HOUR_MS)  # курс «сутки назад»


def settings_from(config: Config) -> p.Settings:
    c = config.lst
    return p.Settings(
        min_net=c.min_net,
        zscore=c.zscore_30d,
        zscore_min_days=c.zscore_min_days,
        stress_multiplier=c.stress_wait_multiplier,
        max_skew_ms=c.max_time_skew_s * 1000,
    )


def funding_average(
    connection: sqlite3.Connection, config: Config, symbol: str, now_ms: int
) -> Decimal | None:
    """Средняя часовая ставка за окно. Меньше половины часов: не считается."""
    window = config.lst.funding_window_h
    rates = store.funding_rates(connection, symbol, now_ms - window * store.HOUR_MS, now_ms, now_ms)
    if len(rates) < window // 2:
        return None
    return sum((rate for _, rate in rates), Decimal(0)) / len(rates)


def hedge_fee(
    connection: sqlite3.Connection, config: Config, symbol: str, now_ms: int
) -> Decimal | None:
    """Открыть и закрыть шорт: комиссии и медианное проскальзывание за сутки."""
    books = recent_books(connection, now_ms).get((store.HEDGE_VENUE, symbol), [])
    slip = bt.typical_slippage(books, format(config.paper_size_usd, "f"))
    if slip is None:
        return None
    return 2 * config.fees[store.HEDGE_VENUE].taker + slip[0] + slip[1]


def inputs(
    connection: sqlite3.Connection,
    config: Config,
    token: Token,
    row: sqlite3.Row,
    now_ms: int,
) -> p.Inputs:
    data_ms = row["observed_at_ms"]
    skew_ms = config.lst.max_time_skew_s * 1000
    window_ms = config.lst.zscore_window_days * store.DAY_MS
    history = store.hourly(connection, token.key, data_ms - window_ms, data_ms, skew_ms)
    discounts, days, waits = [], set(), []
    for item in history:
        if item["fair"] is not None and item["price"] is not None:
            discounts.append(p.discount(Decimal(item["price"]), Decimal(item["fair"])))
            days.add(item["observed_at_ms"] // store.DAY_MS)
        if item["wait_s"] is not None:
            waits.append(Decimal(item["wait_s"]) / 86_400)

    ago = connection.execute(
        "SELECT fair FROM lst_observations WHERE token = ? AND observed_at_ms BETWEEN ? AND ? "
        "AND fair IS NOT NULL ORDER BY observed_at_ms DESC LIMIT 1",
        (token.key, data_ms - FAIR_AGO_MS[1], data_ms - FAIR_AGO_MS[0]),
    ).fetchone()
    details = json.loads(row["details"])

    def days_of(seconds: int | None) -> Decimal | None:
        return None if seconds is None else Decimal(seconds) / 86_400

    return p.Inputs(
        token=token.key,
        name=token.name,
        base=token.base,
        data_ms=data_ms,
        fair_ms=row["fair_at_ms"],
        fair=store.dec(row["fair"]),
        price=store.dec(row["price"]),
        size_base=Decimal(row["size_base"]),
        venue=row["venue"],
        route=row["route"],
        fee=store.dec(row["fee"]),
        wait_days=days_of(row["wait_s"]),
        stress_fee=store.dec(row["stress_fee"]),
        stress_wait_days=days_of(row["stress_wait_s"]),
        gas_base=store.dec(row["gas_base"]),
        note=row["note"],
        history=tuple(discounts),
        history_days=len(days),
        funding_1h=funding_average(connection, config, token.base, now_ms),
        hedge_fee=hedge_fee(connection, config, token.base, now_ms),
        fair_day_ago=None if ago is None else Decimal(ago["fair"]),
        wait_median_days=statistics.median(waits) if waits else None,
        bunker="bunker" in details,
        pool_stale="pool_stale" in details,
    )


def build(connection: sqlite3.Connection, config: Config, *, now_ms: int) -> list[p.Assessment]:
    """Токены со свежим наблюдением, в порядке списка."""
    settings, age = settings_from(config), config.lst.max_age_min * 60_000
    found = []
    for token in TOKENS:
        row = store.latest(connection, token.key, now_ms, age)
        if row is not None:
            found.append(p.assess(inputs(connection, config, token, row, now_ms), settings))
    return found


def save(connection: sqlite3.Connection, computed_ms: int, items: Sequence[p.Assessment]) -> None:
    with transaction(connection):
        connection.execute("DELETE FROM lst_assessments")
        connection.executemany(
            "INSERT INTO lst_assessments VALUES (?, ?)",
            [(item.inputs.token, item.model_dump_json()) for item in items],
        )
        store.set_state(connection, "signals_ms", str(computed_ms))


def load(connection: sqlite3.Connection) -> tuple[int | None, list[p.Assessment]]:
    """(когда посчитано, расчёты). None: расчёта ещё не было."""
    computed = store.get_state(connection, "signals_ms")
    saved = {
        row["token"]: p.Assessment.model_validate_json(row["data"])
        for row in connection.execute("SELECT token, data FROM lst_assessments")
    }
    items = [saved[token.key] for token in TOKENS if token.key in saved]
    return None if computed is None else int(computed), items
