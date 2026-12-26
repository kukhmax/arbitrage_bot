"""Отчёт этапа 3 на маленькой базе: строится целиком, правило вывода работает как заявлено."""

import sqlite3
from collections import Counter
from collections.abc import Iterator
from decimal import Decimal as D
from pathlib import Path

import pytest
from helpers import BASE

from arb_scanner.analysis import backtest as bt
from arb_scanner.analysis import funding_report as report
from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.core.market import CANDLE_MS, HOUR_MS

CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"
DAYS = 12


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """Одна монета на двух биржах: двое суток спред высокий, сутки нулевой."""
    opened = db.connect(tmp_path / "test.db")
    db.migrate(opened, now=BASE)
    end = to_ms(BASE) // HOUR_MS * HOUR_MS
    start = end - (DAYS + 1) * 24 * HOUR_MS
    for venue, rate in (("hyperliquid", "0.0002"), ("lighter", "0")):
        opened.execute(
            "INSERT INTO markets (venue, symbol, venue_ref, coin, multiplier, rfq, "
            "maintenance_margin, first_seen_ms, last_seen_ms) "
            "VALUES (?, 'X', '1', 'X', 1, 0, '0.0125', 0, 0)",
            (venue,),
        )
        opened.execute(
            "INSERT INTO book_snapshots VALUES (?, 'X', 0, 0, NULL, NULL, ?)",
            (venue, '{"1000":{"buy":"0.0003","sell":"0.0003"}}'),
        )
        opened.executemany(
            "INSERT INTO funding_history VALUES (?, 'X', ?, ?, ?, 0)",
            [
                (venue, hour, hour, rate if (hour - start) // HOUR_MS % 72 < 48 else "0")
                for hour in range(start, end + HOUR_MS, HOUR_MS)
            ],
        )
        opened.executemany(
            "INSERT INTO price_candles VALUES (?, 'X', ?, '100', '101', '99', '100')",
            [(venue, open_ms) for open_ms in range(start, end + HOUR_MS, CANDLE_MS)],
        )
    yield opened
    opened.close()


def small_config(min_trades: int) -> Config:
    config = load_config(CONFIG_PATH)
    return config.model_copy(
        update={
            "collection": config.collection.model_copy(update={"history_days": DAYS}),
            "backtest": config.backtest.model_copy(
                update={"validation_days": 4, "min_trades": min_trades}
            ),
        }
    )


@pytest.mark.parametrize("min_trades", [1, 30])
def test_report_builds_from_the_database(connection: sqlite3.Connection, min_trades: int) -> None:
    text = report.build(connection, small_config(min_trades), now=BASE)
    # Двух сделок мало для «да»: без пяти лучших от результата ничего не остаётся.
    assert "## Ответ: данных мало" in text
    assert ("Лучшая на подборе" in text) == (min_trades == 1)
    assert "| доля часов ≥ 50% | — | — |" in text  # порог не относится к мгновенному сигналу
    for number in range(1, 9):
        assert f"## {number}. " in text
    assert "монет 1, пар 1, рынков 2" in text


def test_report_needs_candles(tmp_path: Path) -> None:
    empty = db.connect(tmp_path / "empty.db")
    db.migrate(empty, now=BASE)
    with pytest.raises(ValueError, match="candles"):
        report.build(empty, small_config(30), now=BASE)
    empty.close()


def summary(trades: int, net: str, top: str = "0") -> bt.Summary:
    zero = D(0)
    return bt.Summary(
        trades=trades,
        incomplete=0,
        net=D(net),
        funding=zero,
        basis=zero,
        cost=zero,
        penalty=zero,
        median_net=None,
        win_share=None,
        avg_hours=None,
        top_net=D(top),
        max_open=1,
        avg_open=zero,
        max_drawdown=zero,
        reasons=Counter(),
        period_hours=720,
        held_hours=0,
    )


@pytest.mark.parametrize(
    ("base", "doubled", "expected"),
    [
        (summary(29, "1"), summary(29, "1"), "данных мало"),  # мало сделок
        (summary(30, "1", "0.5"), summary(30, "0.5"), "да"),
        (summary(30, "1", "0.5"), summary(30, "-0.1"), "данных мало"),  # не держит издержки ×2
        (summary(30, "1", "1.5"), summary(30, "0.5"), "данных мало"),  # весь плюс в 5 сделках
        (summary(30, "-1"), summary(30, "-2"), "нет"),
        (summary(30, "0"), summary(30, "-1"), "нет"),
    ],
)
def test_verdict_rule(base: bt.Summary, doubled: bt.Summary, expected: str) -> None:
    strategy = bt.Strategy("s", 1, D("0.3"), D("0.15"))
    assert report.verdict([report.Check(strategy, base, doubled)], 30)[0] == expected
