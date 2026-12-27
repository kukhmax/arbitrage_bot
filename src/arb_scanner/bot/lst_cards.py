"""Карточки дисконтов LST и ответ /lst. Без сети: числа из расчёта раздела 5.3.

Главное число это чистыми за сделку: такие случаи редки, годовая цифра условна.
"""

import sqlite3
from datetime import datetime
from decimal import Decimal

from arb_scanner.bot.cards import age
from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.lst.report import ROUTE_NAMES, wait_text
from arb_scanner.lst.signals import load
from arb_scanner.paper.report import money, number, percent
from arb_scanner.strategies.lst_discount import Assessment

NO_DATA = "Дисконты LST ещё не посчитаны: они появляются после первого цикла сбора. /health"
MESSAGE_CHARS = 3900


def signed(value: Decimal | None, places: int = 2) -> str:
    return "нет данных" if value is None else money(value * 100, places) + "%"


def seconds(days: Decimal) -> int:
    return int(days * 86_400)


def waiting(item: Assessment) -> str:
    i = item.inputs
    if i.route is None:
        return i.note or "погасить сейчас нельзя"
    name = ROUTE_NAMES[i.route]
    if i.wait_days is None:
        return f"{name}, срок неизвестен"
    return f"{name}, {wait_text(seconds(i.wait_days))}"


def price_line(item: Assessment) -> str:
    i = item.inputs
    if item.discount is None or i.fair is None or i.price is None:
        return "Дисконт: нет данных"
    return (
        f"Дисконт {percent(item.discount, 2)}: курс {number(i.fair, 6)} {i.base}, покупка "
        f"{number(i.price, 6)} ({i.venue}, {number(i.size_base, 4)} {i.base})"
    )


def card(item: Assessment, config: Config, now_ms: int) -> str:
    i = item.inputs
    kinds = " и ".join(
        "по порогу" if s == "порог" else "по отклонению от нормы" for s in item.signals
    )
    head = f"LST · {i.name} · " + (f"сигнал {kinds}" if kinds else "не сигнал")
    if item.signals:
        head += " · НУЖНА РУЧНАЯ ПРОВЕРКА"
    lines = [
        head,
        f"Чистыми за сделку: {signed(item.net)} (порог {percent(config.lst.min_net, 2)})",
        price_line(item),
    ]
    fee = "" if i.fee is None else f", комиссия {percent(i.fee, 2)}"
    lines.append(f"Погашение: {waiting(item)}{fee}")
    if i.wait_days is not None and i.wait_days > 0 and item.net is not None:
        apr = "" if item.apr is None else f"Годовых при таком сроке: {percent(item.apr)}; "
        lines.append(f"{apr}с шортом {i.base} на ожидание: {signed(item.hedged)}")
    if item.stress_wait_days is not None and item.stress_wait_days > 0:
        apr = "" if item.stress_apr is None else f", годовых {percent(item.stress_apr)}"
        times = number(config.lst.stress_wait_multiplier, 0)
        longer = f"ждать в {times} раза дольше ({wait_text(seconds(item.stress_wait_days))})"
        if i.route == "reserve":  # кризис: резерва нет, остаётся вывод стейк-счётом
            longer = f"резерв опустеет и {longer}"
        lines.append(
            f"Если {longer}: чистыми {signed(item.stress_net)}{apr}, "
            f"с шортом {signed(item.stress_hedged)}"
        )
    if item.z is not None:
        lines.append(
            f"Отклонение от нормы за {config.lst.zscore_window_days} дн.: {money(item.z, 1)}σ"
        )
    else:
        lines.append(f"Нормы ещё нет: история {i.history_days} из {config.lst.zscore_min_days} дн.")
    if item.flags:
        lines.append("Проверить: " + "; ".join(item.flags))
    if item.reasons:
        lines.append("Не сигнал: " + "; ".join(item.reasons))
    lines.append(f"Данные {age(now_ms, i.data_ms)}")
    return "\n".join(lines)


def short_line(item: Assessment) -> str:
    i = item.inputs
    found = "нет данных" if item.discount is None else percent(item.discount, 2)
    text = f"• {i.name}: дисконт {found}"
    if item.net is not None:
        text += f", чистыми {signed(item.net)}"
    text += f" — {waiting(item)}"
    if (
        item.apr is not None and item.net is not None and item.net > 0
    ):  # убыток в год не пересчитываем
        text += f" ({percent(item.apr)} годовых)"
    if i.route is not None and item.reasons and item.net is None:
        text += f". {item.reasons[0]}"
    flags = [flag for flag in item.flags if not item.signals]
    if flags:
        text += ". Проверить: " + "; ".join(flags)
    return text


def lst_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    computed, items = load(connection)
    if computed is None:
        return NO_DATA
    if not items:
        return f"Свежих данных по LST нет, расчёт {format_warsaw(from_ms(computed))}. /health"
    now_ms = to_ms(now)
    head = (
        f"Дисконты LST · размер {number(config.paper_size_usd, 0)} USD · порог чистыми "
        f"{percent(config.lst.min_net, 2)}"
    )
    if now_ms - computed > 2 * config.collection.interval_s * 1000:
        head += f"\nРасчёт старый: {format_warsaw(from_ms(computed))}. /health"
    signals = [item for item in items if item.signals]
    if not signals:
        head += "\nСигналов нет."
    parts = [head, *(card(item, config, now_ms) for item in signals)]
    lines = [short_line(item) for item in items if not item.signals]
    if lines:
        parts.append("\n".join(lines))
    history = max(item.inputs.history_days for item in items)
    tail = f"Данные {age(now_ms, min(item.inputs.data_ms for item in items))}."
    if history < config.lst.zscore_min_days:
        tail = (
            f"Отклонение от нормы считается с {config.lst.zscore_min_days} суток истории, "
            f"сейчас {history}. {tail}"
        )
    parts.append(tail)
    text = ""
    for part in parts:  # сколько частей влезает в одно сообщение Telegram
        if text and len(text) + len(part) + 2 > MESSAGE_CHARS:
            break
        text = f"{text}\n\n{part}" if text else part
    return text
