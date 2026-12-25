"""Разбор настоящих ответов бирж: единицы, знак и фильтр рынков."""

import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from helpers import BASE

from arb_scanner.core.errors import BadResponseError
from arb_scanner.core.orderbook import mid_price
from arb_scanner.sources import extended, hyperliquid, lighter

FIXTURES = Path(__file__).parent / "fixtures"
BASE_HOURLY = D("0.0000125")  # 0,01% за 8 часов


def response(name: str) -> Any:
    record = json.loads((FIXTURES / f"{name}.json").read_text(), parse_float=D)
    assert record["status"] == 200
    return record["response"]


def test_hyperliquid_quotes() -> None:
    quotes = {
        q.symbol: q
        for q in hyperliquid.parse_quotes(response("hyperliquid/metaAndAssetCtxs"), BASE)
    }
    assert len(quotes) == 177  # из 235 сняты 58
    btc = quotes["BTC"]
    assert btc.funding_1h == BASE_HOURLY  # уже за час, на 8 не делить
    assert btc.open_interest_usd == D("49522.55708") * D("49444.0")  # из монет в USD
    assert btc.maintenance_margin == D("0.0125")  # половина от 1/40
    assert "kPEPE" in quotes


def test_lighter_current_rate_is_per_8_hours() -> None:
    rates = lighter.parse_current_rates(response("lighter/funding-rates"))
    assert rates[1] == D("0.00009599999999999999") / 8  # BTC, только своя биржа
    assert rates[1].quantize(D("0.000001")) == D("0.000012")


def test_lighter_history_is_percent_with_direction() -> None:
    payload = response("lighter/fundings_BTC")
    first = lighter.parse_funding(payload)[0]
    assert first.rate_1h == D("0.000012")  # 0.0012 это проценты
    # Независимая проверка: value это выплата в USD на монету, value/цена равно доле.
    implied = D(payload["fundings"][0]["value"]) / D(49_460)
    assert abs(implied / first.rate_1h - 1) < D("0.05")
    mixed = response("lighter/fundings_sign_AAVE")
    signs = [point.rate_1h > 0 for point in lighter.parse_funding(mixed)]
    assert signs == [row["direction"] == "long" for row in mixed["fundings"]]
    assert True in signs and False in signs


def test_lighter_quotes_keep_crypto_and_count_one_side_of_open_interest() -> None:
    payload = response("lighter/orderBookDetails")
    quotes = lighter.parse_quotes(payload, {}, BASE)
    assert quotes and all(q.funding_1h is None for q in quotes)  # нет ставки это не ноль
    op = next(q for q in quotes if q.symbol == "OP")
    assert op.open_interest_usd == D("1543534.2") * D("0.06462")
    assert op.maintenance_margin == D("0.0399")
    payload["order_book_details"][0]["strategy_index"] = 5  # акции
    assert "OP" not in {q.symbol for q in lighter.parse_quotes(payload, {}, BASE)}


def test_extended_quotes_keep_active_crypto_perps() -> None:
    payload = response("extended/markets")
    quotes = extended.parse_quotes(payload, BASE)
    categories = {m["name"]: m["category"] for m in payload["data"]}
    assert quotes and all(categories[q.symbol] == "Crypto" for q in quotes)
    ena = next(q for q in quotes if q.symbol == "ENA-USD")
    assert ena.name == "ENA" and not ena.rfq
    assert ena.funding_1h == D("0.000013")
    assert ena.open_interest_usd == D("752842.222667")  # уже в USD
    assert ena.maintenance_margin == D("0.01")


def test_all_three_venues_give_hourly_btc_funding_of_the_same_order() -> None:
    hl = next(
        q
        for q in hyperliquid.parse_quotes(response("hyperliquid/metaAndAssetCtxs"), BASE)
        if q.symbol == "BTC"
    ).funding_1h
    li = lighter.parse_current_rates(response("lighter/funding-rates"))[1]
    ex = extended.parse_funding(response("extended/funding_BTC"))[0].rate_1h
    for rate in (hl, li, ex):
        assert rate is not None and BASE_HOURLY / 2 < rate < BASE_HOURLY * 2


@pytest.mark.parametrize(
    ("parser", "name"),
    [
        (hyperliquid.parse_book, "hyperliquid/l2Book_BTC"),
        (lighter.parse_book, "lighter/orderBookOrders_250_BTC"),
        (extended.parse_book, "extended/orderbook_BTC"),
        (extended.parse_book, "extended/orderbook_rfq_kBOME"),
    ],
)
def test_books_are_sorted_and_not_crossed(parser: Any, name: str) -> None:
    book = parser(response(name))
    assert mid_price(book) is not None
    assert [p for p, _ in book.bids] == sorted((p for p, _ in book.bids), reverse=True)
    assert [p for p, _ in book.asks] == sorted(p for p, _ in book.asks)


def test_history_parsers() -> None:
    assert len(hyperliquid.parse_funding(response("hyperliquid/fundingHistory_window_BTC"))) == 10
    assert lighter.parse_funding(response("lighter/fundings_page_BTC"))
    assert extended.parse_funding(response("extended/funding_rfq_kBOME"))


@pytest.mark.parametrize(
    ("parser", "payload"),
    [
        (hyperliquid.parse_funding, [{"time": 1, "fundingRate": "NaN"}]),
        (lighter.parse_funding, {"fundings": [{"timestamp": 1, "rate": "0.1", "direction": "?"}]}),
        (extended.parse_funding, {"status": "ERROR", "data": []}),
        (hyperliquid.parse_book, {"levels": "нет"}),
    ],
)
def test_unexpected_shape_is_a_source_error(parser: Any, payload: Any) -> None:
    with pytest.raises(BadResponseError):
        parser(payload)


def test_suspicious_market_name_is_rejected() -> None:
    payload = response("extended/markets")
    payload["data"][0]["name"] = "../admin?x=1"
    with pytest.raises(BadResponseError):
        extended.parse_quotes(payload, BASE)
