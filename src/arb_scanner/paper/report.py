"""Тексты о виртуальном счёте для бота и команды paper. Все суммы складываются из строк базы."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from arb_scanner.core.clock import WARSAW, format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.paper.engine import LEGS, SIDES, entry_prices, price_pnl
from arb_scanner.paper.signals import latest_quotes

VENUE_NAMES = {"hyperliquid": "Hyperliquid", "lighter": "Lighter", "extended": "Extended"}
LEG_NAMES = {"short": "шорт", "long": "лонг"}
STATE_NAMES = {
    "pending": "ждёт входа",
    "open": "открыта",
    "closing": "ждёт выхода",
    "closed": "закрыта",
    "cancelled": "отменена",
}
# Причины выхода простыми словами.
REASON_NOTES = {
    "риск ликвидации": "цена ушла так, что бирже осталось немного до принудительного закрытия",
    "ликвидация": "биржа принудительно закрыла позицию",
    "разворот знака": "ставки поменялись местами: теперь платили бы мы",
    "спред ниже порога": "разница ставок стала слишком маленькой",
    "переход в другую пару": "нашлась пара выгоднее",
}
LISTED_OPEN = 8
LISTED_CLOSED = 5
LAST_PAYMENTS = 6

# Независимая проверка итога: считает сам SQLite, а не код расчёта.
CHECK_SQL = """SELECT
  (SELECT total(amount_usd) FROM paper_funding WHERE trade_id = :id) AS funding,
  total(pnl_usd) AS price, total(fee_usd) AS fees,
  total(slippage_usd) AS slippage, total(penalty_usd) AS penalty
FROM paper_fills WHERE trade_id = :id"""


@dataclass(frozen=True)
class Result:
    funding: Decimal
    price: Decimal
    fees: Decimal
    slippage: Decimal
    penalty: Decimal
    short_payments: int
    long_payments: int

    @property
    def payments(self) -> str:
        """Ставки по ногам приходят не одновременно, поэтому счёт раздельный."""
        return f"выплаты: шорт {self.short_payments}, лонг {self.long_payments}"

    @property
    def net(self) -> Decimal:
        return self.funding + self.price - self.fees - self.slippage - self.penalty


def result(connection: sqlite3.Connection, trade_id: int) -> Result:
    funding = Decimal(0)
    count = {"short": 0, "long": 0}
    for row in connection.execute(
        "SELECT leg, amount_usd FROM paper_funding WHERE trade_id = ?", (trade_id,)
    ):
        count[row[0]] += 1
        funding += Decimal(row[1])
    price = fees = slippage = penalty = Decimal(0)
    for row in connection.execute(
        "SELECT pnl_usd, fee_usd, slippage_usd, penalty_usd FROM paper_fills WHERE trade_id = ?",
        (trade_id,),
    ):
        price += Decimal(row[0])
        fees += Decimal(row[1])
        slippage += Decimal(row[2])
        penalty += Decimal(row[3])
    return Result(funding, price, fees, slippage, penalty, count["short"], count["long"])


def number(value: Decimal, places: int) -> str:
    return f"{value:.{places}f}".replace(".", ",")


def money(value: Decimal, places: int = 2) -> str:
    text = number(value, places)
    if text.lstrip("-").strip("0,") == "":
        return text.lstrip("-")
    return text if text.startswith("-") else "+" + text


def percent(value: Decimal, places: int = 1) -> str:
    return number(value * 100, places) + "%"


def short_time(ms: int) -> str:
    return from_ms(ms).astimezone(WARSAW).strftime("%d.%m %H:%M")


def direction(trade: sqlite3.Row) -> str:
    short, long = VENUE_NAMES[trade["short_venue"]], VENUE_NAMES[trade["long_venue"]]
    return f"📉 Шорт {short} / 📈 лонг {long}"


def outcome(value: Decimal) -> str:
    """Значок результата: прибыль, убыток или ноль."""
    if value > 0:
        return "✅"
    return "❌" if value < 0 else "➖"


def explained(reason: str) -> str:
    note = REASON_NOTES.get(reason)
    return reason if note is None else f"{reason} ({note})"


def get_trade(connection: sqlite3.Connection, trade_id: int) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM paper_trades WHERE id = ?", (trade_id,)
    ).fetchone()
    return row


def close_estimate(
    connection: sqlite3.Connection, config: Config, trade: sqlite3.Row, now_ms: int
) -> Decimal | None:
    """Итог, если закрыть по последним mark и стаканам. None: свежих данных нет."""
    interval_ms = config.collection.interval_s * 1000
    quotes = latest_quotes(connection, now_ms, interval_ms)
    entries = entry_prices(connection, trade["id"])
    notional = Decimal(trade["notional_usd"])
    size = format(config.paper_size_usd, "f")
    total = result(connection, trade["id"]).net
    for leg in LEGS:
        venue, symbol = trade[f"{leg}_venue"], trade[f"{leg}_symbol"]
        quote = quotes.get((venue, symbol))
        book = connection.execute(
            "SELECT json_extract(slippage, ?) FROM book_snapshots WHERE venue = ? AND symbol = ? "
            "AND slot_ms >= ? AND observed_at_ms <= ? ORDER BY slot_ms DESC LIMIT 1",
            (f'$."{size}".{SIDES[leg, "close"]}', venue, symbol, now_ms - 3 * interval_ms, now_ms),
        ).fetchone()
        if quote is None or quote.mark_px is None or book is None or book[0] is None:
            return None
        total += price_pnl(leg, entries[leg], quote.mark_px, notional)
        total -= (config.fees[venue].taker + Decimal(book[0])) * notional
    return total


def position_lines(
    connection: sqlite3.Connection, config: Config, trade: sqlite3.Row, now_ms: int
) -> list[str]:
    totals = result(connection, trade["id"])
    estimate = close_estimate(connection, config, trade, now_ms)
    lines = [
        f"🔹 #{trade['id']} {trade['coin']} · с {short_time(trade['entry_ms'])}",
        direction(trade),
        f"💸 ставки принесли {money(totals.funding)} USD ({totals.payments})",
        f"🧾 расходы на вход {money(-(totals.fees + totals.slippage))} USD",
        "❔ если закрыть сейчас: нет свежих данных"
        if estimate is None
        else f"{outcome(estimate)} если закрыть сейчас: {money(estimate)} USD",
    ]
    if trade["state"] == "closing":
        lines.append(f"⏳ ждёт выхода: {explained(trade['reason'])}")
    return lines


def account_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    now_ms = to_ms(now)
    trades = connection.execute("SELECT * FROM paper_trades ORDER BY id").fetchall()
    size = number(config.paper_size_usd, 0)
    lines = [
        f"💼 Виртуальный счёт · {format_warsaw(now)}",
        "Это проверка на бумаге: настоящих денег и ордеров нет.",
        f"Сделка по фандингу это две ноги по {size} USD на разных биржах.",
        "",
    ]
    closed = [t for t in trades if t["state"] == "closed"]
    complete = [t for t in closed if t["funding_complete"]]
    totals = [result(connection, t["id"]) for t in complete]
    zero = Decimal(0)
    lines.append(f"🏁 Закрытых сделок: {len(complete)}")
    if totals:
        wins = sum(r.net > 0 for r in totals)
        net = sum((r.net for r in totals), zero)
        lines += [
            f"{outcome(net)} чистыми {money(net)} USD, в плюс {wins} из {len(totals)}",
            f"💸 ставки {money(sum((r.funding for r in totals), zero))} · "
            f"📈 разница цен {money(sum((r.price for r in totals), zero))}",
            f"🧾 комиссии и проскальзывание "
            f"{money(-sum((r.fees + r.slippage for r in totals), zero))} · "
            f"💥 ликвидации {money(-sum((r.penalty for r in totals), zero))}",
        ]
        for trade in complete[-LISTED_CLOSED:]:
            net = result(connection, trade["id"]).net
            lines.append(
                f"{outcome(net)} #{trade['id']} {trade['coin']}: {money(net)} ({trade['reason']})"
            )
    if len(closed) > len(complete):
        waiting = len(closed) - len(complete)
        lines.append(f"⏳ Ждут ставок по последним часам (не в итогах): {waiting}")

    held = [t for t in trades if t["state"] in ("open", "closing")]
    lines += ["", f"📂 Открытых позиций: {len(held)}"]
    for trade in held[:LISTED_OPEN]:
        lines += ["", *position_lines(connection, config, trade, now_ms)]
    if len(held) > LISTED_OPEN:
        lines.append(f"… и ещё {len(held) - LISTED_OPEN}")
    pending = [f"#{t['id']} {t['coin']}" for t in trades if t["state"] == "pending"]
    if pending:
        lines += ["", "⏳ Ждут исполнения: " + ", ".join(pending[:LISTED_OPEN])]
    if held:
        lines += [
            "",
            "ℹ️ «Если закрыть сейчас» уже включает расходы на выход, поэтому новые позиции "
            "обычно в минусе.",
        ]
    lines += ["", "🔎 Разбор одной сделки: /paper НОМЕР"]
    return "\n".join(lines)


def trade_text(
    connection: sqlite3.Connection, config: Config, trade_id: int, *, full: bool = False
) -> str:
    """full: все выплаты и проверка итога запросом, для команды в терминале."""
    trade = get_trade(connection, trade_id)
    if trade is None:
        return f"Сделки #{trade_id} нет."
    hold = percent(Decimal(trade["signal_hold_share"]), 0)
    lines = [
        f"🧾 Сделка #{trade_id} · {trade['coin']} · {STATE_NAMES[trade['state']]}",
        direction(trade),
        f"Рынки {trade['short_symbol']} / {trade['long_symbol']}, по "
        f"{number(Decimal(trade['notional_usd']), 0)} USD на ногу",
        "",
        f"📡 Сигнал {format_warsaw(from_ms(trade['signal_slot_ms']))}",
        f"Разница ставок за 7 дней в среднем {percent(Decimal(trade['signal_spread']) * 8760)} "
        f"годовых, в нашу сторону {hold} времени",
        f"Прогноз чистыми {percent(Decimal(trade['forecast_net_apr']))} годовых на ногу",
    ]
    if trade["reason"]:
        lines.append(f"❓ Причина: {explained(trade['reason'])}")

    fills = connection.execute(
        "SELECT * FROM paper_fills WHERE trade_id = ? ORDER BY action DESC, leg DESC", (trade_id,)
    ).fetchall()
    if fills:
        lines += ["", "🚪 Вход и выход"]
    for fill in fills:
        action = "вход" if fill["action"] == "open" else "выход"
        line = (
            f"{action} {LEG_NAMES[fill['leg']]} {short_time(fill['observed_at_ms'])} "
            f"по {fill['price']}: комиссия {number(Decimal(fill['fee_usd']), 4)}, "
            f"проскальзывание {number(Decimal(fill['slippage_usd']), 4)}"
        )
        if fill["action"] == "close":
            line += f", цена {money(Decimal(fill['pnl_usd']), 4)}"
            if Decimal(fill["penalty_usd"]):
                line += f", ликвидация -{number(Decimal(fill['penalty_usd']), 4)}"
        lines.append(line)

    payments = connection.execute(
        "SELECT * FROM paper_funding WHERE trade_id = ? ORDER BY hour_ms, leg DESC", (trade_id,)
    ).fetchall()
    lines += ["", "💸 Плата по ставкам (фандинг)"]
    for leg in LEGS:
        amounts = [Decimal(p["amount_usd"]) for p in payments if p["leg"] == leg]
        lines.append(
            f"выплаты, {LEG_NAMES[leg]}: {len(amounts)} шт., "
            f"{money(sum(amounts, Decimal(0)), 4)} USD"
        )
    shown = payments if full else payments[-LAST_PAYMENTS:]
    if shown:
        lines.append("все выплаты:" if full else "последние выплаты:")
        lines += [
            f"  {short_time(p['hour_ms'])} {LEG_NAMES[p['leg']]} ставка "
            f"{number(Decimal(p['rate_1h']) * 100, 5)}% за час: "
            f"{money(Decimal(p['amount_usd']), 4)}"
            for p in shown
        ]

    totals = result(connection, trade_id)
    label = "Итог" if trade["state"] == "closed" else "Пока без выхода"
    lines += [
        "",
        f"{outcome(totals.net)} {label}: фандинг {money(totals.funding, 4)}, цена "
        f"{money(totals.price, 4)}, комиссии {money(-totals.fees, 4)}, проскальзывание "
        f"{money(-totals.slippage, 4)}, ликвидация {money(-totals.penalty, 4)} = "
        f"{money(totals.net, 4)} USD",
    ]
    if full:
        row = connection.execute(CHECK_SQL, {"id": trade_id}).fetchone()
        net = row["funding"] + row["price"] - row["fees"] - row["slippage"] - row["penalty"]
        lines += [
            "",
            f"Проверка запросом (:id = {trade_id}):",
            CHECK_SQL,
            f"фандинг {row['funding']:.4f}, цена {row['price']:.4f}, комиссии {row['fees']:.4f}, "
            f"проскальзывание {row['slippage']:.4f}, ликвидация {row['penalty']:.4f}, "
            f"итог {net:.4f}",
        ]
    return "\n".join(lines)


def opened_text(connection: sqlite3.Connection, trade: sqlite3.Row) -> str:
    totals = result(connection, trade["id"])
    return "\n".join(
        [
            f"🆕 Виртуальная сделка #{trade['id']} открыта · {trade['coin']}",
            direction(trade),
            "",
            f"🕒 Вход {format_warsaw(from_ms(trade['entry_ms']))}",
            f"🧾 Расходы на вход {money(-(totals.fees + totals.slippage))} USD: сначала их нужно "
            "окупить",
            f"📅 Ожидаем чистыми {percent(Decimal(trade['forecast_net_apr']))} годовых на ногу",
            "",
            "ℹ️ Делать ничего не нужно: это проверка на бумаге.",
            f"🔎 Подробно: /paper {trade['id']}",
        ]
    )


def closed_text(connection: sqlite3.Connection, trade: sqlite3.Row) -> str:
    totals = result(connection, trade["id"])
    hours = number(Decimal(trade["exit_ms"] - trade["entry_ms"]) / 3_600_000, 1)
    return "\n".join(
        [
            f"🏁 Виртуальная сделка #{trade['id']} закрыта · {trade['coin']}",
            direction(trade),
            "",
            f"{outcome(totals.net)} Итого: {money(totals.net)} USD",
            f"💸 ставки {money(totals.funding)}",
            f"📈 разница цен {money(totals.price)}",
            f"🧾 комиссии и проскальзывание {money(-(totals.fees + totals.slippage))}",
            f"💥 ликвидация {money(-totals.penalty)}",
            "",
            f"❓ Причина выхода: {explained(trade['reason'])}",
            f"⏱ Держали {hours} ч, {totals.payments}",
            f"🔎 Подробно: /paper {trade['id']}",
        ]
    )
