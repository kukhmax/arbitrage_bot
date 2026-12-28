"""Тексты о виртуальных LST-сделках для бота и команды lst. Все суммы из строк базы."""

import sqlite3
from decimal import Decimal

from arb_scanner.core.clock import format_warsaw, from_ms
from arb_scanner.lst import BY_KEY
from arb_scanner.paper.report import money, number, outcome, percent, short_time

ROUTE_NAMES = {
    "queue": "очередь вывода Lido",
    "burn": "burn в контракте Rocket Pool",
    "reserve": "из резерва стейк-пула",
    "stake": "вывод стейк-счётом",
    "delayed": "отложенный вывод Marinade",
}
STATE_NAMES = {
    "pending": "ждёт входа",
    "open": "открыта",
    "closed": "закрыта",
    "cancelled": "отменена",
}
LISTED = 6

# Независимая проверка итога: считает сам SQLite, а не код расчёта.
CHECK_SQL = """SELECT
  CAST(received AS REAL) * min(CAST(fair_entry AS REAL), CAST(fair_exit AS REAL))
    * (1 - CAST(fee AS REAL)) - CAST(size_base AS REAL) - CAST(gas_base AS REAL) AS pnl
FROM lst_trades WHERE id = ?"""


def wait_text(seconds: int) -> str:
    if seconds <= 0:
        return "сразу"
    if seconds < 36 * 3600:
        return f"{number(Decimal(seconds) / 3600, 0)} ч"
    return f"{number(Decimal(seconds) / 86_400, 1)} дн."


def get_trade(connection: sqlite3.Connection, trade_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM lst_trades WHERE id = ?", (trade_id,)
    ).fetchone()
    return row


def title(trade: sqlite3.Row) -> str:
    return f"LST {BY_KEY[trade['token']].name}"


def account_lines(connection: sqlite3.Connection) -> list[str]:
    trades = connection.execute("SELECT * FROM lst_trades ORDER BY id").fetchall()
    closed = [t for t in trades if t["state"] == "closed"]
    held = [t for t in trades if t["state"] == "open"]
    lines = ["💧 Дисконты LST (модуль C)", f"🏁 закрытых сделок: {len(closed)}"]
    if closed:
        plain = sum((Decimal(t["pnl_usd"]) for t in closed), Decimal(0))
        hedged = [Decimal(t["pnl_hedged_usd"]) for t in closed if t["pnl_hedged_usd"]]
        lines.append(f"{outcome(plain)} чистыми {money(plain)} USD без хеджа")
        if hedged:
            lines.append(
                f"🛡 с хеджем {money(sum(hedged, Decimal(0)))} USD ({len(hedged)} из {len(closed)})"
            )
        lines += [
            f"{outcome(Decimal(t['pnl_usd']))} #{t['id']} {title(t)}: "
            f"{money(Decimal(t['pnl_usd']))} ({t['reason']})"
            for t in closed[-LISTED:]
        ]
    lines.append(f"📂 открытых позиций: {len(held)}")
    lines += [
        f"🔹 #{t['id']} {title(t)}: с {short_time(t['entry_ms'])}, "
        f"получим около {short_time(t['due_ms'])}"
        for t in held[:LISTED]
    ]
    pending = [f"#{t['id']} {title(t)}" for t in trades if t["state"] == "pending"]
    if pending:
        lines.append("⏳ ждут входа: " + ", ".join(pending[:LISTED]))
    lines.append("🔎 разбор: /lst НОМЕР")
    return lines


def entry_line(trade: sqlite3.Row) -> str:
    base = BY_KEY[trade["token"]].base
    size, received = Decimal(trade["size_base"]), Decimal(trade["received"])
    return (
        f"🚪 Вход {short_time(trade['entry_ms'])}: {number(size, 4)} {base} → "
        f"{number(received, 4)} токенов по {number(size / received, 6)} при курсе "
        f"{number(Decimal(trade['fair_entry']), 6)}; {ROUTE_NAMES[trade['route']]}, "
        f"{'получаем сразу' if trade['wait_s'] <= 0 else 'ждать ' + wait_text(trade['wait_s'])}"
    )


def opened_text(trade: sqlite3.Row) -> str:
    return "\n".join(
        [
            f"🆕 Виртуально открыта сделка #{trade['id']}: {title(trade)}",
            "",
            entry_line(trade),
            f"📅 Прогноз чистыми {percent(Decimal(trade['forecast_net']), 2)} за сделку",
            "⚠️ Нужна ручная проверка: большой дисконт может означать взлом, слэшинг или паузу",
            f"🔎 Подробно: /lst {trade['id']}",
        ]
    )


def result_lines(trade: sqlite3.Row) -> list[str]:
    base = BY_KEY[trade["token"]].base
    pnl = Decimal(trade["pnl_base"])
    lines = [
        f"💰 Получено {number(Decimal(trade['proceeds_base']), 6)} − вложено "
        f"{number(Decimal(trade['size_base']), 6)} − газ {number(Decimal(trade['gas_base']), 6)} "
        f"= {money(pnl, 6)} {base} ({percent(pnl / Decimal(trade['size_base']), 2)})",
        f"💵 В долларах без хеджа {money(Decimal(trade['pnl_usd']))} USD: цена {base} "
        f"{number(Decimal(trade['price_usd_entry']), 2)} → "
        f"{number(Decimal(trade['price_usd_exit']), 2)}",
    ]
    if trade["wait_s"] > 0:
        if trade["pnl_hedged_usd"] is None:
            lines.append("🛡 С хеджем: не посчитано, не хватает выплат или стакана")
        else:
            lines.append(
                f"🛡 С шортом {base}: {money(Decimal(trade['pnl_hedged_usd']))} USD "
                f"(выплаты {money(Decimal(trade['funding_base']), 6)} {base})"
            )
    return lines


def closed_text(trade: sqlite3.Row) -> str:
    return "\n".join(
        [
            f"🏁 Виртуально закрыта сделка #{trade['id']}: {title(trade)}",
            "",
            f"{outcome(Decimal(trade['pnl_usd']))} Итог: {trade['reason']}",
            *result_lines(trade),
            f"📅 Прогноз был {percent(Decimal(trade['forecast_net']), 2)}",
        ]
    )


def trade_text(connection: sqlite3.Connection, trade_id: int) -> str:
    trade = get_trade(connection, trade_id)
    if trade is None:
        return f"LST-сделки #{trade_id} нет."
    lines = [
        f"🧾 LST-сделка #{trade_id} · {title(trade)} · {STATE_NAMES[trade['state']]}",
        f"📡 Сигнал {format_warsaw(from_ms(trade['signal_ms']))}: прогноз "
        f"{percent(Decimal(trade['forecast_net']), 2)}",
    ]
    if trade["state"] in ("pending", "cancelled"):
        if trade["reason"]:
            lines.append(f"Причина отмены: {trade['reason']}")
        return "\n".join(lines)
    lines.append(entry_line(trade))
    lines.append(
        f"🧾 Комиссия погашения {percent(Decimal(trade['fee']), 2)}, газ "
        f"{number(Decimal(trade['gas_base']), 6)}"
    )
    if trade["state"] == "open":
        lines.append(f"⏳ Ждём до {format_warsaw(from_ms(trade['due_ms']))}")
    else:
        lines += [
            f"🏁 Выход {short_time(trade['exit_ms'])}: {trade['reason']}",
            *result_lines(trade),
        ]
        check = connection.execute(CHECK_SQL, (trade_id,)).fetchone()
        lines.append(f"Проверка SQL: итог в базовой монете {check['pnl']:.6f}")
    return "\n".join(lines)
