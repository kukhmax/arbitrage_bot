"""Формулы раздела 5.1 постановки.

Ставка это доля за час, плюс: платит лонг. Шорт открывается там, где ставка выше, лонг там,
где ниже. Доходности это доли (0.31 значит 31%), издержки и результат это доли от номинала
одной ноги.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby, pairwise
from statistics import median

HOURS_PER_YEAR = Decimal(8760)
ZERO = Decimal(0)


def spread_h(r_short: Decimal, r_long: Decimal) -> Decimal:
    return r_short - r_long


def gross_apr(spread: Decimal) -> Decimal:
    return spread * HOURS_PER_YEAR


def trade_cost(fees: Sequence[Decimal], slippages: Sequence[Decimal]) -> Decimal:
    """Комиссии и проскальзывание четырёх исполнений: вход и выход по обеим ногам."""
    if len(fees) != 4 or len(slippages) != 4:
        raise ValueError("нужно ровно четыре исполнения")
    return sum(fees, ZERO) + sum(slippages, ZERO)


def net_return(spread: Decimal, hours: Decimal, cost: Decimal) -> Decimal:
    return spread * hours - cost


def net_apr(spread: Decimal, hours: Decimal, cost: Decimal) -> Decimal:
    """Годовая доходность на номинал одной ноги, если держать hours часов."""
    return net_return(spread, hours, cost) * HOURS_PER_YEAR / hours


def roc_apr(apr: Decimal, leverage: Decimal) -> Decimal:
    """Доходность на весь капитал: залог нужен на обе ноги."""
    return apr * leverage / 2


def breakeven_hours(spread: Decimal, cost: Decimal) -> Decimal | None:
    """Через сколько часов фандинг покроет издержки. None: при таком спреде никогда."""
    return None if spread <= 0 else cost / spread


def spread_for_net_apr(apr: Decimal, hours: Decimal, cost: Decimal) -> Decimal:
    """Какой часовой спред даёт заданный net_apr при сроке hours."""
    return apr / HOURS_PER_YEAR + cost / hours


def liquidation_distance(leverage: Decimal, maintenance_margin: Decimal, *, long: bool) -> Decimal:
    """На какую долю цена должна пойти против ноги до ликвидации (изолированная маржа).

    Залог P/L, ликвидация, когда остаток равен поддерживающей марже от текущей стоимости:
    лонг P(1-1/L)/(1-m), шорт P(1+1/L)/(1+m).
    """
    room = 1 / leverage - maintenance_margin
    return room / (1 - maintenance_margin) if long else room / (1 + maintenance_margin)


@dataclass(frozen=True)
class Stability:
    mean: Decimal
    median: Decimal
    hold_share: Decimal  # доля часов выше порога с тем же знаком, что сейчас
    reversals: int  # сколько раз менялся знак
    median_run_hours: Decimal  # медианный непрерывный отрезок выше порога
    current_to_mean: Decimal | None  # None: среднее равно нулю


def stability(spreads: Sequence[Decimal], threshold: Decimal) -> Stability:
    """Устойчивость по часовым спредам окна (1, 3 или 7 дней), последний это текущий."""
    if not spreads:
        raise ValueError("нет данных")
    current = spreads[-1]
    direction = -1 if current < 0 else 1
    held = [spread * direction > threshold for spread in spreads]
    runs = [sum(1 for _ in group) for above, group in groupby(held) if above]
    signs = [spread > 0 for spread in spreads if spread != 0]
    mean = sum(spreads, ZERO) / len(spreads)
    return Stability(
        mean=mean,
        median=Decimal(median(spreads)),
        hold_share=Decimal(sum(held)) / len(spreads),
        reversals=sum(a != b for a, b in pairwise(signs)),
        median_run_hours=Decimal(median(runs)) if runs else ZERO,
        current_to_mean=None if mean == 0 else current / mean,
    )
