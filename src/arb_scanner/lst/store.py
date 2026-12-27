"""Запись и чтение таблиц модуля C. Чтение всегда «на момент»: будущие строки не видны."""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from arb_scanner.core.store import text, transaction

HOUR_MS = 3_600_000
DAY_MS = 24 * HOUR_MS
HEDGE_VENUE = "hyperliquid"  # здесь берутся цена ETH и SOL и ставка для хеджа шортом


@dataclass(frozen=True)
class Observation:
    token: str
    observed_at_ms: int  # когда получена котировка
    fair_at_ms: int  # когда получен курс погашения
    fair: Decimal | None
    price: Decimal | None
    size_base: Decimal
    received: Decimal | None
    venue: str | None
    route: str | None
    fee: Decimal | None
    wait_s: int | None
    stress_fee: Decimal | None
    stress_wait_s: int | None
    gas_base: Decimal | None
    price_usd: Decimal  # цена ETH или SOL, по ней считался размер
    note: str | None = None
    details: dict[str, str] = field(default_factory=dict)


def dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def get_state(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM lst_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def set_state(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO lst_state VALUES (?, ?)", (key, value))


def save(connection: sqlite3.Connection, observations: Sequence[Observation]) -> int:
    with transaction(connection):
        connection.executemany(
            "INSERT OR REPLACE INTO lst_observations VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    o.token,
                    o.observed_at_ms,
                    o.fair_at_ms,
                    text(o.fair),
                    text(o.price),
                    text(o.size_base),
                    text(o.received),
                    o.venue,
                    o.route,
                    text(o.fee),
                    o.wait_s,
                    text(o.stress_fee),
                    o.stress_wait_s,
                    text(o.gas_base),
                    text(o.price_usd),
                    o.note,
                    json.dumps(o.details, ensure_ascii=False),
                )
                for o in observations
            ],
        )
    return len(observations)


def latest(
    connection: sqlite3.Connection, token: str, at_ms: int, max_age_ms: int
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM lst_observations WHERE token = ? AND observed_at_ms BETWEEN ? AND ? "
        "ORDER BY observed_at_ms DESC LIMIT 1",
        (token, at_ms - max_age_ms, at_ms),
    ).fetchone()
    return row


def hourly(
    connection: sqlite3.Connection, token: str, start_ms: int, before_ms: int, max_skew_ms: int
) -> list[sqlite3.Row]:
    """По одному наблюдению в час, первому: так свежие и свёрнутые данные весят одинаково."""
    return connection.execute(
        "SELECT *, min(observed_at_ms) FROM lst_observations "
        "WHERE token = ? AND observed_at_ms >= ? AND observed_at_ms < ? "
        "AND abs(observed_at_ms - fair_at_ms) <= ? "
        "GROUP BY observed_at_ms / 3600000 ORDER BY observed_at_ms",
        (token, start_ms, before_ms, max_skew_ms),
    ).fetchall()


def compact(connection: sqlite3.Connection, cutoff_ms: int) -> int:
    """Старше срока хранения остаётся первое наблюдение каждого часа."""
    with transaction(connection):
        return connection.execute(
            "DELETE FROM lst_observations WHERE observed_at_ms < ? AND (token, observed_at_ms) "
            "NOT IN (SELECT token, min(observed_at_ms) FROM lst_observations "
            "WHERE observed_at_ms < ? GROUP BY token, observed_at_ms / 3600000)",
            (cutoff_ms, cutoff_ms),
        ).rowcount


def perp_mark(
    connection: sqlite3.Connection, symbol: str, at_ms: int, max_age_ms: int
) -> Decimal | None:
    """Цена монеты из снимков модуля A."""
    row = connection.execute(
        "SELECT mark_px FROM perp_snapshots WHERE venue = ? AND symbol = ? "
        "AND observed_at_ms BETWEEN ? AND ? ORDER BY slot_ms DESC LIMIT 1",
        (HEDGE_VENUE, symbol, at_ms - max_age_ms, at_ms),
    ).fetchone()
    return None if row is None else dec(row[0])


def funding_rates(
    connection: sqlite3.Connection, symbol: str, after_ms: int, until_ms: int, known_ms: int
) -> list[tuple[int, Decimal]]:
    """Часовые выплаты за (after_ms, until_ms], известные к моменту known_ms."""
    return [
        (row[0], Decimal(row[1]))
        for row in connection.execute(
            "SELECT hour_ms, rate_1h FROM funding_history WHERE venue = ? AND symbol = ? "
            "AND hour_ms > ? AND hour_ms <= ? AND fetched_at_ms <= ? ORDER BY hour_ms",
            (HEDGE_VENUE, symbol, after_ms, until_ms, known_ms),
        )
    ]
