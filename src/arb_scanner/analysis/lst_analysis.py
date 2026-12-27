"""Отчёт docs/ANALYSIS_LST.md по тому, что лежит в базе на момент now.

Здесь только таблицы, размер выборки и правила, по которым они получены. Выводы человек
пишет отдельно. История копится с запуска сбора: публичный RPC не отдаёт прошлые блоки.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.lst import TOKENS, Token, store
from arb_scanner.lst.report import ROUTE_NAMES, wait_text
from arb_scanner.lst.signals import settings_from
from arb_scanner.paper.report import number, percent
from arb_scanner.strategies import lst_discount as p

LARGEST = 5  # столько самых больших дисконтов показывать по каждому токену


def table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def share(value: Decimal | None, places: int = 2) -> str:
    return "—" if value is None else percent(value, places)


def quantile(values: Sequence[Decimal], q: Decimal) -> Decimal:
    """Квантиль с линейной интерполяцией по отсортированной выборке."""
    ordered = sorted(values)
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


@dataclass(frozen=True)
class Point:
    """Одно часовое наблюдение с пересчитанными дисконтом, издержками и чистой доходностью."""

    ms: int
    route: str | None
    wait_s: int | None
    discount: Decimal | None
    cost: Decimal | None  # комиссия погашения и газ, доля
    net: Decimal | None


def point(row: sqlite3.Row) -> Point:
    fair, price = store.dec(row["fair"]), store.dec(row["price"])
    fee, gas = store.dec(row["fee"]), store.dec(row["gas_base"])
    gas_share = None if gas is None else gas / Decimal(row["size_base"])
    discount = cost = net = None
    if fair is not None and price is not None:
        discount = p.discount(price, fair)
    if fee is not None and gas_share is not None:
        cost = fee + gas_share
        if fair is not None and price is not None:
            net = p.net(fair, fee, price, gas_share)
    return Point(row["observed_at_ms"], row["route"], row["wait_s"], discount, cost, net)


def points(
    connection: sqlite3.Connection, config: Config, token: Token, now_ms: int
) -> list[Point]:
    skew = config.lst.max_time_skew_s * 1000
    return [point(row) for row in store.hourly(connection, token.key, 0, now_ms + 1, skew)]


def usual_section(data: dict[str, list[Point]], config: Config) -> list[str]:
    rows = []
    for token in TOKENS:
        values = [x.discount for x in data[token.key] if x.discount is not None]
        if not values:
            rows.append([token.name, "0"] + ["—"] * 5)
            continue
        rows.append(
            [
                token.name,
                str(len(values)),
                share(quantile(values, Decimal("0.5")), 3),
                share(quantile(values, Decimal("0.1")), 3),
                share(quantile(values, Decimal("0.9")), 3),
                share(min(values), 3),
                share(max(values), 3),
            ]
        )
    head = ["Токен", "Часов", "Медиана", "10%", "90%", "Минимум", "Максимум"]
    return [
        "## 1. Обычный дисконт каждого токена",
        "",
        "Дисконт = 1 − цена покупки / курс погашения. Цена исполнимая, на "
        f"{number(config.paper_size_usd, 0)} USD. Отрицательный дисконт: на рынке дороже, чем "
        "по курсу. По одной точке в час.",
        "",
        *table(head, rows),
    ]


def covered_section(data: dict[str, list[Point]], config: Config) -> list[str]:
    rows = []
    for token in TOKENS:
        items = data[token.key]
        known = [x for x in items if x.net is not None and x.cost is not None]
        if not known:
            unavailable = sum(x.route is None for x in items)
            rows.append([token.name, "0", "—", "—", "—", f"{unavailable} из {len(items)}"])
            continue
        nets = [x.net for x in known if x.net is not None]
        costs = [x.cost for x in known if x.cost is not None]
        rows.append(
            [
                token.name,
                str(len(known)),
                share(quantile(costs, Decimal("0.5")), 3),
                str(sum(value > 0 for value in nets)),
                str(sum(value >= config.lst.min_net for value in nets)),
                f"{sum(x.route is None for x in items)} из {len(items)}",
            ]
        )
    head = [
        "Токен",
        "Часов с расчётом",
        "Комиссия и газ (медиана)",
        "Чистыми > 0",
        f"Чистыми ≥ {percent(config.lst.min_net, 2)}",
        "Часов без погашения",
    ]
    return [
        "## 2. Как часто дисконт покрывал издержки",
        "",
        "Издержки: комиссия погашения протокола и газ на вход и погашение. Комиссия пула при "
        "покупке уже в цене. «Без погашения»: протокол в этот час не мог выдать базовую монету.",
        "",
        *table(head, rows),
    ]


def queue_section(data: dict[str, list[Point]]) -> list[str]:
    rows = []
    for token in TOKENS:
        known = [x for x in data[token.key] if x.discount is not None]
        largest = sorted(known, key=lambda x: x.discount or 0, reverse=True)[:LARGEST]
        for x in largest:
            route = "погасить нельзя" if x.route is None else ROUTE_NAMES[x.route]
            wait = "—" if x.wait_s is None else wait_text(x.wait_s)
            moment = from_ms(x.ms).strftime("%d.%m %H:%M")
            rows.append([token.name, moment, share(x.discount, 3), share(x.net, 3), route, wait])
    waits = []
    for token in TOKENS:
        values = [x.wait_s for x in data[token.key] if x.wait_s is not None]
        if values:
            middle = int(quantile([Decimal(v) for v in values], Decimal("0.5")))
            waits.append(
                [token.name, str(len(values))]
                + [wait_text(v) for v in (min(values), middle, max(values))]
            )
        else:
            waits.append([token.name, "0", "—", "—", "—"])
    head = ["Токен", "Время (UTC)", "Дисконт", "Чистыми", "Путь погашения", "Ждать"]
    return [
        "## 3. Что было с очередью при самых больших дисконтах",
        "",
        f"По {LARGEST} самых больших дисконтов каждого токена за весь сбор.",
        "",
        *table(head, rows),
        "",
        "Разброс срока погашения за весь сбор:",
        "",
        *table(["Токен", "Часов", "Мин.", "Медиана", "Макс."], waits),
    ]


def build(connection: sqlite3.Connection, config: Config, *, now: datetime) -> str:
    now_ms = to_ms(now)
    data = {token.key: points(connection, config, token, now_ms) for token in TOKENS}
    moments = [x.ms for items in data.values() for x in items]
    settings = settings_from(config)
    lines = [
        "# Дисконты стейкинг-токенов (этап 7)",
        "",
        f"Построено {format_warsaw(now)} командой `python -m arb_scanner lst --analysis`.",
        "",
    ]
    if not moments:
        return "\n".join([*lines, "Наблюдений в базе нет: сначала нужен сбор (`run`).", ""])
    days = len({ms // store.DAY_MS for ms in moments})
    span = Decimal(max(moments) - min(moments)) / store.HOUR_MS
    lines += [
        f"**Выборка:** с {format_warsaw(from_ms(min(moments)))} по "
        f"{format_warsaw(from_ms(max(moments)))}, это {number(span, 1)} ч, разных суток с "
        f"данными {days}.",
    ]
    if days < settings.zscore_min_days:
        lines += [
            "",
            f"**Истории мало.** Отклонение от нормы считается с {settings.zscore_min_days} "
            "суток, а обычный дисконт и частоту покрытия издержек по такой выборке оценивать "
            "нельзя. Числа ниже показывают только, что собрано на сегодня.",
        ]
    lines += [""]
    lines += usual_section(data, config)
    lines += [""]
    lines += covered_section(data, config)
    lines += [""]
    lines += queue_section(data)
    lines += [
        "",
        "## Запрос к базе",
        "",
        "```sql",
        "SELECT token, datetime(min(observed_at_ms) / 1000, 'unixepoch') AS hour, price, fair,",
        "       1 - CAST(price AS REAL) / CAST(fair AS REAL) AS discount, route, wait_s",
        "FROM lst_observations",
        "GROUP BY token, observed_at_ms / 3600000 ORDER BY token, hour;",
        "```",
        "",
    ]
    return "\n".join(lines)
