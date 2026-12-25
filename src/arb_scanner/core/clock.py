"""Время: внутри и в базе только UTC, для человека Europe/Warsaw."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

WARSAW = ZoneInfo("Europe/Warsaw")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_ms(moment: datetime) -> int:
    """Миллисекунды с 1970 года целочисленно. Наивное время не принимается."""
    if moment.tzinfo is None:
        raise ValueError("время без часового пояса")
    return (moment - EPOCH) // timedelta(milliseconds=1)


def from_ms(value: int) -> datetime:
    return EPOCH + timedelta(milliseconds=value)


def format_warsaw(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("время без часового пояса")
    return moment.astimezone(WARSAW).strftime("%d.%m.%Y %H:%M %Z")
