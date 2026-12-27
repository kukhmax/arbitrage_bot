"""Бэктест фандинга на истории.

Время: выплата часа h известна в час h. Решение в час t берёт только ставки с часом <= t.
Сделка исполняется в t + задержка и получает выплаты строго после исполнения входа и не позже
исполнения выхода. Цены берутся из 30-минутных свечей: задержка 5 минут исполняется по цене
начала часа. По каждой монете не больше одной позиции.

Издержки берутся из сегодняшних стаканов (истории стаканов нет), это оценка.
"""

import json
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from itertools import combinations
from statistics import median

from arb_scanner.analysis.coverage import VENUES
from arb_scanner.core import store
from arb_scanner.core.config import Config
from arb_scanner.core.market import CANDLE_MS, HOUR_MS
from arb_scanner.strategies import funding as f

ZERO = Decimal(0)
ONE = Decimal(1)
TOP_TRADES = 5


@dataclass(frozen=True)
class Price:
    open: Decimal
    high: Decimal
    low: Decimal


class Candles(Mapping[int, Price]):
    """Свечи строками: миллионы объектов Decimal не нужны одновременно и занимают память."""

    def __init__(self, rows: dict[int, str]) -> None:
        self._rows = rows

    def __getitem__(self, open_ms: int) -> Price:
        return Price(*map(Decimal, self._rows[open_ms].split()))

    def __iter__(self) -> Iterator[int]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)


@dataclass(frozen=True)
class Market:
    venue: str
    symbol: str
    coin: str
    rates: Mapping[int, Decimal]  # час выплаты -> доля за час
    prices: Mapping[int, Price]  # начало свечи -> цены
    buy_slip: Decimal
    sell_slip: Decimal
    taker: Decimal
    maker: Decimal
    maintenance: Decimal


@dataclass(frozen=True)
class Strategy:
    name: str
    window_h: int  # спред входа и выхода это среднее за столько часов
    entry_net_apr: Decimal
    exit_net_apr: Decimal
    min_hold_share: Decimal | None = None  # доля часов окна выше порога входа
    exit_window_h: int | None = None  # None: то же окно, что и на входе


@dataclass(frozen=True)
class Scenario:
    delay_min: int = 5
    cost_multiplier: Decimal = ONE  # решения по оценке, списываются издержки в k раз больше
    maker: bool = False  # комиссии maker и без проскальзывания: оптимистичная граница


BASELINE = Scenario()  # задержка 5 минут, обычные издержки, taker


@dataclass(frozen=True)
class Rules:
    horizon_h: Decimal  # на какой срок считается net_apr в сигналах
    leverage: Decimal
    min_liq_distance: Decimal
    max_slippage: Decimal = ONE  # рынок с проскальзыванием больше не берётся
    switch_min_gain_apr: Decimal | None = None  # None: между парами не переходить


def instant_strategy(config: Config) -> Strategy:
    limits = config.funding
    return Strategy("мгновенный", 1, limits.hot_net_apr, limits.exit_net_apr)


def stable_strategy(config: Config) -> Strategy:
    limits = config.funding
    return Strategy(
        "устойчивый",
        limits.stable_window_h,
        limits.stable_net_apr_7d,
        limits.exit_net_apr_stable,
        limits.stable_min_hold_share,
    )


def config_rules(config: Config) -> Rules:
    limits = config.funding
    return Rules(
        horizon_h=Decimal(limits.horizon_h),
        leverage=limits.max_leverage,
        min_liq_distance=limits.min_liq_distance,
        max_slippage=limits.max_slippage_per_fill,
        switch_min_gain_apr=limits.switch_min_gain_apr,
    )


@dataclass(frozen=True)
class Trade:
    coin: str
    short_venue: str
    long_venue: str
    entry_ms: int  # час решения о входе
    exit_ms: int  # час решения о выходе
    funding: Decimal  # всё в долях номинала одной ноги
    basis: Decimal  # результат от разницы цен между биржами
    cost: Decimal
    penalty: Decimal  # потерянная при ликвидации поддерживающая маржа
    reason: str
    complete: bool  # False: нет цены или ставки, в итоги не входит

    @property
    def net(self) -> Decimal:
        return self.funding + self.basis - self.cost - self.penalty


class Pair:
    """Две биржи для одной монеты. spread = ставка a минус ставка b по общей сетке часов."""

    def __init__(self, a: Market, b: Market, hours: range) -> None:
        self.a = a
        self.b = b
        self.hours = hours
        self.spread = [
            a.rates[h] - b.rates[h] if h in a.rates and h in b.rates else None for h in hours
        ]
        self._above: dict[tuple[Decimal, int], list[int]] = {}

    @cached_property
    def _totals(self) -> tuple[list[Decimal], list[int]]:
        """Накопленные суммы и число часов с данными; нужны не всем парам."""
        sums, counts = [ZERO], [0]
        for value in self.spread:
            sums.append(sums[-1] + (value or ZERO))
            counts.append(counts[-1] + (value is not None))
        return sums, counts

    @property
    def worst_slip(self) -> Decimal:
        return max(self.a.buy_slip, self.a.sell_slip, self.b.buy_slip, self.b.sell_slip)

    def mean(self, index: int, window: int) -> Decimal | None:
        """Средний спред за window часов, включая index. None: окно неполное."""
        low = index + 1 - window
        sums, counts = self._totals
        if low < 0 or counts[index + 1] - counts[low] < window:
            return None
        return (sums[index + 1] - sums[low]) / window

    def held(self, index: int, window: int, threshold: Decimal, direction: int) -> int:
        """Сколько часов окна спред в нужную сторону был выше порога."""
        counts = self._above.get((threshold, direction))
        if counts is None:
            counts = [0]
            for value in self.spread:
                above = value is not None and value * direction > threshold
                counts.append(counts[-1] + above)
            self._above[(threshold, direction)] = counts
        return counts[index + 1] - counts[index + 1 - window]

    def cost(self, maker: bool) -> Decimal:
        """Издержки круга. От направления не зависят: каждую ногу и покупают, и продают."""
        a, b = self.a, self.b
        fee_a, fee_b = (a.maker, b.maker) if maker else (a.taker, b.taker)
        slips = [ZERO] * 4 if maker else [a.sell_slip, b.buy_slip, a.buy_slip, b.sell_slip]
        return f.trade_cost([fee_a, fee_b, fee_a, fee_b], slips)


@dataclass
class Position:
    pair: Pair
    direction: int  # 1: шорт a, лонг b; -1: наоборот
    entry_ms: int
    entry_short: Decimal
    entry_long: Decimal
    cost: Decimal  # оценка на момент решения
    funding: Decimal = ZERO
    missing: bool = False
    forced_short: Decimal | None = None  # цена принудительного закрытия ноги
    forced_long: Decimal | None = None

    @property
    def short(self) -> Market:
        return self.pair.a if self.direction == 1 else self.pair.b

    @property
    def long(self) -> Market:
        return self.pair.b if self.direction == 1 else self.pair.a

    def accrue(self, index: int) -> None:
        value = self.pair.spread[index]
        if value is None:
            self.missing = True
        else:
            self.funding += value * self.direction


def price_offset(delay_min: int) -> int:
    """Свеча, по цене открытия которой исполняется сделка."""
    return delay_min * 60_000 // CANDLE_MS * CANDLE_MS


def has_room(short: Market, long: Market, rules: Rules) -> bool:
    """Обе ноги уже на входе не ближе к ликвидации, чем разрешено во время удержания."""
    return (
        f.liquidation_distance(rules.leverage, short.maintenance, long=False)
        >= rules.min_liq_distance
        and f.liquidation_distance(rules.leverage, long.maintenance, long=True)
        >= rules.min_liq_distance
    )


@dataclass(frozen=True)
class Choice:
    """Пара и сторона, прошедшие порог входа."""

    pair: Pair
    direction: int
    cost: Decimal
    apr: Decimal


def best_entry(
    pairs: Sequence[Pair], index: int, strategy: Strategy, maker: bool, rules: Rules
) -> Choice | None:
    """Лучшая пара монеты по порогу входа. Правило общее для бэктеста и виртуальных сделок."""
    best: Choice | None = None
    for pair in pairs:
        mean = pair.mean(index, strategy.window_h)
        if mean is None or mean == 0 or pair.worst_slip > rules.max_slippage:
            continue
        direction = 1 if mean > 0 else -1
        legs = (pair.a, pair.b) if direction == 1 else (pair.b, pair.a)
        if not has_room(*legs, rules):
            continue
        cost = pair.cost(maker)
        apr = f.net_apr(mean * direction, rules.horizon_h, cost)
        if apr < strategy.entry_net_apr:
            continue
        if strategy.min_hold_share is not None:
            threshold = f.spread_for_net_apr(strategy.entry_net_apr, rules.horizon_h, cost)
            held = pair.held(index, strategy.window_h, threshold, direction)
            if held < strategy.min_hold_share * strategy.window_h:
                continue
        if best is None or apr > best.apr:
            best = Choice(pair, direction, cost, apr)
    return best


def exit_reason(spread: Decimal, cost: Decimal, strategy: Strategy, rules: Rules) -> str:
    """Выход по ставкам. spread в сторону позиции, cost оценён на входе. Пусто: держать."""
    if spread < 0:
        return "разворот знака"
    if f.net_apr(spread, rules.horizon_h, cost) < strategy.exit_net_apr:
        return "спред ниже порога"
    return ""


def worth_switching(current: Decimal, found: Decimal, cost: Decimal, rules: Rules) -> bool:
    """Окупает ли переход новый круг издержек. Спреды в сторону каждой из позиций.

    Выход из старой пары платится в любом случае, поэтому лишний только новый круг.
    """
    if rules.switch_min_gain_apr is None:
        return False
    return f.net_apr(found - current, rules.horizon_h, cost) >= rules.switch_min_gain_apr


def try_enter(
    pairs: Sequence[Pair],
    index: int,
    strategy: Strategy,
    scenario: Scenario,
    rules: Rules,
) -> Position | None:
    """Вход в лучшую пару по ценам из свечей. Без цены вход не открывается."""
    choice = best_entry(pairs, index, strategy, scenario.maker, rules)
    if choice is None:
        return None
    pair, direction = choice.pair, choice.direction
    hour = pair.hours[index]
    at = hour + price_offset(scenario.delay_min)
    short, long = (pair.a, pair.b) if direction == 1 else (pair.b, pair.a)
    if at not in short.prices or at not in long.prices:
        return None
    return Position(pair, direction, hour, short.prices[at].open, long.prices[at].open, choice.cost)


def liquidation_state(
    position: Position, hour: int, offset: int, rules: Rules
) -> tuple[str, Decimal] | None:
    """(причина выхода, штраф), если нога ликвидирована за прошедший час или близка к этому."""
    short, long = position.short, position.long
    short_room = f.liquidation_distance(rules.leverage, short.maintenance, long=False)
    long_room = f.liquidation_distance(rules.leverage, long.maintenance, long=True)
    for open_ms in (hour - HOUR_MS, hour - CANDLE_MS):
        if open_ms < position.entry_ms + offset:
            continue
        up = short.prices.get(open_ms)
        if up is not None and up.high / position.entry_short - 1 >= short_room:
            position.forced_short = position.entry_short * (1 + short_room)
            return "ликвидация", short.maintenance
        down = long.prices.get(open_ms)
        if down is not None and 1 - down.low / position.entry_long >= long_room:
            position.forced_long = position.entry_long * (1 - long_room)
            return "ликвидация", long.maintenance
    now_short, now_long = short.prices.get(hour), long.prices.get(hour)
    if (
        now_short is not None
        and short_room - (now_short.open / position.entry_short - 1) < rules.min_liq_distance
    ) or (
        now_long is not None
        and long_room - (1 - now_long.open / position.entry_long) < rules.min_liq_distance
    ):
        return "риск ликвидации", ZERO
    return None


def better_position(
    pairs: Sequence[Pair],
    position: Position,
    index: int,
    strategy: Strategy,
    scenario: Scenario,
    rules: Rules,
) -> Position | None:
    """Другая пара той же монеты, переход в которую окупает новый круг издержек."""
    if rules.switch_min_gain_apr is None:
        return None
    current = position.pair.mean(index, strategy.window_h)
    others = [pair for pair in pairs if pair is not position.pair]
    found = try_enter(others, index, strategy, scenario, rules)
    if found is None or current is None:
        return None
    mean = found.pair.mean(index, strategy.window_h)
    assert mean is not None
    better = worth_switching(
        current * position.direction, mean * found.direction, found.cost, rules
    )
    return found if better else None


def close(
    position: Position, index: int, reason: str, penalty: Decimal, scenario: Scenario
) -> Trade:
    hours = position.pair.hours
    hour = hours[index]
    executed = hour + scenario.delay_min * 60_000
    entered = position.entry_ms + scenario.delay_min * 60_000
    later = index + 1
    while later < len(hours) and hours[later] <= executed:  # только при задержке от часа
        if hours[later] > entered:
            position.accrue(later)
        later += 1
    at = hour + price_offset(scenario.delay_min)
    now_short, now_long = position.short.prices.get(at), position.long.prices.get(at)
    # Ликвидированная нога закрыта по цене ликвидации, даже если цена потом вернулась.
    exit_short = position.forced_short or (now_short.open if now_short else None)
    exit_long = position.forced_long or (now_long.open if now_long else None)
    complete = not position.missing and exit_short is not None and exit_long is not None
    basis = ZERO
    if exit_short is not None and exit_long is not None:
        basis = (position.entry_short - exit_short) / position.entry_short + (
            exit_long - position.entry_long
        ) / position.entry_long
    return Trade(
        coin=position.pair.a.coin,
        short_venue=position.short.venue,
        long_venue=position.long.venue,
        entry_ms=position.entry_ms,
        exit_ms=hour,
        funding=position.funding,
        basis=basis,
        cost=position.cost * scenario.cost_multiplier,
        penalty=penalty,
        reason=reason,
        complete=complete,
    )


def simulate(
    pairs: Sequence[Pair],
    strategy: Strategy,
    scenario: Scenario,
    rules: Rules,
    first: int,
    last: int,
) -> list[Trade]:
    """Сделки по одной монете на отрезке [first, last] общей сетки часов."""
    trades: list[Trade] = []
    position: Position | None = None
    exit_window = strategy.exit_window_h or strategy.window_h
    for index in range(first, last + 1):
        if position is None:
            if index < last:
                position = try_enter(pairs, index, strategy, scenario, rules)
            continue
        hour = position.pair.hours[index]
        if hour > position.entry_ms + scenario.delay_min * 60_000:
            position.accrue(index)
        reason, penalty, switch_to = "", ZERO, None
        state = liquidation_state(position, hour, price_offset(scenario.delay_min), rules)
        if state is not None:
            reason, penalty = state
        elif (mean := position.pair.mean(index, exit_window)) is not None:
            reason = exit_reason(mean * position.direction, position.cost, strategy, rules)
        if not reason and index < last:
            switch_to = better_position(pairs, position, index, strategy, scenario, rules)
            if switch_to is not None:
                reason = "переход в другую пару"
        if not reason and index == last:
            reason = "конец периода"
        if reason:
            trades.append(close(position, index, reason, penalty, scenario))
            position = switch_to
    return trades


def run(
    coins: Mapping[str, Sequence[Pair]],
    strategy: Strategy,
    scenario: Scenario,
    rules: Rules,
    first: int,
    last: int,
) -> list[Trade]:
    trades = []
    for coin in sorted(coins):
        trades += simulate(coins[coin], strategy, scenario, rules, first, last)
    return trades


@dataclass(frozen=True)
class Summary:
    trades: int
    incomplete: int
    net: Decimal  # суммы долей номинала по всем сделкам
    funding: Decimal
    basis: Decimal
    cost: Decimal
    penalty: Decimal
    median_net: Decimal | None
    win_share: Decimal | None
    avg_hours: Decimal | None
    top_net: Decimal  # пять лучших сделок
    max_open: int
    avg_open: Decimal
    max_drawdown: Decimal  # по закрытым сделкам
    reasons: Counter[str]
    period_hours: int
    held_hours: int  # сумма часов всех сделок

    @property
    def mean_net(self) -> Decimal | None:
        return None if not self.trades else self.net / self.trades

    @property
    def apr_while_open(self) -> Decimal | None:
        """net_apr на номинал ноги за то время, что позиции были открыты."""
        return None if not self.held_hours else self.net * f.HOURS_PER_YEAR / self.held_hours

    @property
    def without_top(self) -> Decimal:
        return self.net - self.top_net

    def return_on_capital(self, leverage: Decimal) -> Decimal | None:
        """Капитал: залог обеих ног на самое большое число одновременных позиций."""
        return None if not self.max_open else self.net * leverage / (2 * self.max_open)

    def annual_return(self, leverage: Decimal) -> Decimal | None:
        value = self.return_on_capital(leverage)
        return None if value is None else value * f.HOURS_PER_YEAR / self.period_hours


def summarize(trades: Sequence[Trade], period_hours: int) -> Summary:
    done = [t for t in trades if t.complete]
    events = sorted([(t.entry_ms, 1) for t in done] + [(t.exit_ms, -1) for t in done])
    current = max_open = 0
    for _, change in events:  # при равном времени сначала закрытия
        current += change
        max_open = max(max_open, current)
    held = [(t.exit_ms - t.entry_ms) // HOUR_MS for t in done]
    peak = total = drawdown = ZERO
    for trade in sorted(done, key=lambda t: (t.exit_ms, t.coin)):
        total += trade.net
        peak = max(peak, total)
        drawdown = max(drawdown, peak - total)
    nets = sorted((t.net for t in done), reverse=True)
    return Summary(
        trades=len(done),
        incomplete=len(trades) - len(done),
        net=sum(nets, ZERO),
        funding=sum((t.funding for t in done), ZERO),
        basis=sum((t.basis for t in done), ZERO),
        cost=sum((t.cost for t in done), ZERO),
        penalty=sum((t.penalty for t in done), ZERO),
        median_net=Decimal(median(nets)) if nets else None,
        win_share=Decimal(sum(n > 0 for n in nets)) / len(nets) if nets else None,
        avg_hours=Decimal(sum(held)) / len(held) if held else None,
        top_net=sum((n for n in nets[:TOP_TRADES] if n > 0), ZERO),
        max_open=max_open,
        avg_open=Decimal(sum(held)) / period_hours if period_hours else ZERO,
        max_drawdown=drawdown,
        reasons=Counter(t.reason for t in done),
        period_hours=period_hours,
        held_hours=sum(held),
    )


@dataclass(frozen=True)
class Data:
    """Всё, что нужно бэктесту и статистике, загруженное из базы."""

    hours: range
    coins: dict[str, list[Pair]]  # только пары, где есть стакан и свечи обеих ног
    all_pairs: list[Pair]  # все общие монеты: только для статистики спредов
    markets: list[Market]  # рынки из coins
    excluded: Counter[str]  # почему рынки со стаканом не вошли


def load_rates(connection: sqlite3.Connection) -> dict[tuple[str, str], dict[int, Decimal]]:
    rates: dict[tuple[str, str], dict[int, Decimal]] = {}
    for row in connection.execute("SELECT venue, symbol, hour_ms, rate_1h FROM funding_history"):
        rates.setdefault((row[0], row[1]), {})[row[2]] = Decimal(row[3])
    return rates


def typical_slippage(tables: Iterable[str], size: str) -> tuple[Decimal, Decimal] | None:
    """Медиана (покупка, продажа) по стаканам. None: заявка чаще не помещается, чем помещается."""
    buys: list[Decimal] = []
    sells: list[Decimal] = []
    total = 0
    for table in tables:
        sides = json.loads(table).get(size)
        if sides is None:
            continue
        total += 1
        if sides["buy"] is not None and sides["sell"] is not None:
            buys.append(Decimal(sides["buy"]))
            sells.append(Decimal(sides["sell"]))
    if not buys or len(buys) * 2 < total:
        return None
    return Decimal(median(buys)), Decimal(median(sells))


def median_slippage(
    connection: sqlite3.Connection, venue: str, symbol: str, size: str
) -> tuple[Decimal, Decimal] | None:
    rows = connection.execute(
        "SELECT slippage FROM book_snapshots WHERE venue = ? AND symbol = ?", (venue, symbol)
    )
    return typical_slippage((row[0] for row in rows), size)


def load_prices(connection: sqlite3.Connection, venue: str, symbol: str) -> Candles:
    rows = connection.execute(
        "SELECT open_ms, open, high, low FROM price_candles WHERE venue = ? AND symbol = ?",
        (venue, symbol),
    )
    return Candles({row[0]: f"{row[1]} {row[2]} {row[3]}" for row in rows})


def time_grid(connection: sqlite3.Connection, days: int) -> range:
    """Часы периода. Конец отступает на 2 часа: выход с задержкой 60 минут требует цены."""
    last_rate = connection.execute("SELECT max(hour_ms) FROM funding_history").fetchone()[0]
    last_candle = connection.execute("SELECT max(open_ms) FROM price_candles").fetchone()[0]
    if last_rate is None or last_candle is None:
        raise ValueError("нет истории фандинга или свечей: сначала run и candles")
    end = min(last_rate, last_candle // HOUR_MS * HOUR_MS) - 2 * HOUR_MS
    return range(end - days * 24 * HOUR_MS, end + HOUR_MS, HOUR_MS)


def load(connection: sqlite3.Connection, config: Config) -> Data:
    hours = time_grid(connection, config.collection.history_days)
    rates = load_rates(connection)
    size = format(config.paper_size_usd, "f")
    rows = {
        (r["venue"], r["symbol"]): r for r in connection.execute("SELECT * FROM markets").fetchall()
    }
    blocked = {
        frozenset({(r[0], r[1]), (r[2], r[3])})
        for r in connection.execute(
            "SELECT venue_a, symbol_a, venue_b, symbol_b FROM pair_checks "
            "WHERE blocked_since_ms IS NOT NULL"
        )
    }

    excluded: Counter[str] = Counter()
    by_coin: dict[str, list[Market]] = {}
    for venue in VENUES:
        fees = config.fees[venue]
        for ref in store.book_markets(connection, venue):
            key = (venue, ref.symbol)
            slip = median_slippage(connection, venue, ref.symbol, size)
            margin = rows[key]["maintenance_margin"]
            prices = load_prices(connection, venue, ref.symbol)
            if slip is None:
                excluded[f"стакан не вмещает {size} USD"] += 1
            elif margin is None:
                excluded["нет поддерживающей маржи"] += 1
            elif key not in rates:
                excluded["нет истории фандинга"] += 1
            elif not prices:
                excluded["нет свечей"] += 1
            else:
                market = Market(
                    venue=venue,
                    symbol=ref.symbol,
                    coin=ref.coin,
                    rates=rates[key],
                    prices=prices,
                    buy_slip=slip[0],
                    sell_slip=slip[1],
                    taker=fees.taker,
                    maker=fees.maker,
                    maintenance=Decimal(margin),
                )
                by_coin.setdefault(ref.coin, []).append(market)

    def allowed(a: tuple[str, str], b: tuple[str, str]) -> bool:
        return frozenset({a, b}) not in blocked

    coins = {}
    for coin, markets in by_coin.items():
        pairs = [
            Pair(a, b, hours)
            for a, b in combinations(markets, 2)
            if a.venue != b.venue and allowed((a.venue, a.symbol), (b.venue, b.symbol))
        ]
        if pairs:
            coins[coin] = pairs

    # Для распределения спредов берутся все общие монеты, включая те, что не исполнить.
    every: dict[str, list[tuple[str, str]]] = {}
    for venue in VENUES:
        for key, row in rows.items():
            if key[0] == venue and key in rates:
                every.setdefault(row["coin"], []).append(key)
    empty: dict[int, Price] = {}
    all_pairs = []
    for coin, keys in sorted(every.items()):
        for a, b in combinations(keys, 2):
            if a[0] == b[0] or not allowed(a, b):
                continue
            first, second = (
                Market(v, s, coin, rates[(v, s)], empty, ZERO, ZERO, ZERO, ZERO, ZERO)
                for v, s in (a, b)
            )
            all_pairs.append(Pair(first, second, hours))

    used = {(m.venue, m.symbol): m for pairs in coins.values() for p in pairs for m in (p.a, p.b)}
    return Data(hours, coins, all_pairs, list(used.values()), excluded)
