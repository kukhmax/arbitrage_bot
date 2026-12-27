"""Модуль C: контрольный пример 5.3, разбор ответов, спокойный день и искусственный дисконт."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import httpx
import pytest
from helpers import FakeClock, make_client
from test_collect import CONFIG_PATH
from test_pt import START, fixture, in_loop

from arb_scanner.analysis import lst_analysis
from arb_scanner.bot import lst_cards, watch
from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.config import Config, load_config
from arb_scanner.core.errors import BadResponseError
from arb_scanner.core.runner import Cycle, Job, run_cycle
from arb_scanner.lst import BY_KEY, collect, report, signals, store
from arb_scanner.sources import ethereum, jupiter, lido, solana
from arb_scanner.strategies import lst_discount as p

HOUR = timedelta(hours=1)
HOUR_MS = 3_600_000
FIXTURES = Path(__file__).resolve().parent / "fixtures"
JITO = BY_KEY["jitosol"].mint or ""
MSOL = BY_KEY["msol"].mint or ""


def request_body(name: str) -> Any:
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    return json.loads(text)["request"]["body"]


# Суммы, на которые сняты котировки в сохранённых ответах.
ETH_WEI = int(request_body("ethereum/s7_lst_batch")[6]["params"][0]["data"][-128:-64], 16)
LAMPORTS = int(fixture("jupiter/s7_order_jitosol")["inAmount"])
ETH_USD = D(1000) / (D(ETH_WEI) / D(10) ** 18)
SOL_USD = D(1000) / (D(LAMPORTS) / D(10) ** 9)


# --- формулы и контрольный пример раздела 5.3 ---


def test_control_example() -> None:
    assert p.discount(D("0.992"), D(1)) == D("0.008")
    value = p.net(D(1), D("0.001"), D("0.992"), D("0.0002"))
    assert round(value * 100, 4) == D("0.6856")
    apr = p.simple_apr(value, D(3))
    assert apr is not None and round(apr * 100, 2) == D("83.42")
    assert p.simple_apr(value, D(0)) is None


SETTINGS = p.Settings(
    min_net=D("0.005"),
    zscore=D(3),
    zscore_min_days=14,
    stress_multiplier=D(3),
    max_skew_ms=60_000,
)


def make_inputs(**changes: Any) -> p.Inputs:
    base: dict[str, Any] = {
        "token": "jitosol",
        "name": "JitoSOL",
        "base": "SOL",
        "data_ms": 100_000,
        "fair_ms": 100_000,
        "fair": D(1),
        "price": D("0.992"),
        "size_base": D(10),
        "venue": "Jupiter",
        "route": "queue",
        "fee": D("0.001"),
        "wait_days": D(3),
        "stress_fee": D("0.001"),
        "stress_wait_days": D(3),
        "gas_base": D("0.002"),
        "note": None,
        "history": (),
        "history_days": 0,
        "funding_1h": D("0.00001"),
        "hedge_fee": D("0.001"),
        "fair_day_ago": None,
        "wait_median_days": None,
    }
    return p.Inputs(**(base | changes))


def test_signal_with_stress_and_hedge() -> None:
    found = p.assess(make_inputs(), SETTINGS)
    assert found.signals == (p.THRESHOLD,) and found.passes and not found.reasons
    assert found.net is not None and round(found.net * 100, 4) == D("0.6856")
    assert found.stress_wait_days == D(9)
    assert found.apr is not None and found.stress_apr is not None
    assert round(found.apr / found.stress_apr, 6) == D(3)
    # шорт получает 0,001% в час 72 часа и платит 0,1% за вход и выход
    assert found.hedged == found.net + D("0.00072") - D("0.001")
    assert p.DANGER in found.flags


def test_below_threshold_is_silent() -> None:
    found = p.assess(make_inputs(price=D("0.998")), SETTINGS)
    assert not found.signals and not found.flags
    assert found.reasons and found.reasons[0].startswith("чистыми 0,0")


def test_stale_pair_and_missing_data_are_not_zero() -> None:
    late = p.assess(make_inputs(fair_ms=100_000 - 60_001), SETTINGS)
    assert late.discount is None and late.net is None and "разрывом" in late.reasons[0]
    assert p.assess(make_inputs(fair_ms=40_000), SETTINGS).passes  # ровно 60 с ещё можно
    for changes in ({"price": None}, {"fair": None}, {"wait_days": None}, {"gas_base": None}):
        found = p.assess(make_inputs(**changes), SETTINGS)
        assert found.net is None and not found.signals and found.reasons, changes


def test_deviation_needs_enough_days_and_a_profit() -> None:
    history = tuple(D("0.0005") + D("0.0001") * (i % 3) for i in range(100))
    young = p.assess(make_inputs(price=D("0.997"), history=history, history_days=13), SETTINGS)
    assert young.z is None and not young.signals
    found = p.assess(make_inputs(price=D("0.997"), history=history, history_days=14), SETTINGS)
    assert found.z is not None and found.z > 3 and found.signals == (p.DEVIATION,)
    assert not found.passes and p.DANGER in found.flags
    loss = p.assess(make_inputs(price=D("0.9995"), history=history, history_days=14), SETTINGS)
    assert loss.net is not None and loss.net < 0 and not loss.signals


def test_unredeemable_token_reports_only_a_large_discount() -> None:
    history = tuple(D("0.0005") + D("0.0001") * (i % 3) for i in range(100))
    changes: dict[str, Any] = {
        "route": None,
        "note": "погасить нельзя",
        "history": history,
        "history_days": 20,
    }
    small = p.assess(make_inputs(price=D("0.997"), **changes), SETTINGS)
    assert not small.signals and small.reasons == ("погасить нельзя",)
    large = p.assess(make_inputs(price=D("0.95"), **changes), SETTINGS)
    assert large.signals == (p.DEVIATION,) and large.net is None and p.DANGER in large.flags


def test_flags() -> None:
    found = p.assess(
        make_inputs(
            fair_day_ago=D("1.001"),
            wait_median_days=D(1),
            bunker=True,
            pool_stale=True,
        ),
        SETTINGS,
    )
    text = " ".join(found.flags)
    for part in ("курс погашения", "bunker", "вдвое", "не обновлён"):
        assert part in text


def test_redemption_routes() -> None:
    epoch = solana.Epoch(number=10, remaining_s=36_000, length_s=93_000)
    pool = solana.StakePool("m", "r", D("1.3"), 10, D("0.002"), D("0.001"), True)
    fast = collect.pool_redemption(pool, D(100), D(20), epoch)
    assert (fast.route, fast.fee, fast.wait_s) == ("reserve", D("0.001"), 0)
    assert (fast.stress_fee, fast.stress_wait_s) == (D("0.002"), 36_000)
    empty = collect.pool_redemption(pool, D("20.5"), D(20), epoch)  # нужен запас 1 SOL
    assert (empty.route, empty.wait_s) == ("stake", 36_000)

    state = solana.Marinade("m", D("1.4"), D("0.002"), D("0.001"), False)
    normal = collect.marinade_redemption(state, D(20), epoch, 2)
    assert (normal.route, normal.wait_s) == ("delayed", 36_000 + 7200)
    late = collect.marinade_redemption(state, D(20), solana.Epoch(10, 3600, 93_000), 2)
    assert late.wait_s == 3600 + 7200 + 93_000
    paused = solana.Marinade("m", D("1.4"), D("0.002"), D("0.001"), True)
    assert collect.marinade_redemption(paused, D(20), epoch, 2).route is None


# --- разбор сохранённых ответов ---


def test_ethereum_batch() -> None:
    body = request_body("ethereum/s7_lst_batch")
    assert ethereum.lst_calls(ETH_WEI, body[0]["params"][1]) == body
    found = ethereum.parse_lst(fixture("ethereum/s7_lst_batch"))
    assert round(found.steth_per_wsteth, 6) == D("1.253133")
    assert round(found.eth_per_reth, 6) == D("1.178627")
    assert found.reth_collateral < D("0.001") and not found.queue_paused and not found.bunker
    assert set(found.quotes) == {"wsteth", "reth"}
    assert collect.reth_redemption(found, D("0.6")).route is None
    with pytest.raises(BadResponseError):
        ethereum.parse_lst([{"id": 0, "result": "0x"}])


def test_solana_accounts() -> None:
    epoch, data = solana.parse_state(fixture("solana/s7_pools"))
    assert epoch.number == 1126 and 0 < epoch.remaining_s < epoch.length_s
    pool = solana.parse_stake_pool(data[0], JITO)
    assert round(pool.rate, 6) == D("1.319001")
    assert pool.stake_withdrawal_fee == pool.sol_withdrawal_fee == D("0.001")
    assert pool.sol_withdraw_open and pool.last_update_epoch == epoch.number
    state = solana.parse_marinade(data[2], MSOL)
    assert round(state.rate, 6) == D("1.426417") and state.delayed_unstake_fee == D("0.002")
    assert not state.paused
    assert solana.parse_lamports(fixture("solana/s7_reserves"))[0] > 10**13
    with pytest.raises(BadResponseError):
        solana.parse_stake_pool(data[0], MSOL)  # другой токен
    with pytest.raises(BadResponseError):
        solana.parse_marinade(data[0], MSOL)


def test_jupiter_quote_without_transaction() -> None:
    payload = fixture("jupiter/s7_order_jitosol")
    assert payload["transaction"] is None
    assert jupiter.parse_quote(payload, JITO, LAMPORTS) == int(payload["outAmount"])
    for broken in (
        {"transaction": "AQAB"},
        {"outputMint": MSOL},
        {"errorCode": 1},
        {"outAmount": "0"},
    ):
        with pytest.raises(BadResponseError):
            jupiter.parse_quote(payload | broken, JITO, LAMPORTS)


def test_lido_wait() -> None:
    wait = lido.parse_wait_s(fixture("lido/s7_request_time"))
    assert wait is not None and 17 * 86_400 < wait < 19 * 86_400
    assert lido.parse_wait_s({"status": "calculating"}) is None


# --- весь цикл на сохранённых ответах ---


class Sources:
    """Отвечает за RPC Ethereum и Solana, Lido и Jupiter. Скидки включаются множителями."""

    def __init__(self) -> None:
        self.jitosol_bonus = D(1)  # во сколько раз больше JitoSOL дают за те же SOL
        self.wsteth_bonus = D(1)
        self.broken: set[str] = set()
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api").strip("/")
        if path == "v2/request-time/calculate":
            return self.reply("lido", fixture("lido/s7_request_time"))
        if path == "swap/v2/order":
            return self.reply("jupiter", self.quote(request.url.params))
        body = json.loads(request.content)
        if isinstance(body, list):
            if body[0]["method"] == "eth_call":
                return self.reply("ethereum", self.batch())
            return self.reply("solana", fixture("solana/s7_pools"))
        if body["method"] == "eth_blockNumber":
            return self.reply("ethereum", fixture("ethereum/s7_block"))
        return self.reply("solana", fixture("solana/s7_reserves"))

    def reply(self, source: str, body: Any) -> httpx.Response:
        if source in self.broken:
            return httpx.Response(403, json={"error": "blocked"})
        return httpx.Response(200, content=json.dumps(body, default=float))

    def quote(self, params: httpx.QueryParams) -> dict[str, Any]:
        names = {BY_KEY[key].mint: key for key in ("jitosol", "jupsol", "msol")}
        name = names[params["outputMint"]]
        saved: dict[str, Any] = fixture(f"jupiter/s7_order_{name}")
        amount = int(params["amount"])
        received = D(saved["outAmount"]) * amount / D(saved["inAmount"])
        if name == "jitosol":
            received *= self.jitosol_bonus
        return saved | {"inAmount": str(amount), "outAmount": str(int(received))}

    def batch(self) -> list[dict[str, Any]]:
        answers = [dict(item) for item in fixture("ethereum/s7_lst_batch")]
        for item in answers:
            if item["id"] in (6, 7, 10):  # котировки wstETH и stETH
                value = int(int(item["result"][2:66], 16) * self.wsteth_bonus)
                item["result"] = "0x" + f"{value:064x}" + item["result"][66:]
        return answers


@pytest.fixture
def config(tmp_path: Path) -> Config:
    loaded = load_config(CONFIG_PATH)
    return loaded.model_copy(update={"database_path": tmp_path / "lst.db"})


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
        self.funding_until = to_ms(START) - 200 * HOUR_MS
        self.fund(to_ms(START))

    def now(self) -> Any:
        return START + timedelta(seconds=self.clock.seconds)

    def fund(self, until_ms: int) -> None:
        """Часовые выплаты Hyperliquid по ETH и SOL до until_ms: 0,001% за час."""
        hour = self.funding_until // HOUR_MS * HOUR_MS + HOUR_MS
        while hour <= until_ms:
            for symbol in ("ETH", "SOL"):
                self.connection.execute(
                    "INSERT OR IGNORE INTO funding_history VALUES (?, ?, ?, ?, ?, ?)",
                    ("hyperliquid", symbol, hour, hour, "0.00001", hour + 1),
                )
            hour += HOUR_MS
        self.funding_until = until_ms

    async def perps(self, cycle: Cycle) -> int:
        """Вместо задачи Hyperliquid: цены ETH и SOL и стакан для хеджа."""
        now_ms = to_ms(self.now())
        slippage = json.dumps({"1000": {"buy": "0.0001", "sell": "0.0001"}})
        for symbol, price in (("ETH", ETH_USD), ("SOL", SOL_USD)):
            self.connection.execute(
                "INSERT OR REPLACE INTO perp_snapshots (venue, symbol, slot_ms, observed_at_ms, "
                "mark_px) VALUES ('hyperliquid', ?, ?, ?, ?)",
                (symbol, cycle.slot_ms, now_ms, str(price)),
            )
            self.connection.execute(
                "INSERT OR REPLACE INTO book_snapshots VALUES "
                "('hyperliquid', ?, ?, ?, NULL, NULL, ?)",
                (symbol, cycle.slot_ms, now_ms, slippage),
            )
        cycle.finish("quotes:hyperliquid")
        return 2

    async def cycle(self, *, after: timedelta = timedelta(0)) -> dict[str, str | None]:
        self.clock.seconds += after.total_seconds()
        self.fund(to_ms(self.now()))
        clients = {
            name: make_client(self.sources, self.clock, name=name)
            for name in ("lido", "jupiter", "ethereum_rpc", "solana_rpc")
        }
        apis = collect.Apis(
            lido.Lido(clients["lido"]),
            jupiter.Jupiter(clients["jupiter"]),
            ethereum.EthereumRpc(clients["ethereum_rpc"]),
            solana.SolanaRpc(clients["solana_rpc"]),
        )
        jobs = [
            Job("hyperliquid", self.perps),
            *collect.build_jobs(self.config, self.connection, apis, now=self.now),
        ]
        results = await run_cycle(jobs, self.connection, timeout_s=30, interval_s=300, now=self.now)
        for client in clients.values():
            await client.__aexit__(None, None, None)
        return {r.source: r.error for r in results}

    def trades(self) -> list[sqlite3.Row]:
        return self.connection.execute("SELECT * FROM lst_trades ORDER BY id").fetchall()

    def found(self) -> dict[str, p.Assessment]:
        return {item.inputs.token: item for item in signals.load(self.connection)[1]}


@pytest.fixture
def world(config: Config, connection: sqlite3.Connection) -> World:
    return World(config, connection)


@in_loop
async def test_calm_day_is_silent(world: World) -> None:
    errors = await world.cycle()
    assert set(errors.values()) == {None}
    found = world.found()
    assert list(found) == ["wsteth", "reth", "jitosol", "jupsol", "msol"]
    assert not any(item.signals for item in found.values())
    assert (
        world.trades() == []
        and watch.lst_notices(world.connection, world.config, world.now()) == []
    )

    wsteth, reth, jito = found["wsteth"], found["reth"], found["jitosol"]
    assert wsteth.discount is not None and 0 < wsteth.discount < D("0.002")
    assert wsteth.inputs.route == "queue" and wsteth.inputs.wait_days is not None
    assert (
        17 < wsteth.inputs.wait_days < 19 and wsteth.net is not None and 0 < wsteth.net < D("0.005")
    )
    assert reth.inputs.route is None and reth.net is None and reth.discount is not None
    assert jito.inputs.route == "reserve" and jito.inputs.wait_days == 0 and jito.apr is None
    assert jito.hedged == jito.net  # ждать нечего, хедж не нужен
    assert found["msol"].inputs.route == "delayed" and found["msol"].hedged is not None

    text = lst_cards.lst_text(world.connection, world.config, world.now())
    assert "Сигналов нет." in text and "годовых" in text and "(-" not in text
    for name in ("wstETH", "rETH", "JitoSOL", "JupSOL", "mSOL"):
        assert name in text


@in_loop
async def test_jupiter_is_asked_only_for_a_price(world: World) -> None:
    await world.cycle()
    orders = [r for r in world.sources.requests if r.url.path.endswith("swap/v2/order")]
    assert len(orders) == 3
    for request in orders:
        assert request.method == "GET"
        assert set(request.url.params) == {"inputMint", "outputMint", "amount"}  # без taker


@in_loop
async def test_artificial_discount_signals_and_redeems_at_once(world: World) -> None:
    world.sources.jitosol_bonus = D("1.02")
    await world.cycle()
    jito = world.found()["jitosol"]
    assert jito.passes and jito.net is not None and D("0.017") < jito.net < D("0.022")
    (trade,) = world.trades()
    assert trade["state"] == "pending" and trade["token"] == "jitosol"

    (notice,) = watch.lst_notices(world.connection, world.config, world.now())
    assert "НУЖНА РУЧНАЯ ПРОВЕРКА" in notice.text and "Чистыми за сделку: +1," in notice.text
    watch.commit(world.connection, notice)
    assert watch.lst_notices(world.connection, world.config, world.now()) == []

    await world.cycle(after=HOUR)
    (trade,) = world.trades()
    assert trade["state"] == "closed" and trade["reason"] == "получено из протокола"
    pnl = D(trade["pnl_base"])
    assert D("0.28") < pnl < D("0.37")  # около 2% от 16,5 SOL
    assert D(trade["funding_base"]) == 0 and D(trade["pnl_hedged_base"]) == pnl
    check = world.connection.execute(report.CHECK_SQL, (1,)).fetchone()
    assert check["pnl"] == pytest.approx(float(pnl))
    assert "Проверка SQL" in report.trade_text(world.connection, 1)

    texts = [n.text for n in watch.lst_paper_notices(world.connection)]
    assert len(texts) == 2 and "открыта" in texts[0] and "закрыта" in texts[1]
    await world.cycle(after=HOUR)  # повторный вход не раньше чем через сутки
    assert len(world.trades()) == 1
    assert "закрытых сделок: 1" in "\n".join(report.account_lines(world.connection))


@in_loop
async def test_queue_trade_waits_and_counts_the_hedge(world: World) -> None:
    world.sources.wsteth_bonus = D("1.02")
    await world.cycle()
    await world.cycle(after=HOUR)
    (trade,) = world.trades()
    assert trade["state"] == "open" and trade["route"] == "queue"
    assert trade["due_ms"] - trade["entry_ms"] == trade["wait_s"] * 1000
    await world.cycle(after=timedelta(days=10))
    assert world.trades()[0]["state"] == "open"

    await world.cycle(after=timedelta(days=9))
    (trade,) = world.trades()
    assert trade["state"] == "closed"
    hours = trade["due_ms"] // HOUR_MS - trade["entry_ms"] // HOUR_MS
    size = D(trade["size_base"])
    assert D(trade["funding_base"]) == D("0.00001") * hours * size
    assert D(trade["pnl_hedged_base"]) == (
        D(trade["pnl_base"]) + D(trade["funding_base"]) - D(trade["hedge_fee"]) * size
    )
    text = report.trade_text(world.connection, 1)
    assert "С шортом ETH" in text and "Проверка SQL" in text


@in_loop
async def test_lower_rate_at_redemption_reduces_the_result(world: World) -> None:
    world.sources.wsteth_bonus = D("1.02")
    await world.cycle()
    await world.cycle(after=HOUR)
    world.connection.execute(
        "UPDATE lst_trades SET fair_entry = '1.30'"  # как будто курс потом упал
    )
    await world.cycle(after=timedelta(days=19))
    (trade,) = world.trades()
    assert trade["reason"] == "получено меньше: курс погашения снизился"
    expected = D(trade["received"]) * D(trade["fair_exit"])
    assert D(trade["proceeds_base"]) == pytest.approx(expected)


@in_loop
async def test_signal_gone_before_entry_is_cancelled(world: World) -> None:
    world.sources.jitosol_bonus = D("1.02")
    await world.cycle()
    world.sources.jitosol_bonus = D(1)
    await world.cycle(after=HOUR)
    (trade,) = world.trades()
    assert trade["state"] == "cancelled" and "пропал до входа" in trade["reason"]


@in_loop
async def test_one_source_down_does_not_stop_the_rest(world: World) -> None:
    world.sources.broken = {"jupiter"}
    errors = await world.cycle()
    assert errors["lst_sol"] is not None and errors["lst_eth"] is None and errors["lst"] is None
    found = world.found()
    assert found["msol"].inputs.fair is not None and found["msol"].net is None  # курс записан
    assert found["wsteth"].net is not None

    world.sources.broken = {"lido"}
    errors = await world.cycle(after=HOUR)
    assert errors["lido"] is not None and errors["lst_eth"] is None
    assert world.found()["wsteth"].net is None  # старый срок очереди не берётся


@in_loop
async def test_calculation_does_not_see_the_future(world: World) -> None:
    await world.cycle()
    now_ms = to_ms(world.now())
    before = signals.build(world.connection, world.config, now_ms=now_ms)
    world.connection.execute(
        "INSERT INTO lst_observations SELECT token, observed_at_ms + 1000, fair_at_ms + 1000, "
        "fair, '1', size_base, received, venue, route, fee, wait_s, stress_fee, stress_wait_s, "
        "gas_base, price_usd, note, details FROM lst_observations"
    )
    assert signals.build(world.connection, world.config, now_ms=now_ms) == before
    assert signals.build(world.connection, world.config, now_ms=now_ms - 1) == []
    signals.save(world.connection, now_ms, [])  # всё устарело: так и сказать
    assert "Свежих данных по LST нет" in lst_cards.lst_text(
        world.connection, world.config, world.now()
    )


def observed(token: str, at_ms: int, price: str) -> store.Observation:
    return store.Observation(
        token=token,
        observed_at_ms=at_ms,
        fair_at_ms=at_ms,
        fair=D(1),
        price=D(price),
        size_base=D(10),
        received=D(10) / D(price),
        venue="Jupiter",
        route="reserve",
        fee=D("0.001"),
        wait_s=0,
        stress_fee=D("0.001"),
        stress_wait_s=36_000,
        gas_base=D("0.001"),
        price_usd=D(60),
    )


def test_norm_comes_from_the_hourly_history(config: Config, connection: sqlite3.Connection) -> None:
    now_ms = to_ms(START)
    rows = [observed("jitosol", now_ms - i * HOUR_MS, f"0.999{i % 3}") for i in range(1, 24 * 15)]
    rows.append(observed("jitosol", now_ms, "0.996"))  # чистыми 0,29%: ниже порога
    store.save(connection, rows)
    (found,) = signals.build(connection, config, now_ms=now_ms)
    assert len(found.inputs.history) == 24 * 15 - 1 and found.inputs.history_days >= 14
    assert found.z is not None and found.z > 3 and found.signals == (p.DEVIATION,)


def test_old_rows_are_thinned_to_one_per_hour(connection: sqlite3.Connection) -> None:
    start = to_ms(START) // HOUR_MS * HOUR_MS
    store.save(connection, [observed("jitosol", start + i * 300_000, "0.999") for i in range(24)])
    assert store.compact(connection, start + HOUR_MS) == 11
    (left,) = connection.execute("SELECT count(*) FROM lst_observations").fetchone()
    assert left == 13


@in_loop
async def test_analysis_admits_a_short_history(world: World) -> None:
    empty = lst_analysis.build(world.connection, world.config, now=world.now())
    assert "Наблюдений в базе нет" in empty
    await world.cycle()
    await world.cycle(after=HOUR)
    text = lst_analysis.build(world.connection, world.config, now=world.now())
    assert "Истории мало" in text
    for title in ("Обычный дисконт", "покрывал издержки", "Что было с очередью", "Запрос к базе"):
        assert title in text
    assert "| JitoSOL | 2 |" in text
