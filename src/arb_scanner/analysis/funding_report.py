"""Отчёт этапа 3 в Markdown: статистика спредов и бэктест с раздельными периодами.

Правило вывода задано здесь заранее и не зависит от того, что получилось (см. verdict).
"""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from itertools import groupby
from statistics import correlation, median

from arb_scanner.analysis import backtest as bt
from arb_scanner.analysis.coverage import VENUES, percentile
from arb_scanner.core import store
from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.strategies import funding as f

WARMUP_H = 168  # недельному окну нужна неделя истории
WEEK_H = 168
DURATION_LEVELS = (Decimal("0.10"), Decimal("0.20"), Decimal("0.30"))
LARGE_PAST = 0.20  # годовых: что считать заметным прошлым спредом
TIGHT_MARGIN = Decimal("0.10")  # меньше такого запаса над порогом ликвидации: выход вот-вот
LIGHTER_CHANGE = datetime(2026, 12, 27, tzinfo=UTC)
HOURS_PER_YEAR = float(f.HOURS_PER_YEAR)


def comma(text: str) -> str:
    return text.replace(".", ",")


def pct(value: Decimal | float | None, digits: int = 1) -> str:
    return "нет" if value is None else comma(f"{float(value) * 100:.{digits}f}%")


def usd(value: Decimal) -> str:
    return comma(f"{float(value):+.0f}")


def num(value: Decimal | float | None, digits: int = 1) -> str:
    return "нет" if value is None else comma(f"{float(value):.{digits}f}")


def table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return [*lines, ""]


def venue_pair(pair: bt.Pair) -> str:
    return f"{pair.a.venue} – {pair.b.venue}"


def by_venue_pair(pairs: Sequence[bt.Pair]) -> dict[str, list[bt.Pair]]:
    result: dict[str, list[bt.Pair]] = {}
    for pair in pairs:
        result.setdefault(venue_pair(pair), []).append(pair)
    return dict(sorted(result.items()))


def spread_distribution(pairs: Sequence[bt.Pair]) -> list[float]:
    """Модули часовых спредов в годовых долях, по возрастанию."""
    return sorted(
        abs(float(value)) * HOURS_PER_YEAR
        for pair in pairs
        for value in pair.spread
        if value is not None
    )


def episodes(pair: bt.Pair, level: Decimal) -> list[int]:
    """Длины непрерывных отрезков, где спред одного знака выше level годовых."""
    threshold = level / f.HOURS_PER_YEAR
    states = [
        0 if value is None or abs(value) <= threshold else (1 if value > 0 else -1)
        for value in pair.spread
    ]
    return [sum(1 for _ in group) for state, group in groupby(states) if state]


@dataclass(frozen=True)
class Prediction:
    points: int
    pearson: float | None
    rank: float | None
    large_points: int
    same_sign: float | None
    kept: float | None  # медиана: следующий спред к прошлому, со знаком прошлого


def prediction(pairs: Sequence[bt.Pair], past_h: int) -> Prediction:
    """Прошлый спред за past_h часов против среднего за следующие 7 дней. Окна не пересекаются."""
    past: list[float] = []
    future: list[float] = []
    for pair in pairs:
        for index in range(WARMUP_H - 1, len(pair.spread) - WEEK_H, WEEK_H):
            before = pair.mean(index, past_h)
            after = pair.mean(index + WEEK_H, WEEK_H)
            if before is not None and after is not None:
                past.append(float(before) * HOURS_PER_YEAR)
                future.append(float(after) * HOURS_PER_YEAR)
    large = [(p, n) for p, n in zip(past, future, strict=True) if abs(p) >= LARGE_PAST]
    varied = len(past) > 2 and len(set(past)) > 1 and len(set(future)) > 1
    return Prediction(
        points=len(past),
        pearson=correlation(past, future) if varied else None,
        rank=correlation(past, future, method="ranked") if varied else None,
        large_points=len(large),
        same_sign=sum(p * n > 0 for p, n in large) / len(large) if large else None,
        kept=median(n / p for p, n in large) if large else None,
    )


def basis_noise(connection: sqlite3.Connection, pairs: Sequence[bt.Pair]) -> list[float]:
    """Насколько меняется разница цен пары за 5 минут: по соседним снимкам."""
    cache: dict[tuple[str, str], dict[int, float]] = {}

    def marks(venue: str, symbol: str) -> dict[int, float]:
        if (venue, symbol) not in cache:
            cache[(venue, symbol)] = {
                row[0]: float(row[1])
                for row in connection.execute(
                    "SELECT slot_ms, mark_px FROM perp_snapshots "
                    "WHERE venue = ? AND symbol = ? AND mark_px IS NOT NULL",
                    (venue, symbol),
                )
            }
        return cache[(venue, symbol)]

    changes = []
    for pair in pairs:
        a, b = marks(pair.a.venue, pair.a.symbol), marks(pair.b.venue, pair.b.symbol)
        for slot in a.keys() & b.keys():
            following = slot + 300_000
            if following in a and following in b:
                changes.append(abs((a[following] / b[following]) / (a[slot] / b[slot]) - 1))
    return sorted(changes)


def specified(config: Config) -> list[bt.Strategy]:
    """Две стратегии с порогами из постановки."""
    limits = config.funding
    return [
        bt.Strategy("мгновенный", 1, limits.hot_net_apr, limits.exit_net_apr),
        bt.Strategy(
            "устойчивый",
            limits.stable_window_h,
            limits.stable_net_apr_7d,
            limits.exit_net_apr_stable,
            limits.stable_min_hold_share,
        ),
    ]


def grid(config: Config) -> list[bt.Strategy]:
    share = config.funding.stable_min_hold_share
    return [
        bt.Strategy(
            f"окно {window} ч, вход {pct(entry, 0)}",
            window,
            entry,
            entry / 2,
            None if window == 1 else share,
        )
        for window in config.backtest.grid_window_h
        for entry in config.backtest.grid_entry_net_apr
    ]


@dataclass(frozen=True)
class Check:
    """Проверка одной стратегии на отложенном периоде."""

    strategy: bt.Strategy
    base: bt.Summary
    doubled: bt.Summary  # издержки ×2


def verdict(checks: Sequence[Check], min_trades: int) -> tuple[str, str]:
    """«да»: сделок достаточно и плюс сохраняется при издержках ×2 и без 5 лучших сделок.
    «нет»: там, где сделок достаточно, результат нулевой или отрицательный.
    Иначе «данных мало».
    """
    enough = [c for c in checks if c.base.trades >= min_trades]
    if not enough:
        return "данных мало", f"ни у одной стратегии нет {min_trades} сделок на проверке"
    robust = [
        c.strategy.name
        for c in enough
        if c.base.net > 0 and c.doubled.net > 0 and c.base.without_top > 0
    ]
    if robust:
        return "да", "плюс выдерживает издержки ×2 и удаление 5 лучших: " + ", ".join(robust)
    if all(c.base.net <= 0 for c in enough):
        return "нет", f"после издержек убыток у всех стратегий с {min_trades}+ сделками"
    return "данных мало", "плюс есть, но не выдерживает издержки ×2 или пропадает без 5 лучших"


RESULT_HEADER = (
    "Стратегия",
    "Сделок",
    "Чистыми, USD",
    "На сделку",
    "Медиана",
    "В плюс",
    "Часов в сделке",
    "Позиций макс.",
    "В позиции: net_apr / roc_apr",
    "Годовых на весь капитал",
)
PARTS_HEADER = (
    "Стратегия",
    "Фандинг",
    "Разница цен",
    "Издержки",
    "Без 5 лучших",
    "Просадка",
    "Выходы",
)


class Results:
    def __init__(self, config: Config) -> None:
        self.size = config.paper_size_usd
        self.leverage = config.funding.max_leverage

    def money(self, fraction: Decimal) -> str:
        return usd(fraction * self.size)

    def while_open(self, s: bt.Summary) -> str:
        apr = s.apr_while_open
        if apr is None:
            return "нет"
        return f"{pct(apr)} / {pct(f.roc_apr(apr, self.leverage))}"

    def row(self, name: str, s: bt.Summary) -> list[str]:
        return [
            name,
            str(s.trades),
            self.money(s.net),
            pct(s.mean_net, 2),
            pct(s.median_net, 2),
            pct(s.win_share, 0),
            num(s.avg_hours, 0),
            str(s.max_open),
            self.while_open(s),
            pct(s.annual_return(self.leverage)),
        ]

    def parts(self, name: str, s: bt.Summary) -> list[str]:
        reasons = ", ".join(f"{reason} {count}" for reason, count in s.reasons.most_common())
        return [
            name,
            self.money(s.funding),
            self.money(s.basis),
            self.money(-s.cost - s.penalty),
            self.money(s.without_top),
            self.money(-s.max_drawdown),
            reasons or "нет",
        ]


def slippage_by_size(connection: sqlite3.Connection, config: Config) -> list[str]:
    """Все рынки со стаканом: сколько стоит исполнить одну ногу разного размера."""
    limit = config.funding.max_slippage_per_fill
    rows = []
    for venue in VENUES:
        markets = store.book_markets(connection, venue)
        if not markets:
            continue
        for size in config.funding.notional_sizes_usd:
            found = [
                bt.median_slippage(connection, venue, m.symbol, format(size, "f")) for m in markets
            ]
            fits = sorted(float(buy + sell) / 2 for buy, sell in (x for x in found if x))
            within = sum(x is not None and max(x) <= limit for x in found)
            rows.append(
                [
                    venue,
                    pct(config.fees[venue].taker, 3),
                    f"{size} USD",
                    str(len(markets)),
                    str(len(markets) - len(fits)),
                    pct(percentile_float(fits, 0.5), 3) if fits else "нет",
                    pct(percentile_float(fits, 0.9), 3) if fits else "нет",
                    str(within),
                ]
            )
    header = [
        "Биржа",
        "Комиссия taker",
        "Размер ноги",
        "Рынков",
        "Стакан не вмещает",
        "Проскальзывание, медиана",
        "90-й процентиль",
        f"Не выше {pct(limit, 2)}",
    ]
    return table(header, rows)


Change = Callable[[bt.Strategy], bt.Strategy | None]  # None: порог к стратегии не относится
Evaluate = Callable[[bt.Strategy, tuple[int, int], bt.Rules], bt.Summary]


def same(strategy: bt.Strategy) -> bt.Strategy:
    return strategy


def hold_share(share: str) -> Change:
    return lambda s: None if s.min_hold_share is None else replace(s, min_hold_share=Decimal(share))


def threshold_variants(rules: bt.Rules) -> list[tuple[str, Change, bt.Rules]]:
    """Каждый порог меняется по одному, остальные как в постановке."""
    return [
        ("как в постановке", same, rules),
        ("доля часов ≥ 50%", hold_share("0.50"), rules),
        ("доля часов ≥ 80%", hold_share("0.80"), rules),
        ("выход при net_apr < 0%", lambda s: replace(s, exit_net_apr=bt.ZERO), rules),
        (
            "выход при net_apr ниже порога входа",
            lambda s: replace(s, exit_net_apr=s.entry_net_apr),
            rules,
        ),
        ("переход от +30%", same, replace(rules, switch_min_gain_apr=Decimal("0.30"))),
        ("без переходов", same, replace(rules, switch_min_gain_apr=None)),
        ("запас до ликвидации 35%", same, replace(rules, min_liq_distance=Decimal("0.35"))),
        ("запас до ликвидации 0%", same, replace(rules, min_liq_distance=bt.ZERO)),
        ("плечо 1", same, replace(rules, leverage=bt.ONE)),
        ("проскальзывание ≤ 0,05%", same, replace(rules, max_slippage=Decimal("0.0005"))),
        ("без предела проскальзывания", same, replace(rules, max_slippage=bt.ONE)),
        ("net_apr на срок 24 ч", same, replace(rules, horizon_h=Decimal(24))),
        ("net_apr на срок 720 ч", same, replace(rules, horizon_h=Decimal(720))),
    ]


def thresholds(
    config: Config,
    rules: bt.Rules,
    evaluate: Evaluate,
    selection: tuple[int, int],
    validation: tuple[int, int],
) -> list[str]:
    spec = specified(config)
    rows = []
    for label, change, changed in threshold_variants(rules):
        cells = [label]
        for base in spec:
            strategy = change(base)
            for period in (selection, validation):
                if strategy is None:
                    cells.append("—")
                    continue
                found = evaluate(strategy, period, changed)
                cells.append(f"{usd(found.net * config.paper_size_usd)} / {found.trades}")
        rows.append(cells)
    header = ["Порог"]
    header += [f"{s.name}, {part}" for s in spec for part in ("подбор", "проверка")]
    return table(header, rows)


def build(connection: sqlite3.Connection, config: Config, *, now: datetime) -> str:
    data = bt.load(connection, config)
    settings = config.backtest
    rules = bt.Rules(
        horizon_h=Decimal(config.funding.horizon_h),
        leverage=config.funding.max_leverage,
        min_liq_distance=config.funding.min_liq_distance,
        max_slippage=config.funding.max_slippage_per_fill,
        switch_min_gain_apr=config.funding.switch_min_gain_apr,
    )
    hours = data.hours
    split = len(hours) - settings.validation_days * 24
    if split <= WARMUP_H:
        raise ValueError("истории меньше, чем нужно для двух периодов")
    selection = (WARMUP_H, split - 1)
    validation = (split, len(hours) - 1)

    def evaluate(
        strategy: bt.Strategy,
        period: tuple[int, int],
        scenario: bt.Scenario = bt.BASELINE,
        changed: bt.Rules = rules,
    ) -> bt.Summary:
        trades = bt.run(data.coins, strategy, scenario, changed, *period)
        return bt.summarize(trades, period[1] - period[0])

    def moment(index: int) -> str:
        return format_warsaw(from_ms(hours[index]))

    results = Results(config)
    spec = specified(config)
    spec_selection = {s.name: evaluate(s, selection) for s in spec}
    candidates = [(s, evaluate(s, selection)) for s in grid(config)]
    eligible = [(s, r) for s, r in candidates if r.trades >= settings.min_trades]
    picked = max(eligible, key=lambda item: item[1].net)[0] if eligible else None

    checked = [*spec, *([picked] if picked else [])]
    checks = [
        Check(
            s,
            evaluate(s, validation),
            evaluate(s, validation, bt.Scenario(cost_multiplier=Decimal(2))),
        )
        for s in checked
    ]
    answer, why = verdict(checks, settings.min_trades)

    limit = config.funding.max_slippage_per_fill
    executable = [p for pairs in data.coins.values() for p in pairs if p.worst_slip <= limit]
    coins = {p.a.coin for p in executable}
    markets_used = {(m.venue, m.symbol) for p in executable for m in (p.a, p.b)}
    lines = [
        "# Этап 3: фандинг между биржами, расчёт и бэктест",
        "",
        f"Отчёт построен {format_warsaw(now)} командой `python -m arb_scanner backtest`.",
        "",
        f"## Ответ: {answer}",
        "",
        f"Стоит ли продолжать модуль A: **{answer}**, {why}.",
        "",
        "## Данные",
        "",
        f"- Ставки: {moment(0)} – {moment(len(hours) - 1)}, {len(hours)} часов.",
        f"- Подбор: {moment(selection[0])} – {moment(selection[1])}. "
        f"Проверка: {moment(validation[0])} – {moment(validation[1])}.",
        f"- В бэктесте: монет {len(coins)}, пар {len(executable)}, рынков {len(markets_used)} "
        f"(стакан, свечи, проскальзывание не выше {pct(limit, 2)} за исполнение). Ещё рынков "
        f"отсеяно по проскальзыванию или паре: {len(data.markets) - len(markets_used)}.",
        f"- Не вошли: {', '.join(f'{k} — {v}' for k, v in data.excluded.items()) or 'никто'}.",
        f"- Номинал одной ноги: {config.paper_size_usd} USD, плечо {results.leverage}.",
        "",
        "## Правила расчёта",
        "",
        f"- `net_apr` в сигналах считается на срок {config.funding.horizon_h} часов.",
        "- Мгновенный сигнал: спред последнего часа. Устойчивый: средний спред за "
        f"{config.funding.stable_window_h} часов и доля часов выше порога входа не меньше "
        f"{pct(config.funding.stable_min_hold_share, 0)}.",
        "- Выход: тот же спред (за то же окно) даёт `net_apr` ниже порога выхода или сменил знак; "
        f"до ликвидации ноги меньше {pct(config.funding.min_liq_distance, 0)}; конец периода.",
        "- Переход в другую пару той же монеты: если прирост `net_apr` с учётом нового круга "
        f"издержек не меньше {pct(config.funding.switch_min_gain_apr, 0)}.",
        "- Вход и выход через 5 минут после решения, по одной позиции на монету.",
        "- Результат = фандинг + разница цен между биржами − комиссии − проскальзывание.",
        "- «В позиции» это доходность за часы, когда позиция открыта. «Годовых на весь капитал» "
        "считает капитал по наибольшему числу одновременных позиций, вместе с простоем.",
        "",
    ]

    lines += ["## Издержки", ""]
    lines += slippage_by_size(connection, config)
    cost_rows = []
    horizon = Decimal(config.funding.horizon_h)
    for name, pairs in by_venue_pair(executable).items():
        cost = Decimal(median(pair.cost(False) for pair in pairs))
        cost_rows.append(
            [
                name,
                pct(cost, 3),
                pct(cost / horizon * f.HOURS_PER_YEAR),
                pct(f.spread_for_net_apr(config.funding.hot_net_apr, horizon, cost) * 8760),
            ]
        )
    lines += table(
        [
            "Пара бирж",
            "Круг (4 исполнения)",
            f"Спред, годовых, чтобы выйти в ноль за {config.funding.horizon_h} ч",
            f"Спред, годовых, чтобы дать net_apr {pct(config.funding.hot_net_apr, 0)}",
        ],
        cost_rows,
    )

    tight = sum(
        f.liquidation_distance(rules.leverage, m.maintenance, long=False)
        < rules.min_liq_distance + TIGHT_MARGIN
        for m in data.markets
    )
    lines += [
        f"При плече {results.leverage} у рынков Hyperliquid и Lighter с высокой поддерживающей "
        f"маржой расстояние до ликвидации на входе почти равно порогу выхода "
        f"{pct(rules.min_liq_distance, 0)}. Рынков с запасом меньше {pct(TIGHT_MARGIN, 0)} над "
        f"порогом: {tight} из {len(data.markets)}.",
        "",
    ]

    lines += ["## 1. Распределение спредов (годовых, по модулю, до издержек)", ""]
    rows = []
    for label, group in (("все общие монеты", data.all_pairs), ("исполнимые", executable)):
        for name, pairs in by_venue_pair(group).items():
            values = spread_distribution(pairs)
            rows.append(
                [
                    name,
                    label,
                    str(len(pairs)),
                    str(len(values)),
                    pct(percentile_float(values, 0.5)),
                    pct(percentile_float(values, 0.9)),
                    pct(percentile_float(values, 0.99)),
                ]
            )
    lines += table(["Пара бирж", "Монеты", "Пар", "Часов", "Медиана", "90-й", "99-й"], sorted(rows))

    lines += ["## 2. Сколько живёт спред (исполнимые пары)", ""]
    rows = []
    for name, pairs in by_venue_pair(executable).items():
        total = sum(value is not None for pair in pairs for value in pair.spread)
        for level in DURATION_LEVELS:
            lengths = sorted(length for pair in pairs for length in episodes(pair, level))
            rows.append(
                [
                    name,
                    f"> {pct(level, 0)}",
                    str(len(lengths)),
                    str(percentile(lengths, 0.5)) if lengths else "нет",
                    str(percentile(lengths, 0.9)) if lengths else "нет",
                    pct(sum(lengths) / total if total else None),
                ]
            )
    lines += table(
        ["Пара бирж", "Уровень", "Отрезков", "Медиана, ч", "90-й, ч", "Доля времени"], rows
    )

    lines += ["## 3. Предсказывает ли прошлый спред следующие 7 дней", ""]
    rows = []
    for label, group in (("исполнимые", executable), ("все общие", data.all_pairs)):
        for days in (3, 7):
            p = prediction(group, days * 24)
            rows.append(
                [
                    label,
                    f"{days} дня" if days < 5 else f"{days} дней",
                    str(p.points),
                    num(p.pearson, 2),
                    num(p.rank, 2),
                    str(p.large_points),
                    pct(p.same_sign, 0),
                    num(p.kept, 2),
                ]
            )
    lines += table(
        [
            "Пары",
            "Прошлое окно",
            "Точек",
            "Корреляция Пирсона",
            "Ранговая",
            f"Точек с |прошлым| ≥ {pct(LARGE_PAST, 0)}",
            "Знак сохранился",
            "Следующий / прошлый, медиана",
        ],
        rows,
    )

    lines += ["## 4. Бэктест с порогами из постановки", ""]
    for title, period, found in (
        ("Подбор", selection, spec_selection),
        ("Проверка", validation, {c.strategy.name: c.base for c in checks[: len(spec)]}),
    ):
        lines += [f"### {title} (дней: {(period[1] - period[0]) // 24})", ""]
        lines += table(RESULT_HEADER, [results.row(s.name, found[s.name]) for s in spec])
        lines += table(PARTS_HEADER, [results.parts(s.name, found[s.name]) for s in spec])
    incomplete = sum(c.base.incomplete for c in checks)
    lines += [f"Сделок без полных данных (не в итогах) на проверке: {incomplete}.", ""]

    lines += ["## Подбор порогов (только на периоде подбора)", ""]
    lines += [
        "Порог выхода равен половине порога входа. Это поиск на истории: лучшая строка из "
        f"{len(candidates)} всегда выглядит лучше, чем будет на самом деле.",
        "",
    ]
    lines += table(RESULT_HEADER, [results.row(s.name, r) for s, r in candidates])
    if picked:
        check = checks[-1]
        lines += [f"Лучшая на подборе: **{picked.name}**. На проверке:", ""]
        lines += table(RESULT_HEADER, [results.row(picked.name, check.base)])
        lines += table(PARTS_HEADER, [results.parts(picked.name, check.base)])
    else:
        lines += [f"Ни у одного набора нет {settings.min_trades} сделок: выбирать не из чего.", ""]

    lines += ["## 5. Чувствительность (период проверки, чистыми в USD / сделок)", ""]
    scenarios = [
        (f"издержки ×{k}", bt.Scenario(cost_multiplier=k)) for k in settings.cost_multipliers
    ]
    scenarios += [(f"задержка {d} мин", bt.Scenario(delay_min=d)) for d in settings.delays_min]
    scenarios += [("maker (без проскальзывания)", bt.Scenario(maker=True))]
    variants: list[tuple[str, bt.Scenario, bt.Rules, int | None]] = [
        (label, scenario, rules, None) for label, scenario in scenarios
    ]
    plain = bt.BASELINE
    variants += [
        ("выход по спреду за 1 ч", plain, rules, 1),
        ("выход по спреду за 24 ч", plain, rules, 24),
        ("выход по спреду за 168 ч", plain, rules, 168),
    ]
    rows = []
    for label, scenario, changed, exit_window in variants:
        cells = [label]
        for check in checks:
            strategy = check.strategy
            if exit_window is not None:
                strategy = replace(strategy, exit_window_h=exit_window)
            found_summary = evaluate(strategy, validation, scenario, changed)
            cells.append(f"{results.money(found_summary.net)} / {found_summary.trades}")
        rows.append(cells)
    lines += table(["Сценарий", *(c.strategy.name for c in checks)], rows)
    noise = basis_noise(connection, executable)
    if noise:
        lines += [
            "Свечи 30-минутные, поэтому задержка 5 минут считается по цене начала часа. Разница "
            f"цен пары за 5 минут меняется в медиане на {pct(percentile_float(noise, 0.5), 3)}, "
            f"в 90% случаев не больше {pct(percentile_float(noise, 0.9), 3)} "
            f"(по {len(noise)} соседним снимкам).",
            "",
        ]

    lines += ["## 6. Доля пяти лучших сделок (период проверки)", ""]
    rows = [
        [
            c.strategy.name,
            results.money(c.base.net),
            results.money(c.base.top_net),
            pct(c.base.top_net / c.base.net) if c.base.net > 0 else "итог не в плюсе",
            results.money(c.base.without_top),
        ]
        for c in checks
    ]
    lines += table(["Стратегия", "Итого", "Пять лучших", "Их доля", "Без них"], rows)

    lines += ["## 7. Lighter до и после 27.12.2026", ""]
    cut = to_ms(LIGHTER_CHANGE)
    lighter = [m for m in data.markets if m.venue == "lighter"]
    before = sum(hour < cut for m in lighter for hour in m.rates if hour in hours)
    after = sum(hour >= cut for m in lighter for hour in m.rates if hour in hours)
    lines += [
        f"Часов Lighter в расчёте до смены формулы: {before}, после: {after}. "
        "По документации (docs/DATA_SOURCES.md, этап 0) смена касается только рынков с "
        "`funding_premium_multiplier` < 100, крипторынки не меняются.",
        "",
    ]

    lines += ["## 8. Пороги из раздела 6 (чистыми в USD / сделок)", ""]
    lines += [
        "Каждый порог меняется по одному. По этой таблице пороги не выбираются: она показывает, "
        "меняет ли порог знак результата на обоих периодах.",
        "",
    ]
    lines += thresholds(
        config,
        rules,
        lambda strategy, period, changed: evaluate(strategy, period, changed=changed),
        selection,
        validation,
    )

    lines += [
        "## Ограничения",
        "",
        "- Истории стаканов нет: проскальзывание взято из сегодняшних стаканов. В спокойное "
        "и бурное время оно другое.",
        "- Рынки отбираются по сегодняшней ликвидности: это тоже взгляд из будущего.",
        "- Монеты, снятые с торгов за эти 90 дней, в выборку не попали (смещение выживших).",
        "- Свечи Hyperliquid это цены сделок, у Lighter и Extended mark-цены.",
        "- RFQ-рынки Extended не считаются: стакана для исполнения нет.",
        "- Номинал позиции считается постоянным: фандинг начислен на цену входа.",
        "- Просадка посчитана по закрытым сделкам, без переоценки открытых.",
        "- Не учтены: частичное исполнение, перевод залога между биржами, отказ биржи, налоги.",
        "- Один период в 90 дней это один режим рынка.",
        "",
        "## Запросы к базе",
        "",
        "```sql",
        "-- ставки, по которым считались спреды",
        "SELECT venue, count(DISTINCT symbol), count(*), min(hour_ms), max(hour_ms)",
        "FROM funding_history GROUP BY venue;",
        "-- проскальзывание одной ноги на 1000 USD",
        "SELECT venue, symbol, slot_ms, json_extract(slippage, '$.\"1000\"')",
        "FROM book_snapshots ORDER BY venue, symbol, slot_ms;",
        "-- цены",
        "SELECT venue, count(DISTINCT symbol), count(*) FROM price_candles GROUP BY venue;",
        "-- заблокированные пары",
        "SELECT * FROM pair_checks WHERE blocked_since_ms IS NOT NULL;",
        "```",
        "",
    ]
    return "\n".join(lines)


def percentile_float(ordered: Sequence[float], share: float) -> float:
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))] if ordered else 0.0
