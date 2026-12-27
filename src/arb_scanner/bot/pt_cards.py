"""Карточки «PT против займа» и ответ /pt. Без сети: числа из расчёта раздела 5.2."""

import sqlite3
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from arb_scanner.bot.cards import age
from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.paper.report import number, percent
from arb_scanner.pt.report import PROTOCOL_NAMES, chain_name, date
from arb_scanner.pt.signals import load
from arb_scanner.strategies.pt_carry import Assessment, Scenario

NO_DATA = "PT ещё не посчитаны: данные Pendle, Morpho и Aave приходят раз в час. /health"
MAX_CARDS = 2
MAX_LINES = 8
MESSAGE_CHARS = 3900


def share(value: Decimal | None, places: int = 1) -> str:
    return "нет данных" if value is None else percent(value, places)


def money_short(value: Decimal | None) -> str:
    if value is None:
        return "нет данных"
    if value >= 1_000_000:
        return f"{number(value / 1_000_000, 2)} млн USD"
    return f"{number(value / 1000, 0)} тыс. USD"


def scenario_name(item: Scenario) -> str:
    shock = number(item.shock * 100, 0)
    if item.kind == "yield":
        return f"доходность PT +{shock} п.п. и выход сейчас"
    return f"отвязка актива PT на {shock}%"


def signed(value: Decimal) -> str:
    text = number(value * 100, 1)
    return text if text.startswith("-") else "+" + text


def stress_line(item: Assessment) -> str:
    groups = {}
    for kind in ("yield", "depeg"):
        groups[kind] = [s for s in item.scenarios if s.kind == kind]
    parts = []
    for kind, name, unit in (("yield", "доходность PT", " п.п."), ("depeg", "отвязка", "%")):
        rows = groups[kind]
        if rows:
            shocks = "/".join(number(s.shock * 100, 0) for s in rows)
            losses = " / ".join(share(s.capital_change) for s in rows)
            sign = "+" if kind == "yield" else ""
            parts.append(f"{name} {sign}{shocks}{unit}: {losses}")
    for scenario in item.scenarios:
        if scenario.kind == "borrow":
            times = number(scenario.shock, 0)
            parts.append(f"ставка займа ×{times}: {share(scenario.net_apy)} годовых")
    return "Стресс (капитал): " + "; ".join(parts) if parts else "Стресс: нет данных"


def risk_line(item: Assessment) -> str:
    found = list(item.flags)
    i = item.inputs
    if i.max_pool_drop is not None and item.drop_to_liq is not None:
        if i.max_pool_drop < item.drop_to_liq:
            found.append(
                f"продажами в пул цену не уронить больше чем на {percent(i.max_pool_drop)}, "
                "до ликвидации рынком не довести"
            )
        elif i.liquidation_size_pt is not None:
            found.append(f"продажа {number(i.liquidation_size_pt, 0)} PT доведёт до ликвидации")
    return "Риски: " + "; ".join(found)


def card(item: Assessment, now_ms: int) -> str:
    i = item.inputs
    lines = [
        f"PT {i.name} · {chain_name(i.chain_id)} · долг {i.debt_symbol} в "
        f"{PROTOCOL_NAMES[i.protocol]} · погашение {date(i.expiry_ms)} ({number(i.days, 0)} дн.)",
        f"Без плеча: {share(item.net_unlevered)} годовых · USDC в Aave "
        f"{share(i.usdc_supply_apy)} · держать {i.name}: {share(i.underlying_apy)}",
        f"Плечо {item.leverage}: {share(item.net_levered)} годовых"
        + ("" if item.edge is None else f" ({signed(item.edge)} п.п. к PT без плеча)"),
        f"Заём {share(i.borrow_7d)} в среднем за 7 дн.; на максимуме за 30 дн. "
        f"{share(i.borrow_max_30d)} было бы {share(item.net_borrow_max)} годовых",
    ]
    if item.hf is not None and item.drop_to_liq is not None:
        lines.append(
            f"HF {number(item.hf, 2)}, ликвидация при падении залога на "
            f"{percent(item.drop_to_liq)}; весь доход съест ставка займа "
            f"{share(item.borrow_break)}"
        )
    lines.append(stress_line(item))
    worst = item.worst_capital_change()
    if worst is not None and worst.capital_change is not None:
        hf = "" if worst.hf is None else f", HF {number(worst.hf, 2)}"
        lines.append(
            f"Худший сценарий: {scenario_name(worst)}: {percent(worst.capital_change)} капитала{hf}"
        )
    lines.append(risk_line(item))
    if item.reasons:
        lines.append("Не сигнал: " + "; ".join(item.reasons))
    lines.append(
        f"Пул {money_short(i.liquidity_usd)}, свободно для займа {money_short(i.free_usd)}, "
        f"данные {age(now_ms, i.data_ms)}"
    )
    return "\n".join(lines)


def short_line(item: Assessment) -> str:
    i = item.inputs
    return (
        f"• {i.name} ({chain_name(i.chain_id)}), долг {i.debt_symbol}: плечо "
        f"{share(item.net_levered)}, без плеча {share(item.net_unlevered)} — "
        + "; ".join(item.reasons)
    )


def fit(parts: Sequence[str]) -> str:
    """Сколько частей влезает в одно сообщение Telegram."""
    text = ""
    for part in parts:
        if text and len(text) + len(part) + 2 > MESSAGE_CHARS:
            break
        text = f"{text}\n\n{part}" if text else part
    return text


def pt_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    computed, items = load(connection)
    if computed is None:
        return NO_DATA
    now_ms = to_ms(now)
    head = f"PT против займа · капитал {number(config.paper_size_usd, 0)} USD"
    if now_ms - computed > 2 * config.collection.interval_s * 1000:
        head += f"\nРасчёт старый: {format_warsaw(from_ms(computed))}. /health"
    passing = [item for item in items if item.passes]
    rest = [item for item in items if not item.passes]
    if not passing:
        head += "\nСигналов нет: ни одна пара не прошла пороги."
    parts = [head, *(card(item, now_ms) for item in passing[:MAX_CARDS])]
    if len(passing) > MAX_CARDS:
        parts.append("Ещё сигналы: " + ", ".join(i.inputs.name for i in passing[MAX_CARDS:]))
    if rest:
        lines = [short_line(item) for item in rest[:MAX_LINES]]
        if len(rest) > MAX_LINES:
            lines.append(f"… и ещё {len(rest) - MAX_LINES}")
        parts.append("\n".join(["Не прошли пороги:", *lines]))
    return fit(parts)
