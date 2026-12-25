"""Стакан и проскальзывание: средняя цена исполнения размера против середины."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

Level = tuple[Decimal, Decimal]  # цена, размер в единицах биржи


@dataclass(frozen=True)
class Book:
    bids: tuple[Level, ...]  # лучшие первыми: по убыванию цены
    asks: tuple[Level, ...]  # по возрастанию цены


def make_book(bids: Iterable[Level], asks: Iterable[Level]) -> Book:
    """Отсортировать стороны и убрать пустые уровни."""
    return Book(
        bids=tuple(sorted((x for x in bids if x[0] > 0 and x[1] > 0), reverse=True)),
        asks=tuple(sorted(x for x in asks if x[0] > 0 and x[1] > 0)),
    )


def mid_price(book: Book) -> Decimal | None:
    """Середина между лучшими ценами. Пустая сторона или перехлёст: данных нет."""
    if not book.bids or not book.asks or book.bids[0][0] >= book.asks[0][0]:
        return None
    return (book.bids[0][0] + book.asks[0][0]) / 2


def fill_price(levels: Sequence[Level], notional_usd: Decimal) -> Decimal | None:
    """Средняя цена заявки на notional_usd. Глубины не хватает: None, а не «дёшево»."""
    if notional_usd <= 0:
        raise ValueError("номинал должен быть положительным")
    left = notional_usd
    size = Decimal(0)
    for price, available in levels:
        value = price * available
        if value >= left:
            return notional_usd / (size + left / price)
        left -= value
        size += available
    return None


def slippage(book: Book, notional_usd: Decimal) -> tuple[Decimal | None, Decimal | None]:
    """(покупка, продажа) долей от середины. Оба значения не меньше нуля."""
    mid = mid_price(book)
    if mid is None:
        return None, None
    bought = fill_price(book.asks, notional_usd)
    sold = fill_price(book.bids, notional_usd)
    return (
        None if bought is None else bought / mid - 1,
        None if sold is None else 1 - sold / mid,
    )
