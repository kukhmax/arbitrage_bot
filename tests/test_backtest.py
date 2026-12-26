"""Бэктест на рядах, посчитанных вручную: время выплат, задержка, выходы и отсутствие
заглядывания в будущее."""

from collections.abc import Mapping
from decimal import Decimal as D

from arb_scanner.analysis import backtest as bt
from arb_scanner.core.market import CANDLE_MS, HOUR_MS
from arb_scanner.strategies import funding as f

HOURS = range(0, 60 * HOUR_MS, HOUR_MS)
SPREAD = D("0.000048")
COST = D("0.0021")
INSTANT = bt.Strategy("мгновенный", 1, D("0.30"), D("0.15"))
RULES = bt.Rules(horizon_h=D(168), leverage=D(2), min_liq_distance=D("0.25"))


def prices(moves: Mapping[int, str] | None = None) -> dict[int, bt.Price]:
    """Цена 100; moves: цена с этой получасовой свечи и дальше."""
    result, price = {}, D(100)
    for number in range(len(HOURS) * 2 + 4):
        price = D((moves or {}).get(number, price))
        result[number * CANDLE_MS] = bt.Price(price, price, price)
    return result


def market(
    venue: str,
    rates: Mapping[int, str],
    *,
    taker: str = "0",
    slip: str = "0.0003",
    moves: Mapping[int, str] | None = None,
    missing: tuple[int, ...] = (),
) -> bt.Market:
    """rates: час -> ставка, начиная с него и до следующего указанного."""
    series, rate = {}, D(0)
    for index, hour in enumerate(HOURS):
        rate = D(rates.get(index, rate))
        if index not in missing:
            series[hour] = rate
    return bt.Market(
        venue=venue,
        symbol="X",
        coin="X",
        rates=series,
        prices=prices(moves),
        buy_slip=D(slip),
        sell_slip=D(slip),
        taker=D(taker),
        maker=D(0),
        maintenance=D("0.0125"),
    )


def example_pair(**short: object) -> bt.Pair:
    """Контрольный пример постановки: спред есть с 10-го по 20-й час включительно."""
    a = market("hyperliquid", {10: "0.00006", 21: "0"}, taker="0.00045", **short)  # type: ignore[arg-type]
    b = market("lighter", {10: "0.000012", 21: "0"})
    return bt.Pair(a, b, HOURS)


def trades(
    pair: bt.Pair,
    scenario: bt.Scenario = bt.BASELINE,
    rules: bt.Rules = RULES,
    last: int = len(HOURS) - 1,
    strategy: bt.Strategy = INSTANT,
) -> list[bt.Trade]:
    return bt.simulate([pair], strategy, scenario, rules, 0, last)


def test_one_trade_by_hand() -> None:
    (trade,) = trades(example_pair())
    assert trade.short_venue == "hyperliquid"  # ставка выше: там шорт
    assert (trade.entry_ms, trade.exit_ms) == (10 * HOUR_MS, 21 * HOUR_MS)
    assert trade.funding == 10 * SPREAD  # выплата 10-го часа уже прошла, первая на 11-м
    assert trade.cost == COST
    assert trade.basis == 0
    assert trade.net == 10 * SPREAD - COST
    assert trade.reason == "спред ниже порога"
    assert trade.complete


def test_reversed_rates_open_the_opposite_direction() -> None:
    a = market("hyperliquid", {10: "-0.00006", 21: "0"})
    b = market("lighter", {10: "0", 21: "0"})
    (trade,) = trades(bt.Pair(a, b, HOURS))
    assert (trade.short_venue, trade.long_venue) == ("lighter", "hyperliquid")
    assert trade.funding == 10 * D("0.00006")


def test_delay_of_an_hour_shifts_the_payments() -> None:
    (trade,) = trades(example_pair(), bt.Scenario(delay_min=60))
    # Вход исполнен в 11:00, первая выплата на 12-м часе; выход в 22:00.
    assert trade.funding == 9 * SPREAD


def test_delayed_fill_uses_the_later_price() -> None:
    pair = example_pair(moves={21: "110"})  # свеча 10:30 и дальше
    early = trades(pair, bt.Scenario(delay_min=5))[0]
    late = trades(pair, bt.Scenario(delay_min=30))[0]
    assert early.basis == (D(100) - 110) / 100  # вход по 100, выход по 110: шорт в минусе
    assert late.basis == 0


def test_cost_multiplier_charges_more_without_changing_decisions() -> None:
    base, doubled = (
        trades(example_pair())[0],
        trades(example_pair(), bt.Scenario(cost_multiplier=D(2)))[0],
    )
    assert (doubled.entry_ms, doubled.exit_ms) == (base.entry_ms, base.exit_ms)
    assert doubled.cost == 2 * base.cost


def test_maker_removes_slippage_and_uses_maker_fees() -> None:
    assert trades(example_pair(), bt.Scenario(maker=True))[0].cost == 0


def test_future_rates_do_not_change_past_decisions() -> None:
    changed = bt.Pair(
        market("hyperliquid", {10: "0.00006", 21: "0", 30: "0.01", 40: "-0.01"}, taker="0.00045"),
        market("lighter", {10: "0.000012", 21: "0"}),
        HOURS,
    )
    early = [t for t in trades(changed) if t.exit_ms < 30 * HOUR_MS]
    assert early == trades(example_pair())


def test_position_open_at_the_end_is_closed() -> None:
    (trade,) = trades(example_pair(), last=15)
    assert trade.reason == "конец периода"
    assert trade.funding == 5 * SPREAD


def test_missing_rate_while_holding_excludes_the_trade() -> None:
    (trade,) = trades(example_pair(missing=(13,)))
    assert not trade.complete
    summary = bt.summarize([trade], 59)
    assert (summary.trades, summary.incomplete, summary.net) == (0, 1, D(0))


def test_slippage_above_the_limit_blocks_the_market() -> None:
    limited = bt.Rules(D(168), D(2), D("0.25"), max_slippage=D("0.0002"))
    assert trades(example_pair(), rules=limited) == []


def test_price_move_triggers_risk_exit_and_liquidation() -> None:
    # Шорт 2x с маржой 1,25%: до ликвидации 48%, порог выхода 25% остатка.
    risk = trades(example_pair(moves={26: "130"}))[0]  # свеча 13:00: рост на 30%
    assert (risk.reason, risk.exit_ms, risk.penalty) == ("риск ликвидации", 13 * HOUR_MS, D(0))
    gone = trades(example_pair(moves={25: "160"}))[0]
    assert (gone.reason, gone.penalty) == ("ликвидация", D("0.0125"))
    # Нога закрыта по цене ликвидации (+48%), а не по последней цене (+60%).
    room = f.liquidation_distance(D(2), D("0.0125"), long=False)
    assert abs(gone.basis + room) < D("1e-20")


def test_spike_that_comes_back_still_liquidates_at_the_liquidation_price() -> None:
    spike = trades(example_pair(moves={25: "160", 26: "100"}))[0]
    assert spike.reason == "ликвидация"
    assert spike.basis < D("-0.48")


def test_no_entry_when_the_leg_is_already_too_close_to_liquidation() -> None:
    tight = bt.Rules(D(168), D(2), D("0.49"))  # у шорта с маржой 1,25% запас 48%
    assert trades(example_pair(), rules=tight) == []


def test_compact_candles_read_back_as_decimals() -> None:
    series = bt.Candles({0: "0.00001234 0.0000130 0.000012"})
    assert series[0] == bt.Price(D("0.00001234"), D("0.0000130"), D("0.000012"))
    assert series.get(CANDLE_MS) is None and len(series) == 1


def test_switch_to_a_much_better_pair() -> None:
    a = market("hyperliquid", {10: "0.00006", 41: "0"})
    b = market("lighter", {41: "0"})
    c = market("extended", {20: "-0.0003", 41: "0"})
    pairs = [bt.Pair(a, b, HOURS), bt.Pair(a, c, HOURS)]
    rules = bt.Rules(D(168), D(2), D("0.25"), switch_min_gain_apr=D("0.10"))
    first, second = bt.simulate(pairs, INSTANT, bt.Scenario(), rules, 0, 59)[:2]
    assert (first.reason, first.long_venue, first.exit_ms) == (
        "переход в другую пару",
        "lighter",
        20 * HOUR_MS,
    )
    assert (second.long_venue, second.entry_ms) == ("extended", 20 * HOUR_MS)


def test_stable_signal_needs_the_share_of_hours() -> None:
    stable = bt.Strategy("устойчивый", 10, D("0.10"), D("0.05"), D("0.65"))
    (trade,) = trades(example_pair(), strategy=stable)
    # Седьмой из десяти часов окна выше порога наступает на 16-м часу.
    assert trade.entry_ms == 16 * HOUR_MS


def test_window_helpers_agree_with_the_stability_function() -> None:
    pair = example_pair()
    window = [value for value in pair.spread[8:18] if value is not None]
    threshold = D("0.00001")
    expected = f.stability(window, threshold)
    assert pair.mean(17, 10) == expected.mean
    assert pair.held(17, 10, threshold, 1) == expected.hold_share * 10
    assert pair.mean(8, 10) is None  # окно ещё не набралось


def test_summary_counts_capital_by_the_peak_number_of_positions() -> None:
    (trade,) = trades(example_pair())
    summary = bt.summarize([trade, trade], 100)
    assert summary.max_open == 2
    # Две сделки по 11 часов: доходность в позиции считается на часы обеих.
    assert summary.apr_while_open == summary.net * 8760 / 22
    assert summary.return_on_capital(D(2)) == summary.net * 2 / 4
