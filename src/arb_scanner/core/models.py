"""Базовые модели. Правила: нет данных это не ноль; будущее не видно."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict


class DataStatus(StrEnum):
    OK = "ok"
    STALE = "stale"  # старше допустимого возраста
    MISSING = "missing"  # значения нет
    FUTURE = "future"  # на момент расчёта ещё не было известно


class Reading(BaseModel):
    """Одно измерение. value=None означает «данных нет», ноль это настоящее значение."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    key: str
    value: Decimal | None
    observed_at: AwareDatetime

    def status(self, at: datetime, max_age: timedelta) -> DataStatus:
        if self.observed_at > at:
            return DataStatus.FUTURE
        if self.value is None:
            return DataStatus.MISSING
        if at - self.observed_at > max_age:
            return DataStatus.STALE
        return DataStatus.OK


def usable_asof(
    readings: Iterable[Reading], at: datetime, max_age: timedelta
) -> dict[tuple[str, str], Reading]:
    """Значения, пригодные для расчёта на момент at.

    Берётся последнее измерение не позже at. Если оно пустое или устарело, ключ
    исключается: откатываться к более старому значению нельзя.
    """
    latest: dict[tuple[str, str], Reading] = {}
    for reading in readings:
        if reading.observed_at > at:
            continue
        key = (reading.source, reading.key)
        if key not in latest or reading.observed_at > latest[key].observed_at:
            latest[key] = reading
    return {
        key: reading
        for key, reading in latest.items()
        if reading.status(at, max_age) is DataStatus.OK
    }
