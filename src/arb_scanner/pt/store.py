"""Запись и чтение таблиц модуля B. Чтение всегда «на момент»: будущие строки не видны."""

import json
import sqlite3
from collections.abc import Iterable, Sequence
from decimal import Decimal

from arb_scanner.core.store import text, transaction
from arb_scanner.sources import pendle
from arb_scanner.strategies.pt_carry import Level

DAY_MS = 86_400_000


def dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def get_state(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM pt_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def set_state(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO pt_state VALUES (?, ?)", (key, value))


def save_markets(
    connection: sqlite3.Connection, at_ms: int, markets: Iterable[pendle.Market]
) -> int:
    rows = [
        (
            m.chain_id,
            m.market,
            at_ms,
            m.name,
            m.pt,
            m.accounting,
            m.expiry_ms,
            text(m.implied_apy),
            text(m.underlying_apy),
            text(m.liquidity_usd),
        )
        for m in markets
    ]
    with transaction(connection):
        connection.executemany(
            "INSERT OR REPLACE INTO pt_markets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
        )
    return len(rows)


def latest_markets(
    connection: sqlite3.Connection, at_ms: int, max_age_ms: int
) -> list[sqlite3.Row]:
    """Последняя строка по каждому рынку не позже at_ms и не старше max_age_ms."""
    return connection.execute(
        "SELECT *, max(observed_at_ms) FROM pt_markets "
        "WHERE observed_at_ms BETWEEN ? AND ? GROUP BY chain_id, market",
        (at_ms - max_age_ms, at_ms),
    ).fetchall()


def latest_loans(connection: sqlite3.Connection, at_ms: int, max_age_ms: int) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT *, max(observed_at_ms) FROM pt_loans "
        "WHERE observed_at_ms BETWEEN ? AND ? GROUP BY chain_id, pt, protocol, option",
        (at_ms - max_age_ms, at_ms),
    ).fetchall()


def save_quote(
    connection: sqlite3.Connection,
    chain_id: int,
    market: str,
    at_ms: int,
    side_cost: Decimal | None,
    book: pendle.Book | None,
) -> None:
    def pack(levels: Sequence[Level]) -> str:
        return json.dumps([[str(x.apy), str(x.amm), str(x.limit)] for x in levels])

    connection.execute(
        "INSERT OR REPLACE INTO pt_quotes VALUES (?, ?, ?, ?, ?, ?)",
        (
            chain_id,
            market,
            at_ms,
            text(side_cost),
            None if book is None else pack(book.buy),
            None if book is None else pack(book.sell),
        ),
    )


def levels(packed: str | None) -> tuple[Level, ...] | None:
    if packed is None:
        return None
    return tuple(Level(Decimal(a), Decimal(m), Decimal(x)) for a, m, x in json.loads(packed))


def latest_quote(
    connection: sqlite3.Connection, chain_id: int, market: str, at_ms: int, max_age_ms: int
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM pt_quotes WHERE chain_id = ? AND market = ? "
        "AND observed_at_ms BETWEEN ? AND ? ORDER BY observed_at_ms DESC LIMIT 1",
        (chain_id, market, at_ms - max_age_ms, at_ms),
    ).fetchone()
    return row


def save_prices(
    connection: sqlite3.Connection, at_ms: int, prices: dict[tuple[int, str], Decimal]
) -> None:
    connection.executemany(
        "INSERT OR REPLACE INTO pt_prices VALUES (?, ?, ?, ?)",
        [(chain, token, at_ms, text(price)) for (chain, token), price in prices.items()],
    )


def price(
    connection: sqlite3.Connection, chain_id: int, token: str, at_ms: int, max_age_ms: int
) -> Decimal | None:
    row = connection.execute(
        "SELECT price_usd FROM pt_prices WHERE chain_id = ? AND token = ? "
        "AND observed_at_ms BETWEEN ? AND ? ORDER BY observed_at_ms DESC LIMIT 1",
        (chain_id, token, at_ms - max_age_ms, at_ms),
    ).fetchone()
    return None if row is None else Decimal(row[0])


def save_token(
    connection: sqlite3.Connection, chain_id: int, token: str, symbol: str | None, decimals: int
) -> None:
    connection.execute(
        "INSERT INTO pt_tokens VALUES (?, ?, ?, ?) ON CONFLICT (chain_id, token) DO UPDATE SET "
        "symbol = coalesce(excluded.symbol, symbol), decimals = excluded.decimals",
        (chain_id, token, symbol, decimals),
    )


def token(connection: sqlite3.Connection, chain_id: int, address: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM pt_tokens WHERE chain_id = ? AND token = ?", (chain_id, address)
    ).fetchone()
    return row


def save_oracles(
    connection: sqlite3.Connection, at_ms: int, options: Iterable[pendle.LoanOption]
) -> int:
    rows = 0
    with transaction(connection):
        for item in options:
            save_token(
                connection, item.chain_id, item.debt_token, item.debt_symbol, item.debt_decimals
            )
            connection.execute(
                "INSERT OR REPLACE INTO pt_oracles VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.chain_id,
                    item.pt,
                    item.protocol,
                    item.debt_token,
                    item.oracle_pt,
                    item.oracle_underlying,
                    at_ms,
                ),
            )
            rows += 1
    return rows


def oracle(
    connection: sqlite3.Connection, chain_id: int, pt: str, protocol: str, debt_token: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM pt_oracles WHERE chain_id = ? AND pt = ? AND protocol = ? "
        "ORDER BY debt_token = ? DESC, observed_at_ms DESC LIMIT 1",
        (chain_id, pt, protocol, debt_token),
    ).fetchone()
    return row


def save_loan(
    connection: sqlite3.Connection,
    at_ms: int,
    *,
    chain_id: int,
    pt: str,
    protocol: str,
    option: str,
    debt_token: str,
    debt_symbol: str | None,
    lltv: Decimal,
    borrow_now: Decimal | None,
    borrow_7d: Decimal | None,
    borrow_max_30d: Decimal | None,
    free_usd: Decimal | None,
    supply_capped: bool = False,
) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO pt_loans VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            chain_id,
            pt,
            protocol,
            option,
            at_ms,
            debt_token,
            debt_symbol,
            text(lltv),
            text(borrow_now),
            text(borrow_7d),
            text(borrow_max_30d),
            text(free_usd),
            int(supply_capped),
        ),
    )


def save_borrow_days(
    connection: sqlite3.Connection,
    at_ms: int,
    chain_id: int,
    protocol: str,
    option: str,
    days: Iterable[tuple[int, Decimal]],
) -> None:
    connection.executemany(
        "INSERT OR REPLACE INTO pt_borrow_days VALUES (?, ?, ?, ?, ?, ?)",
        [(chain_id, protocol, option, day, text(rate), at_ms) for day, rate in days],
    )


def borrow_days(
    connection: sqlite3.Connection,
    chain_id: int,
    protocol: str,
    option: str,
    at_ms: int,
    days: int = 30,
) -> list[tuple[int, Decimal]]:
    return [
        (row[0], Decimal(row[1]))
        for row in connection.execute(
            "SELECT day_ms, borrow_apy FROM pt_borrow_days WHERE chain_id = ? AND protocol = ? "
            "AND option = ? AND day_ms > ? AND day_ms <= ? AND observed_at_ms <= ? ORDER BY day_ms",
            (chain_id, protocol, option, at_ms - days * DAY_MS, at_ms, at_ms),
        )
    ]


def save_yield_days(
    connection: sqlite3.Connection,
    at_ms: int,
    chain_id: int,
    market: str,
    days: Iterable[tuple[int, Decimal]],
) -> None:
    connection.executemany(
        "INSERT OR REPLACE INTO pt_yield_days VALUES (?, ?, ?, ?, ?)",
        [(chain_id, market, day, text(value), at_ms) for day, value in days],
    )


def yield_days(
    connection: sqlite3.Connection, chain_id: int, market: str, at_ms: int, days: int = 30
) -> dict[int, Decimal]:
    return {
        row[0]: Decimal(row[1])
        for row in connection.execute(
            "SELECT day_ms, implied_apy FROM pt_yield_days WHERE chain_id = ? AND market = ? "
            "AND day_ms > ? AND day_ms <= ? AND observed_at_ms <= ?",
            (chain_id, market, at_ms - days * DAY_MS, at_ms, at_ms),
        )
    }


def yield_fetched_ms(connection: sqlite3.Connection, chain_id: int, market: str) -> int:
    (value,) = connection.execute(
        "SELECT max(observed_at_ms) FROM pt_yield_days WHERE chain_id = ? AND market = ?",
        (chain_id, market),
    ).fetchone()
    return value or 0


def save_rate(connection: sqlite3.Connection, name: str, at_ms: int, value: Decimal | int) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO pt_rates VALUES (?, ?, ?)", (name, at_ms, str(value))
    )


def rate(connection: sqlite3.Connection, name: str, at_ms: int, max_age_ms: int) -> Decimal | None:
    row = connection.execute(
        "SELECT value FROM pt_rates WHERE name = ? AND observed_at_ms BETWEEN ? AND ? "
        "ORDER BY observed_at_ms DESC LIMIT 1",
        (name, at_ms - max_age_ms, at_ms),
    ).fetchone()
    return None if row is None else Decimal(row[0])


def compact(connection: sqlite3.Connection, cutoff_ms: int) -> int:
    """Почасовые строки старше срока хранения. Истории по суткам и сделки остаются.

    Ставка размещения USDC в Aave тоже остаётся: с ней сравнивается итог за весь замер.
    """
    removed = 0
    with transaction(connection):
        for table in ("pt_markets", "pt_loans", "pt_prices", "pt_quotes", "pt_rates"):
            keep = " AND name != 'usdc_supply_apy'" if table == "pt_rates" else ""
            removed += connection.execute(
                f"DELETE FROM {table} WHERE observed_at_ms < ?{keep}",
                (cutoff_ms,),
            ).rowcount
    return removed
