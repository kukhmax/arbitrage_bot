"""Модуль B, формулы раздела 5.2. Чистые функции: без сети и базы.

APY и ставки это доли за год, сроки в днях, цена PT в базовом активе (на погашении 1).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

YEAR = Decimal(365)
ONE = Decimal(1)


def pt_apy(price: Decimal, days: Decimal) -> Decimal:
    return (ONE / price) ** (YEAR / days) - ONE


def pt_price(apy: Decimal, days: Decimal) -> Decimal:
    return (ONE + apy) ** (-days / YEAR)


def ltv(leverage: Decimal) -> Decimal:
    return ONE - ONE / leverage


def net_apy(
    leverage: Decimal, apy: Decimal, borrow_apy: Decimal, cost: Decimal, days: Decimal
) -> Decimal:
    """Линейная оценка на капитал. cost: доля от размера позиции за вход и выход."""
    return leverage * apy - (leverage - ONE) * borrow_apy - leverage * cost * YEAR / days


def health_factor(leverage: Decimal, lltv: Decimal) -> Decimal | None:
    return None if leverage <= ONE else lltv / ltv(leverage)


def drop_to_liquidation(leverage: Decimal, lltv: Decimal) -> Decimal | None:
    return None if leverage <= ONE else ONE - ltv(leverage) / lltv


def borrow_break_even(leverage: Decimal, apy: Decimal) -> Decimal | None:
    """Ставка займа, при которой доход на капитал равен нулю."""
    return None if leverage <= ONE else leverage * apy / (leverage - ONE)


def price_drop(apy_before: Decimal, apy_after: Decimal, days: Decimal) -> Decimal:
    """На какую долю падает цена PT, если его доходность прыгает."""
    return ONE - pt_price(apy_after, days) / pt_price(apy_before, days)


@dataclass(frozen=True)
class Level:
    """Уровень стакана Pendle: доходность и объём в PT, доступный до неё."""

    apy: Decimal
    amm: Decimal
    limit: Decimal


def max_pool_drop(sell: Sequence[Level], apy_now: Decimal, days: Decimal) -> Decimal | None:
    """Насколько продажи в пул могут уронить цену PT, если выбрать всю его ликвидность."""
    reachable = [level.apy for level in sell if level.amm > 0]
    if not reachable:
        return None
    return max(Decimal(0), price_drop(apy_now, max(reachable), days))


def size_to_drop(
    sell: Sequence[Level], apy_now: Decimal, days: Decimal, drop: Decimal
) -> Decimal | None:
    """Сколько PT надо продать в пул, чтобы цена упала на drop. None: пул так не упадёт.

    Только ликвидность пула: лимитные заявки могут снять в любой момент.
    """
    total, previous = Decimal(0), Decimal(0)
    for level in sell:
        fallen = price_drop(apy_now, level.apy, days)
        if fallen >= drop and fallen > previous:
            return total + level.amm * (drop - previous) / (fallen - previous)
        total += level.amm
        previous = max(previous, fallen)
    return None


def price_impact(
    levels: Sequence[Level], apy_now: Decimal, days: Decimal, size: Decimal
) -> Decimal | None:
    """Насколько средняя цена сделки на size PT отличается от текущей.

    Покупка по Book.buy даёт число не меньше нуля, продажа по Book.sell не больше нуля.
    None: столько не продать и не купить.
    """
    left, cost, apy = size, Decimal(0), apy_now
    for level in levels:
        capacity = level.amm + level.limit
        if capacity <= 0:
            continue
        taken = min(left, capacity)
        end = apy + (level.apy - apy) * taken / capacity
        cost += taken * pt_price((apy + end) / 2, days)
        left -= taken
        apy = end
        if left <= 0:
            return cost / size / pt_price(apy_now, days) - ONE
    return None


class Settings(BaseModel):
    """Пороги и допущения расчёта, все из config.yaml."""

    model_config = ConfigDict(frozen=True)

    leverage: Decimal
    min_hf: Decimal
    min_edge: Decimal
    min_liquidity_usd: Decimal
    days_min: int
    days_max: int
    capital_usd: Decimal
    free_borrow_multiple: Decimal
    yield_shocks: tuple[Decimal, ...]
    depegs: tuple[Decimal, ...]
    borrow_multiplier: Decimal


class Inputs(BaseModel):
    """Всё, что известно о паре «PT и заём под него» на момент расчёта. None это нет данных."""

    model_config = ConfigDict(frozen=True)

    chain_id: int
    market: str
    name: str  # на чём PT, по названию рынка Pendle
    pt: str
    accounting: str  # в этом активе PT гасится один к одному
    debt_token: str
    expiry_ms: int
    protocol: str
    option: str
    debt_symbol: str
    lltv: Decimal
    oracle_pt: str | None
    oracle_underlying: str | None
    days: Decimal
    implied_apy: Decimal | None
    underlying_apy: Decimal | None
    liquidity_usd: Decimal | None
    borrow_now: Decimal | None
    borrow_7d: Decimal | None
    borrow_max_30d: Decimal | None
    free_usd: Decimal | None
    side_cost: Decimal | None  # комиссия и спред Pendle в одну сторону, доля
    impact: Decimal | None  # сдвиг цены от нашего размера
    gas_usd: Decimal | None  # за одну сторону
    usdc_supply_apy: Decimal | None
    max_pool_drop: Decimal | None
    liquidation_size_pt: Decimal | None
    supply_capped: bool
    data_ms: int


class Scenario(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: str  # yield | borrow | depeg
    shock: Decimal
    capital_change: Decimal | None  # разовый убыток капитала, доля
    net_apy: Decimal | None  # годовых на капитал при новой ставке займа
    hf: Decimal | None


class Assessment(BaseModel):
    """Расчёт по одной паре. reasons пуст: это сигнал."""

    model_config = ConfigDict(frozen=True)

    inputs: Inputs
    leverage: Decimal
    cost_unlevered: Decimal | None  # доля позиции за вход и выход
    cost_levered: Decimal | None
    net_unlevered: Decimal | None
    net_levered: Decimal | None
    net_borrow_max: Decimal | None  # на максимальной ставке займа за 30 дней
    edge: Decimal | None
    hf: Decimal | None
    drop_to_liq: Decimal | None
    borrow_break: Decimal | None
    scenarios: tuple[Scenario, ...]
    reasons: tuple[str, ...]
    flags: tuple[str, ...]

    @property
    def passes(self) -> bool:
        return not self.reasons

    @property
    def key(self) -> str:
        i = self.inputs
        return f"{i.chain_id}:{i.market}:{i.protocol}:{i.option}"

    def worst_capital_change(self) -> Scenario | None:
        losses = [s for s in self.scenarios if s.capital_change is not None]
        return min(losses, key=lambda s: s.capital_change or 0, default=None)


def _pct(value: Decimal, places: int = 1) -> str:
    return f"{value * 100:.{places}f}".replace(".", ",") + "%"


def _millions(value: Decimal) -> str:
    return f"{value / 1_000_000:.2f}".replace(".", ",") + " млн USD"


def risk_flags(inputs: Inputs) -> list[str]:
    flags = []
    if inputs.debt_symbol.casefold() != inputs.name.casefold():
        flags.append(
            f"долг в {inputs.debt_symbol}, а PT на {inputs.name}: это ещё ставка на привязку"
        )
    oracle = (inputs.oracle_pt or "").casefold()
    if "linear" in oracle:
        flags.append("оракул PT по линейной кривой: настоящий обвал цены он не заметит")
    elif "twap" in oracle or "market" in oracle:
        flags.append("оракул PT по рынку: цену можно сдвинуть крупной продажей")
    else:
        flags.append("тип оракула PT неизвестен")
    if "market" in (inputs.oracle_underlying or "").casefold():
        flags.append(f"цену {inputs.name} оракул берёт с рынка: отвязка снижает HF")
    return flags


def rejections(inputs: Inputs, settings: Settings, edge: Decimal | None) -> list[str]:
    found = []
    if not settings.days_min <= inputs.days <= settings.days_max:
        found.append(f"срок {inputs.days:.0f} дн. вне {settings.days_min}–{settings.days_max}")
    if inputs.liquidity_usd is None:
        found.append("ликвидность пула неизвестна")
    elif inputs.liquidity_usd < settings.min_liquidity_usd:
        found.append(
            f"пул {_millions(inputs.liquidity_usd)} меньше {_millions(settings.min_liquidity_usd)}"
        )
    debt = (settings.leverage - ONE) * settings.capital_usd
    if inputs.free_usd is None:
        found.append("свободная ликвидность займа неизвестна")
    elif inputs.free_usd < debt * settings.free_borrow_multiple:
        found.append(f"свободно для займа только {inputs.free_usd:.0f} USD")
    if inputs.supply_capped:
        found.append("лимит залога этим PT исчерпан")
    missing = [
        label
        for label, value in (
            ("доходности PT", inputs.implied_apy),
            ("ставки займа за 7 дней", inputs.borrow_7d),
            ("котировки Pendle", inputs.side_cost),
            ("цены газа", inputs.gas_usd),
        )
        if value is None
    ]
    if missing:
        found.append("нет " + ", ".join(missing))
    hf = health_factor(settings.leverage, inputs.lltv)
    if hf is not None and hf < settings.min_hf:
        found.append(f"HF {hf:.2f} ниже {settings.min_hf}")
    if edge is not None and edge < settings.min_edge:
        gain = f"{edge * 100:.2f}".replace(".", ",")
        need = f"{settings.min_edge * 100:.1f}".replace(".", ",")
        found.append(f"выгода к PT без плеча {gain} п.п. меньше {need} п.п.")
    return found


def scenarios(inputs: Inputs, settings: Settings, cost_levered: Decimal | None) -> list[Scenario]:
    leverage, found = settings.leverage, []
    hf = health_factor(leverage, inputs.lltv)
    if inputs.implied_apy is not None and inputs.days > 0:
        for shock in settings.yield_shocks:
            drop = price_drop(inputs.implied_apy, inputs.implied_apy + shock, inputs.days)
            # Досрочный выход: теряем падение цены и ещё раз платим за продажу.
            loss = leverage * (drop + (inputs.side_cost or 0))
            found.append(
                Scenario(
                    kind="yield",
                    shock=shock,
                    capital_change=-loss,
                    net_apy=None,
                    hf=None if hf is None else hf * (ONE - drop),
                )
            )
    if inputs.implied_apy is not None and inputs.borrow_7d is not None and cost_levered is not None:
        found.append(
            Scenario(
                kind="borrow",
                shock=settings.borrow_multiplier,
                capital_change=None,
                net_apy=net_apy(
                    leverage,
                    inputs.implied_apy,
                    inputs.borrow_7d * settings.borrow_multiplier,
                    cost_levered,
                    inputs.days,
                ),
                hf=hf,
            )
        )
    for depeg in settings.depegs:
        # Залог дешевеет на depeg, долг нет: капитал теряет в leverage раз больше.
        found.append(
            Scenario(
                kind="depeg",
                shock=depeg,
                capital_change=-leverage * depeg,
                net_apy=None,
                hf=None if hf is None else hf * (ONE - depeg),
            )
        )
    return found


def assess(inputs: Inputs, settings: Settings) -> Assessment:
    leverage = settings.leverage
    cost_1 = cost_l = net_1 = net_l = net_max = edge = break_even = None
    if inputs.side_cost is not None and inputs.gas_usd is not None and inputs.impact is not None:
        # Держим до погашения: PT покупается со спредом и сдвигом цены, гасится без них.
        buy = inputs.side_cost + inputs.impact
        cost_1 = buy + 2 * inputs.gas_usd / settings.capital_usd
        cost_l = buy + 2 * inputs.gas_usd / (settings.capital_usd * leverage)
    if inputs.implied_apy is not None:
        break_even = borrow_break_even(leverage, inputs.implied_apy)
    if (
        inputs.implied_apy is not None
        and cost_1 is not None
        and cost_l is not None
        and inputs.days > 0
    ):
        net_1 = net_apy(ONE, inputs.implied_apy, Decimal(0), cost_1, inputs.days)
        if inputs.borrow_7d is not None:
            net_l = net_apy(leverage, inputs.implied_apy, inputs.borrow_7d, cost_l, inputs.days)
            edge = net_l - net_1
        if inputs.borrow_max_30d is not None:
            net_max = net_apy(
                leverage, inputs.implied_apy, inputs.borrow_max_30d, cost_l, inputs.days
            )
    reasons = rejections(inputs, settings, edge)
    if net_l is None and not reasons:
        reasons.append("нет данных для расчёта")
    return Assessment(
        inputs=inputs,
        leverage=leverage,
        cost_unlevered=cost_1,
        cost_levered=cost_l,
        net_unlevered=net_1,
        net_levered=net_l,
        net_borrow_max=net_max,
        edge=edge,
        hf=health_factor(leverage, inputs.lltv),
        drop_to_liq=drop_to_liquidation(leverage, inputs.lltv),
        borrow_break=break_even,
        scenarios=tuple(scenarios(inputs, settings, cost_l)),
        reasons=tuple(reasons),
        flags=tuple(risk_flags(inputs)),
    )
