"""Устаревшие и пустые данные помечаются и не участвуют в расчёте."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from helpers import BASE

from arb_scanner.core.models import DataStatus, Reading, usable_asof

MAX_AGE = timedelta(seconds=600)


def reading(value: str | None, seconds: int, key: str = "BTC") -> Reading:
    return Reading(
        source="hl",
        key=key,
        value=None if value is None else Decimal(value),
        observed_at=BASE + timedelta(seconds=seconds),
    )


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (reading("1", -600), DataStatus.OK),
        (reading("1", -601), DataStatus.STALE),
        (reading(None, -1), DataStatus.MISSING),
        (reading("0", -1), DataStatus.OK),  # ноль это значение, а не «нет данных»
        (reading("1", 1), DataStatus.FUTURE),
    ],
)
def test_status(item: Reading, expected: DataStatus) -> None:
    assert item.status(BASE, MAX_AGE) is expected


def test_future_is_invisible() -> None:
    result = usable_asof([reading("1", -10), reading("2", 10)], BASE, MAX_AGE)
    assert result["hl", "BTC"].value == Decimal("1")


def test_latest_empty_value_does_not_fall_back_to_older() -> None:
    assert usable_asof([reading("1", -100), reading(None, -10)], BASE, MAX_AGE) == {}


def test_stale_key_is_excluded() -> None:
    result = usable_asof([reading("1", -700), reading("2", -5, key="ETH")], BASE, MAX_AGE)
    assert set(result) == {("hl", "ETH")}


def test_naive_time_is_rejected() -> None:
    with pytest.raises(ValueError):
        Reading(source="hl", key="BTC", value=None, observed_at=datetime(2026, 12, 25))
