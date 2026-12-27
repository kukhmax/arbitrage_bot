"""Виртуальные LST-сделки: купить на paper_size_usd и погасить через протокол.

Вход по следующему наблюдению после сигнала. Получаем received × min(курс входа, курс выхода)
× (1 − комиссия): в очереди вознаграждения не начисляются, а слэшинг снижает выдачу. Отдельно
считается вариант с шортом перпа на время ожидания по фактическим часовым выплатам.
"""

import sqlite3
from collections.abc import Sequence
from decimal import Decimal

from arb_scanner.core.config import Config
from arb_scanner.core.store import text, transaction
from arb_scanner.lst import BY_KEY, store
from arb_scanner.strategies import lst_discount as p

STALE_ENTRY_MS = 3 * store.HOUR_MS  # нет новых данных дольше: вход отменяется
FUNDING_WAIT_MS = 48 * store.HOUR_MS  # столько ждём недостающие выплаты для хеджа


def step(
    connection: sqlite3.Connection,
    config: Config,
    *,
    now_ms: int,
    assessments: Sequence[p.Assessment],
) -> int:
    with transaction(connection):
        changes = 0
        found = {item.inputs.token: item for item in assessments}
        for trade in _trades(connection, "pending"):
            changes += _enter(connection, trade, found.get(trade["token"]), now_ms)
        changes += _open_new(connection, config, assessments, now_ms)
        for trade in _trades(connection, "open"):  # вывод из резерва закрывается тут же
            changes += _close(connection, config, trade, now_ms)
        return changes


def _trades(connection: sqlite3.Connection, state: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM lst_trades WHERE state = ? ORDER BY id", (state,)
    ).fetchall()


def _cancel(connection: sqlite3.Connection, trade_id: int, now_ms: int, reason: str) -> int:
    connection.execute(
        "UPDATE lst_trades SET state = 'cancelled', exit_ms = ?, reason = ? WHERE id = ?",
        (now_ms, reason, trade_id),
    )
    return 1


def _open_new(
    connection: sqlite3.Connection,
    config: Config,
    assessments: Sequence[p.Assessment],
    now_ms: int,
) -> int:
    opened = 0
    for item in assessments:
        if not item.passes:
            continue
        token = item.inputs.token
        active, last_exit = connection.execute(
            "SELECT count(*) FILTER (WHERE state IN ('pending', 'open')), "
            "max(exit_ms) FILTER (WHERE state IN ('closed', 'cancelled')) "
            "FROM lst_trades WHERE token = ?",
            (token,),
        ).fetchone()
        if active or (
            last_exit is not None and now_ms - last_exit < config.lst.reentry_h * store.HOUR_MS
        ):
            continue
        connection.execute(
            "INSERT INTO lst_trades (token, state, signal_ms, signal_data_ms, forecast_net) "
            "VALUES (?, 'pending', ?, ?, ?)",
            (token, now_ms, item.inputs.data_ms, text(item.net)),
        )
        opened += 1
    return opened


def _enter(
    connection: sqlite3.Connection, trade: sqlite3.Row, item: p.Assessment | None, now_ms: int
) -> int:
    if item is None or item.inputs.data_ms <= trade["signal_data_ms"]:
        if now_ms - trade["signal_ms"] > STALE_ENTRY_MS:
            return _cancel(connection, trade["id"], now_ms, "нет новых данных для входа")
        return 0
    if not item.passes:
        why = item.reasons[0] if item.reasons else "порог не пройден"
        return _cancel(connection, trade["id"], now_ms, f"сигнал пропал до входа: {why}")
    i = item.inputs
    row = store.latest(connection, i.token, i.data_ms, 0)
    assert row is not None and i.wait_days is not None
    wait_s = row["wait_s"]
    connection.execute(
        "UPDATE lst_trades SET state = 'open', entry_ms = ?, due_ms = ?, size_base = ?, "
        "received = ?, fair_entry = ?, route = ?, fee = ?, wait_s = ?, gas_base = ?, "
        "price_usd_entry = ?, hedge_fee = ? WHERE id = ?",
        (
            i.data_ms,
            i.data_ms + wait_s * 1000,
            row["size_base"],
            row["received"],
            row["fair"],
            row["route"],
            row["fee"],
            wait_s,
            row["gas_base"],
            row["price_usd"],
            text(i.hedge_fee),
            trade["id"],
        ),
    )
    return 1


def _close(connection: sqlite3.Connection, config: Config, trade: sqlite3.Row, now_ms: int) -> int:
    due_ms = trade["due_ms"]
    if now_ms < due_ms:
        return 0
    row = connection.execute(
        "SELECT * FROM lst_observations WHERE token = ? AND observed_at_ms BETWEEN ? AND ? "
        "AND fair IS NOT NULL ORDER BY observed_at_ms DESC LIMIT 1",
        (trade["token"], max(due_ms, now_ms - config.lst.max_age_min * 60_000), now_ms),
    ).fetchone()
    if row is None:
        return 0

    size = Decimal(trade["size_base"])
    funding, hedge_cost = Decimal(0), Decimal(0)
    hedge_known = True
    if trade["wait_s"] > 0:
        base = BY_KEY[trade["token"]].base
        rates = store.funding_rates(connection, base, trade["entry_ms"], due_ms, now_ms)
        expected = due_ms // store.HOUR_MS - trade["entry_ms"] // store.HOUR_MS
        if len(rates) < expected and now_ms - due_ms < FUNDING_WAIT_MS:
            return 0  # ждём, пока придут все выплаты
        fee = store.dec(trade["hedge_fee"])
        if len(rates) < expected or fee is None:
            hedge_known = False
        else:
            funding = sum((rate for _, rate in rates), Decimal(0)) * size
            hedge_cost = fee * size

    fair_exit = Decimal(row["fair"])
    paid = min(Decimal(trade["fair_entry"]), fair_exit)
    proceeds = Decimal(trade["received"]) * paid * (1 - Decimal(trade["fee"]))
    pnl = proceeds - size - Decimal(trade["gas_base"])
    hedged = pnl + funding - hedge_cost if hedge_known else None
    price_entry, price_exit = Decimal(trade["price_usd_entry"]), Decimal(row["price_usd"])
    reason = "получено из протокола"
    if fair_exit < Decimal(trade["fair_entry"]):
        reason = "получено меньше: курс погашения снизился"
    connection.execute(
        "UPDATE lst_trades SET state = 'closed', exit_ms = ?, fair_exit = ?, proceeds_base = ?, "
        "pnl_base = ?, funding_base = ?, pnl_hedged_base = ?, price_usd_exit = ?, pnl_usd = ?, "
        "pnl_hedged_usd = ?, reason = ? WHERE id = ?",
        (
            row["observed_at_ms"],
            row["fair"],
            text(proceeds),
            text(pnl),
            text(funding) if hedge_known else None,
            text(hedged),
            row["price_usd"],
            text(pnl * price_exit + size * (price_exit - price_entry)),
            None if hedged is None else text(hedged * price_exit),
            reason,
            trade["id"],
        ),
    )
    return 1
