"""Этап 8: показатели, правила решения и отчёт на настоящих виртуальных сделках трёх модулей."""

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
import test_lst
import test_paper
import test_pt
from helpers import BASE
from test_collect import CONFIG_PATH
from test_pt import START, in_loop

from arb_scanner.analysis import final_report as final
from arb_scanner.bot import messages
from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.paper import report
from arb_scanner.pt import store as pt_store

HOUR = timedelta(hours=1)
HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(CONFIG_PATH).model_copy(update={"database_path": tmp_path / "final.db"})


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.database_path)
    db.migrate(conn, now=BASE)
    yield conn
    conn.close()


def since(config: Config, moment: datetime, **changes: Any) -> Config:
    update = {"since": moment, **changes}
    return config.model_copy(update={"final": config.final.model_copy(update=update)})


def trade(number: int, coin: str, start: int, end: int | None, net: str | None, **more: Any) -> Any:
    """Сделка с капиталом 1000 USD; start и end в часах."""
    fields: dict[str, Any] = {"capital": D(1000)} | more
    return final.Trade(
        number,
        coin,
        start * HOUR_MS,
        None if end is None else end * HOUR_MS,
        net=None if net is None else D(net),
        **fields,
    )


def curve(*points: tuple[int, str]) -> tuple[tuple[int, D], ...]:
    return tuple((hour * HOUR_MS, D(value)) for hour, value in points)


# --- показатели на выдуманных сделках ---


def test_drawdown_follows_open_positions_and_closed_results() -> None:
    first = trade(1, "A", 1, 5, "10", curve=curve((1, "-2"), (2, "8"), (3, "3")))
    second = trade(2, "B", 4, None, None, curve=curve((4, "-1"), (6, "-12")))
    # сумма по часам: -2, 8, 3, 2, 9 (первая закрыта с 10), -2: от пика 9 вниз на 11
    assert final.max_drawdown([first, second], 0, 10 * HOUR_MS) == D(11)
    assert final.max_drawdown([first], 0, 10 * HOUR_MS) == D(5)  # с 8 до 3
    assert final.max_drawdown([], 0, HOUR_MS) == 0


def test_capital_and_time_in_market() -> None:
    trades = [
        trade(1, "A", 1, 3, "1"),
        trade(2, "B", 2, 4, "1"),
        trade(3, "C", 6, 6, "1", capital=D(2500)),  # мгновенная сделка тоже занимает капитал
        trade(4, "D", 8, None, None),
    ]
    assert final.peak_capital(trades, 10 * HOUR_MS) == D(2500)
    assert final.peak_capital(trades[:2], 10 * HOUR_MS) == D(2000)
    # заняты часы 1–4 и 8–10 из десяти
    assert final.market_share(trades, 0, 10 * HOUR_MS) == D("0.5")


def statistics(trades: list[Any], *, apy: str | None = "0.036", key: str = "funding") -> Any:
    module = final.Module(key, key, trades, 0)
    return final.statistics(module, 0, 365 * DAY_MS, None if apy is None else D(apy))


def test_statistics_without_best_and_with_doubled_costs() -> None:
    stats = statistics(
        [
            trade(1, "A", 1, 2, "30", costs=D(5)),
            trade(2, "A", 3, 4, "20", costs=D(5)),
            trade(3, "B", 5, 6, "-8", costs=D(5)),
            trade(4, "C", 7, None, None, curve=curve((7, "-2"))),
            trade(5, "D", 7, None, None, curve=curve((7, "100"))),
        ]
    )
    assert (stats.closed, stats.opened, stats.wins) == (3, 2, 2)
    assert stats.closed_net == D(42) and stats.open_value == D(98)
    assert stats.total == D(42)  # открытая прибыль не засчитывается
    assert stats.without_best_trade == D(12)
    assert stats.best_coin == "A" and stats.without_best_coin == D(-8)
    assert stats.doubled == D(27)
    assert stats.aave is not None and round(stats.aave, 2) == D("72.00")  # 3,6% на 2000 за год
    assert stats.annual == D(42) / D(2000)
    losing = statistics([trade(1, "A", 1, None, None, curve=curve((1, "-9")))])
    assert losing.total == D(-9)  # открытый убыток засчитывается


def decide(config: Config, key: str, stats: Any, days: int = 30) -> tuple[str, list[str]]:
    return final.verdict(key, stats, D(days), config)


def test_nothing_is_decided_before_enough_data(config: Config) -> None:
    few = statistics([trade(1, "A", 1, 2, "500")])
    decision, missing = decide(config, "funding", few, days=29)
    assert decision == final.MORE_DATA
    assert missing == ["прошло 29 из 30 дней", "закрыто 1 из 30 сделок"]
    many = [trade(i, f"C{i}", i, i + 1, "1") for i in range(1, 31)]
    assert decide(config, "pt", statistics(many, apy=None, key="pt"))[1] == [
        "нет ставки Aave за период"
    ]
    real = final.real_money("funding", decision, missing)
    assert real.startswith("не переходить")


def test_verdict_rules(config: Config) -> None:
    def thirty(net: str, **more: Any) -> list[Any]:
        return [trade(i, f"C{i}", 2 * i, 2 * i + 1, net, **more) for i in range(1, 31)]

    # 30 × 3 USD на капитал 1000 за год: 90 USD против 36 в Aave
    good = statistics(thirty("3", costs=D(1)))
    assert decide(config, "funding", good) == (final.CONTINUE, [])
    assert final.real_money("funding", final.CONTINUE, []) == "условия постановки выполнены"
    expensive = statistics(thirty("3", costs=D(4)))
    decision, failed = decide(config, "funding", expensive)
    assert decision == final.REWORK and failed == ["не выполнено: плюс при удвоенных издержках"]
    assert decide(config, "pt", statistics(thirty("3"), key="pt")) == (final.CONTINUE, [])
    assert final.real_money("pt", final.CONTINUE, []).startswith("не переходить")
    weak = statistics(thirty("0.5", costs=D(0)))  # 15 USD, меньше Aave
    assert decide(config, "funding", weak)[0] == final.REWORK
    bad = statistics(thirty("-1", costs=D(0)))
    assert decide(config, "funding", bad)[0] == final.CLOSE
    lucky = statistics([*thirty("-1")[:29], trade(99, "X", 100, 101, "500")])
    assert "плюс без лучшей сделки" in decide(config, "funding", lucky)[1][0]


# --- ставка Aave и хранение ---


def test_aave_history_outlives_raw_data(connection: sqlite3.Connection) -> None:
    now_ms = to_ms(START)
    for day in range(40):
        at = now_ms - day * DAY_MS
        pt_store.save_rate(connection, "usdc_supply_apy", at, D("0.04"))
        pt_store.save_rate(connection, "gas_price_wei", at, 1)
    pt_store.compact(connection, now_ms - 30 * DAY_MS)
    counts = dict(connection.execute("SELECT name, count(*) FROM pt_rates GROUP BY name"))
    assert counts == {"usdc_supply_apy": 40, "gas_price_wei": 31}
    assert final.aave_apy(connection, now_ms - 39 * DAY_MS, now_ms) == (D("0.04"), 40)
    assert final.aave_apy(connection, now_ms - 100 * DAY_MS, now_ms) == (None, 40)  # дыры
    assert final.aave_apy(connection, now_ms + DAY_MS, now_ms + 2 * DAY_MS) == (None, 0)


def test_empty_report_is_marked_preliminary(config: Config, connection: sqlite3.Connection) -> None:
    text = final.build(connection, config, now=datetime(2026, 12, 28, tzinfo=UTC))
    assert "Предварительный отчёт: прошло 1,0 из 30 дней" in text
    assert "нет данных" in text and "Закрытых сделок нет." in text
    assert text.count(f"**{final.MORE_DATA}**") == 3
    later = final.build(connection, config, now=datetime(2027, 1, 30, tzinfo=UTC))
    assert "Предварительный" not in later and "закрыто 0 из 30 сделок" in later


def test_yearly_return_waits_for_the_full_period() -> None:
    module = final.Module("funding", "A", [trade(1, "A", 1, None, None, curve=curve((1, "-9")))], 0)

    def row(days: int) -> str:
        stats = final.statistics(module, 0, days * DAY_MS, None)
        lines = final.results_section([(module, stats)], D(days), 30)
        return next(line for line in lines if line.startswith("| Годовых"))

    assert row(1) == "| Годовых на весь капитал | — |"  # иначе издержки входа дали бы около −330%
    assert row(30) == "| Годовых на весь капитал | -11,0% |"


def test_daily_summary_counts_the_days(config: Config) -> None:
    early = messages.measurement_line(config, datetime(2027, 1, 1, 9, tzinfo=UTC))
    assert early == "Замер для итогового решения: день 5 из 30"
    late = messages.measurement_line(config, datetime(2027, 1, 26, 9, tzinfo=UTC))
    assert "итоговый отчёт командой final" in late


# --- на настоящих сделках модулей ---


def closed_total(connection: sqlite3.Connection, key: str, since_ms: int) -> float:
    (value,) = connection.execute(final.CHECK_SQL[key], {"since": since_ms}).fetchone()
    return float(value)


def test_funding_trade_in_the_report(config: Config, connection: sqlite3.Connection) -> None:
    config = since(config, BASE)
    world = test_paper.World(connection, config)
    world.both(0)
    world.step(0)
    world.snapshot(test_paper.HL, 1, "100", slip=("0.0009", "0.0003"))
    world.snapshot(test_paper.LI, 1, "100.1", slip=("0.0002", "0.0009"))
    world.step(1)
    world.rates(test_paper.HL, range(1, 3), "0.00004")
    world.rates(test_paper.LI, range(1, 3), "-0.00001")
    world.both(25)
    world.step(25)

    now = BASE + 3 * HOUR
    held = final.funding_module(connection, to_ms(BASE), to_ms(now)).trades[0]
    assert held.net is None and held.capital == D(1000)
    # после входа: комиссия 0,45 и проскальзывание 0,5; дальше по 0,05 в час
    values = [value for _, value in held.curve]
    assert values[:3] == [D("-0.95"), D("-0.90"), D("-0.85")]
    # в 15:00 виден снимок 14:05: лонг куплен по 100.1, сейчас 100
    assert len(values) == 4 and round(values[3], 3) == D("-1.849")

    world.both(26, "130", "130.2")
    world.step(26)
    world.both(27, "131", "131.2")
    world.step(27)
    _, modules, _, _ = final.collect(connection, config, now=now)
    module, stats = modules[0]
    (done,) = module.trades
    net = report.result(connection, 1).net
    assert stats.closed_net == net and done.expected + sum(done.parts.values()) == net
    assert done.parts["спред оказался другим"] == D("0.02")  # 0,10 вместо 0,08 за два часа
    assert done.costs == D("1.6") and stats.doubled == stats.total - D("1.6")
    assert stats.drawdown == D("0.95") and stats.peak_capital == D(1000)
    assert closed_total(connection, "funding", to_ms(BASE)) == pytest.approx(float(net))
    text = final.build(connection, config, now=now)
    assert "спред оказался другим" in text
    assert "Причины выхода: риск ликвидации (1)." in text


@in_loop
async def test_pt_trade_in_the_report(config: Config, connection: sqlite3.Connection) -> None:
    world = test_pt.World(config, connection)
    await test_pt.open_trade(world)
    world.sources.week = D("0.25")
    world.sources.asset_price = D("0.99")
    await world.cycle(after=HOUR)
    start = to_ms(config.final.since)
    module = final.pt_module(connection, start, to_ms(world.now()))
    (done,) = module.trades
    assert done.net is not None and done.coin == "reUSD (Ethereum)"
    assert float(done.expected + sum(done.parts.values())) == pytest.approx(float(done.net))
    assert done.parts["цена расчётного актива PT изменилась"] < D(-15)  # −1% на 2000 USD
    assert done.parts["цена долгового токена изменилась"] == 0
    assert closed_total(connection, "pt", start) == pytest.approx(float(done.net))
    _, modules, apy, _ = final.collect(connection, config, now=world.now())
    assert apy is not None and D("0.01") < apy < D("0.1")
    assert modules[1][1].drawdown >= -done.net


@in_loop
async def test_lst_trades_in_the_report(config: Config, connection: sqlite3.Connection) -> None:
    world = test_lst.World(config, connection)
    world.sources.jitosol_bonus = D("1.02")
    world.sources.wsteth_bonus = D("1.02")
    await world.cycle()
    await world.cycle(after=HOUR)
    start = to_ms(config.final.since)
    module = final.lst_module(connection, config, start, to_ms(world.now()))
    held, done = sorted(module.trades, key=lambda t: t.net is not None)
    assert held.net is None and held.curve and done.net is not None
    assert held.capital == pytest.approx(D(1500), abs=D("0.01"))  # позиция и маржа шорта
    assert done.capital == pytest.approx(D(1000), abs=D("0.01"))  # ждать нечего, хедж не нужен

    await world.cycle(after=timedelta(days=19))
    module = final.lst_module(connection, config, start, to_ms(world.now()))
    assert all(t.net is not None for t in module.trades) and len(module.trades) == 2
    for item in module.trades:
        assert item.net is not None
        total = item.expected + sum(item.parts.values())
        assert float(total) == pytest.approx(float(item.net))
    net = sum(float(t.net or 0) for t in module.trades)
    assert closed_total(connection, "lst", start) == pytest.approx(net)
    text = final.build(connection, config, now=world.now())
    for part in ("Дисконты LST", "хедж: фандинг и комиссии", "Расход на сервер"):
        assert part in text
