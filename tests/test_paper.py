"""Этап 4: виртуальная сделка на известных числах, сигналы без будущего, карточки и спам."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from helpers import BASE, FakeClock
from test_bot import answers, incoming
from test_collect import CONFIG_PATH, cycle, make_venues

from arb_scanner.analysis import backtest as bt
from arb_scanner.bot import cards, watch
from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.paper import engine, report, signals

SLOT = 300_000
T0 = to_ms(BASE)  # 25.12.2026 12:00 UTC, ровный час
HL, LI = ("hyperliquid", "AAA"), ("lighter", "AAA")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(CONFIG_PATH).model_copy(update={"database_path": tmp_path / "paper.db"})


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.database_path)
    db.migrate(conn, now=BASE)
    yield conn
    conn.close()


class World:
    """Две биржи, монета AAA. Шорт Hyperliquid платят 0.00004 в час, на Lighter ставка 0."""

    def __init__(self, connection: sqlite3.Connection, config: Config) -> None:
        self.connection = connection
        self.config = config
        for venue, symbol in (HL, LI):
            self.market(venue, symbol)
        self.rates(HL, range(-200, 1), "0.00004")
        self.rates(LI, range(-200, 1), "0")

    def market(self, venue: str, symbol: str, coin: str = "AAA", margin: str = "0.01") -> None:
        self.connection.execute(
            "INSERT INTO markets VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?)",
            (venue, symbol, symbol, coin, margin, T0, T0, T0),
        )

    def rates(
        self, key: tuple[str, str], hours: range, rate: str, *, fetched_ms: int | None = None
    ) -> None:
        for offset in hours:
            hour = T0 + offset * HOUR_MS
            self.connection.execute(
                "INSERT OR REPLACE INTO funding_history VALUES (?, ?, ?, ?, ?, ?)",
                (*key, hour, hour, rate, fetched_ms or max(hour, T0) + 60_000),
            )

    def snapshot(
        self,
        key: tuple[str, str],
        slot: int,
        mark: str,
        *,
        rate: str = "0",
        volume: str = "5000000",
        slip: tuple[str | None, str | None] | None = ("0.0001", "0.0001"),
    ) -> None:
        """Снимок окна и стакан (покупка, продажа); slip=None: стакана нет."""
        at = T0 + slot * SLOT
        self.connection.execute(
            "INSERT OR REPLACE INTO perp_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (*key, at, at + 5_000, rate, mark, mark, "1000000", volume),
        )
        if slip is not None:
            table = {"1000": {"buy": slip[0], "sell": slip[1]}}
            self.connection.execute(
                "INSERT OR REPLACE INTO book_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
                (*key, at, at + 60_000, mark, mark, json.dumps(table)),
            )

    def both(
        self, slot: int, short_mark: str = "100", long_mark: str = "100", **kwargs: str
    ) -> None:
        self.snapshot(HL, slot, short_mark, rate=kwargs.get("hl", "0.00004"))
        self.snapshot(LI, slot, long_mark, rate=kwargs.get("li", "0"))

    def step(self, slot: int) -> list[signals.Signal]:
        """Как задача сборщика: снимки записаны, расчёт через четыре минуты после начала окна."""
        now_ms = T0 + slot * SLOT + 240_000
        found = signals.build(self.connection, self.config, now_ms=now_ms)
        signals.save(self.connection, now_ms, found)
        engine.step(
            self.connection, self.config, slot_ms=T0 + slot * SLOT, now_ms=now_ms, signals=found
        )
        return found

    def trades(self) -> list[sqlite3.Row]:
        return self.connection.execute("SELECT * FROM paper_trades ORDER BY id").fetchall()


@pytest.fixture
def world(connection: sqlite3.Connection, config: Config) -> World:
    return World(connection, config)


def now_at(slot: int) -> timedelta:
    return timedelta(milliseconds=slot * SLOT + 240_000)


def test_full_trade_adds_up_by_hand_and_by_sql(world: World) -> None:
    world.both(0)
    world.step(0)
    (trade,) = world.trades()
    assert (trade["state"], trade["short_venue"], trade["long_venue"]) == (
        "pending",
        "hyperliquid",
        "lighter",
    )
    assert world.connection.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 0

    # Вход в следующем окне: шорт продаёт по 100, лонг покупает по 100.1.
    world.snapshot(HL, 1, "100", slip=("0.0009", "0.0003"))
    world.snapshot(LI, 1, "100.1", slip=("0.0002", "0.0009"))
    world.step(1)
    (trade,) = world.trades()
    assert trade["state"] == "open"
    assert trade["entry_ms"] == T0 + SLOT + 5_000

    # Выплаты 13:00 и 14:00 по фактическим ставкам: шорт получает свою, лонг платит свою.
    world.rates(HL, range(1, 3), "0.00004")
    world.rates(LI, range(1, 3), "-0.00001")
    world.both(25)  # 14:05
    world.step(25)
    amounts = world.connection.execute(
        "SELECT leg, amount_usd FROM paper_funding ORDER BY hour_ms, leg"
    ).fetchall()
    assert [(leg, D(value)) for leg, value in amounts] == [
        ("long", D("0.01")),
        ("short", D("0.04")),
    ] * 2

    # Цена ушла на 30% против шорта: до ликвидации меньше 25%, выход в следующем окне.
    world.both(26, "130", "130.2")
    world.step(26)
    (trade,) = world.trades()
    assert (trade["state"], trade["reason"]) == ("closing", "риск ликвидации")
    world.both(27, "131", "131.2")
    world.step(27)
    (trade,) = world.trades()
    assert (trade["state"], trade["funding_complete"]) == ("closed", 1)
    assert trade["exit_ms"] == T0 + 27 * SLOT + 5_000

    totals = report.result(world.connection, trade["id"])
    price = (D(100) - D(131)) / 100 * 1000 + (D("131.2") - D("100.1")) / D("100.1") * 1000
    assert totals.funding == D("0.1")  # 2 часа по (0.00004 + 0.00001) x 1000
    assert totals.price == price.quantize(D("0.00000001"))
    assert totals.fees == D("0.9")  # Hyperliquid 0.045% на вход и выход, Lighter 0
    assert totals.slippage == D("0.7")  # вход 0.3 + 0.2, выход по 0.1
    assert totals.net == totals.funding + totals.price - D("1.6")

    row = world.connection.execute(report.CHECK_SQL, {"id": trade["id"]}).fetchone()
    by_sql = row["funding"] + row["price"] - row["fees"] - row["slippage"] - row["penalty"]
    assert by_sql == pytest.approx(float(totals.net), abs=1e-9)

    text = report.trade_text(world.connection, world.config, trade["id"], full=True)
    assert "Причина: риск ликвидации" in text and "Проверка запросом" in text
    assert text.count("ставка 0,00400% за час: +0,0400") == 2
    assert f"= {report.money(totals.net, 4)} USD" in text
    account = report.account_text(world.connection, world.config, BASE + timedelta(hours=3))
    assert "Закрытых сделок: 1" in account and report.money(totals.net) in account


def test_nothing_is_read_from_the_future(world: World) -> None:
    world.both(0)
    before = signals.build(world.connection, world.config, now_ms=T0 + 240_000)
    assert {s.level for s in before} == {"stable", "now"}

    # Ставка следующего часа, поздно полученная ставка и снимок следующего окна.
    world.rates(HL, range(1, 2), "1")
    world.rates(LI, range(0, 1), "-1", fetched_ms=T0 + HOUR_MS)
    world.connection.execute(
        "DELETE FROM funding_history WHERE venue = 'lighter' AND hour_ms = ?", (T0,)
    )
    world.rates(LI, range(0, 1), "-1", fetched_ms=T0 + HOUR_MS)
    world.both(1, "500", "7")
    after = signals.build(world.connection, world.config, now_ms=T0 + 240_000)

    stable = next(s for s in after if s.level == "stable")
    assert stable.hour_ms == T0 - HOUR_MS  # выплата 12:00 по Lighter ещё не получена
    assert stable.spread == D("0.00004")
    assert next(s for s in after if s.level == "now").spread == D("0.00004")
    assert stable.mismatch == 0


def test_signal_needs_full_window_fresh_data_and_unblocked_pair(world: World) -> None:
    world.both(0)

    def stable(now_ms: int = T0 + 240_000) -> list[signals.Signal]:
        found = signals.build(world.connection, world.config, now_ms=now_ms)
        return [s for s in found if s.level == "stable"]

    (signal,) = stable()
    assert signal.passes and signal.hold_share == 1
    assert signal.cost == D("0.0013")  # комиссии 0.0009 и четыре проскальзывания по 0.0001

    world.connection.execute(
        "INSERT INTO pair_checks VALUES "
        "('hyperliquid', 'AAA', 'lighter', 'AAA', 'AAA', 1, 1, '0.05', '0.05', 0, 0)"
    )
    assert stable() == []
    world.connection.execute("DELETE FROM pair_checks")
    world.connection.execute(
        "DELETE FROM funding_history WHERE venue = 'lighter' AND hour_ms = ?",
        (T0 - 5 * HOUR_MS,),
    )
    assert stable() == []  # одной выплаты в окне нет: это не ноль


def test_stale_rates_or_snapshots_give_no_signal(world: World) -> None:
    world.both(36)  # 15:00, а последняя выплата 12:00
    found = signals.build(world.connection, world.config, now_ms=T0 + 36 * SLOT + 240_000)
    assert [s.level for s in found] == ["now"]
    assert signals.build(world.connection, world.config, now_ms=T0 + 40 * SLOT) == []


def test_thin_book_cancels_entry_until_next_payment(world: World) -> None:
    world.both(0)
    world.step(0)
    world.snapshot(HL, 1, "100", slip=("0.0001", None))  # продать 1000 USD не во что
    world.snapshot(LI, 1, "100")
    world.step(1)
    (trade,) = world.trades()
    assert (trade["state"], trade["reason"]) == ("cancelled", "стакан на входе тоньше допустимого")
    world.both(2)
    world.step(2)
    assert len(world.trades()) == 1  # по той же выплате повторно не входим

    world.rates(HL, range(1, 2), "0.00004")
    world.rates(LI, range(1, 2), "0")
    world.both(13)
    world.step(13)
    assert [t["state"] for t in world.trades()] == ["cancelled", "pending"]


def test_entry_waits_for_data_and_gives_up_after_three_windows(world: World) -> None:
    world.both(0)
    world.step(0)
    for slot in (1, 2, 3):
        world.snapshot(HL, slot, "100")  # Lighter молчит
        world.step(slot)
        assert world.trades()[0]["state"] == "pending"
    world.both(4)
    world.step(4)
    assert world.trades()[0]["state"] == "cancelled"
    assert world.connection.execute("SELECT count(*) FROM paper_fills").fetchone()[0] == 0


def test_same_window_is_processed_once(world: World) -> None:
    world.both(0)
    found = world.step(0)
    for _ in range(2):
        changed = engine.step(
            world.connection, world.config, slot_ms=T0, now_ms=T0 + 250_000, signals=found
        )
        assert changed == 0
    assert [t["state"] for t in world.trades()] == ["pending"]  # в окне сигнала не исполняется


def test_liquidated_leg_closes_at_liquidation_price_and_loses_margin(world: World) -> None:
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)
    world.both(2, "150", "150")  # +50% при запасе шорта 0.49/1.01 = 48,5%
    world.step(2)
    world.both(3, "110", "110")  # цена вернулась, но нога уже закрыта биржей
    world.step(3)
    (trade,) = world.trades()
    assert (trade["state"], trade["reason"], trade["liquidated"]) == (
        "closed",
        "ликвидация",
        "short",
    )
    fill = world.connection.execute(
        "SELECT * FROM paper_fills WHERE leg = 'short' AND action = 'close'"
    ).fetchone()
    assert D(fill["price"]) == pytest.approx(D(100) * (1 + D("0.49") / D("1.01")), abs=D("1e-9"))
    assert D(fill["penalty_usd"]) == 10 and D(fill["slippage_usd"]) == 0


def signal(
    spread: str, *, short: str = "hyperliquid", long: str = "lighter", passes: bool = True
) -> signals.Signal:
    legs = [
        signals.Leg(venue=v, symbol="AAA", maintenance=D("0.01"), volume_24h_usd=D(5_000_000))
        for v in (short, long)
    ]
    return signals.Signal(
        level="stable",
        coin="AAA",
        short=legs[0],
        long=legs[1],
        spread=D(spread),
        spread_now=D(spread),
        hold_share=D(1),
        cost=D("0.0013"),
        room=D("0.48"),
        room_venue=short,
        slippage=D("0.0001"),
        passes=passes,
        hour_ms=T0,
        data_ms=T0,
        mismatch=D(0),
    )


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ([signal("0.00004")], ""),
        ([signal("0.00004", short="lighter", long="hyperliquid")], "разворот знака"),
        ([signal("0.00001")], "спред ниже порога"),
        ([], ""),  # расчёта по паре нет: по ставкам не решаем
        ([signal("0.00004"), signal("0.0002", long="extended")], "переход в другую пару"),
        ([signal("0.00004"), signal("0.0002", long="extended", passes=False)], ""),
    ],
)
def test_exit_reasons_match_the_backtest_rules(
    world: World, found: list[signals.Signal], expected: str
) -> None:
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)
    (trade,) = world.trades()
    entries = engine.entry_prices(world.connection, trade["id"])
    reason, target = engine.exit_decision(trade, entries, dict(entries), found, world.config)
    assert reason == expected
    assert (target is not None) == (expected == "переход в другую пару")


def test_switch_opens_the_new_pair_while_closing_the_old(world: World) -> None:
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)
    world.market("extended", "AAA")
    world.rates(("extended", "AAA"), range(-200, 1), "-0.0002")
    for slot in (2, 3):
        world.both(slot)
        world.snapshot(("extended", "AAA"), slot, "100", rate="-0.0002")
        world.step(slot)
    old, new = world.trades()
    assert (old["state"], old["reason"]) == ("closed", "переход в другую пару")
    assert (new["state"], new["long_venue"]) == ("open", "extended")


def test_new_pair_waits_until_the_old_position_is_closed(world: World) -> None:
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)
    world.market("extended", "AAA")
    world.rates(("extended", "AAA"), range(-200, 1), "-0.0002")
    world.both(2)
    world.snapshot(("extended", "AAA"), 2, "100", rate="-0.0002")
    world.step(2)
    # Lighter замолчал: старую пару не закрыть, значит и новую не открывать.
    world.snapshot(HL, 3, "100")
    world.snapshot(("extended", "AAA"), 3, "100", rate="-0.0002")
    world.step(3)
    assert [t["state"] for t in world.trades()] == ["closing", "pending"]


def test_live_strategy_is_the_backtest_one(config: Config) -> None:
    stable = bt.stable_strategy(config)
    assert (stable.window_h, stable.entry_net_apr, stable.exit_net_apr) == (
        168,
        D("0.10"),
        D("0.05"),
    )
    assert stable.min_hold_share == D("0.65")


def test_card_reproduces_the_example_from_the_task(config: Config) -> None:
    spread = D("0.18") / 8760
    example = signal("0").model_copy(
        update={
            "coin": "COIN",
            "spread": spread,
            "spread_now": D("0.21") / 8760,
            "cost": spread * 168 - D("0.0024"),
            "hold_share": D("0.72"),
            "long": signal("0").long.model_copy(update={"volume_24h_usd": D(200_000)}),
        }
    )
    assert cards.card(example, config, T0 + 40_000).splitlines() == [
        "💱 ФАНДИНГ · устойчивый · COIN",
        "📉 Шорт Hyperliquid / 📈 лонг Lighter",
        "",
        "💰 Чистыми за 7 дней: 0,24% от номинала ноги (≈ +2,40 USD на 1000 USD)",
        "📅 На весь капитал: 6,3% годовых без плеча",
        "↔️ Спред: 21% годовых сейчас, 18% в среднем за 7 дней",
        "⏱ Окупаемость: 2,1 дня · спред держался 72% часов",
        "⚠️ Риски: низкий объём на Lighter",
        "🕒 Данные: 40 секунд назад",
    ]


def test_card_numbers_agree_with_each_other(world: World) -> None:
    world.both(0)
    found = world.step(0)
    stable = next(s for s in found if s.level == "stable")
    text = cards.card(stable, world.config, T0 + 300_000)

    def number(prefix: str) -> float:
        line = next(line for line in text.splitlines() if line.startswith(prefix))
        return float(line.removeprefix(prefix).split("%")[0].split()[0].replace(",", "."))

    net_week = number("💰 Чистыми за 7 дней: ")
    assert net_week == 0.54  # 0.00004 x 168 - 0.0013
    assert "(≈ +5,42 USD на 1000 USD)" in text  # 0,00672 - 0,0013 = 0,542% от 1000
    assert number("📅 На весь капитал: ") == pytest.approx(net_week * 8760 / 168 / 2, abs=0.15)
    assert number("⏱ Окупаемость: ") == pytest.approx(0.0013 / 0.00004 / 24, abs=0.05)
    assert "Спред: 35% годовых сейчас, 35% в среднем" in text  # 0.00004 x 8760


def test_stable_signal_is_not_repeated_without_a_reason(world: World) -> None:
    connection, config = world.connection, world.config

    def check(slot: int, rate: str = "0.00004") -> list[watch.Notice]:
        hour = slot * SLOT // HOUR_MS
        world.rates(HL, range(-200, hour + 1), rate)
        world.rates(LI, range(-200, hour + 1), "0")
        world.both(slot)
        world.step(slot)
        notices = watch.signal_notices(connection, config, BASE + now_at(slot))
        for notice in notices:
            watch.commit(connection, notice)
        return [n for n in notices if n.text.startswith("💱 ФАНДИНГ")]

    assert len(check(0)) == 1
    assert check(1) == []
    assert check(12, "0.00006") == []  # изменилась, но не прошло 4 часов
    assert check(60) == []  # прошло 5 часов, доходность прежняя
    assert len(check(72, "0.00006")) == 1  # прошло время и выросла больше чем на 20%
    assert check(132, "0.00001") == []  # пропал
    assert len(check(144)) == 1  # вернулся после паузы


def test_old_calculation_is_not_sent(world: World) -> None:
    world.both(0)
    world.step(0)
    assert watch.signal_notices(world.connection, world.config, BASE + timedelta(hours=1)) == []


def test_hot_signals_come_as_one_digest_with_a_pause_between(world: World) -> None:
    connection, config = world.connection, world.config

    def check(slot: int) -> list[str]:
        world.step(slot)
        notices = watch.signal_notices(connection, config, BASE + now_at(slot))
        for notice in notices:
            watch.commit(connection, notice)
        return [n.text for n in notices if n.text.startswith("⚡")]

    world.both(0, hl="0.0005")
    (text,) = check(0)
    assert "AAA: шорт Hyperliquid / лонг Lighter · 438% годовых" in text
    assert "был убыточен" in text

    for venue in ("hyperliquid", "lighter"):
        world.market(venue, "BBB", coin="BBB")
    world.both(1, hl="0.0005")
    world.snapshot(("hyperliquid", "BBB"), 1, "5", rate="0.001")
    world.snapshot(("lighter", "BBB"), 1, "5")
    assert check(1) == []  # новая монета ждёт: пауза между сводками не прошла
    world.both(48, hl="0.0005")
    world.snapshot(("hyperliquid", "BBB"), 48, "5", rate="0.001")
    world.snapshot(("lighter", "BBB"), 48, "5")
    (text,) = check(48)  # через 4 часа; AAA не изменился
    assert "BBB" in text and "AAA" not in text

    quiet = config.model_copy(
        update={"alerts": config.alerts.model_copy(update={"hot_digest_min": 0})}
    )
    connection.execute("DELETE FROM bot_state")
    notices = watch.signal_notices(connection, quiet, BASE + now_at(48))
    assert not any(n.text.startswith("⚡") for n in notices)


def test_paper_open_and_close_are_reported_once_and_mute_holds_them(world: World) -> None:
    connection, config = world.connection, world.config
    started = BASE - timedelta(hours=1)
    watch.set_state(connection, "summary_date", "2026-12-25")

    def texts(slot: int) -> list[str]:
        notices = watch.pending(connection, config, BASE + now_at(slot), started)
        for notice in notices:
            watch.commit(connection, notice)
        return [n.text for n in notices if "Виртуальная сделка" in n.text]

    world.both(0)
    world.step(0)
    assert texts(0) == []
    world.both(1)
    world.step(1)
    watch.mute(connection, BASE, 1)
    assert texts(1) == []
    watch.mute(connection, BASE, 0)
    (opened,) = texts(1)
    assert opened.startswith("🆕") and "/paper 1" in opened
    assert texts(1) == []

    world.both(2, "130", "130")
    world.step(2)
    world.both(3, "130", "130")
    world.step(3)
    (closed,) = texts(3)
    assert closed.startswith("🏁") and "Итого: -" in closed and "❌" in closed
    assert "риск ликвидации (цена ушла так" in closed  # причина объяснена словами
    assert texts(4) == []


def test_estimate_of_closing_needs_fresh_prices_and_books(world: World) -> None:
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)
    (trade,) = world.trades()

    def estimate(slot: int) -> D | None:
        now_ms = T0 + slot * SLOT + 240_000
        return report.close_estimate(world.connection, world.config, trade, now_ms)

    assert estimate(1) == D("-1.3")  # цены на месте: весь круг комиссий и проскальзывания
    for key in (HL, LI):  # снимки идут, а стаканов давно нет
        world.snapshot(key, 9, "100", slip=None)
    assert estimate(9) is None


def test_bot_commands(world: World) -> None:
    connection, config = world.connection, world.config
    world.both(0)
    world.step(0)
    world.both(1)
    world.step(1)

    def ask(text: str) -> str:
        ((_, reply),) = answers(config, connection, incoming(text), at=BASE + now_at(1))
        return reply

    top = ask("/top")
    assert "✅ AAA 📌: шорт Hyperliquid / лонг Lighter" in top and "сейчас 35%" in top
    assert ask("/funding").startswith("💱 ФАНДИНГ · устойчивый · AAA")
    one = ask("/funding aaa")
    assert "Hyperliquid 35,0% · Lighter 0,0%" in one and "порог входа пройден" in one
    assert "нет на этих биржах" in ask("/funding ZZZ")
    account = ask("/paper")
    assert "Открытых позиций: 1" in account and "если закрыть сейчас:" in account
    assert ask("/paper 1").startswith("🧾 Сделка #1 · AAA · открыта")
    assert ask("/paper #1").startswith("🧾 Сделка #1")
    assert "Сделки #7 нет" in ask("/paper 7")
    assert "Нужен номер" in ask("/paper всё")


def test_collector_job_computes_signals_after_snapshots(
    connection: sqlite3.Connection, config: Config
) -> None:
    clock = FakeClock()
    paper = cycle(connection, config, make_venues(clock), clock)["paper"]
    assert paper.ok, paper.error
    computed, found = signals.load(connection)
    assert computed == to_ms(clock.utc())
    assert found == []  # ставки бирж одинаковы: спреда нет
