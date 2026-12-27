"""Отчёт docs/ANALYSIS_PT.md по тому, что лежит в базе на момент now.

Числа из последнего расчёта и из историй по суткам. Выводы человек пишет отдельно: здесь
только таблицы, размер выборки и правила, по которым они получены.
"""

import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from arb_scanner.core.clock import format_warsaw, to_ms
from arb_scanner.core.config import Config
from arb_scanner.paper.report import number, percent
from arb_scanner.pt import store
from arb_scanner.pt.report import PROTOCOL_NAMES, chain_name, date
from arb_scanner.pt.signals import load, max_age_ms
from arb_scanner.strategies import pt_carry as p

SMALL_DROPS = (Decimal("0.01"), Decimal("0.02"))


def share(value: Decimal | None, places: int = 1) -> str:
    return "—" if value is None else percent(value, places)


def points(value: Decimal | None) -> str:
    return "—" if value is None else number(value * 100, 2)


def millions(value: Decimal | None) -> str:
    return "—" if value is None else number(value / 1_000_000, 2)


def table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def pair(item: p.Assessment) -> str:
    i = item.inputs
    return (
        f"{i.name} ({chain_name(i.chain_id)}), {i.debt_symbol}, {PROTOCOL_NAMES[i.protocol]}, "
        f"LLTV {percent(i.lltv)}"
    )


def labels(items: Sequence[p.Assessment]) -> dict[str, str]:
    """Подписи строк. У двух рынков Morpho с одинаковыми условиями виден номер рынка."""
    plain = {x.key: pair(x) for x in items}
    seen = Counter(plain.values())
    return {
        key: name if seen[name] == 1 else f"{name}, рынок {key.rsplit(':', 1)[-1][:6]}"
        for key, name in plain.items()
    }


def returns_section(
    items: Sequence[p.Assessment], config: Config, names: Mapping[str, str]
) -> list[str]:
    edge = config.pt_carry.min_net_edge_over_unlevered
    computed = [x for x in items if x.edge is not None]
    computed.sort(key=lambda x: x.edge or 0, reverse=True)
    notable = [x for x in computed if x.edge is not None and x.edge >= edge]
    lines = [
        f"## 1. Где плечо {config.pt_carry.max_leverage} даёт заметно больше, чем PT без плеча",
        "",
        f"«Заметно» это не меньше {percent(edge)} годовых (порог из постановки). Таких пар "
        f"{len(notable)} из {len(computed)} с расчётом. Ставка займа средняя за 7 дней, "
        "«на максимуме» это наибольшее из суточных точек за 30 дней, среднего за 7 дней и "
        "текущей ставки.",
        "",
    ]
    rows = [
        [
            names[x.key],
            str(number(x.inputs.days, 0)),
            share(x.net_unlevered),
            share(x.net_levered),
            points(x.edge),
            share(x.net_borrow_max),
            "сигнал" if x.passes else "нет",
        ]
        for x in computed
    ]
    head = ["Пара", "Дней", "Без плеча", "С плечом", "Разница, п.п.", "На макс. ставке", "Сигнал"]
    return lines + table(head, rows)


def break_even_section(
    connection: sqlite3.Connection,
    items: Sequence[p.Assessment],
    config: Config,
    names: Mapping[str, str],
    now_ms: int,
) -> list[str]:
    leverage = config.pt_carry.max_leverage
    rows = []
    for item in items:
        i = item.inputs
        borrow = store.borrow_days(connection, i.chain_id, i.protocol, i.option, now_ms)
        yields = store.yield_days(connection, i.chain_id, i.market, now_ms)
        both = [(rate, yields[day]) for day, rate in borrow if day in yields]
        if not both:
            rows.append([names[item.key], "0", "—", "—", "—", "—"])
            continue
        worse = sum(rate > apy for rate, apy in both)
        loss = sum(rate >= (p.borrow_break_even(leverage, apy) or rate + 1) for rate, apy in both)
        rates = [rate for rate, _ in both]
        rows.append(
            [
                names[item.key],
                str(len(both)),
                str(worse),
                str(loss),
                share(sum(rates, Decimal(0)) / len(rates), 2),
                share(max(rates), 2),
            ]
        )
    head = [
        "Пара",
        "Дней с данными",
        "Дней ставка > доходности PT",
        "Дней ставка ≥ безубыточности",
        "Ставка в среднем",
        "Максимум",
    ]
    return [
        "## 2. Как часто ставка займа превышала точку безубыточности",
        "",
        "Последние 30 суток, по дням: ставка займа (Morpho или Aave) против implied APY того "
        "же дня (Pendle). Ставка выше доходности PT: плечо в этот день уменьшало доход. Ставка "
        f"не ниже L × доходность / (L − 1) при L = {leverage}: дохода не оставалось совсем. "
        "Издержки здесь не учтены. Суточные точки Morpho сглажены: пики внутри суток в них "
        "не видны, поэтому числа ниже это нижняя оценка.",
        "",
        *table(head, rows),
    ]


def liquidation_section(
    connection: sqlite3.Connection, items: Sequence[p.Assessment], config: Config, now_ms: int
) -> list[str]:
    best: dict[tuple[int, str], p.Assessment] = {}
    for item in items:
        key = (item.inputs.chain_id, item.inputs.market)
        if key not in best or item.inputs.lltv > best[key].inputs.lltv:
            best[key] = item
    worst_allowed = 1 - 1 / config.pt_carry.min_hf
    rows = []
    for (chain, market), item in best.items():
        i = item.inputs
        quote = store.latest_quote(connection, chain, market, now_ms, max_age_ms(config))
        sell = None if quote is None else store.levels(quote["sell"])
        if sell is None or i.implied_apy is None:
            rows.append([f"{i.name} ({chain_name(chain)})", millions(i.liquidity_usd)] + ["—"] * 5)
            continue
        sizes = [p.size_to_drop(sell, i.implied_apy, i.days, d) for d in SMALL_DROPS]
        rows.append(
            [
                f"{i.name} ({chain_name(chain)})",
                millions(i.liquidity_usd),
                share(i.max_pool_drop, 2),
                *("не уронить" if x is None else number(x, 0) for x in sizes),
                share(item.drop_to_liq),
                "не довести" if i.liquidation_size_pt is None else number(i.liquidation_size_pt, 0),
            ]
        )
    head = [
        "Рынок",
        "Пул, млн USD",
        "Макс. падение цены PT",
        "PT на −1%",
        "PT на −2%",
        "Нужно для ликвидации",
        "PT до ликвидации",
    ]
    return [
        "## 3. Какой размер сделки сдвинет пул до ликвидации позиции",
        "",
        "Считается по стакану Pendle, только ликвидность пула: лимитные заявки могут снять. "
        f"Плечо {config.pt_carry.max_leverage}. Даже при самом большом разрешённом плече "
        f"(HF {config.pt_carry.min_hf}) для ликвидации нужно падение залога на "
        f"{percent(worst_allowed)}. Если оракул PT идёт по линейной кривой, продажи в пул на "
        "ликвидацию не влияют вовсе.",
        "",
        *table(head, rows),
    ]


def stress_section(items: Sequence[p.Assessment], names: Mapping[str, str]) -> list[str]:
    rows = []
    for item in items:
        if item.net_levered is None:
            continue
        by_kind: dict[str, list[p.Scenario]] = {}
        for scenario in item.scenarios:
            by_kind.setdefault(scenario.kind, []).append(scenario)
        borrow = by_kind.get("borrow")
        rows.append(
            [
                names[item.key],
                " / ".join(share(s.capital_change) for s in by_kind.get("yield", [])),
                "—" if not borrow else share(borrow[0].net_apy),
                " / ".join(share(s.capital_change) for s in by_kind.get("depeg", [])),
            ]
        )
    head = [
        "Пара",
        "Доходность PT +5 / +10 / +15 п.п.",
        "Ставка ×2, годовых",
        "Отвязка 1 / 3 / 5%",
    ]
    return [
        "## 4. Стресс-тесты",
        "",
        "Изменение капитала при разовом событии (досрочный выход при скачке доходности, "
        "отвязка актива PT от долга) и доход годовых, если ставка займа удвоится.",
        "",
        *table(head, rows),
    ]


def filtered_section(
    connection: sqlite3.Connection,
    items: Sequence[p.Assessment],
    config: Config,
    names: Mapping[str, str],
    now_ms: int,
) -> list[str]:
    markets = store.latest_markets(connection, now_ms, max_age_ms(config))
    watch = config.pt_carry.watch_liquidity_usd
    small = [
        m for m in markets if m["liquidity_usd"] is None or Decimal(m["liquidity_usd"]) < watch
    ]
    with_loan = {(x.inputs.chain_id, x.inputs.market) for x in items}
    no_loan = [
        m for m in markets if m not in small and (m["chain_id"], m["market"]) not in with_loan
    ]
    lines = [
        "## 5. Какие рынки отсеяны и почему",
        "",
        f"Действующих рынков Pendle: {len(markets)}. С пулом меньше "
        f"{millions(watch)} млн USD (не считались): {len(small)}. Крупнее, но без рынка займа "
        f"под их PT в Morpho (listed) и Aave: {len(no_loan)}. С расчётом: {len(with_loan)} "
        f"рынков, {len(items)} пар «PT и заём».",
        "",
    ]
    if no_loan:
        rows = [
            [
                f"{m['name']} ({chain_name(m['chain_id'])})",
                millions(Decimal(m["liquidity_usd"])),
                share(store.dec(m["implied_apy"])),
                date(m["expiry_ms"]),
            ]
            for m in sorted(no_loan, key=lambda m: -Decimal(m["liquidity_usd"]))
        ]
        lines += ["Без рынка займа:", ""]
        lines += table(["Рынок", "Пул, млн USD", "Implied APY", "Погашение"], rows)
        lines.append("")
    rows = [[names[x.key], "; ".join(x.reasons)] for x in items if not x.passes]
    lines += ["Пары с расчётом, не прошедшие пороги:", "", *table(["Пара", "Причины"], rows)]
    return lines


def base_section(items: Sequence[p.Assessment], names: Mapping[str, str]) -> list[str]:
    usdc = next((x.inputs.usdc_supply_apy for x in items if x.inputs.usdc_supply_apy), None)
    rows = [
        [names[x.key], share(x.net_levered), share(x.net_unlevered), share(x.inputs.underlying_apy)]
        for x in items
        if x.passes
    ]
    lines = [
        "## 6. Сравнение с тремя базами",
        "",
        f"Простое размещение USDC в Aave (Ethereum Core): {share(usdc, 2)} годовых.",
        "",
    ]
    if rows:
        lines += table(["Пара с сигналом", "С плечом", "PT без плеча", "Держать актив"], rows)
    else:
        lines.append("Пар с сигналом сейчас нет.")
    return lines


def build(connection: sqlite3.Connection, config: Config, *, now: datetime) -> str:
    computed, items = load(connection)
    now_ms = to_ms(now)
    if computed is None:
        return "Расчёта PT ещё нет: дождитесь цикла сбора.\n"
    passing = [x for x in items if x.passes]
    names = labels(items)
    lines = [
        "# Модуль B: PT против займа",
        "",
        f"Отчёт команды `pt --analysis`, {format_warsaw(now)}. Пар «PT и заём»: {len(items)}, "
        f"прошли пороги: {len(passing)}. Капитал сделки {number(config.paper_size_usd, 0)} USD, "
        f"плечо {config.pt_carry.max_leverage}. Доходы это расчёт на сегодняшних данных до "
        "погашения, а не результат: виртуальные сделки только начаты.",
        "",
        *returns_section(items, config, names),
        "",
        *break_even_section(connection, items, config, names, now_ms),
        "",
        *liquidation_section(connection, items, config, now_ms),
        "",
        *stress_section(items, names),
        "",
        *filtered_section(connection, items, config, names, now_ms),
        "",
        *base_section(items, names),
        "",
    ]
    return "\n".join(lines)
