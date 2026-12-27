"""Виртуальные сделки «PT с плечом». Только записи в базу: ордеров и подписей здесь нет.

Вход: сигнал на расчёте t, исполнение по первым данным позже t. Выход: погашение, ставка займа
за 7 дней не ниже точки безубыточности или HF ниже минимума. Цена PT в расчётном активе
считается из implied APY, PT и долг переоцениваются по ценам токенов в USD, проценты
начисляются по наблюдавшейся ставке за каждый отрезок между наблюдениями.
"""

import sqlite3
from collections.abc import Sequence
from decimal import Decimal

from arb_scanner.core.config import Config
from arb_scanner.core.store import text, transaction
from arb_scanner.pt import signals, store
from arb_scanner.strategies import pt_carry as p

YEAR_MS = Decimal(365 * store.DAY_MS)
PENDING_LIMIT_MS = 3 * 3_600_000  # столько ждать данных для входа
MATURITY_PRICE_AGE_MS = 48 * 3_600_000  # рынок после погашения пропадает, цена актива нет


def step(
    connection: sqlite3.Connection,
    config: Config,
    *,
    now_ms: int,
    assessments: Sequence[p.Assessment],
) -> int:
    """Один проход: входы, переоценка и выходы, новые сигналы. Возвращает число изменений."""
    with transaction(connection):
        by_key = {a.key: a for a in assessments}
        changes = 0
        held = _trades(connection, "open")  # открытые этим проходом переоцениваются со следующего
        for trade in _trades(connection, "pending"):
            key = f"{trade['chain_id']}:{trade['market']}:{trade['protocol']}:{trade['option']}"
            changes += _enter(connection, config, trade, by_key.get(key), now_ms)
        for trade in held:
            changes += _update(connection, config, trade, now_ms)
        changes += _open_new(connection, config, assessments, now_ms)
    return changes


def _trades(connection: sqlite3.Connection, state: str) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM pt_trades WHERE state = ? ORDER BY id", (state,)
    ).fetchall()


def _cancel(connection: sqlite3.Connection, trade_id: int, now_ms: int, reason: str) -> int:
    connection.execute(
        "UPDATE pt_trades SET state = 'cancelled', exit_ms = ?, reason = ? WHERE id = ?",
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
    after = now_ms - config.pt_carry.reentry_h * 3_600_000
    for (chain, market), item in signals.best_by_market(assessments).items():
        busy = connection.execute(
            "SELECT 1 FROM pt_trades WHERE chain_id = ? AND market = ? "
            "AND (state IN ('pending', 'open') OR exit_ms > ?)",
            (chain, market, after),
        ).fetchone()
        i = item.inputs
        if busy or item.net_levered is None or item.net_unlevered is None:
            continue
        connection.execute(
            "INSERT INTO pt_trades (chain_id, market, protocol, option, pt, name, accounting, "
            "debt_token, debt_symbol, expiry_ms, state, capital_usd, leverage, lltv, signal_ms, "
            "forecast_net_apr, forecast_unlevered) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)",
            (
                chain,
                market,
                i.protocol,
                i.option,
                i.pt,
                i.name,
                i.accounting,
                i.debt_token,
                i.debt_symbol,
                i.expiry_ms,
                text(config.paper_size_usd),
                text(item.leverage),
                text(i.lltv),
                now_ms,
                text(item.net_levered),
                text(item.net_unlevered),
            ),
        )
        opened += 1
    return opened


def _enter(
    connection: sqlite3.Connection,
    config: Config,
    trade: sqlite3.Row,
    item: p.Assessment | None,
    now_ms: int,
) -> int:
    late = now_ms - trade["signal_ms"] > PENDING_LIMIT_MS
    if item is None or item.inputs.data_ms <= trade["signal_ms"]:
        return (
            _cancel(connection, trade["id"], now_ms, "нет новых данных после сигнала")
            if late
            else 0
        )
    if not item.passes:
        reason = f"сигнал пропал до входа: {item.reasons[0]}"
        return _cancel(connection, trade["id"], now_ms, reason)
    i = item.inputs
    age = signals.max_age_ms(config)
    asset = store.price(connection, i.chain_id, i.accounting, now_ms, age)
    debt = store.price(connection, i.chain_id, i.debt_token, now_ms, age)
    if (
        asset is None
        or debt is None
        or i.implied_apy is None
        or i.side_cost is None
        or i.impact is None
        or i.gas_usd is None
    ):
        return _cancel(connection, trade["id"], now_ms, "нет цен для входа") if late else 0
    capital, leverage = Decimal(trade["capital_usd"]), Decimal(trade["leverage"])
    price = p.pt_price(i.implied_apy, i.days)
    amount = capital * leverage / (asset * price * (1 + i.side_cost + i.impact))
    borrowed = capital * (leverage - 1) / debt
    connection.execute(
        "UPDATE pt_trades SET state = 'open', entry_ms = ?, entry_implied_apy = ?, "
        "pt_amount = ?, entry_asset_usd = ?, debt_tokens = ?, entry_debt_usd = ?, gas_usd = ? "
        "WHERE id = ?",
        (
            now_ms,
            text(i.implied_apy),
            text(amount),
            text(asset),
            text(borrowed),
            text(debt),
            text(i.gas_usd),
            trade["id"],
        ),
    )
    value = amount * price * asset
    owed = borrowed * debt
    (observed,) = connection.execute(
        "SELECT max(observed_at_ms) FROM pt_markets WHERE chain_id = ? AND market = ? "
        "AND observed_at_ms <= ?",
        (i.chain_id, i.market, now_ms),
    ).fetchone()
    _mark(
        connection,
        trade["id"],
        observed,
        i.implied_apy,
        i.borrow_now,
        Decimal(0),
        value,
        owed,
        i.lltv * value / owed,
    )
    return 1


def _mark(
    connection: sqlite3.Connection,
    trade_id: int,
    observed_ms: int,
    implied: Decimal | None,
    borrow: Decimal | None,
    interest: Decimal,
    value: Decimal | None,
    owed: Decimal | None,
    hf: Decimal | None,
) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO pt_marks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            trade_id,
            observed_ms,
            text(implied),
            text(borrow),
            text(interest),
            text(value),
            text(owed),
            text(hf),
        ),
    )


def debt_total(connection: sqlite3.Connection, trade: sqlite3.Row) -> Decimal:
    """Долг с начисленными процентами, в токенах займа."""
    total = Decimal(trade["debt_tokens"])
    for row in connection.execute(
        "SELECT interest_tokens FROM pt_marks WHERE trade_id = ?", (trade["id"],)
    ):
        total += Decimal(row[0])
    return total


def _accrual(
    connection: sqlite3.Connection, trade: sqlite3.Row, until_ms: int, rate: Decimal
) -> Decimal:
    """Проценты с последней отметки, где ставка была известна, до until_ms."""
    (since,) = connection.execute(
        "SELECT max(observed_at_ms) FROM pt_marks WHERE trade_id = ? AND borrow_apy IS NOT NULL",
        (trade["id"],),
    ).fetchone()
    if since is None or until_ms <= since:
        return Decimal(0)
    return debt_total(connection, trade) * rate * Decimal(until_ms - since) / YEAR_MS


def _last_rate(connection: sqlite3.Connection, trade_id: int) -> Decimal | None:
    row = connection.execute(
        "SELECT borrow_apy FROM pt_marks WHERE trade_id = ? AND borrow_apy IS NOT NULL "
        "ORDER BY observed_at_ms DESC LIMIT 1",
        (trade_id,),
    ).fetchone()
    return None if row is None else Decimal(row[0])


def _update(connection: sqlite3.Connection, config: Config, trade: sqlite3.Row, now_ms: int) -> int:
    if now_ms >= trade["expiry_ms"]:
        return _redeem(connection, config, trade, now_ms)
    age = signals.max_age_ms(config)
    market = connection.execute(
        "SELECT * FROM pt_markets WHERE chain_id = ? AND market = ? "
        "AND observed_at_ms BETWEEN ? AND ? ORDER BY observed_at_ms DESC LIMIT 1",
        (trade["chain_id"], trade["market"], now_ms - age, now_ms),
    ).fetchone()
    if market is None or market["implied_apy"] is None:
        return 0
    observed = market["observed_at_ms"]
    (last,) = connection.execute(
        "SELECT max(observed_at_ms) FROM pt_marks WHERE trade_id = ?", (trade["id"],)
    ).fetchone()
    if last is not None and observed <= last:
        return 0

    loan = connection.execute(
        "SELECT * FROM pt_loans WHERE chain_id = ? AND pt = ? AND protocol = ? AND option = ? "
        "AND observed_at_ms BETWEEN ? AND ? ORDER BY observed_at_ms DESC LIMIT 1",
        (trade["chain_id"], trade["pt"], trade["protocol"], trade["option"], now_ms - age, now_ms),
    ).fetchone()
    borrow = None if loan is None else store.dec(loan["borrow_now"])
    week = None if loan is None else store.dec(loan["borrow_7d"])
    interest = Decimal(0) if borrow is None else _accrual(connection, trade, observed, borrow)
    implied = Decimal(market["implied_apy"])
    days = Decimal(trade["expiry_ms"] - now_ms) / store.DAY_MS
    asset = store.price(connection, trade["chain_id"], trade["accounting"], now_ms, age)
    debt = store.price(connection, trade["chain_id"], trade["debt_token"], now_ms, age)

    value = owed = hf = None
    price = p.pt_price(implied, days)
    if asset is not None and debt is not None:
        value = Decimal(trade["pt_amount"]) * price * asset
        owed = (debt_total(connection, trade) + interest) * debt
        hf = Decimal(trade["lltv"]) * value / owed
    _mark(connection, trade["id"], observed, implied, borrow, interest, value, owed, hf)

    reason = None
    leverage = Decimal(trade["leverage"])
    limit = p.borrow_break_even(leverage, Decimal(trade["entry_implied_apy"]))
    if week is not None and limit is not None and week >= limit:
        reason = (
            f"ставка займа за 7 дней {week * 100:.1f}% не ниже точки безубыточности "
            f"{limit * 100:.1f}%"
        )
    elif hf is not None and hf < config.pt_carry.min_hf:
        reason = f"HF {hf:.2f} ниже {config.pt_carry.min_hf}"
    if reason is None or asset is None or debt is None:
        return 1

    quote = store.latest_quote(connection, trade["chain_id"], trade["market"], now_ms, age)
    sell = None if quote is None else store.levels(quote["sell"])
    cost = None if quote is None else store.dec(quote["side_cost"])
    gas = signals.gas_usd(connection, config, trade["chain_id"], now_ms)
    if sell is None or cost is None or gas is None:
        return 1  # продать не по чему: ждём котировку
    impact = p.price_impact(sell, implied, days, Decimal(trade["pt_amount"]))
    if impact is None:
        return 1
    return _close(
        connection, trade, now_ms, price * (1 + impact) * (1 - cost), asset, debt, gas, reason
    )


def _redeem(connection: sqlite3.Connection, config: Config, trade: sqlite3.Row, now_ms: int) -> int:
    """Погашение: PT меняется на расчётный актив один к одному."""
    chain = trade["chain_id"]
    asset = store.price(connection, chain, trade["accounting"], now_ms, MATURITY_PRICE_AGE_MS)
    debt = store.price(connection, chain, trade["debt_token"], now_ms, MATURITY_PRICE_AGE_MS)
    gas = signals.gas_usd(connection, config, chain, now_ms)
    if asset is None or debt is None or gas is None:
        return 0
    rate = _last_rate(connection, trade["id"])
    if rate is not None:
        interest = _accrual(connection, trade, trade["expiry_ms"], rate)
        _mark(connection, trade["id"], trade["expiry_ms"], None, rate, interest, None, None, None)
    return _close(connection, trade, now_ms, Decimal(1), asset, debt, gas, "погашение")


def _close(
    connection: sqlite3.Connection,
    trade: sqlite3.Row,
    now_ms: int,
    pt_price: Decimal,
    asset: Decimal,
    debt: Decimal,
    gas: Decimal,
    reason: str,
) -> int:
    proceeds = Decimal(trade["pt_amount"]) * pt_price * asset
    repaid = debt_total(connection, trade) * debt
    gas_total = Decimal(trade["gas_usd"]) + gas
    pnl = proceeds - repaid - Decimal(trade["capital_usd"]) - gas_total
    connection.execute(
        "UPDATE pt_trades SET state = 'closed', exit_ms = ?, exit_pt_price = ?, "
        "exit_asset_usd = ?, exit_debt_usd = ?, proceeds_usd = ?, repaid_usd = ?, gas_usd = ?, "
        "pnl_usd = ?, reason = ? WHERE id = ?",
        (
            now_ms,
            text(pt_price),
            text(asset),
            text(debt),
            text(proceeds),
            text(repaid),
            text(gas_total),
            text(pnl),
            reason,
            trade["id"],
        ),
    )
    return 1
