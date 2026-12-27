"""Модуль C: дисконт стейкинг-токена к погашению (раздел 5.3). Без сети и базы.

Всё считается в базовой монете, ETH или SOL, а не в долларах.
"""

from collections.abc import Sequence
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

ZERO = Decimal(0)
ONE = Decimal(1)
YEAR_DAYS = Decimal(365)
HOURS_PER_DAY = Decimal(24)

THRESHOLD = "порог"
DEVIATION = "отклонение"
DANGER = "большой дисконт может означать взлом, слэшинг или паузу вывода"


class Model(BaseModel):
    model_config = ConfigDict(frozen=True)


def discount(market: Decimal, fair: Decimal) -> Decimal:
    """discount = 1 − market / fair."""
    return ONE - market / fair


def net(fair: Decimal, redeem_fee: Decimal, buy_price: Decimal, gas: Decimal) -> Decimal:
    """net = fair × (1 − redeem_fee) / buy_price − 1 − gas. gas это доля от вложенного."""
    return fair * (ONE - redeem_fee) / buy_price - ONE - gas


def simple_apr(value: Decimal, wait_days: Decimal) -> Decimal | None:
    """simple_apr = net × 365 / wait_days. Погашение в той же транзакции: годовой нет."""
    return None if wait_days <= 0 else value * YEAR_DAYS / wait_days


def zscore(value: Decimal, history: Sequence[Decimal]) -> Decimal | None:
    """На сколько стандартных отклонений value выше среднего по истории."""
    if len(history) < 2:
        return None
    mean = sum(history, ZERO) / len(history)
    variance = sum(((x - mean) ** 2 for x in history), ZERO) / (len(history) - 1)
    return None if variance == 0 else (value - mean) / variance.sqrt()


def hedged_net(
    value: Decimal, wait_days: Decimal, funding_1h: Decimal | None, hedge_fee: Decimal | None
) -> Decimal | None:
    """Чистыми с шортом перпа на всё ожидание.

    Шорт получает положительную ставку и платит отрицательную. Комиссии и проскальзывание
    открытия и закрытия в hedge_fee. Погашение сразу: хедж не нужен.
    """
    if wait_days <= 0:
        return value
    if funding_1h is None or hedge_fee is None:
        return None
    return value + funding_1h * wait_days * HOURS_PER_DAY - hedge_fee


class Settings(Model):
    min_net: Decimal
    zscore: Decimal
    zscore_min_days: int
    stress_multiplier: Decimal
    max_skew_ms: int


class Inputs(Model):
    token: str
    name: str
    base: str
    data_ms: int  # когда получена котировка
    fair_ms: int  # когда получен курс погашения
    fair: Decimal | None
    price: Decimal | None  # исполнимая цена покупки на size_base
    size_base: Decimal
    venue: str | None
    route: str | None  # queue | burn | reserve | stake | delayed; None: погасить нельзя
    fee: Decimal | None
    wait_days: Decimal | None  # None: срок неизвестен
    stress_fee: Decimal | None  # медленный путь на случай кризиса
    stress_wait_days: Decimal | None
    gas_base: Decimal | None  # вход и погашение вместе
    note: str | None  # почему погасить нельзя
    history: tuple[Decimal, ...]  # дисконты за окно до этого наблюдения, по одному в час
    history_days: int  # за сколько разных суток они собраны
    funding_1h: Decimal | None  # средняя ставка перпа на базовую монету
    hedge_fee: Decimal | None  # открыть и закрыть шорт, доля
    fair_day_ago: Decimal | None
    wait_median_days: Decimal | None
    bunker: bool = False
    pool_stale: bool = False


class Assessment(Model):
    inputs: Inputs
    discount: Decimal | None
    net: Decimal | None
    apr: Decimal | None
    hedged: Decimal | None
    stress_wait_days: Decimal | None
    stress_net: Decimal | None
    stress_apr: Decimal | None
    stress_hedged: Decimal | None
    z: Decimal | None
    signals: tuple[str, ...]  # THRESHOLD, DEVIATION
    reasons: tuple[str, ...]  # почему нет сигнала по порогу
    flags: tuple[str, ...]  # что проверить вручную

    @property
    def passes(self) -> bool:
        """Прошёл порог по чистым: по такому сигналу открывается виртуальная сделка."""
        return THRESHOLD in self.signals


def _percent(value: Decimal) -> str:
    return f"{value * 100:.2f}".replace(".", ",") + "%"


def assess(inputs: Inputs, settings: Settings) -> Assessment:
    reasons: list[str] = []
    skew_ms = abs(inputs.data_ms - inputs.fair_ms)
    fair, price = inputs.fair, inputs.price
    if skew_ms > settings.max_skew_ms:  # пара отбрасывается целиком
        reasons.append(
            f"курс и цена сняты с разрывом {skew_ms / 1000:.0f} с "
            f"(можно {settings.max_skew_ms // 1000})"
        )
        fair = price = None
    elif fair is None:
        reasons.append("нет курса погашения")
    elif price is None:
        reasons.append("нет котировки покупки")

    gas = None if inputs.gas_base is None else inputs.gas_base / inputs.size_base
    found = None if fair is None or price is None else discount(price, fair)

    value = apr = hedged = None
    if inputs.route is None:
        reasons.append(inputs.note or "погасить сейчас нельзя")
    elif inputs.wait_days is None:
        reasons.append("нет срока очереди")
    if gas is None:
        reasons.append("нет цены газа")
    if (
        fair is not None
        and price is not None
        and gas is not None
        and inputs.fee is not None
        and inputs.route is not None
        and inputs.wait_days is not None
    ):
        value = net(fair, inputs.fee, price, gas)
        apr = simple_apr(value, inputs.wait_days)
        hedged = hedged_net(value, inputs.wait_days, inputs.funding_1h, inputs.hedge_fee)

    stress_wait = stress = stress_apr = stress_hedged = None
    if value is not None and inputs.stress_wait_days is not None and inputs.stress_fee is not None:
        assert fair is not None and price is not None and gas is not None
        stress_wait = inputs.stress_wait_days * settings.stress_multiplier
        stress = net(fair, inputs.stress_fee, price, gas)
        stress_apr = simple_apr(stress, stress_wait)
        stress_hedged = hedged_net(stress, stress_wait, inputs.funding_1h, inputs.hedge_fee)

    z = None
    if found is not None and inputs.history_days >= settings.zscore_min_days:
        z = zscore(found, inputs.history)

    signals = []
    if value is not None:
        if value >= settings.min_net:
            signals.append(THRESHOLD)
        else:
            reasons.append(f"чистыми {_percent(value)}, нужно {_percent(settings.min_net)}")
    # Отклонение без заработка это шум: при ровной истории σ крошечная. Когда погасить нельзя,
    # чистых нет, и сообщить стоит только о заметном дисконте: это повод проверить токен.
    worth = value > 0 if value is not None else False
    if inputs.route is None and found is not None:
        worth = found >= settings.min_net
    if z is not None and z >= settings.zscore and worth:
        signals.append(DEVIATION)

    flags: list[str] = []
    if signals:
        flags.append(DANGER)
    if fair is not None and inputs.fair_day_ago is not None and fair < inputs.fair_day_ago:
        flags.append("курс погашения за сутки упал: возможен слэшинг")
    if inputs.bunker:
        flags.append("Lido в режиме bunker: вывод замедлен")
    if (
        inputs.wait_days is not None
        and inputs.wait_median_days is not None
        and inputs.wait_days > 2 * inputs.wait_median_days
        and inputs.wait_days > 1
    ):
        flags.append("очередь вывода вдвое длиннее обычной")
    if inputs.pool_stale:
        flags.append("пул ещё не обновлён в этой эпохе")

    return Assessment(
        inputs=inputs,
        discount=found,
        net=value,
        apr=apr,
        hedged=hedged,
        stress_wait_days=stress_wait,
        stress_net=stress,
        stress_apr=stress_apr,
        stress_hedged=stress_hedged,
        z=z,
        signals=tuple(signals),
        reasons=() if THRESHOLD in signals else tuple(reasons),
        flags=tuple(flags),
    )
