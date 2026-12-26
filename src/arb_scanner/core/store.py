"""Запись и чтение рыночных данных. Повторный запуск в том же слоте не создаёт дублей."""

import json
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations, groupby

from arb_scanner.core import tickers
from arb_scanner.core.clock import to_ms
from arb_scanner.core.market import HOUR_MS, Candle, FundingPoint, PerpQuote
from arb_scanner.core.orderbook import Book, slippage

SLIPPAGE_STEP = Decimal("0.00000001")

Slippage = dict[str, dict[str, str | None]]


@dataclass(frozen=True)
class MarketRef:
    symbol: str
    venue_ref: str
    coin: str
    rfq: bool


@dataclass
class HistoryBounds:
    min_hour: int | None = None
    max_hour: int | None = None
    exhausted_at_ms: int | None = None


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def nearest_hour(time_ms: int) -> int:
    return (time_ms + HOUR_MS // 2) // HOUR_MS * HOUR_MS


def save_quotes(
    connection: sqlite3.Connection,
    venue: str,
    slot_ms: int,
    quotes: Sequence[PerpQuote],
    aliases: Mapping[str, str],
) -> int:
    """Обновить список рынков и записать снимки. Возвращает число новых снимков."""
    with transaction(connection):
        for quote in quotes:
            coin, multiplier = tickers.canonical(venue, quote.symbol, quote.name, aliases)
            connection.execute(
                "INSERT INTO markets (venue, symbol, venue_ref, coin, multiplier, rfq, "
                "maintenance_margin, first_seen_ms, last_seen_ms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (venue, symbol) DO UPDATE SET "
                "venue_ref = excluded.venue_ref, coin = excluded.coin, "
                "multiplier = excluded.multiplier, rfq = excluded.rfq, "
                "maintenance_margin = excluded.maintenance_margin, "
                "last_seen_ms = max(last_seen_ms, excluded.last_seen_ms)",
                (
                    venue,
                    quote.symbol,
                    quote.venue_ref,
                    coin,
                    multiplier,
                    int(quote.rfq),
                    text(quote.maintenance_margin),
                    slot_ms,
                    slot_ms,
                ),
            )
        before = connection.total_changes
        connection.executemany(
            "INSERT OR IGNORE INTO perp_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    venue,
                    q.symbol,
                    slot_ms,
                    to_ms(q.observed_at),
                    text(q.funding_1h),
                    text(q.mark_px),
                    text(q.index_px),
                    text(q.open_interest_usd),
                    text(q.volume_24h_usd),
                )
                for q in quotes
            ],
        )
        return connection.total_changes - before


def common_markets(connection: sqlite3.Connection, venue: str, *, since_ms: int) -> list[MarketRef]:
    """Рынки биржи, монета которых торгуется хотя бы ещё на одной."""
    rows = connection.execute(
        "SELECT symbol, venue_ref, coin, rfq FROM markets m "
        "WHERE venue = ? AND last_seen_ms >= ? AND EXISTS ("
        "SELECT 1 FROM markets o WHERE o.coin = m.coin AND o.venue != m.venue "
        "AND o.last_seen_ms >= ?) ORDER BY symbol",
        (venue, since_ms, since_ms),
    )
    return [MarketRef(r["symbol"], r["venue_ref"], r["coin"], bool(r["rfq"])) for r in rows]


def set_book_markets(
    connection: sqlite3.Connection, venue: str, symbols: Collection[str], slot_ms: int
) -> None:
    """Запомнить, каким рынкам нужен стакан: от этого отчёт считает пропуски."""
    with transaction(connection):
        for row in connection.execute(
            "SELECT symbol, book_since_ms FROM markets WHERE venue = ?", (venue,)
        ).fetchall():
            wanted = row["symbol"] in symbols
            if wanted == (row["book_since_ms"] is not None):
                continue
            connection.execute(
                "UPDATE markets SET book_since_ms = ? WHERE venue = ? AND symbol = ?",
                (slot_ms if wanted else None, venue, row["symbol"]),
            )


def slippage_table(book: Book, notionals: Sequence[Decimal]) -> Slippage:
    table: Slippage = {}
    for notional in notionals:
        buy, sell = slippage(book, notional)
        table[text(notional) or ""] = {
            "buy": None if buy is None else text(buy.quantize(SLIPPAGE_STEP)),
            "sell": None if sell is None else text(sell.quantize(SLIPPAGE_STEP)),
        }
    return table


def save_book(
    connection: sqlite3.Connection,
    venue: str,
    symbol: str,
    slot_ms: int,
    observed_at_ms: int,
    book: Book,
    notionals: Sequence[Decimal],
) -> int:
    cursor = connection.execute(
        "INSERT OR IGNORE INTO book_snapshots VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            venue,
            symbol,
            slot_ms,
            observed_at_ms,
            text(book.bids[0][0]) if book.bids else None,
            text(book.asks[0][0]) if book.asks else None,
            json.dumps(slippage_table(book, notionals), separators=(",", ":")),
        ),
    )
    return cursor.rowcount


def history_bounds(connection: sqlite3.Connection, venue: str) -> dict[str, HistoryBounds]:
    bounds: dict[str, HistoryBounds] = {}
    for row in connection.execute(
        "SELECT symbol, min(hour_ms) AS low, max(hour_ms) AS high FROM funding_history "
        "WHERE venue = ? GROUP BY symbol",
        (venue,),
    ):
        bounds[row["symbol"]] = HistoryBounds(row["low"], row["high"])
    for row in connection.execute(
        "SELECT symbol, exhausted_at_ms FROM history_state WHERE venue = ?", (venue,)
    ):
        bounds.setdefault(row["symbol"], HistoryBounds()).exhausted_at_ms = row["exhausted_at_ms"]
    return bounds


def save_funding(
    connection: sqlite3.Connection,
    venue: str,
    symbol: str,
    points: Sequence[FundingPoint],
    fetched_at_ms: int,
) -> int:
    with transaction(connection):
        before = connection.total_changes
        connection.executemany(
            "INSERT OR IGNORE INTO funding_history VALUES (?, ?, ?, ?, ?, ?)",
            [
                (venue, symbol, nearest_hour(p.time_ms), p.time_ms, text(p.rate_1h), fetched_at_ms)
                for p in points
            ],
        )
        return connection.total_changes - before


def mark_exhausted(connection: sqlite3.Connection, venue: str, symbol: str, at_ms: int) -> None:
    connection.execute(
        "INSERT INTO history_state VALUES (?, ?, ?) "
        "ON CONFLICT (venue, symbol) DO UPDATE SET exhausted_at_ms = excluded.exhausted_at_ms",
        (venue, symbol, at_ms),
    )


def book_markets(connection: sqlite3.Connection, venue: str) -> list[MarketRef]:
    """Рынки, по которым есть хотя бы один стакан: только их можно считать в бэктесте."""
    rows = connection.execute(
        "SELECT symbol, venue_ref, coin, rfq FROM markets m WHERE venue = ? AND EXISTS ("
        "SELECT 1 FROM book_snapshots b WHERE b.venue = m.venue AND b.symbol = m.symbol) "
        "ORDER BY symbol",
        (venue,),
    )
    return [MarketRef(r["symbol"], r["venue_ref"], r["coin"], bool(r["rfq"])) for r in rows]


def candle_bounds(
    connection: sqlite3.Connection, venue: str, symbol: str
) -> tuple[int, int] | None:
    """(начало первой, начало последней) загруженной свечи."""
    row = connection.execute(
        "SELECT min(open_ms), max(open_ms) FROM price_candles WHERE venue = ? AND symbol = ?",
        (venue, symbol),
    ).fetchone()
    return None if row[0] is None else (row[0], row[1])


def save_candles(
    connection: sqlite3.Connection, venue: str, symbol: str, candles: Sequence[Candle]
) -> int:
    with transaction(connection):
        before = connection.total_changes
        connection.executemany(
            "INSERT OR IGNORE INTO price_candles VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (venue, symbol, c.open_ms, text(c.open), text(c.high), text(c.low), text(c.close))
                for c in candles
            ],
        )
        return connection.total_changes - before


def price_mismatch(price_a: Decimal, mult_a: int, price_b: Decimal, mult_b: int) -> Decimal:
    """Относительное расхождение цен за одну монету."""
    a = price_a / mult_a
    b = price_b / mult_b
    return abs(a - b) / min(a, b)


def check_pairs(
    connection: sqlite3.Connection,
    slot_ms: int,
    *,
    max_mismatch: Decimal,
    unblocked_coins: Collection[str],
) -> int:
    """Сравнить цены общих монет в этом слоте. Расхождение выше порога блокирует пару."""
    rows = connection.execute(
        "SELECT m.coin, m.venue, m.symbol, m.multiplier, s.mark_px FROM perp_snapshots s "
        "JOIN markets m ON m.venue = s.venue AND m.symbol = s.symbol "
        "WHERE s.slot_ms = ? AND s.mark_px IS NOT NULL ORDER BY m.coin, m.venue, m.symbol",
        (slot_ms,),
    ).fetchall()
    checked = 0
    with transaction(connection):
        for coin, group in groupby(rows, key=lambda r: r["coin"]):
            for a, b in combinations(list(group), 2):
                if a["venue"] == b["venue"]:
                    continue
                price_a, price_b = Decimal(a["mark_px"]), Decimal(b["mark_px"])
                if price_a <= 0 or price_b <= 0:
                    continue
                value = price_mismatch(price_a, a["multiplier"], price_b, b["multiplier"])
                key = (a["venue"], a["symbol"], b["venue"], b["symbol"])
                old = connection.execute(
                    "SELECT * FROM pair_checks WHERE venue_a = ? AND symbol_a = ? "
                    "AND venue_b = ? AND symbol_b = ?",
                    key,
                ).fetchone()
                if old is not None and old["last_slot_ms"] >= slot_ms:
                    continue  # этот слот уже учтён
                breach = value > max_mismatch
                blocked = None if old is None else old["blocked_since_ms"]
                if breach and blocked is None:
                    blocked = slot_ms
                if coin in unblocked_coins:
                    blocked = None  # проверено владельцем
                connection.execute(
                    "INSERT OR REPLACE INTO pair_checks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        *key,
                        coin,
                        1 if old is None else old["samples"] + 1,
                        int(breach) + (0 if old is None else old["breaches"]),
                        text(value if old is None else max(value, Decimal(old["max_mismatch"]))),
                        text(value),
                        slot_ms,
                        blocked,
                    ),
                )
                checked += 1
    return checked


def _mean(values: Sequence[Decimal]) -> str | None:
    return text(sum(values, Decimal(0)) / len(values)) if values else None


def _mean_slippage(tables: Sequence[Slippage]) -> str | None:
    result: Slippage = {}
    for notional in sorted({key for table in tables for key in table}, key=Decimal):
        result[notional] = {}
        for side in ("buy", "sell"):
            values = [
                Decimal(value)
                for table in tables
                if (value := table.get(notional, {}).get(side)) is not None
            ]
            result[notional][side] = _mean(values)
    return json.dumps(result, separators=(",", ":")) if result else None


def compact(connection: sqlite3.Connection, cutoff_ms: int) -> int:
    """Свернуть снимки старше cutoff (целые часы) в часовые агрегаты и удалить их."""
    cutoff = cutoff_ms // HOUR_MS * HOUR_MS
    snapshots = connection.execute(
        "SELECT * FROM perp_snapshots WHERE slot_ms < ? ORDER BY venue, symbol, slot_ms", (cutoff,)
    ).fetchall()
    books = connection.execute(
        "SELECT venue, symbol, slot_ms, slippage FROM book_snapshots WHERE slot_ms < ?", (cutoff,)
    ).fetchall()
    if not snapshots and not books:
        return 0
    by_hour: dict[tuple[str, str, int], tuple[list[sqlite3.Row], list[Slippage]]] = {}
    for row in snapshots:
        key = (row["venue"], row["symbol"], row["slot_ms"] // HOUR_MS * HOUR_MS)
        by_hour.setdefault(key, ([], []))[0].append(row)
    for row in books:
        key = (row["venue"], row["symbol"], row["slot_ms"] // HOUR_MS * HOUR_MS)
        by_hour.setdefault(key, ([], []))[1].append(json.loads(row["slippage"]))

    def last(rows: Sequence[sqlite3.Row], column: str) -> str | None:
        return next((r[column] for r in reversed(rows) if r[column] is not None), None)

    with transaction(connection):
        for (venue, symbol, hour), (rows, tables) in by_hour.items():
            rates = [Decimal(r["funding_1h"]) for r in rows if r["funding_1h"] is not None]
            connection.execute(
                "INSERT OR REPLACE INTO perp_hourly VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    venue,
                    symbol,
                    hour,
                    len(rows),
                    _mean(rates),
                    last(rows, "mark_px"),
                    last(rows, "index_px"),
                    last(rows, "open_interest_usd"),
                    last(rows, "volume_24h_usd"),
                    len(tables),
                    _mean_slippage(tables),
                ),
            )
        connection.execute("DELETE FROM perp_snapshots WHERE slot_ms < ?", (cutoff,))
        connection.execute("DELETE FROM book_snapshots WHERE slot_ms < ?", (cutoff,))
        connection.execute("DELETE FROM collection_runs WHERE started_at_ms < ?", (cutoff,))
    return len(snapshots) + len(books)
