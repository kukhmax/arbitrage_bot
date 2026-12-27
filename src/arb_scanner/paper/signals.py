"""Сигналы фандинга на момент now по тому, что уже лежит в базе.

Будущего не читает: выплата берётся, если её час наступил и она уже получена, снимок и стакан,
если они получены не позже now. Правило входа по устойчивому спреду то же, что в бэктесте.

Два уровня из постановки:
stable  средний спред за окно (7 дней), по нему открываются виртуальные сделки;
now     спред текущих ставок, только для сведения.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from typing import Literal

from pydantic import BaseModel, ConfigDict

from arb_scanner.analysis import backtest as bt
from arb_scanner.analysis.coverage import VENUES
from arb_scanner.core import store
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.strategies import funding as f

SLIPPAGE_WINDOW_MS = 24 * HOUR_MS  # в бэктесте медиана по всем стаканам, здесь за сутки
RATE_MAX_AGE_MS = 2 * HOUR_MS  # последняя выплата старше: по паре сигнала нет
SNAPSHOT_MAX_SLOTS = 2  # снимок старше стольких окон: рынка сейчас не видно

Level = Literal["stable", "now"]


class Leg(BaseModel):
    model_config = ConfigDict(frozen=True)

    venue: str
    symbol: str
    maintenance: Decimal
    volume_24h_usd: Decimal | None

    @property
    def key(self) -> tuple[str, str]:
        return self.venue, self.symbol


class Signal(BaseModel):
    model_config = ConfigDict(frozen=True)

    level: Level
    coin: str
    short: Leg
    long: Leg
    spread: Decimal  # по нему решение, в сторону позиции, доля за час, всегда больше нуля
    spread_now: Decimal | None  # текущие ставки в ту же сторону, может быть меньше нуля
    hold_share: Decimal | None  # доля часов окна выше порога входа, только для stable
    cost: Decimal  # комиссии и проскальзывание круга, доля номинала
    room: Decimal  # меньший из запасов ног до ликвидации на входе
    room_venue: str
    slippage: Decimal  # худшее из четырёх исполнений
    passes: bool
    hour_ms: int | None  # последняя выплата окна
    data_ms: int  # самый старый из снимков пары
    mismatch: Decimal | None  # расхождение цен бирж сейчас

    @property
    def keys(self) -> frozenset[tuple[str, str]]:
        return frozenset({self.short.key, self.long.key})


@dataclass(frozen=True)
class Quote:
    observed_at_ms: int
    funding_1h: Decimal | None
    mark_px: Decimal | None
    volume_24h_usd: Decimal | None


@dataclass(frozen=True)
class Live:
    market: bt.Market
    quote: Quote
    multiplier: int


def latest_quotes(
    connection: sqlite3.Connection, now_ms: int, interval_ms: int
) -> dict[tuple[str, str], Quote]:
    rows = connection.execute(
        "SELECT venue, symbol, observed_at_ms, funding_1h, mark_px, volume_24h_usd "
        "FROM perp_snapshots WHERE slot_ms >= ? AND observed_at_ms <= ? ORDER BY slot_ms",
        (now_ms - (SNAPSHOT_MAX_SLOTS + 1) * interval_ms, now_ms),
    )

    def number(value: str | None) -> Decimal | None:
        return None if value is None else Decimal(value)

    return {
        (r[0], r[1]): Quote(r[2], number(r[3]), number(r[4]), number(r[5]))
        for r in rows
        if now_ms - r[2] <= SNAPSHOT_MAX_SLOTS * interval_ms
    }


def recent_books(connection: sqlite3.Connection, now_ms: int) -> dict[tuple[str, str], list[str]]:
    books: dict[tuple[str, str], list[str]] = {}
    for row in connection.execute(
        "SELECT venue, symbol, slippage FROM book_snapshots "
        "WHERE slot_ms >= ? AND observed_at_ms <= ?",
        (now_ms - SLIPPAGE_WINDOW_MS, now_ms),
    ):
        books.setdefault((row[0], row[1]), []).append(row[2])
    return books


def recent_rates(
    connection: sqlite3.Connection, now_ms: int, hours: int
) -> dict[tuple[str, str], dict[int, Decimal]]:
    rates: dict[tuple[str, str], dict[int, Decimal]] = {}
    for row in connection.execute(
        "SELECT venue, symbol, hour_ms, rate_1h FROM funding_history "
        "WHERE hour_ms >= ? AND hour_ms <= ? AND fetched_at_ms <= ?",
        (now_ms - hours * HOUR_MS - RATE_MAX_AGE_MS, now_ms, now_ms),
    ):
        rates.setdefault((row[0], row[1]), {})[row[2]] = Decimal(row[3])
    return rates


def live_markets(
    connection: sqlite3.Connection, config: Config, now_ms: int
) -> dict[str, list[Live]]:
    """Рынки по монетам, у которых есть свежий снимок, стаканы и поддерживающая маржа."""
    interval_ms = config.collection.interval_s * 1000
    quotes = latest_quotes(connection, now_ms, interval_ms)
    books = recent_books(connection, now_ms)
    rates = recent_rates(connection, now_ms, config.funding.stable_window_h)
    size = format(config.paper_size_usd, "f")
    coins: dict[str, list[Live]] = {}
    for row in connection.execute("SELECT * FROM markets ORDER BY coin, venue, symbol"):
        key = (row["venue"], row["symbol"])
        quote, margin = quotes.get(key), row["maintenance_margin"]
        slip = bt.typical_slippage(books.get(key, ()), size)
        if row["venue"] not in VENUES or quote is None or margin is None or slip is None:
            continue
        fees = config.fees[row["venue"]]
        market = bt.Market(
            venue=row["venue"],
            symbol=row["symbol"],
            coin=row["coin"],
            rates=rates.get(key, {}),
            prices={},
            buy_slip=slip[0],
            sell_slip=slip[1],
            taker=fees.taker,
            maker=fees.maker,
            maintenance=Decimal(margin),
        )
        coins.setdefault(row["coin"], []).append(Live(market, quote, row["multiplier"]))
    return coins


def blocked_pairs(connection: sqlite3.Connection) -> set[frozenset[tuple[str, str]]]:
    return {
        frozenset({(r[0], r[1]), (r[2], r[3])})
        for r in connection.execute(
            "SELECT venue_a, symbol_a, venue_b, symbol_b FROM pair_checks "
            "WHERE blocked_since_ms IS NOT NULL"
        )
    }


def pair_signals(coin: str, a: Live, b: Live, config: Config, now_ms: int) -> list[Signal]:
    """Не больше двух сигналов пары: по среднему за окно и по текущим ставкам."""
    strategy, rules = bt.stable_strategy(config), bt.config_rules(config)
    rate_a, rate_b = a.quote.funding_1h, b.quote.funding_1h
    current = None if rate_a is None or rate_b is None else rate_a - rate_b
    mismatch = None
    if a.quote.mark_px and b.quote.mark_px:
        mismatch = store.price_mismatch(
            a.quote.mark_px, a.multiplier, b.quote.mark_px, b.multiplier
        )

    def signal(
        level: Level,
        pair: bt.Pair,
        direction: int,
        spread: Decimal,
        *,
        passes: bool,
        hold_share: Decimal | None = None,
        hour_ms: int | None = None,
    ) -> Signal:
        short, long = (a, b) if direction == 1 else (b, a)
        rooms = (
            f.liquidation_distance(rules.leverage, short.market.maintenance, long=False),
            f.liquidation_distance(rules.leverage, long.market.maintenance, long=True),
        )
        legs = [
            Leg(
                venue=live.market.venue,
                symbol=live.market.symbol,
                maintenance=live.market.maintenance,
                volume_24h_usd=live.quote.volume_24h_usd,
            )
            for live in (short, long)
        ]
        return Signal(
            level=level,
            coin=coin,
            short=legs[0],
            long=legs[1],
            spread=spread,
            spread_now=None if current is None else current * direction,
            hold_share=hold_share,
            cost=pair.cost(False),
            room=min(rooms),
            room_venue=(short if rooms[0] <= rooms[1] else long).market.venue,
            slippage=pair.worst_slip,
            passes=passes,
            hour_ms=hour_ms,
            data_ms=min(a.quote.observed_at_ms, b.quote.observed_at_ms),
            mismatch=mismatch,
        )

    result = []
    window = strategy.window_h
    if a.market.rates and b.market.rates:
        hour = min(max(a.market.rates), max(b.market.rates))
        hours = range(hour - (window - 1) * HOUR_MS, hour + HOUR_MS, HOUR_MS)
        pair = bt.Pair(a.market, b.market, hours)
        mean = pair.mean(window - 1, window) if now_ms - hour <= RATE_MAX_AGE_MS else None
        if mean:
            direction = 1 if mean > 0 else -1
            threshold = f.spread_for_net_apr(
                strategy.entry_net_apr, rules.horizon_h, pair.cost(False)
            )
            held = pair.held(window - 1, window, threshold, direction)
            passes = bt.best_entry([pair], window - 1, strategy, False, rules) is not None
            result.append(
                signal(
                    "stable",
                    pair,
                    direction,
                    mean * direction,
                    passes=passes,
                    hold_share=Decimal(held) / window,
                    hour_ms=hour,
                )
            )
    if current:
        direction = 1 if current > 0 else -1
        pair = bt.Pair(a.market, b.market, range(0))
        legs = (a.market, b.market) if direction == 1 else (b.market, a.market)
        apr = f.net_apr(current * direction, rules.horizon_h, pair.cost(False))
        passes = (
            apr >= config.funding.hot_net_apr
            and pair.worst_slip <= rules.max_slippage
            and bt.has_room(*legs, rules)
        )
        result.append(signal("now", pair, direction, current * direction, passes=passes))
    return result


def build(connection: sqlite3.Connection, config: Config, *, now_ms: int) -> list[Signal]:
    blocked = blocked_pairs(connection)
    signals: list[Signal] = []
    for coin, markets in live_markets(connection, config, now_ms).items():
        for a, b in combinations(markets, 2):
            keys = frozenset({(a.market.venue, a.market.symbol), (b.market.venue, b.market.symbol)})
            if a.market.venue != b.market.venue and keys not in blocked:
                signals += pair_signals(coin, a, b, config, now_ms)
    return signals


def save(connection: sqlite3.Connection, computed_ms: int, signals: Sequence[Signal]) -> None:
    with store.transaction(connection):
        connection.execute("DELETE FROM funding_signals")
        connection.executemany(
            "INSERT INTO funding_signals (level, coin, data) VALUES (?, ?, ?)",
            [(s.level, s.coin, s.model_dump_json()) for s in signals],
        )
        connection.execute(
            "INSERT OR REPLACE INTO paper_state VALUES ('signals_ms', ?)", (str(computed_ms),)
        )


def load(connection: sqlite3.Connection) -> tuple[int | None, list[Signal]]:
    """(когда посчитаны, сигналы). None: расчёта ещё не было."""
    row = connection.execute("SELECT value FROM paper_state WHERE key = 'signals_ms'").fetchone()
    signals = [
        Signal.model_validate_json(r[0])
        for r in connection.execute("SELECT data FROM funding_signals ORDER BY id")
    ]
    return (None if row is None else int(row[0])), signals


def net_apr(signal: Signal, config: Config) -> Decimal:
    return f.net_apr(signal.spread, Decimal(config.funding.horizon_h), signal.cost)


def best_by_coin(signals: Sequence[Signal], level: Level, config: Config) -> dict[str, Signal]:
    """Для каждой монеты лучшая прошедшая порог пара этого уровня."""
    best: dict[str, Signal] = {}
    for signal in signals:
        if signal.level != level or not signal.passes:
            continue
        other = best.get(signal.coin)
        if other is None or net_apr(signal, config) > net_apr(other, config):
            best[signal.coin] = signal
    return best
