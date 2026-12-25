"""Строгий разбор ответов перп-бирж."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from arb_scanner.core.clock import utc_now
from arb_scanner.core.errors import BadResponseError

# Имя рынка попадает в путь запроса, поэтому посторонние символы не принимаются.
SYMBOL = re.compile(r"[A-Za-z0-9_.\-]+")

Now = Callable[[], datetime]


class VenueBase:
    def __init__(self, now: Now = utc_now) -> None:
        self._now = now


def number(value: Any) -> Decimal | None:
    """Число из ответа. Пусто это None, мусор это ошибка, а не ноль."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"вместо числа {value!r}")
    result = Decimal(value)
    if not result.is_finite():
        raise ValueError(f"недопустимое число {value!r}")
    return result


def required(value: Any) -> Decimal:
    result = number(value)
    if result is None:
        raise ValueError("пустое обязательное число")
    return result


def checked_symbol(value: Any) -> str:
    if not isinstance(value, str) or not SYMBOL.fullmatch(value):
        raise ValueError(f"подозрительное имя рынка {value!r}")
    return value


@contextmanager
def parsing(source: str) -> Iterator[None]:
    """Любое расхождение формы ответа с ожидаемой становится ошибкой источника."""
    try:
        yield
    except (KeyError, IndexError, TypeError, ValueError, InvalidOperation) as error:
        raise BadResponseError(source, f"{type(error).__name__}: {error}") from error
