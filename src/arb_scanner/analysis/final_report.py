"""Отчёт этапа 8 (docs/FINAL_REPORT.md) по виртуальным сделкам всех трёх модулей.

Правила решения заданы в config.yaml (final) и в verdict() до появления результатов, задним
числом их не менять. Прогноз и факт разложены на слагаемые: прогноз на фактический срок плюс
отличия дают итог сделки.
"""

import re
import sqlite3
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.lst import BY_KEY
from arb_scanner.lst import store as lst_store
from arb_scanner.paper.engine import price_pnl
from arb_scanner.paper.report import money, number, percent, result
from arb_scanner.pt.report import chain_name

DAY_MS = 24 * HOUR_MS
YEAR_DAYS = Decimal(365)
ZERO = Decimal(0)

MORE_DATA = "данных недостаточно"
CONTINUE = "продолжать"
REWORK = "доработать"
CLOSE = "закрыть"

# Запросы, которыми итоги закрытых сделок пересчитывает сам SQLite.
CHECK_SQL = {
    "funding": """SELECT total(
  (SELECT total(amount_usd) FROM paper_funding f WHERE f.trade_id = t.id)
  + (SELECT total(pnl_usd) - total(fee_usd) - total(slippage_usd) - total(penalty_usd)
     FROM paper_fills x WHERE x.trade_id = t.id))
FROM paper_trades t WHERE t.state = 'closed' AND t.funding_complete = 1 AND t.entry_ms >= :since""",
    "pt": "SELECT total(pnl_usd) FROM pt_trades WHERE state = 'closed' AND entry_ms >= :since",
    "lst": "SELECT total(pnl_hedged_usd) FROM lst_trades "
    "WHERE state = 'closed' AND entry_ms >= :since",
}


@dataclass(frozen=True)
class Trade:
    id: int
    coin: str  # монета, рынок или токен: для «без лучшей монеты»
    entry_ms: int
    exit_ms: int | None  # None: ещё открыта
    capital: Decimal
    net: Decimal | None  # итог закрытой сделки, USD
    curve: tuple[tuple[int, Decimal], ...] = ()  # (время, переоценка), пока открыта
    costs: Decimal = ZERO  # комиссии и проскальзывание: их удваивает проверка модуля A
    expected: Decimal = ZERO  # прогноз сигнала в USD на фактический срок
    parts: dict[str, Decimal] = field(default_factory=dict)  # expected + parts = net
    reason: str = ""  # почему вышли


@dataclass(frozen=True)
class Module:
    key: str
    title: str
    trades: list[Trade]
    cancelled: int
    skipped: int = 0  # закрытые, но без полного результата
    skipped_why: str = ""


@dataclass(frozen=True)
class Stats:
    closed: int
    opened: int
    wins: int
    closed_net: Decimal
    open_value: Decimal  # переоценка открытых без издержек выхода
    total: Decimal  # закрытые плюс открытые, только если они в минусе
    drawdown: Decimal
    peak_capital: Decimal
    market_share: Decimal
    annual: Decimal | None
    aave: Decimal | None
    without_best_trade: Decimal | None
    without_best_coin: Decimal | None
    best_coin: str | None
    doubled: Decimal | None


# --- сделки модулей ---


def hourly_marks(
    connection: sqlite3.Connection, venue: str, symbol: str, start_ms: int, end_ms: int
) -> dict[int, Decimal]:
    """Цена на конец каждого часа: из часовых агрегатов и из ещё не свёрнутых снимков."""
    marks: dict[int, Decimal] = {}
    key = (venue, symbol, start_ms - HOUR_MS, end_ms)
    for hour, mark in connection.execute(
        "SELECT hour_ms, mark_px_last FROM perp_hourly WHERE venue = ? AND symbol = ? "
        "AND hour_ms BETWEEN ? AND ?",
        key,
    ):
        if mark is not None:
            marks[hour + HOUR_MS] = Decimal(mark)
    for slot, mark in connection.execute(
        "SELECT slot_ms, mark_px FROM perp_snapshots WHERE venue = ? AND symbol = ? "
        "AND slot_ms BETWEEN ? AND ? ORDER BY slot_ms",
        key,
    ):
        if mark is not None:
            marks[slot // HOUR_MS * HOUR_MS + HOUR_MS] = Decimal(mark)
    return marks


def _funding_curve(
    connection: sqlite3.Connection, row: sqlite3.Row, end_ms: int
) -> tuple[tuple[int, Decimal], ...]:
    """По часам: выплаты, издержки входа и разница цен ног, если бы закрывались сейчас."""
    fills = {
        fill["leg"]: fill
        for fill in connection.execute(
            "SELECT * FROM paper_fills WHERE trade_id = ? AND action = 'open'", (row["id"],)
        )
    }
    paid = sum((Decimal(f["fee_usd"]) + Decimal(f["slippage_usd"]) for f in fills.values()), ZERO)
    payments: dict[int, Decimal] = {}
    for hour, amount in connection.execute(
        "SELECT hour_ms, amount_usd FROM paper_funding WHERE trade_id = ?", (row["id"],)
    ):
        payments[hour] = payments.get(hour, ZERO) + Decimal(amount)
    marks = {
        leg: hourly_marks(
            connection, row[f"{leg}_venue"], row[f"{leg}_symbol"], row["entry_ms"], end_ms
        )
        for leg in fills
    }
    notional = Decimal(row["notional_usd"])
    curve = [(row["entry_ms"], -paid)]
    total = -paid
    last = {leg: Decimal(fill["price"]) for leg, fill in fills.items()}  # последняя известная
    for hour in range(row["entry_ms"] // HOUR_MS * HOUR_MS + HOUR_MS, end_ms + 1, HOUR_MS):
        total += payments.get(hour, ZERO)
        value = total
        for leg, fill in fills.items():
            last[leg] = marks[leg].get(hour, last[leg])
            value += price_pnl(leg, Decimal(fill["price"]), last[leg], notional)
        curve.append((hour, value))
    return tuple(curve)


def funding_module(connection: sqlite3.Connection, since_ms: int, now_ms: int) -> Module:
    trades: list[Trade] = []
    skipped = 0
    for row in connection.execute(
        "SELECT * FROM paper_trades WHERE entry_ms BETWEEN ? AND ? ORDER BY id", (since_ms, now_ms)
    ).fetchall():
        closed = row["state"] == "closed"
        if closed and not row["funding_complete"]:
            skipped += 1
            continue
        notional = Decimal(row["notional_usd"])
        capital = 2 * notional / Decimal(row["leverage"])
        curve = _funding_curve(connection, row, row["exit_ms"] if closed else now_ms)
        if not closed:
            trades.append(
                Trade(row["id"], row["coin"], row["entry_ms"], None, capital, None, curve)
            )
            continue
        found, exit_ms = result(connection, row["id"]), row["exit_ms"]
        hours = exit_ms // HOUR_MS - row["entry_ms"] // HOUR_MS
        spread = Decimal(row["signal_spread"]) * hours * notional
        cost = Decimal(row["cost_estimate"]) * notional
        parts = {
            "спред оказался другим": found.funding - spread,
            "цены бирж разошлись": found.price,
            "издержки отличались от оценки": cost - found.fees - found.slippage,
            "ликвидация": -found.penalty,
        }
        trades.append(
            Trade(
                row["id"],
                row["coin"],
                row["entry_ms"],
                exit_ms,
                capital,
                found.net,
                curve,
                costs=found.fees + found.slippage,
                expected=spread - cost,
                parts=parts,
                reason=row["reason"],
            )
        )
    return Module(
        "funding",
        "A. Фандинг между биржами",
        trades,
        _cancelled(connection, "paper_trades", since_ms),
        skipped,
        "ждут ставок за последние часы",
    )


def pt_module(connection: sqlite3.Connection, since_ms: int, now_ms: int) -> Module:
    trades: list[Trade] = []
    for row in connection.execute(
        "SELECT * FROM pt_trades WHERE entry_ms BETWEEN ? AND ? ORDER BY id", (since_ms, now_ms)
    ).fetchall():
        capital, gas = Decimal(row["capital_usd"]), Decimal(row["gas_usd"])
        curve = tuple(
            (
                mark["observed_at_ms"],
                Decimal(mark["value_usd"]) - Decimal(mark["debt_usd"]) - capital - gas,
            )
            for mark in connection.execute(
                "SELECT * FROM pt_marks WHERE trade_id = ? AND value_usd IS NOT NULL "
                "ORDER BY observed_at_ms",
                (row["id"],),
            )
        )
        coin = f"{row['name']} ({chain_name(row['chain_id'])})"
        if row["state"] != "closed":
            trades.append(Trade(row["id"], coin, row["entry_ms"], None, capital, None, curve))
            continue
        net = Decimal(row["pnl_usd"])
        days = Decimal(row["exit_ms"] - row["entry_ms"]) / DAY_MS
        expected = Decimal(row["forecast_net_apr"]) * capital * days / YEAR_DAYS
        asset = (
            Decimal(row["pt_amount"])
            * Decimal(row["exit_pt_price"])
            * (Decimal(row["exit_asset_usd"]) - Decimal(row["entry_asset_usd"]))
        )
        debt = -Decimal(row["debt_tokens"]) * (
            Decimal(row["exit_debt_usd"]) - Decimal(row["entry_debt_usd"])
        )
        parts = {
            "цена расчётного актива PT изменилась": asset,
            "цена долгового токена изменилась": debt,
            "ставки, выход до срока и издержки": net - expected - asset - debt,
        }
        trades.append(
            Trade(
                row["id"],
                coin,
                row["entry_ms"],
                row["exit_ms"],
                capital,
                net,
                curve,
                expected=expected,
                parts=parts,
                # в причинах PT стоят числа сделки: для подсчёта убираем их
                reason=re.sub(r" ?[0-9]+[.,][0-9]+%?", "", row["reason"]),
            )
        )
    return Module("pt", "B. PT против займа", trades, _cancelled(connection, "pt_trades", since_ms))


def _lst_curve(
    connection: sqlite3.Connection, row: sqlite3.Row, end_ms: int
) -> tuple[tuple[int, Decimal], ...]:
    """Переоценка с хеджем: что даст погашение по курсу на этот час, в долларах того часа."""
    size = Decimal(row["size_base"])
    base = BY_KEY[row["token"]].base
    fee = Decimal(row["fee"])
    hedge = Decimal(row["hedge_fee"]) if row["hedge_fee"] and row["wait_s"] > 0 else ZERO
    rates = (
        lst_store.funding_rates(connection, base, row["entry_ms"], end_ms, end_ms)
        if row["wait_s"] > 0
        else []
    )
    curve, paid, index = [], ZERO, 0
    for item in connection.execute(
        "SELECT *, min(observed_at_ms) FROM lst_observations WHERE token = ? "
        "AND observed_at_ms BETWEEN ? AND ? AND fair IS NOT NULL "
        "GROUP BY observed_at_ms / 3600000 ORDER BY observed_at_ms",
        (row["token"], row["entry_ms"], end_ms),
    ):
        while index < len(rates) and rates[index][0] <= item["observed_at_ms"]:
            paid += rates[index][1]
            index += 1
        fair = min(Decimal(row["fair_entry"]), Decimal(item["fair"]))
        value = Decimal(row["received"]) * fair * (1 - fee) - size - Decimal(row["gas_base"])
        value += (paid - hedge) * size
        curve.append((item["observed_at_ms"], value * Decimal(item["price_usd"])))
    return tuple(curve)


def lst_module(
    connection: sqlite3.Connection, config: Config, since_ms: int, now_ms: int
) -> Module:
    trades: list[Trade] = []
    skipped = 0
    for row in connection.execute(
        "SELECT * FROM lst_trades WHERE entry_ms BETWEEN ? AND ? ORDER BY id", (since_ms, now_ms)
    ).fetchall():
        closed = row["state"] == "closed"
        if closed and row["pnl_hedged_usd"] is None:
            skipped += 1
            continue
        size = Decimal(row["size_base"])
        capital = size * Decimal(row["price_usd_entry"])
        if row["wait_s"] > 0:  # на время ожидания нужна ещё маржа шорта
            capital *= 1 + 1 / config.funding.max_leverage
        name = BY_KEY[row["token"]].name
        curve = _lst_curve(connection, row, row["exit_ms"] if closed else now_ms)
        if not closed:
            trades.append(Trade(row["id"], name, row["entry_ms"], None, capital, None, curve))
            continue
        rate = Decimal(row["price_usd_exit"])
        forecast = Decimal(row["forecast_net"]) * size
        at_entry = (
            Decimal(row["received"]) * Decimal(row["fair_entry"]) * (1 - Decimal(row["fee"]))
            - size
            - Decimal(row["gas_base"])
        )
        plain, hedged = Decimal(row["pnl_base"]), Decimal(row["pnl_hedged_base"])
        parts = {
            "цена покупки изменилась до входа": (at_entry - forecast) * rate,
            "курс погашения изменился": (plain - at_entry) * rate,
            "хедж: фандинг и комиссии": (hedged - plain) * rate,
        }
        trades.append(
            Trade(
                row["id"],
                name,
                row["entry_ms"],
                row["exit_ms"],
                capital,
                Decimal(row["pnl_hedged_usd"]),
                curve,
                expected=forecast * rate,
                parts=parts,
                reason=row["reason"],
            )
        )
    return Module(
        "lst",
        "C. Дисконты LST (с хеджем шортом)",
        trades,
        _cancelled(connection, "lst_trades", since_ms),
        skipped,
        "не посчитан хедж",
    )


def _cancelled(connection: sqlite3.Connection, table: str, since_ms: int) -> int:
    signal = "signal_slot_ms" if table == "paper_trades" else "signal_ms"
    (count,) = connection.execute(
        f"SELECT count(*) FROM {table} WHERE state = 'cancelled' AND {signal} >= ?", (since_ms,)
    ).fetchone()
    return int(count)


# --- показатели ---


def max_drawdown(trades: Sequence[Trade], since_ms: int, now_ms: int) -> Decimal:
    """Наибольшее падение суммы «закрытые итоги плюс переоценка открытых» от прежнего пика."""
    changes: list[tuple[int, int, Decimal]] = []  # (время, сделка, её стоимость с этого момента)
    for index, trade in enumerate(trades):
        for at_ms, value in trade.curve:
            if trade.exit_ms is None or at_ms < trade.exit_ms:
                changes.append((at_ms, index, value))
        if trade.exit_ms is not None and trade.net is not None:
            changes.append((trade.exit_ms, index, trade.net))
    values: dict[int, Decimal] = {}
    total = peak = worst = ZERO
    ordered = sorted((c for c in changes if since_ms <= c[0] <= now_ms), key=lambda c: c[0])
    for position, (at_ms, index, value) in enumerate(ordered):
        total += value - values.get(index, ZERO)
        values[index] = value
        if position + 1 < len(ordered) and ordered[position + 1][0] == at_ms:
            continue  # сравниваем с пиком, когда учтено всё, что случилось в этот момент
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


def peak_capital(trades: Sequence[Trade], now_ms: int) -> Decimal:
    """Сколько денег понадобилось одновременно. Мгновенная сделка тоже занимает капитал."""
    events: list[tuple[int, int, Decimal]] = []
    for trade in trades:
        events.append((trade.entry_ms, 0, trade.capital))
        end = now_ms if trade.exit_ms is None else trade.exit_ms
        events.append((end, 1, -trade.capital))
    used = peak = ZERO
    for _, _, change in sorted(events):
        used += change
        peak = max(peak, used)
    return peak


def market_share(trades: Iterable[Trade], since_ms: int, now_ms: int) -> Decimal:
    """Доля времени замера, когда открыта хотя бы одна позиция."""
    spans = sorted(
        (max(t.entry_ms, since_ms), now_ms if t.exit_ms is None else min(t.exit_ms, now_ms))
        for t in trades
    )
    covered, until = 0, since_ms
    for start, end in spans:
        covered += max(0, end - max(start, until))
        until = max(until, end)
    return ZERO if now_ms <= since_ms else Decimal(covered) / (now_ms - since_ms)


def aave_apy(
    connection: sqlite3.Connection, since_ms: int, now_ms: int
) -> tuple[Decimal | None, int]:
    """(средняя ставка размещения USDC, суток с данными). Мало суток: ставки нет."""
    days: dict[int, list[Decimal]] = {}
    for at_ms, value in connection.execute(
        "SELECT observed_at_ms, value FROM pt_rates WHERE name = 'usdc_supply_apy' "
        "AND observed_at_ms BETWEEN ? AND ?",
        (since_ms, now_ms),
    ):
        days.setdefault(at_ms // DAY_MS, []).append(Decimal(value))
    period = max(1, (now_ms - since_ms) // DAY_MS)
    if not days or len(days) * 2 < period:
        return None, len(days)
    means = [sum(values, ZERO) / len(values) for values in days.values()]
    return sum(means, ZERO) / len(means), len(days)


def statistics(module: Module, since_ms: int, now_ms: int, apy: Decimal | None) -> Stats:
    closed = [t for t in module.trades if t.net is not None]
    held = [t for t in module.trades if t.net is None]
    nets = [t.net for t in closed if t.net is not None]
    closed_net = sum(nets, ZERO)
    open_value = sum((t.curve[-1][1] for t in held if t.curve), ZERO)
    total = closed_net + min(ZERO, open_value)
    days = Decimal(now_ms - since_ms) / DAY_MS
    capital = peak_capital(module.trades, now_ms)
    by_coin: dict[str, Decimal] = {}
    for trade in closed:
        by_coin[trade.coin] = by_coin.get(trade.coin, ZERO) + (trade.net or ZERO)
    best_coin = max(by_coin, key=lambda coin: by_coin[coin]) if by_coin else None
    annual = aave = None
    if capital > 0 and days > 0:
        annual = total / capital * YEAR_DAYS / days
        if apy is not None:
            aave = capital * ((1 + apy) ** (days / YEAR_DAYS) - 1)
    return Stats(
        closed=len(closed),
        opened=len(held),
        wins=sum(net > 0 for net in nets),
        closed_net=closed_net,
        open_value=open_value,
        total=total,
        drawdown=max_drawdown(module.trades, since_ms, now_ms),
        peak_capital=capital,
        market_share=market_share(module.trades, since_ms, now_ms),
        annual=annual,
        aave=aave,
        without_best_trade=total - max(nets) if nets else None,
        without_best_coin=None if best_coin is None else total - by_coin[best_coin],
        best_coin=best_coin,
        doubled=total - sum((t.costs for t in closed), ZERO)
        if module.key == "funding" and closed
        else None,
    )


def verdict(key: str, stats: Stats, days: Decimal, config: Config) -> tuple[str, list[str]]:
    """Решение по модулю и чего не хватило. Пока данных мало, ничего не решается."""
    rules = config.final
    missing = []
    if days < rules.min_days:
        missing.append(f"прошло {int(days)} из {rules.min_days} дней")
    if stats.closed < rules.min_trades:
        missing.append(f"закрыто {stats.closed} из {rules.min_trades} сделок")
    if not missing and stats.aave is None:
        missing.append("нет ставки Aave за период")
    if missing:
        return MORE_DATA, missing
    assert stats.aave is not None and stats.without_best_trade is not None
    checks = {
        "выше размещения в Aave": stats.total > stats.aave,
        "плюс без лучшей сделки": stats.without_best_trade > 0,
    }
    if key == "funding":
        assert stats.doubled is not None
        checks["плюс при удвоенных издержках"] = stats.doubled > 0
    failed = [f"не выполнено: {name}" for name, passed in checks.items() if not passed]
    if not failed:
        return CONTINUE, []
    return (REWORK if stats.total > 0 else CLOSE), failed


def real_money(key: str, decision: str, missing: Sequence[str]) -> str:
    """Переход к деньгам постановка разрешает только модулю A и только по всем условиям."""
    if key != "funding":
        return "не переходить: условия перехода заданы только для модуля A"
    if decision == CONTINUE:
        return "условия постановки выполнены"
    return "не переходить: " + "; ".join(missing)


# --- текст ---


def table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def usd(value: Decimal | None) -> str:
    return "—" if value is None else money(value)


def results_section(
    modules: Sequence[tuple[Module, Stats]], days: Decimal, min_days: int
) -> list[str]:
    # За часы и дни годовые показывают только издержки входа, умноженные на сотни.
    yearly = days >= min_days
    rows: list[tuple[str, list[str]]] = [
        ("Закрытых сделок", [str(s.closed) for _, s in modules]),
        ("из них в плюс", [str(s.wins) for _, s in modules]),
        ("Открытых позиций", [str(s.opened) for _, s in modules]),
        ("Отменённых до входа", [str(m.cancelled) for m, _ in modules]),
        ("Чистыми по закрытым, USD", [usd(s.closed_net) for _, s in modules]),
        ("Переоценка открытых, USD", [usd(s.open_value) for _, s in modules]),
        ("**Итог для решения, USD**", [usd(s.total) for _, s in modules]),
        ("Максимальная просадка, USD", [number(s.drawdown, 2) for _, s in modules]),
        ("Весь капитал, USD", [number(s.peak_capital, 0) for _, s in modules]),
        ("Доля времени в рынке", [percent(s.market_share) for _, s in modules]),
        (
            "Годовых на весь капитал",
            [percent(s.annual) if yearly and s.annual is not None else "—" for _, s in modules],
        ),
        ("USDC в Aave на тот же капитал, USD", [usd(s.aave) for _, s in modules]),
        ("Без лучшей сделки, USD", [usd(s.without_best_trade) for _, s in modules]),
        ("Без лучшей монеты, USD", [usd(s.without_best_coin) for _, s in modules]),
        ("Лучшая монета", [s.best_coin or "—" for _, s in modules]),
        ("При удвоенных издержках, USD", [usd(s.doubled) for _, s in modules]),
    ]
    lines = [
        "## 1. Результаты по модулям",
        "",
        *table(["Показатель", "A", "B", "C"], [[name, *values] for name, values in rows]),
        "",
        "Итог для решения это закрытые сделки плюс переоценка открытых, если она в минусе: "
        "открытая прибыль не засчитывается, открытый убыток засчитывается. Весь капитал это "
        "наибольшая сумма, занятая одновременно; с ней же сравнивается Aave. Просадка считается "
        "по переоценке открытых позиций без издержек выхода. Годовые считаются с "
        f"{min_days}-го дня замера.",
    ]
    for module, _ in modules:
        if module.skipped:
            lines += [
                "",
                f"Не в итогах, {module.title[:1]}: {module.skipped} ({module.skipped_why}).",
            ]
    return lines


def forecast_section(modules: Sequence[tuple[Module, Stats]]) -> list[str]:
    lines = ["## 2. Прогноз в сигнале и факт", ""]
    for module, _ in modules:
        closed = [t for t in module.trades if t.net is not None]
        lines.append(f"### {module.title}")
        lines.append("")
        if not closed:
            lines += ["Закрытых сделок нет.", ""]
            continue
        expected = sum((t.expected for t in closed), ZERO)
        actual = sum((t.net or ZERO for t in closed), ZERO)
        names = list(dict.fromkeys(name for t in closed for name in t.parts))
        rows = [["Ожидалось по сигналам на фактический срок", money(expected)]]
        rows += [
            [name, money(sum((t.parts.get(name, ZERO) for t in closed), ZERO))] for name in names
        ]
        rows.append(["**Получено**", money(actual)])
        worse = sum((t.net or ZERO) < t.expected for t in closed)
        lines += table(["Слагаемое", "USD"], rows)
        reasons = Counter(t.reason for t in closed)
        lines += [
            "",
            f"Хуже прогноза: {worse} из {len(closed)} сделок. Причины выхода: "
            + ", ".join(f"{name} ({count})" for name, count in reasons.most_common())
            + ".",
            "",
        ]
    return lines


def costs_section(
    modules: Sequence[tuple[Module, Stats]], days: Decimal, config: Config
) -> list[str]:
    rules = config.final
    monthly = rules.server_usd_month + rules.api_usd_month
    enough = [verdict(m.key, s, days, config)[0] != MORE_DATA for m, s in modules]
    rows = []
    for capital in rules.capitals_usd:
        row = [number(capital, 0), percent(12 * monthly / capital, 2)]
        for (_, stats), known in zip(modules, enough, strict=True):
            if known and stats.annual is not None:
                row.append(money(capital * stats.annual / 12 - monthly))
            else:
                row.append("—")
        rows.append(row)
    one_dollar = ", ".join(
        f"{percent(Decimal(12) / capital, 2)} при {number(capital, 0)} USD"
        for capital in rules.capitals_usd
    )
    return [
        "## 3. Расход на сервер и API",
        "",
        f"Сервер {number(rules.server_usd_month, 2)} USD в месяц, API "
        f"{number(rules.api_usd_month, 2)} USD в месяц (`final` в config.yaml). Каждый 1 USD "
        f"расходов в месяц это годовых: {one_dollar}.",
        "",
        "Доход модуля в месяц после расходов, если его годовая доходность сохранится на большем "
        "капитале. Это верхняя граница: с размером растут проскальзывание и сдвиг цены, а "
        "сигналов может не хватить. Пока по модулю мало данных, дохода здесь нет.",
        "",
        *table(["Капитал, USD", "Расходы, % годовых", "A, USD", "B, USD", "C, USD"], rows),
    ]


def decision_section(
    modules: Sequence[tuple[Module, Stats]], days: Decimal, config: Config
) -> list[str]:
    rows = []
    for module, stats in modules:
        decision, missing = verdict(module.key, stats, days, config)
        rows.append(
            [
                module.title,
                f"**{decision}**",
                "; ".join(missing) or "все условия выполнены",
                real_money(module.key, decision, missing),
            ]
        )
    rules = config.final
    return [
        "## 4. Решение по модулям",
        "",
        f"Правила заданы до результатов. Решение принимается не раньше {rules.min_days} дней и "
        f"{rules.min_trades} закрытых сделок модуля. «Продолжать»: итог выше Aave и остаётся "
        "плюсом без лучшей сделки, а для модуля A ещё и при удвоенных издержках. Иначе при "
        "положительном итоге «доработать», при нулевом или отрицательном «закрыть».",
        "",
        *table(["Модуль", "Решение", "Почему", "Реальные деньги"], rows),
    ]


def collected_share(connection: sqlite3.Connection, since_ms: int, now_ms: int) -> Decimal | None:
    """Доля часов замера, за которые есть цена BTC с Hyperliquid: стоял ли сборщик."""
    first, last = since_ms // HOUR_MS, now_ms // HOUR_MS  # текущий час ещё не кончился
    if last <= first:
        return None
    (found,) = connection.execute(
        "SELECT count(*) FROM ("
        "SELECT slot_ms / 3600000 AS hour FROM perp_snapshots "
        "WHERE venue = 'hyperliquid' AND symbol = 'BTC' "
        "UNION SELECT hour_ms / 3600000 FROM perp_hourly "
        "WHERE venue = 'hyperliquid' AND symbol = 'BTC') "
        "WHERE hour >= ? AND hour < ?",
        (first, last),
    ).fetchone()
    return Decimal(found) / (last - first)


def collect(
    connection: sqlite3.Connection, config: Config, *, now: datetime
) -> tuple[Decimal, list[tuple[Module, Stats]], Decimal | None, int]:
    """(дней замера, модули с показателями, ставка Aave, суток с этой ставкой)."""
    since_ms, now_ms = to_ms(config.final.since), to_ms(now)
    days = max(ZERO, Decimal(now_ms - since_ms) / DAY_MS)
    apy, apy_days = aave_apy(connection, since_ms, now_ms)
    modules = [
        funding_module(connection, since_ms, now_ms),
        pt_module(connection, since_ms, now_ms),
        lst_module(connection, config, since_ms, now_ms),
    ]
    return days, [(m, statistics(m, since_ms, now_ms, apy)) for m in modules], apy, apy_days


def build(connection: sqlite3.Connection, config: Config, *, now: datetime) -> str:
    since_ms, now_ms = to_ms(config.final.since), to_ms(now)
    days, modules, apy, apy_days = collect(connection, config, now=now)
    collected = collected_share(connection, since_ms, now_ms)
    lines = ["# Итоговое решение (этап 8)", ""]
    if days < config.final.min_days:
        lines += [
            f"**Предварительный отчёт: прошло {number(days, 1)} из {config.final.min_days} дней. "
            "Решения по нему не принимаются.**",
            "",
        ]
    lines += [
        f"Построено {format_warsaw(now)} командой `python -m arb_scanner final`.",
        "",
        f"- Замер: с {format_warsaw(from_ms(since_ms))}, {number(days, 1)} дн.",
        "- Часы замера с данными сбора: " + ("—" if collected is None else percent(collected)),
        "- Ставка размещения USDC в Aave, средняя: "
        + ("нет данных" if apy is None else f"{percent(apy, 2)} годовых")
        + f" (суток с данными {apy_days})",
        f"- Размер виртуальной позиции: {number(config.paper_size_usd, 0)} USD",
        "",
    ]
    lines += results_section(modules, days, config.final.min_days)
    lines += [""]
    lines += forecast_section(modules)
    lines += costs_section(modules, days, config)
    lines += [""]
    lines += decision_section(modules, days, config)
    lines += [
        "",
        "## Чего виртуальная торговля не показывает",
        "",
        "Частичное исполнение и настоящую задержку, принудительное сокращение позиций, отказ "
        "биржи в момент выхода, взлом контракта, ограничения на вывод, налоги. Хороший "
        "результат на бумаге это необходимое условие, но не достаточное.",
        "",
        "## Запросы к базе",
        "",
        f"`:since` = {since_ms} (начало замера в миллисекундах UTC). Итоги закрытых сделок:",
        "",
    ]
    for key, query in CHECK_SQL.items():
        lines += [f"Модуль {key}:", "", "```sql", query + ";", "```", ""]
    return "\n".join(lines)
