"""Формулы 5.1: контрольные примеры посчитаны вручную."""

from decimal import Decimal as D

import pytest

from arb_scanner.strategies import funding as f


def control_cost() -> D:
    fee, none, slip = D("0.00045"), D(0), D("0.0003")
    return f.trade_cost([fee, none, fee, none], [slip] * 4)


def test_control_example_from_the_spec() -> None:
    spread = f.spread_h(D("0.00006"), D("0.000012"))
    cost = control_cost()
    week = D(168)
    assert f.gross_apr(spread) == D("0.42048")
    assert cost == D("0.0021")
    assert f.net_return(spread, week, cost) == D("0.005964")
    apr = f.net_apr(spread, week, cost)
    assert apr.quantize(D("0.00001")) == D("0.31098")
    for leverage, expected in ((1, "0.15549"), (2, "0.31098"), (3, "0.46647")):
        assert f.roc_apr(apr, D(leverage)).quantize(D("0.00001")) == D(expected)
    assert f.breakeven_hours(spread, cost) == D("43.75")


def test_eight_hour_rate_units() -> None:
    hourly = D("0.0001") / 8
    assert hourly == D("0.0000125")
    assert f.gross_apr(hourly) == D("0.1095")


def test_no_breakeven_without_positive_spread() -> None:
    assert f.breakeven_hours(D(0), D("0.002")) is None
    assert f.breakeven_hours(D("-0.00001"), D("0.002")) is None


def test_spread_for_net_apr_is_the_inverse() -> None:
    spread = f.spread_for_net_apr(D("0.30"), D(168), D("0.0021"))
    assert f.net_apr(spread, D(168), D("0.0021")).quantize(D("0.000001")) == D("0.300000")


def test_cost_needs_four_fills() -> None:
    with pytest.raises(ValueError, match="четыре"):
        f.trade_cost([D(0)] * 2, [D(0)] * 4)


@pytest.mark.parametrize("long", [True, False])
def test_at_liquidation_distance_equity_equals_maintenance_margin(long: bool) -> None:
    leverage, margin, entry = D(2), D("0.05"), D(100)
    move = f.liquidation_distance(leverage, margin, long=long)
    price = entry * (1 - move if long else 1 + move)
    equity = entry / leverage + (price - entry if long else entry - price)
    assert abs(equity - margin * price) < D("1e-20")


def test_stability_over_a_window() -> None:
    spreads = [D(x) for x in ("3", "3", "-1", "3", "3", "3", "1", "3")]
    result = f.stability(spreads, D(2))
    assert result.mean == D("2.25")
    assert result.median == D(3)
    assert result.hold_share == D("0.75")  # шесть часов из восьми выше порога
    assert result.reversals == 2
    assert result.median_run_hours == D(2)  # отрезки 2, 3 и 1
    assert result.current_to_mean == D(3) / D("2.25")


def test_stability_counts_in_the_direction_of_the_current_spread() -> None:
    result = f.stability([D(-3), D(3), D(-3)], D(2))
    assert result.hold_share == D(2) / 3
