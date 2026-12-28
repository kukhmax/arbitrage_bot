"""Карточки сигналов и ответы /top и /funding. Без сети; числа из формул раздела 5.1."""

import sqlite3
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config
from arb_scanner.paper.report import VENUE_NAMES, money, number, percent
from arb_scanner.paper.signals import Leg, Signal, best_by_coin, latest_quotes, load, net_apr
from arb_scanner.strategies import funding as f

ROOM_WARNING = Decimal("0.10")  # запас сверх порога выхода меньше этого: предупредить
MISMATCH_WARNING = Decimal("0.005")
MAX_CARDS = 5
TOP_LINES = 8
NO_DATA = "⏳ Сигналы ещё не посчитаны: сборщик считает их раз в 5 минут. Состояние: /health"


def plural(value: int, one: str, few: str, many: str) -> str:
    if value % 10 == 1 and value % 100 != 11:
        return one
    if value % 10 in (2, 3, 4) and value % 100 not in (12, 13, 14):
        return few
    return many


def age(now_ms: int, data_ms: int) -> str:
    seconds = max(0, (now_ms - data_ms) // 1000)
    if seconds < 120:
        return f"{seconds} {plural(seconds, 'секунду', 'секунды', 'секунд')} назад"
    minutes = seconds // 60
    return f"{minutes} {plural(minutes, 'минуту', 'минуты', 'минут')} назад"


def annual(spread: Decimal, places: int = 0) -> str:
    return percent(f.gross_apr(spread), places)


def payback(spread: Decimal, cost: Decimal) -> str:
    hours = f.breakeven_hours(spread, cost)
    if hours is None:
        return "никогда"
    if hours < 24:
        return f"{number(hours, 1)} ч"
    return f"{number(hours / 24, 1)} дня"


def direction(signal: Signal) -> str:
    return f"шорт {VENUE_NAMES[signal.short.venue]} / лонг {VENUE_NAMES[signal.long.venue]}"


def low_volume(leg: Leg, config: Config) -> str | None:
    if leg.volume_24h_usd is None:
        return f"объём на {VENUE_NAMES[leg.venue]} неизвестен"
    if leg.volume_24h_usd < config.alerts.low_volume_usd:
        return f"низкий объём на {VENUE_NAMES[leg.venue]}"
    return None


def risks(signal: Signal, config: Config) -> list[str]:
    found = [text for leg in (signal.short, signal.long) if (text := low_volume(leg, config))]
    if signal.spread_now is None:
        found.append("текущие ставки неизвестны")
    elif signal.spread_now < 0:
        found.append("сейчас спред против позиции")
    minimum = config.funding.min_liq_distance
    if signal.room - minimum < ROOM_WARNING:
        found.append(
            f"до ликвидации {percent(signal.room, 0)} хода цены на "
            f"{VENUE_NAMES[signal.room_venue]} (выход при {percent(minimum, 0)})"
        )
    if signal.mismatch is not None and signal.mismatch >= MISMATCH_WARNING:
        found.append(f"цены бирж расходятся на {percent(signal.mismatch)}")
    if signal.slippage > config.funding.max_slippage_per_fill:
        found.append("проскальзывание выше допустимого")
    return found


def card(signal: Signal, config: Config, now_ms: int) -> str:
    """Поля из постановки (этап 4). «Без плеча»: капитал равен двум номиналам ноги."""
    horizon = Decimal(config.funding.horizon_h)
    days = number(horizon / 24, 0)
    apr = net_apr(signal, config)
    spread_now = "нет данных" if signal.spread_now is None else annual(signal.spread_now)
    net = f.net_return(signal.spread, horizon, signal.cost)
    size = config.paper_size_usd
    found = risks(signal, config)
    lines = [
        f"💱 ФАНДИНГ · устойчивый · {signal.coin}",
        f"📉 Шорт {VENUE_NAMES[signal.short.venue]} / 📈 лонг {VENUE_NAMES[signal.long.venue]}",
        "",
        f"💰 Чистыми за {days} дней: {percent(net, 2)} от номинала ноги "
        f"(≈ {money(net * size)} USD на {number(size, 0)} USD)",
        f"📅 На весь капитал: {percent(f.roc_apr(apr, Decimal(1)))} годовых без плеча",
        f"↔️ Спред: {spread_now} годовых сейчас, {annual(signal.spread)} в среднем за "
        f"{number(Decimal(config.funding.stable_window_h) / 24, 0)} дней",
        f"⏱ Окупаемость: {payback(signal.spread, signal.cost)}"
        + (
            ""
            if signal.hold_share is None
            else f" · спред держался {percent(signal.hold_share, 0)} часов"
        ),
        "⚠️ Риски: " + ", ".join(found) if found else "🛡 Риски: по этим проверкам не найдены",
        f"🕒 Данные: {age(now_ms, signal.data_ms)}",
    ]
    return "\n".join(lines)


def hot_line(signal: Signal, config: Config) -> str:
    line = (
        f"• {signal.coin}: {direction(signal)} · {annual(signal.spread)} годовых, "
        f"окупится за {payback(signal.spread, signal.cost)}"
    )
    marks = [text for leg in (signal.short, signal.long) if (text := low_volume(leg, config))]
    return line + (f" ({', '.join(marks)})" if marks else "")


def hot_text(signals: Sequence[Signal], config: Config) -> str:
    ordered = sorted(signals, key=lambda s: net_apr(s, config), reverse=True)
    lines = [
        "⚡ Быстрый спред: только к сведению, виртуально не торгуется.",
        "Разница ставок вдруг стала большой. Обычно это живёт 1-2 часа, и в бэктесте вход по "
        "такому сигналу был убыточен.",
        "",
        *(hot_line(s, config) for s in ordered[: MAX_CARDS * 2]),
    ]
    if len(ordered) > MAX_CARDS * 2:
        lines.append(f"… и ещё {len(ordered) - MAX_CARDS * 2}")
    return "\n".join(lines)


def held_coins(connection: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in connection.execute(
            "SELECT coin FROM paper_trades WHERE state IN ('pending', 'open', 'closing')"
        )
    }


def top_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    computed, signals = load(connection)
    if computed is None:
        return NO_DATA
    held = held_coins(connection)
    now_ms = to_ms(now)
    best: dict[str, Signal] = {}
    for signal in signals:
        if signal.level != "stable":
            continue
        other = best.get(signal.coin)
        if other is None or (signal.passes, net_apr(signal, config)) > (
            other.passes,
            net_apr(other, config),
        ):
            best[signal.coin] = signal
    stable = sorted(best.values(), key=lambda s: net_apr(s, config), reverse=True)

    lines = [
        "🏆 Лучшие пары по разнице ставок",
        f"Среднее за 7 дней, все проценты годовые · расчёт {age(now_ms, computed)}",
        "",
    ]
    for signal in stable[:TOP_LINES]:
        mark = "✅" if signal.passes else "▫️"
        now_text = "?" if signal.spread_now is None else annual(signal.spread_now)
        share = percent(signal.hold_share or Decimal(0), 0)
        lines += [
            f"{mark} {signal.coin}{' 📌' if signal.coin in held else ''}: {direction(signal)}",
            f"      за 7 дней {annual(signal.spread)}, сейчас {now_text} · чистыми "
            f"{percent(net_apr(signal, config))}, в нашу сторону {share} времени",
        ]
    if not stable:
        lines.append("Нет пар с полным окном в 7 дней.")
    lines += [
        "",
        "✅ проходит порог входа · ▫️ не дотягивает · 📌 есть виртуальная позиция",
    ]

    current = sorted(
        (
            s
            for s in signals
            if s.level == "now" and s.slippage <= config.funding.max_slippage_per_fill
        ),
        key=lambda s: s.spread,
        reverse=True,
    )
    seen: set[str] = set()
    lines.append("")
    lines.append("⚡ Выше всего по текущим ставкам:")
    for signal in current:
        if signal.coin not in seen:
            seen.add(signal.coin)
            lines.append(f"• {signal.coin}: {direction(signal)} · {annual(signal.spread)}")
        if len(seen) == TOP_LINES // 2:
            break
    return "\n".join(lines)


def coin_rates(connection: sqlite3.Connection, config: Config, coin: str, now_ms: int) -> list[str]:
    quotes = latest_quotes(connection, now_ms, config.collection.interval_s * 1000)
    parts = []
    for row in connection.execute(
        "SELECT venue, symbol FROM markets WHERE coin = ? ORDER BY venue, symbol", (coin,)
    ):
        quote = quotes.get((row[0], row[1]))
        if quote is not None and quote.funding_1h is not None:
            parts.append(f"{VENUE_NAMES[row[0]]} {annual(quote.funding_1h, 1)}")
    return parts


def funding_text(
    connection: sqlite3.Connection, config: Config, now: datetime, coin: str | None
) -> str:
    computed, signals = load(connection)
    if computed is None:
        return NO_DATA
    now_ms = to_ms(now)
    if coin is None:
        passing = sorted(
            best_by_coin(signals, "stable", config).values(),
            key=lambda s: net_apr(s, config),
            reverse=True,
        )
        if not passing:
            return (
                "💤 Сейчас ни одна пара не проходит порог устойчивого сигнала. Это обычное "
                "дело.\nОдна монета: /funding BTC. Лучшие пары: /top"
            )
        cards = [card(s, config, now_ms) for s in passing[:MAX_CARDS]]
        if len(passing) > MAX_CARDS:
            cards.append(f"… и ещё {len(passing) - MAX_CARDS}, смотрите /top")
        return "\n\n".join(cards)

    wanted = coin.upper()
    names = {row[0].upper(): row[0] for row in connection.execute("SELECT coin FROM markets")}
    if wanted not in names:
        return f"🤷 Монеты {coin[:20]} нет на этих биржах."
    name = names[wanted]
    rates = coin_rates(connection, config, name, now_ms)
    lines = [
        f"💱 {name}: ставки сейчас, годовых (плюс: лонг платит шорту)",
        " · ".join(rates) or "свежих ставок нет",
    ]
    pairs = sorted(
        (s for s in signals if s.coin == name and s.level == "stable"),
        key=lambda s: net_apr(s, config),
        reverse=True,
    )
    for signal in pairs:
        state = "✅ порог входа пройден" if signal.passes else "▫️ порог входа не пройден"
        lines += ["", card(signal, config, now_ms), state]
    if not pairs:
        lines += ["", "Пар для расчёта нет: мало истории, нет стакана или пара заблокирована."]
    return "\n".join(lines)
