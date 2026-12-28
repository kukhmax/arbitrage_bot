"""Тексты о виртуальных сделках PT для бота и команды pt. Все суммы из строк базы."""

import sqlite3
from decimal import Decimal

from arb_scanner.core.clock import format_warsaw, from_ms
from arb_scanner.paper.report import money, number, outcome, percent, short_time
from arb_scanner.pt.paper import debt_total

CHAIN_NAMES = {
    1: "Ethereum",
    10: "OP",
    56: "BNB",
    143: "Monad",
    196: "X Layer",
    999: "HyperEVM",
    8453: "Base",
    9745: "Plasma",
    42161: "Arbitrum",
}
PROTOCOL_NAMES = {"morpho": "Morpho", "aave": "Aave"}
STATE_NAMES = {
    "pending": "ждёт входа",
    "open": "открыта",
    "closed": "закрыта",
    "cancelled": "отменена",
}
LISTED = 6

# Независимая проверка итога: считает сам SQLite, а не код расчёта.
CHECK_SQL = """SELECT
  CAST(proceeds_usd AS REAL) - CAST(repaid_usd AS REAL) - CAST(capital_usd AS REAL)
    - CAST(gas_usd AS REAL) AS pnl,
  (CAST(debt_tokens AS REAL)
    + (SELECT total(interest_tokens) FROM pt_marks WHERE trade_id = :id))
    * CAST(exit_debt_usd AS REAL) AS repaid
FROM pt_trades WHERE id = :id"""


def chain_name(chain_id: int) -> str:
    return CHAIN_NAMES.get(chain_id, f"сеть {chain_id}")


def date(ms: int) -> str:
    return from_ms(ms).strftime("%d.%m.%Y")


def get_trade(connection: sqlite3.Connection, trade_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM pt_trades WHERE id = ?", (trade_id,)
    ).fetchone()
    return row


def title(trade: sqlite3.Row) -> str:
    return (
        f"PT {trade['name']} ({chain_name(trade['chain_id'])}), долг {trade['debt_symbol']} "
        f"в {PROTOCOL_NAMES[trade['protocol']]}, плечо {trade['leverage']}"
    )


def last_mark(connection: sqlite3.Connection, trade_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM pt_marks WHERE trade_id = ? AND value_usd IS NOT NULL "
        "ORDER BY observed_at_ms DESC LIMIT 1",
        (trade_id,),
    ).fetchone()
    return row


def paper_value(connection: sqlite3.Connection, trade: sqlite3.Row) -> Decimal | None:
    """Результат по последней переоценке, без издержек выхода."""
    mark = last_mark(connection, trade["id"])
    if mark is None:
        return None
    return (
        Decimal(mark["value_usd"])
        - Decimal(mark["debt_usd"])
        - Decimal(trade["capital_usd"])
        - Decimal(trade["gas_usd"])
    )


def open_line(connection: sqlite3.Connection, trade: sqlite3.Row) -> str:
    value = paper_value(connection, trade)
    mark = last_mark(connection, trade["id"])
    now = "❔ переоценки ещё нет"
    if value is not None and mark is not None:
        now = (
            f"{outcome(value)} сейчас {money(value)} USD · запас прочности HF "
            f"{number(Decimal(mark['hf']), 2)}"
        )
    return f"🔹 #{trade['id']} {title(trade)}\n   с {short_time(trade['entry_ms'])} · {now}"


def account_lines(connection: sqlite3.Connection) -> list[str]:
    trades = connection.execute("SELECT * FROM pt_trades ORDER BY id").fetchall()
    closed = [t for t in trades if t["state"] == "closed"]
    held = [t for t in trades if t["state"] == "open"]
    lines = ["🔒 PT с плечом (модуль B)", f"🏁 закрытых сделок: {len(closed)}"]
    if closed:
        results = [Decimal(t["pnl_usd"]) for t in closed]
        wins = sum(r > 0 for r in results)
        net = sum(results, Decimal(0))
        lines.append(f"{outcome(net)} чистыми {money(net)} USD, в плюс {wins}")
        lines += [
            f"{outcome(Decimal(t['pnl_usd']))} #{t['id']} {t['name']}: "
            f"{money(Decimal(t['pnl_usd']))} ({t['reason']})"
            for t in closed[-LISTED:]
        ]
    lines.append(f"📂 открытых позиций: {len(held)}")
    lines += [open_line(connection, t) for t in held[:LISTED]]
    pending = [f"#{t['id']} {t['name']}" for t in trades if t["state"] == "pending"]
    if pending:
        lines.append("⏳ ждут входа: " + ", ".join(pending[:LISTED]))
    lines.append("🔎 разбор: /pt НОМЕР")
    return lines


def entry_line(trade: sqlite3.Row) -> str:
    return (
        f"🚪 Вход {short_time(trade['entry_ms'])}: {number(Decimal(trade['pt_amount']), 2)} PT при "
        f"доходности {percent(Decimal(trade['entry_implied_apy']), 2)}, занято "
        f"{number(Decimal(trade['debt_tokens']), 2)} {trade['debt_symbol']}, "
        f"погашение {date(trade['expiry_ms'])}"
    )


def opened_text(trade: sqlite3.Row) -> str:
    return "\n".join(
        [
            f"🆕 Виртуально открыта PT-сделка #{trade['id']}",
            title(trade),
            "",
            entry_line(trade),
            f"💵 Свои деньги: {number(Decimal(trade['capital_usd']), 0)} USD",
            f"📅 Ожидаем {percent(Decimal(trade['forecast_net_apr']))} годовых "
            f"(без долга было бы {percent(Decimal(trade['forecast_unlevered']))})",
            "",
            "ℹ️ Делать ничего не нужно: это проверка на бумаге.",
            f"🔎 Подробно: /pt {trade['id']}",
        ]
    )


def closed_text(trade: sqlite3.Row) -> str:
    pnl = Decimal(trade["pnl_usd"])
    held = Decimal(trade["exit_ms"] - trade["entry_ms"]) / 86_400_000
    lines = [
        f"🏁 Виртуально закрыта PT-сделка #{trade['id']}",
        title(trade),
        "",
        f"{outcome(pnl)} Итог {money(pnl)} USD за {number(held, 1)} дн.",
        f"❓ Причина: {trade['reason']}",
    ]
    if held >= 1:
        apr = pnl / Decimal(trade["capital_usd"]) * 365 / held
        lines.append(
            f"📅 Это {percent(apr)} годовых; ожидали {percent(Decimal(trade['forecast_net_apr']))}"
        )
    lines.append(f"🔎 Подробно: /pt {trade['id']}")
    return "\n".join(lines)


def interest_line(connection: sqlite3.Connection, trade: sqlite3.Row) -> str:
    rows = connection.execute(
        "SELECT borrow_apy, interest_tokens FROM pt_marks WHERE trade_id = ?", (trade["id"],)
    ).fetchall()
    rates = [Decimal(r["borrow_apy"]) for r in rows if r["borrow_apy"] is not None]
    total = debt_total(connection, trade) - Decimal(trade["debt_tokens"])
    span = f", ставка {percent(min(rates), 2)}–{percent(max(rates), 2)}" if rates else ""
    return (
        f"💸 Проценты по долгу: {number(total, 4)} {trade['debt_symbol']}, отметок "
        f"{len(rows)}{span}"
    )


def trade_text(connection: sqlite3.Connection, trade_id: int, *, full: bool = False) -> str:
    trade = get_trade(connection, trade_id)
    if trade is None:
        return f"PT-сделки #{trade_id} нет."
    lines = [
        f"🧾 PT-сделка #{trade_id} · {title(trade)} · {STATE_NAMES[trade['state']]}",
        f"📡 Сигнал {format_warsaw(from_ms(trade['signal_ms']))}: прогноз "
        f"{percent(Decimal(trade['forecast_net_apr']))} годовых, без плеча "
        f"{percent(Decimal(trade['forecast_unlevered']))}",
    ]
    if trade["state"] in ("pending", "cancelled"):
        if trade["reason"]:
            lines.append(f"Причина отмены: {trade['reason']}")
        return "\n".join(lines)
    lines.append(entry_line(trade))
    lines.append(
        f"Цены на входе: расчётный актив {number(Decimal(trade['entry_asset_usd']), 4)} USD, "
        f"{trade['debt_symbol']} {number(Decimal(trade['entry_debt_usd']), 4)} USD"
    )
    lines.append(interest_line(connection, trade))
    if trade["state"] == "open":
        value = paper_value(connection, trade)
        mark = last_mark(connection, trade_id)
        if value is not None and mark is not None:
            lines += [
                f"📈 Переоценка {short_time(mark['observed_at_ms'])}: залог "
                f"{number(Decimal(mark['value_usd']), 2)} USD, долг "
                f"{number(Decimal(mark['debt_usd']), 2)} USD, HF {number(Decimal(mark['hf']), 2)}",
                f"{outcome(value)} Если оценить по рынку: {money(value)} USD (без издержек выхода)",
            ]
        lines.append(f"⛽ Газ пока: {number(Decimal(trade['gas_usd']), 2)} USD")
    else:
        lines += [
            f"🏁 Выход {short_time(trade['exit_ms'])}: {trade['reason']}; 1 PT за "
            f"{number(Decimal(trade['exit_pt_price']), 4)} расчётного актива",
            f"{outcome(Decimal(trade['pnl_usd']))} Получено "
            f"{number(Decimal(trade['proceeds_usd']), 2)} − долг "
            f"{number(Decimal(trade['repaid_usd']), 2)} − капитал "
            f"{number(Decimal(trade['capital_usd']), 0)} − газ "
            f"{number(Decimal(trade['gas_usd']), 2)} = {money(Decimal(trade['pnl_usd']))} USD",
        ]
        check = connection.execute(CHECK_SQL, {"id": trade_id}).fetchone()
        lines.append(f"Проверка SQL: итог {check['pnl']:.6f}, долг {check['repaid']:.6f}")
    if full:
        lines.append("Отметки (время, доходность PT, ставка займа, проценты, залог, долг, HF):")
        for r in connection.execute(
            "SELECT * FROM pt_marks WHERE trade_id = ? ORDER BY observed_at_ms", (trade_id,)
        ):
            lines.append(
                f"  {short_time(r['observed_at_ms'])} {r['implied_apy']} {r['borrow_apy']} "
                f"{r['interest_tokens']} {r['value_usd']} {r['debt_usd']} {r['hf']}"
            )
    return "\n".join(lines)
