"""Виртуальный счёт: только записи в базе, никаких ордеров.

Один шаг на окно сбора, после снимков и стаканов:
1. исполнить входы и выходы, решённые в одном из прошлых окон (не в том, где был сигнал);
2. проверить открытые позиции: ликвидация, риск ликвидации, спред, знак, лучшая пара;
3. поставить в очередь новые входы по устойчивому сигналу, по одной позиции на монету;
4. начислить фандинг по фактическим выплатам.

Цена исполнения это mark из снимка окна (стаканы бирж сняты не одновременно), проскальзывание
берётся из стакана того же окна. Фандинг считается от номинала входа.
"""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from arb_scanner.analysis import backtest as bt
from arb_scanner.core import store
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.paper.signals import Signal, best_by_coin, net_apr
from arb_scanner.strategies import funding as f

ENTRY_WAIT_SLOTS = 3  # вход не исполнен за столько окон: сигнал устарел, сделка отменяется
USD = Decimal("0.00000001")

LegName = Literal["short", "long"]
LEGS: tuple[LegName, LegName] = ("short", "long")
SIDES = {
    ("short", "open"): "sell",
    ("long", "open"): "buy",
    ("short", "close"): "buy",
    ("long", "close"): "sell",
}


@dataclass(frozen=True)
class Fill:
    observed_at_ms: int  # когда получен снимок с ценой
    price: Decimal
    slippage: Decimal | None  # None: стакан не вмещает размер


def market_fill(
    connection: sqlite3.Connection,
    venue: str,
    symbol: str,
    side: str,
    slot_ms: int,
    now_ms: int,
    size: str,
) -> Fill | None:
    """Цена и проскальзывание именно этого окна. None: снимка или стакана нет."""
    snapshot = connection.execute(
        "SELECT observed_at_ms, mark_px FROM perp_snapshots WHERE venue = ? AND symbol = ? "
        "AND slot_ms = ? AND observed_at_ms <= ?",
        (venue, symbol, slot_ms, now_ms),
    ).fetchone()
    book = connection.execute(
        "SELECT slippage FROM book_snapshots WHERE venue = ? AND symbol = ? AND slot_ms = ? "
        "AND observed_at_ms <= ?",
        (venue, symbol, slot_ms, now_ms),
    ).fetchone()
    if snapshot is None or snapshot[1] is None or book is None:
        return None
    value = json.loads(book[0]).get(size, {}).get(side)
    return Fill(snapshot[0], Decimal(snapshot[1]), None if value is None else Decimal(value))


def usd(value: Decimal) -> str:
    return format(value.quantize(USD), "f")


def record_fill(
    connection: sqlite3.Connection,
    trade_id: int,
    leg: LegName,
    action: str,
    slot_ms: int,
    fill: Fill,
    *,
    fee_usd: Decimal,
    slippage_usd: Decimal,
    penalty_usd: Decimal = Decimal(0),
    pnl_usd: Decimal = Decimal(0),
) -> None:
    connection.execute(
        "INSERT INTO paper_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            trade_id,
            leg,
            action,
            slot_ms,
            fill.observed_at_ms,
            format(fill.price, "f"),
            format(fill.slippage or Decimal(0), "f"),
            usd(fee_usd),
            usd(slippage_usd),
            usd(penalty_usd),
            usd(pnl_usd),
        ),
    )


def entry_prices(connection: sqlite3.Connection, trade_id: int) -> dict[str, Decimal]:
    return {
        row[0]: Decimal(row[1])
        for row in connection.execute(
            "SELECT leg, price FROM paper_fills WHERE trade_id = ? AND action = 'open'",
            (trade_id,),
        )
    }


def rooms(trade: sqlite3.Row) -> dict[str, Decimal]:
    """На какую долю цена может уйти против каждой ноги до ликвидации."""
    leverage = Decimal(trade["leverage"])
    return {
        "short": f.liquidation_distance(leverage, Decimal(trade["maintenance_short"]), long=False),
        "long": f.liquidation_distance(leverage, Decimal(trade["maintenance_long"]), long=True),
    }


def adverse_move(leg: LegName, entry: Decimal, price: Decimal) -> Decimal:
    return price / entry - 1 if leg == "short" else 1 - price / entry


def price_pnl(leg: LegName, entry: Decimal, exit_price: Decimal, notional: Decimal) -> Decimal:
    return -adverse_move(leg, entry, exit_price) * notional


def cancel(connection: sqlite3.Connection, trade_id: int, reason: str) -> None:
    connection.execute(
        "UPDATE paper_trades SET state = 'cancelled', reason = ? WHERE id = ?", (reason, trade_id)
    )


def fill_entries(connection: sqlite3.Connection, config: Config, slot_ms: int, now_ms: int) -> int:
    size = format(config.paper_size_usd, "f")
    changed = 0
    for trade in connection.execute(
        "SELECT * FROM paper_trades WHERE state = 'pending' AND signal_slot_ms < ? ORDER BY id",
        (slot_ms,),
    ).fetchall():
        if (
            slot_ms - trade["signal_slot_ms"]
            > ENTRY_WAIT_SLOTS * config.collection.interval_s * 1000
        ):
            cancel(connection, trade["id"], "за 15 минут не нашлось цен и стаканов для входа")
            changed += 1
            continue
        fills = {
            leg: market_fill(
                connection,
                trade[f"{leg}_venue"],
                trade[f"{leg}_symbol"],
                SIDES[leg, "open"],
                slot_ms,
                now_ms,
                size,
            )
            for leg in LEGS
        }
        short, long = fills["short"], fills["long"]
        leaving = connection.execute(
            "SELECT 1 FROM paper_trades WHERE coin = ? AND state = 'closing'", (trade["coin"],)
        ).fetchone()
        if short is None or long is None or leaving:  # прежняя позиция по монете ещё не закрыта
            continue
        limit = config.funding.max_slippage_per_fill
        if any(x.slippage is None or x.slippage > limit for x in (short, long)):
            cancel(connection, trade["id"], "стакан на входе тоньше допустимого")
            changed += 1
            continue
        notional = Decimal(trade["notional_usd"])
        for leg, fill in zip(LEGS, (short, long), strict=True):
            assert fill.slippage is not None
            record_fill(
                connection,
                trade["id"],
                leg,
                "open",
                slot_ms,
                fill,
                fee_usd=config.fees[trade[f"{leg}_venue"]].taker * notional,
                slippage_usd=fill.slippage * notional,
            )
        connection.execute(
            "UPDATE paper_trades SET state = 'open', entry_ms = ? WHERE id = ?",
            (max(short.observed_at_ms, long.observed_at_ms), trade["id"]),
        )
        changed += 1
    return changed


def fill_exits(connection: sqlite3.Connection, config: Config, slot_ms: int, now_ms: int) -> int:
    """Выход ждёт, пока обе ноги можно исполнить: позиция всё это время открыта."""
    size = format(config.paper_size_usd, "f")
    changed = 0
    for trade in connection.execute(
        "SELECT * FROM paper_trades WHERE state = 'closing' AND exit_slot_ms < ? ORDER BY id",
        (slot_ms,),
    ).fetchall():
        entries = entry_prices(connection, trade["id"])
        room = rooms(trade)
        notional = Decimal(trade["notional_usd"])
        fills: dict[LegName, Fill] = {}
        for leg in LEGS:
            fill = market_fill(
                connection,
                trade[f"{leg}_venue"],
                trade[f"{leg}_symbol"],
                SIDES[leg, "close"],
                slot_ms,
                now_ms,
                size,
            )
            if fill is None or (fill.slippage is None and trade["liquidated"] != leg):
                break
            fills[leg] = fill
        if len(fills) < len(LEGS):
            continue
        for leg, fill in fills.items():
            fee = config.fees[trade[f"{leg}_venue"]].taker * notional
            penalty = Decimal(0)
            slippage = fill.slippage
            price = fill.price
            if trade["liquidated"] == leg:
                # Биржа уже закрыла ногу по цене ликвидации, даже если цена потом вернулась.
                sign = 1 if leg == "short" else -1
                price = entries[leg] * (1 + sign * room[leg])
                slippage = Decimal(0)
                penalty = Decimal(trade[f"maintenance_{leg}"]) * notional
            assert slippage is not None
            record_fill(
                connection,
                trade["id"],
                leg,
                "close",
                slot_ms,
                Fill(fill.observed_at_ms, price, slippage),
                fee_usd=fee,
                slippage_usd=slippage * notional,
                penalty_usd=penalty,
                pnl_usd=price_pnl(leg, entries[leg], price, notional),
            )
        connection.execute(
            "UPDATE paper_trades SET state = 'closed', exit_ms = ? WHERE id = ?",
            (min(x.observed_at_ms for x in fills.values()), trade["id"]),
        )
        changed += 1
    return changed


def queue_entry(
    connection: sqlite3.Connection, config: Config, signal: Signal, slot_ms: int
) -> None:
    connection.execute(
        "INSERT INTO paper_trades (coin, short_venue, short_symbol, long_venue, long_symbol, "
        "state, notional_usd, leverage, maintenance_short, maintenance_long, signal_slot_ms, "
        "signal_hour_ms, signal_spread, signal_spread_now, signal_hold_share, cost_estimate, "
        "forecast_net_apr) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            signal.coin,
            *signal.short.key,
            *signal.long.key,
            format(config.paper_size_usd, "f"),
            format(config.funding.max_leverage, "f"),
            format(signal.short.maintenance, "f"),
            format(signal.long.maintenance, "f"),
            slot_ms,
            signal.hour_ms,
            format(signal.spread, "f"),
            None if signal.spread_now is None else format(signal.spread_now, "f"),
            format(signal.hold_share or Decimal(0), "f"),
            format(signal.cost, "f"),
            format(net_apr(signal, config), "f"),
        ),
    )


def exit_decision(
    trade: sqlite3.Row,
    entries: dict[str, Decimal],
    marks: dict[str, Decimal],
    signals: Sequence[Signal],
    config: Config,
) -> tuple[str, Signal | None]:
    """(причина выхода или пусто, пара для перехода). Порядок проверок как в бэктесте."""
    strategy, rules = bt.stable_strategy(config), bt.config_rules(config)
    room = rooms(trade)
    for leg in LEGS:
        if leg in marks:
            left = room[leg] - adverse_move(leg, entries[leg], marks[leg])
            if left < rules.min_liq_distance:
                return "риск ликвидации", None

    short = (trade["short_venue"], trade["short_symbol"])
    long = (trade["long_venue"], trade["long_symbol"])
    stable = [s for s in signals if s.level == "stable" and s.coin == trade["coin"]]
    current = next(
        (
            s.spread if s.short.key == short else -s.spread
            for s in stable
            if s.keys == {short, long}
        ),
        None,
    )
    if current is None:  # окно неполное или данные старые: по ставкам не решаем
        return "", None
    if reason := bt.exit_reason(current, Decimal(trade["cost_estimate"]), strategy, rules):
        return reason, None
    others = best_by_coin([s for s in stable if s.keys != {short, long}], "stable", config)
    found = others.get(trade["coin"])
    if found is not None and bt.worth_switching(current, found.spread, found.cost, rules):
        return "переход в другую пару", found
    return "", None


def review_positions(
    connection: sqlite3.Connection,
    config: Config,
    slot_ms: int,
    now_ms: int,
    signals: Sequence[Signal],
) -> int:
    changed = 0
    hour_now = now_ms // HOUR_MS * HOUR_MS
    for trade in connection.execute(
        "SELECT * FROM paper_trades WHERE state IN ('open', 'closing') AND liquidated IS NULL "
        "ORDER BY id"
    ).fetchall():
        entries = entry_prices(connection, trade["id"])
        marks: dict[str, Decimal] = {}
        for leg in LEGS:
            row = connection.execute(
                "SELECT mark_px FROM perp_snapshots WHERE venue = ? AND symbol = ? "
                "AND slot_ms = ? AND observed_at_ms <= ?",
                (trade[f"{leg}_venue"], trade[f"{leg}_symbol"], slot_ms, now_ms),
            ).fetchone()
            if row is not None and row[0] is not None:
                marks[leg] = Decimal(row[0])

        room = rooms(trade)
        hit = next(
            (
                leg
                for leg in LEGS
                if leg in marks and adverse_move(leg, entries[leg], marks[leg]) >= room[leg]
            ),
            None,
        )
        reason, switch_to = "", None
        if hit is not None:
            reason = "ликвидация"
        elif trade["state"] == "open":
            reason, switch_to = exit_decision(trade, entries, marks, signals, config)
        if not reason:
            continue
        connection.execute(
            "UPDATE paper_trades SET state = 'closing', reason = ?, liquidated = ?, "
            "exit_slot_ms = ?, exit_hour_ms = ? WHERE id = ?",
            (reason, hit, slot_ms, hour_now, trade["id"]),
        )
        if switch_to is not None:
            queue_entry(connection, config, switch_to, slot_ms)
        changed += 1
    return changed


def queue_entries(
    connection: sqlite3.Connection, config: Config, slot_ms: int, signals: Sequence[Signal]
) -> int:
    busy = {
        row[0]
        for row in connection.execute(
            "SELECT coin FROM paper_trades WHERE state IN ('pending', 'open', 'closing')"
        )
    }
    # После выхода или отмены повторный вход только по более поздней выплате: без дёрганья.
    last_hour = dict(
        connection.execute(
            "SELECT coin, max(coalesce(exit_hour_ms, signal_hour_ms)) FROM paper_trades "
            "GROUP BY coin"
        ).fetchall()
    )
    queued = 0
    for coin, signal in sorted(best_by_coin(signals, "stable", config).items()):
        if coin in busy or signal.hour_ms is None or signal.hour_ms <= last_hour.get(coin, 0):
            continue
        queue_entry(connection, config, signal, slot_ms)
        queued += 1
    return queued


def accrue(connection: sqlite3.Connection, now_ms: int) -> int:
    """Записать выплаты с часом после входа и не позже выхода. Нет ставки: строки нет."""
    written = 0
    for trade in connection.execute(
        "SELECT * FROM paper_trades WHERE entry_ms IS NOT NULL AND funding_complete = 0"
    ).fetchall():
        end = trade["exit_ms"] or now_ms
        notional = Decimal(trade["notional_usd"])
        for leg in LEGS:
            sign = 1 if leg == "short" else -1  # плюс: платит лонг, значит шорт получает
            rows = connection.execute(
                "SELECT hour_ms, rate_1h FROM funding_history AS h WHERE venue = ? AND symbol = ? "
                "AND hour_ms > ? AND hour_ms <= ? AND fetched_at_ms <= ? AND NOT EXISTS ("
                "SELECT 1 FROM paper_funding p WHERE p.trade_id = ? AND p.hour_ms = h.hour_ms "
                "AND p.leg = ?)",
                (
                    trade[f"{leg}_venue"],
                    trade[f"{leg}_symbol"],
                    trade["entry_ms"],
                    end,
                    now_ms,
                    trade["id"],
                    leg,
                ),
            ).fetchall()
            connection.executemany(
                "INSERT INTO paper_funding VALUES (?, ?, ?, ?, ?)",
                [
                    (trade["id"], hour, leg, rate, usd(sign * Decimal(rate) * notional))
                    for hour, rate in rows
                ],
            )
            written += len(rows)
        if trade["state"] == "closed":
            expected = trade["exit_ms"] // HOUR_MS - trade["entry_ms"] // HOUR_MS
            count = connection.execute(
                "SELECT count(*) FROM paper_funding WHERE trade_id = ?", (trade["id"],)
            ).fetchone()[0]
            if count == expected * len(LEGS):
                connection.execute(
                    "UPDATE paper_trades SET funding_complete = 1 WHERE id = ?", (trade["id"],)
                )
    return written


def step(
    connection: sqlite3.Connection,
    config: Config,
    *,
    slot_ms: int,
    now_ms: int,
    signals: Sequence[Signal],
) -> int:
    """Один шаг на окно; повторный вызов для того же окна ничего не делает."""
    with store.transaction(connection):
        last = connection.execute("SELECT value FROM paper_state WHERE key = 'slot_ms'").fetchone()
        if last is not None and int(last[0]) >= slot_ms:
            return 0
        changed = fill_exits(connection, config, slot_ms, now_ms)  # сначала освободить монету
        changed += fill_entries(connection, config, slot_ms, now_ms)
        changed += review_positions(connection, config, slot_ms, now_ms, signals)
        changed += queue_entries(connection, config, slot_ms, signals)
        changed += accrue(connection, now_ms)
        connection.execute(
            "INSERT OR REPLACE INTO paper_state VALUES ('slot_ms', ?)", (str(slot_ms),)
        )
    return changed
