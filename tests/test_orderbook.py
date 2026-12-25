"""Проскальзывание и тикеры: числа проверяются вручную."""

from decimal import Decimal as D

import pytest

from arb_scanner.core.orderbook import make_book, mid_price, slippage
from arb_scanner.core.tickers import canonical, split_ticker

BOOK = make_book(
    bids=[(D(97), D(10)), (D(99), D(1))],  # порядок на входе любой
    asks=[(D(103), D(10)), (D(101), D(1))],
)


def test_average_fill_price_against_mid() -> None:
    assert mid_price(BOOK) == D(100)
    # Покупка на 204: 1 монета по 101 и 1 по 103, средняя 102, это +2% к середине.
    buy, _ = slippage(BOOK, D(204))
    assert buy == D("0.02")
    # Продажа на 196: 1 по 99 и 1 по 97, средняя 98, это -2%.
    _, sell = slippage(BOOK, D(196))
    assert sell == D("0.02")


def test_small_order_pays_half_the_spread() -> None:
    buy, sell = slippage(BOOK, D(10))
    assert buy is not None and sell is not None
    assert buy.quantize(D("0.0001")) == sell.quantize(D("0.0001")) == D("0.0100")


def test_not_enough_depth_is_no_data_not_zero() -> None:
    assert slippage(BOOK, D(5000)) == (None, None)


@pytest.mark.parametrize(
    "book",
    [
        make_book([], [(D(101), D(1))]),
        make_book([(D(102), D(1))], [(D(101), D(1))]),  # перехлёст
        make_book([(D(99), D(0))], [(D(101), D(1))]),  # пустой уровень
    ],
)
def test_broken_book_gives_nothing(book: object) -> None:
    assert slippage(book, D(10)) == (None, None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("BTC", ("BTC", 1)),
        ("kPEPE", ("PEPE", 1000)),
        ("1000PEPE", ("PEPE", 1000)),
        ("1000000MOG", ("MOG", 1_000_000)),
        ("0G", ("0G", 1)),
        ("2Z", ("2Z", 1)),
        ("KAITO", ("KAITO", 1)),  # заглавная K это не приставка
    ],
)
def test_split_ticker(name: str, expected: tuple[str, int]) -> None:
    assert split_ticker(name) == expected


def test_alias_from_config_wins() -> None:
    assert canonical("lighter", "XYZ", "XYZ", {"lighter:XYZ": "ABC"}) == ("ABC", 1)
    assert canonical("extended", "XYZ-USD", "XYZ", {"lighter:XYZ": "ABC"}) == ("XYZ", 1)
