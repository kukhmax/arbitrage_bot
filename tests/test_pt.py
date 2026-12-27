"""Модуль B: контрольные примеры 5.2, разбор ответов и виртуальная сделка на сохранённых ответах."""

import asyncio
import functools
import json
import sqlite3
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import FakeClock, make_client
from test_collect import CONFIG_PATH

from arb_scanner.analysis import pt_analysis
from arb_scanner.bot import pt_cards, watch
from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.core.runner import run_cycle
from arb_scanner.pt import collect, report, signals, store
from arb_scanner.sources import aave, ethereum, morpho, pendle
from arb_scanner.strategies import pt_carry as p

FIXTURES = Path(__file__).resolve().parent / "fixtures"
START = datetime(2026, 12, 27, 13, 0, tzinfo=UTC)
REUSD = "0x081e16e607d66c87066ec56aa82dc98844bcb411"
USDT_MARKET = "0xcafdf03ed1f5eeb2cce2107dd0ba55faa56b86757b8b4737dccc3b0734acf7ec"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
ACCOUNTING = "0xae8fc9288685516d2eca717056ca69303b348752"


def in_loop(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    """Асинхронный тест без лишней зависимости: pytest видит обычную функцию."""

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return run


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"), parse_float=D)[
        "response"
    ]


def close(value: D, percent: str, places: int = 3) -> bool:
    return round(value * 100, places) == D(percent)


# --- формулы и контрольные примеры раздела 5.2 ---

PRICE, DAYS, BORROW, LLTV, COST = D("0.97"), D(120), D("0.055"), D("0.915"), D("0.004")


def test_control_example_without_and_with_leverage() -> None:
    apy = p.pt_apy(PRICE, DAYS)
    assert close(apy, "9.707")
    assert close(p.net_apy(D(1), apy, BORROW, D(0), DAYS), "9.707")
    assert close(p.net_apy(D(1), apy, BORROW, COST, DAYS), "8.491")
    assert close(p.net_apy(D(2), apy, BORROW, D(0), DAYS), "13.915")
    assert close(p.net_apy(D(2), apy, BORROW, COST, DAYS), "11.481")
    assert close(p.net_apy(D(3), apy, BORROW, D(0), DAYS), "18.122")
    assert close(p.net_apy(D(3), apy, BORROW, COST, DAYS), "14.472")


def test_control_example_liquidation_and_break_even() -> None:
    apy = p.pt_apy(PRICE, DAYS)
    two = (p.health_factor(D(2), LLTV), p.drop_to_liquidation(D(2), LLTV))
    three = (p.health_factor(D(3), LLTV), p.drop_to_liquidation(D(3), LLTV))
    assert two[0] == D("1.83") and three[0] is not None and round(three[0], 4) == D("1.3725")
    assert two[1] is not None and close(two[1], "45.36", 2)
    assert three[1] is not None and close(three[1], "27.14", 2)
    breaks = (p.borrow_break_even(D(2), apy), p.borrow_break_even(D(3), apy))
    assert breaks[0] is not None and close(breaks[0], "19.415")
    assert breaks[1] is not None and close(breaks[1], "14.561")
    assert p.health_factor(D(1), LLTV) is None and p.borrow_break_even(D(1), apy) is None


def test_control_example_stress_price() -> None:
    days = D(107)
    assert round(p.pt_price(D("0.11"), days), 5) == D("0.96987")
    assert round(p.pt_price(D("0.20"), days), 5) == D("0.94796")
    assert close(p.price_drop(D("0.11"), D("0.20"), days), "2.26", 2)
    assert close(p.price_drop(D("0.11"), D("0.25"), days), "3.42", 2)
    assert round(p.pt_price(p.pt_apy(PRICE, DAYS), DAYS), 10) == PRICE


def test_book_impact_and_size_to_move_the_price() -> None:
    days = D(365)  # цена = 1 / (1 + доходность)
    sell = [p.Level(D("0.10"), D(1000), D(5000)), p.Level(D("0.20"), D(1000), D(0))]
    apy = D("0.05")
    half = p.size_to_drop(sell, apy, days, p.price_drop(apy, D("0.10"), days) / 2)
    assert half is not None and round(half) == 500  # половина первого уровня, заявки не в счёт
    assert p.size_to_drop(sell, apy, days, D("0.5")) is None
    assert p.max_pool_drop(sell, apy, days) == p.price_drop(apy, D("0.20"), days)
    buy = [p.Level(D("0.04"), D(1000), D(0))]
    impact = p.price_impact(buy, apy, days, D(500))
    assert impact is not None and 0 < impact < D("0.01")
    down = p.price_impact(sell, apy, days, D(500))
    assert down is not None and -D("0.01") < down < 0
    assert p.price_impact(buy, apy, days, D(2000)) is None


# --- разбор сохранённых ответов ---


def test_pendle_responses() -> None:
    total, markets = pendle.parse_markets(fixture("pendle/s6_markets_active"))
    reusd = next(m for m in markets if m.market == REUSD)
    assert total == 84 and reusd.name == "reUSD" and reusd.chain_id == 1
    assert reusd.implied_apy is not None and close(reusd.implied_apy, "8.199")
    assert reusd.accounting == ACCOUNTING and reusd.liquidity_usd is not None
    assert reusd.expiry_ms == to_ms(datetime(2027, 5, 20, tzinfo=UTC))
    cost = pendle.parse_swap(fixture("pendle/s6_swap_reusd"))
    assert cost is not None and D("0.0005") < cost < D("0.0015")  # около feeRate × T/365
    book = pendle.parse_book(fixture("pendle/s6_book_reusd"), 18)
    assert book.sell[0].apy == D("0.09") and D(386_000) < book.sell[0].amm < D(388_000)
    assert book.buy[0].apy == D("0.08") and book.buy[0].limit > D(4_000_000)
    assert pendle.parse_decimals(fixture("pendle/s6_assets")) == {(1, reusd.pt): 18}
    assert pendle.parse_prices(fixture("pendle/s6_prices"))[(1, reusd.pt)] < 1
    assert pendle.parse_prices({"prices": {f"1-{reusd.pt}": None}}) == {}  # пустое это не ноль
    assert pendle.parse_history(fixture("pendle/s6_history_reusd"))[-1][1] > D("0.08")
    options = pendle.parse_loops(fixture("pendle/s6_loops"))
    usdt = next(o for o in options if o.debt_symbol == "USDT")
    assert usdt.morpho_market == USDT_MARKET and usdt.debt_decimals == 6
    assert usdt.oracle_pt == "Linear Discount Oracle"


def test_morpho_aave_and_gas_responses() -> None:
    cursor, markets = morpho.parse_markets(fixture("morpho/s6_markets_by_collateral"))
    assert cursor is None and {m.lltv for m in markets} == {D("0.915")}
    now, week = morpho.parse_averages(fixture("morpho/s6_apy_averages"))
    assert now is not None and week is not None and 0 < week < D("0.5")
    assert morpho.parse_free(fixture("morpho/s6_liquidity")) == D("2111217917161")
    assert len(morpho.parse_days(fixture("morpho/s6_apy_history"))) == 18

    pt = "0x257561233419039bec3a28be717d14b4f490883d"
    found = aave.parse_markets(fixture("aave/s6_markets"), {(9745, pt)})
    assert {o.debt_symbol for o in found.options} == {"USDT0", "USDe", "GHO"}
    assert {o.lltv for o in found.options} == {D("0.92")}  # порог берётся из E-Mode
    assert found.usdc_supply_apy is not None and close(found.usdc_supply_apy, "3.655")
    days = aave.parse_history(fixture("aave/s6_borrow_history"))
    assert len(days) == 8 and all(D("0.04") < rate < D("0.06") for _, rate in days)
    assert ethereum.parse_gas_price(fixture("ethereum/s6_gas_price")) > 0


# --- расчёт по паре ---


def settings(config: Config) -> p.Settings:
    return signals.settings_from(config)


def make_inputs(**changes: Any) -> p.Inputs:
    base: dict[str, Any] = {
        "chain_id": 1,
        "market": REUSD,
        "name": "reUSD",
        "pt": "0x" + "1" * 40,
        "accounting": ACCOUNTING,
        "debt_token": "0x" + "2" * 40,
        "expiry_ms": 0,
        "protocol": "morpho",
        "option": USDT_MARKET,
        "debt_symbol": "USDT",
        "lltv": D("0.915"),
        "oracle_pt": "Linear Discount Oracle",
        "oracle_underlying": None,
        "days": D(120),
        "implied_apy": p.pt_apy(PRICE, DAYS),
        "underlying_apy": D("0.08"),
        "liquidity_usd": D(6_000_000),
        "borrow_now": BORROW,
        "borrow_7d": BORROW,
        "borrow_max_30d": D("0.09"),
        "free_usd": D(100_000),
        "side_cost": D("0.001"),
        "impact": D(0),
        "gas_usd": D("0.5"),
        "usdc_supply_apy": D("0.036"),
        "max_pool_drop": D("0.03"),
        "liquidation_size_pt": None,
        "supply_capped": False,
        "data_ms": 0,
    }
    return p.Inputs(**(base | changes))


@pytest.fixture
def config(tmp_path: Path) -> Config:
    loaded = load_config(CONFIG_PATH)
    return loaded.model_copy(update={"database_path": tmp_path / "pt.db"})


def test_signal_shows_unlevered_worst_case_and_risks(config: Config) -> None:
    result = p.assess(make_inputs(), settings(config))
    assert result.passes and result.net_unlevered is not None and result.net_levered is not None
    assert result.net_levered - result.net_unlevered == result.edge
    assert result.net_borrow_max is not None and result.net_borrow_max < result.net_levered
    worst = result.worst_capital_change()
    assert worst is not None and worst.capital_change is not None and worst.capital_change < 0
    assert any("привязку" in flag for flag in result.flags)
    assert any("линейной" in flag for flag in result.flags)
    market_oracle = p.assess(make_inputs(oracle_underlying="Market Price Oracle"), settings(config))
    assert any("отвязка снижает HF" in flag for flag in market_oracle.flags)
    kinds = [(s.kind, s.shock) for s in result.scenarios]
    assert kinds == [
        ("yield", D("0.05")),
        ("yield", D("0.1")),
        ("yield", D("0.15")),
        ("borrow", D(2)),
        ("depeg", D("0.01")),
        ("depeg", D("0.03")),
        ("depeg", D("0.05")),
    ]
    assert result.scenarios[-1].capital_change == D("-0.10")  # отвязка 5% при плече 2
    text = pt_cards.card(result, 60_000)
    for part in ("Без плеча", "Худший сценарий", "Риски", "ставка займа ×2"):
        assert part in text


def test_missing_data_is_not_zero(config: Config) -> None:
    for field, label in (
        ("borrow_7d", "ставки займа за 7 дней"),
        ("side_cost", "котировки Pendle"),
        ("gas_usd", "цены газа"),
        ("implied_apy", "доходности PT"),
    ):
        result = p.assess(make_inputs(**{field: None}), settings(config))
        assert not result.passes and result.net_levered is None, field
        assert any(label in reason for reason in result.reasons), field
    assert "свободная ликвидность" in " ".join(
        p.assess(make_inputs(free_usd=None), settings(config)).reasons
    )


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"days": D(10)}, "вне 14–180"),
        ({"liquidity_usd": D(3_000_000)}, "меньше 5,00 млн USD"),
        ({"free_usd": D(9_000)}, "свободно для займа только 9000"),
        ({"supply_capped": True}, "лимит залога"),
        ({"lltv": D("0.625")}, "HF 1.25 ниже 1.3"),
        ({"borrow_7d": D("0.09")}, "выгода к PT без плеча"),
    ],
)
def test_rejections(config: Config, changes: dict[str, Any], reason: str) -> None:
    result = p.assess(make_inputs(**changes), settings(config))
    assert not result.passes and any(reason in text for text in result.reasons), result.reasons


# --- сбор, сигнал и виртуальная сделка на сохранённых ответах ---


class Sources:
    """Ответы из фикстур. Поля можно менять между циклами."""

    def __init__(self) -> None:
        self.week = D("0.043")  # ставка USDT за 7 дней: с ней есть сигнал
        self.asset_price = D("0.999765")
        self.broken: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        if any(part in path for part in self.broken):
            return httpx.Response(403, json={"error": "blocked"})
        body = self.answer(path, request)
        if body is None:
            return httpx.Response(400, json={"error": "Unsupported chain_id"})
        return httpx.Response(200, content=json.dumps(body, default=float))

    def answer(self, path: str, request: httpx.Request) -> Any:
        query = request.url.params
        if path == "v2/markets/all":
            return fixture("pendle/s6_markets_active") | {"total": 2}
        if path == "v2/pt-looping/loop/pts/looping":
            return fixture("pendle/s6_loops")
        if path == "v1/prices/assets":
            prices = {}
            for key in query["ids"].split(","):
                address = key.split("-")[1]
                prices[key] = "3000" if address == WETH else "1"
                if address == ACCOUNTING:
                    prices[key] = str(self.asset_price)
            return {"prices": prices}
        if path == "v1/assets/all":
            return fixture("pendle/s6_assets")
        if path.endswith("swapping-prices"):
            return fixture("pendle/s6_swap_reusd")
        if path.startswith("v2/limit-orders/book"):
            return fixture("pendle/s6_book_reusd")
        if path.endswith("historical-data"):
            return fixture("pendle/s6_history_reusd")
        if path == "v0/blue/markets":
            return fixture("morpho/s6_markets_by_collateral") if query["chain_id"] == "1" else None
        if path.endswith("apy-averages"):
            answer = fixture("morpho/s6_apy_averages")
            if USDT_MARKET in path:
                rates = answer["data"]["borrow_apy_averages"]
                rates["6h"] = rates["7d"] = str(self.week)
            return answer
        if path.endswith("liquidity"):
            return fixture("morpho/s6_liquidity")
        if path.endswith("apy/history"):
            return fixture("morpho/s6_apy_history")
        if path == "graphql":
            text = json.loads(request.content)["query"]
            if "borrowAPYHistory" in text:
                return fixture("aave/s6_borrow_history")
            if "eModeCategories" in text:
                return fixture("aave/s6_markets")
            return {"data": {"chains": [{"chainId": c, "isTestnet": False} for c in (1, 9745)]}}
        return fixture("ethereum/s6_gas_price")


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.database_path)
    db.migrate(conn, now=START)
    yield conn
    conn.close()


class World:
    def __init__(self, config: Config, connection: sqlite3.Connection) -> None:
        self.config, self.connection = config, connection
        self.clock, self.sources = FakeClock(), Sources()

    def now(self) -> datetime:
        return START + timedelta(seconds=self.clock.seconds)

    async def cycle(self, *, after: timedelta = timedelta(0)) -> dict[str, str | None]:
        self.clock.seconds += after.total_seconds()
        clients = {
            name: make_client(self.sources, self.clock, name=name)
            for name in ("pendle", "morpho", "aave", "ethereum_rpc")
        }
        apis = collect.Apis(
            pendle.Pendle(clients["pendle"]),
            morpho.Morpho(clients["morpho"]),
            aave.Aave(clients["aave"]),
            ethereum.EthereumRpc(clients["ethereum_rpc"]),
        )
        jobs = collect.build_jobs(self.config, self.connection, apis, now=self.now)
        results = await run_cycle(jobs, self.connection, timeout_s=30, interval_s=300, now=self.now)
        for client in clients.values():
            await client.__aexit__(None, None, None)
        return {r.source: r.error for r in results}

    def trades(self) -> list[sqlite3.Row]:
        return self.connection.execute("SELECT * FROM pt_trades ORDER BY id").fetchall()


@pytest.fixture
def world(config: Config, connection: sqlite3.Connection) -> World:
    return World(config, connection)


async def open_trade(world: World) -> sqlite3.Row:
    assert set((await world.cycle()).values()) == {None}
    await world.cycle(after=timedelta(hours=1))
    (trade,) = world.trades()
    assert trade["state"] == "open"
    return trade


@in_loop
async def test_first_cycle_signals_and_waits_for_the_next_data(world: World) -> None:
    errors = await world.cycle()
    assert set(errors.values()) == {None}
    computed, items = signals.load(world.connection)
    assert computed == to_ms(world.now())
    best = items[0]
    assert best.passes and best.inputs.debt_symbol == "USDT" and best.inputs.option == USDT_MARKET
    assert best.inputs.oracle_pt == "Linear Discount Oracle"
    assert best.inputs.liquidation_size_pt is None  # пул не уведёт цену на 45%
    other = next(x for x in items if x.inputs.debt_symbol == "USDC" and x.inputs.chain_id == 1)
    assert not other.passes
    assert {x.inputs.protocol for x in items} == {"morpho", "aave"}
    (trade,) = world.trades()
    assert trade["state"] == "pending"

    await world.cycle(after=timedelta(minutes=5))  # новых данных нет: вход не выполняется
    assert world.trades()[0]["state"] == "pending"


@in_loop
async def test_entry_uses_later_data_and_records_every_number(world: World) -> None:
    trade = await open_trade(world)
    assert trade["entry_ms"] > trade["signal_ms"]
    amount = D(trade["pt_amount"])
    assert D(2040) < amount < D(2080)  # 2000 USD по цене около 0,97 минус издержки
    assert D(trade["debt_tokens"]) == D(1000)
    (marks,) = world.connection.execute("SELECT count(*) FROM pt_marks").fetchone()
    assert marks == 1  # тем же проходом сделка не переоценивается
    value = report.paper_value(world.connection, trade)
    assert value is not None and D(-6) < value < 0  # только спред и газ
    assert "PT-сделка #1" in report.trade_text(world.connection, 1, full=True)
    assert "открытых позиций: 1" in "\n".join(report.account_lines(world.connection))


@in_loop
async def test_borrow_spike_closes_the_trade_and_sql_confirms_the_result(world: World) -> None:
    await open_trade(world)
    world.sources.week = D("0.25")  # выше 2 × 8,2%
    await world.cycle(after=timedelta(hours=1))
    (trade,) = world.trades()
    assert trade["state"] == "closed" and "безубыточности" in trade["reason"]
    assert D(trade["exit_pt_price"]) < 1 and D(trade["pnl_usd"]) < 0
    query = "SELECT total(interest_tokens) FROM pt_marks WHERE trade_id = 1"
    (interest,) = world.connection.execute(query).fetchone()
    assert 0.02 < interest < 0.04  # 1000 × 25% × 1 час
    check = world.connection.execute(report.CHECK_SQL, {"id": 1}).fetchone()
    assert check["pnl"] == pytest.approx(float(D(trade["pnl_usd"])))
    assert check["repaid"] == pytest.approx(float(D(trade["repaid_usd"])))
    assert "Проверка SQL" in report.trade_text(world.connection, 1)

    await world.cycle(after=timedelta(hours=1))  # повторный вход не раньше чем через сутки
    assert len(world.trades()) == 1


@in_loop
async def test_depeg_below_min_hf_closes_the_trade(world: World) -> None:
    await open_trade(world)
    world.sources.asset_price = D("0.6")
    await world.cycle(after=timedelta(hours=1))
    (trade,) = world.trades()
    assert trade["state"] == "closed" and trade["reason"].startswith("HF")
    assert D(trade["pnl_usd"]) < D(-700)


@in_loop
async def test_maturity_redeems_one_for_one(world: World) -> None:
    opened = await open_trade(world)
    await world.cycle(after=datetime(2027, 5, 20, 1, tzinfo=UTC) - world.now())
    (trade,) = world.trades()
    assert trade["state"] == "closed" and trade["reason"] == "погашение"
    assert D(trade["exit_pt_price"]) == 1
    assert D(trade["proceeds_usd"]) == D(opened["pt_amount"]) * world.sources.asset_price
    assert D(trade["repaid_usd"]) > D(1000)  # долг с процентами
    assert 0 < D(trade["pnl_usd"]) < D(100)


@in_loop
async def test_signal_that_disappears_is_cancelled_before_entry(world: World) -> None:
    await world.cycle()
    world.sources.week = D("0.08")
    await world.cycle(after=timedelta(hours=1))
    (trade,) = world.trades()
    assert trade["state"] == "cancelled" and "пропал до входа" in trade["reason"]


@in_loop
async def test_one_source_down_does_not_stop_the_rest(world: World) -> None:
    world.sources.broken = {"v0/blue"}
    errors = await world.cycle()
    assert errors["morpho"] is not None and errors["pendle"] is None and errors["pt"] is None
    _, items = signals.load(world.connection)
    assert {x.inputs.protocol for x in items} == {"aave"}


@in_loop
async def test_calculation_does_not_see_the_future(world: World) -> None:
    await world.cycle(after=timedelta(hours=2))
    assert signals.build(world.connection, world.config, now_ms=to_ms(START)) == []
    later = to_ms(world.now() + timedelta(hours=3))  # все данные старше max_age_min
    assert signals.build(world.connection, world.config, now_ms=later) == []
    before = to_ms(datetime(2026, 12, 20, tzinfo=UTC))
    assert store.borrow_days(world.connection, 1, "morpho", USDT_MARKET, before) == []


@in_loop
async def test_bot_reports_signal_and_trade_once(world: World) -> None:
    await world.cycle()
    now = world.now()
    notices = watch.pt_notices(world.connection, world.config, now)
    assert len(notices) == 1 and "долг USDT" in notices[0].text
    watch.commit(world.connection, notices[0])
    assert watch.pt_notices(world.connection, world.config, now) == []
    assert watch.pt_paper_notices(world.connection) == []
    await world.cycle(after=timedelta(hours=1))
    (opened,) = watch.pt_paper_notices(world.connection)
    assert "открыта PT-сделка" in opened.text
    text = pt_cards.pt_text(world.connection, world.config, world.now())
    assert "Не прошли пороги" in text and len(text) < 4096


@in_loop
async def test_analysis_report(world: World) -> None:
    await world.cycle()
    text = pt_analysis.build(world.connection, world.config, now=world.now())
    for heading in ("## 1.", "## 2.", "## 3.", "## 4.", "## 5.", "## 6."):
        assert heading in text
    assert "не довести" in text and "reUSD" in text
