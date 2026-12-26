"""SQLite в режиме WAL: подключение, миграции, журнал запусков."""

import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from arb_scanner.core.clock import from_ms, to_ms
from arb_scanner.core.models import DataStatus

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
MIGRATION_NAME = re.compile(r"(\d{4})_([a-z0-9_]+)\.sql")


@dataclass(frozen=True)
class SourceHealth:
    source: str
    status: DataStatus
    last_success_at: datetime | None
    consecutive_failures: int
    last_error: str | None


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, autocommit=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def migrate(
    connection: sqlite3.Connection, *, now: datetime, directory: Path = MIGRATIONS_DIR
) -> list[int]:
    """Применить новые миграции по порядку, каждую в своей транзакции."""
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at_ms INTEGER NOT NULL)"
    )
    applied = {row[0] for row in connection.execute("SELECT version FROM schema_migrations")}
    found: dict[int, tuple[str, Path]] = {}
    for path in sorted(directory.glob("*.sql")):
        match = MIGRATION_NAME.fullmatch(path.name)
        if match is None or int(match[1]) in found:
            raise ValueError(f"неверное имя или повтор номера миграции: {path.name}")
        found[int(match[1])] = (match[2], path)

    done = []
    for version, (name, path) in sorted(found.items()):
        if version in applied:
            continue
        # Блокировка до проверки: сканер и бот мигрируют одну базу и могут стартовать вместе.
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (version,)
            ).fetchone()
            if row is None:
                connection.executescript(path.read_text(encoding="utf-8"))
                connection.execute(
                    "INSERT INTO schema_migrations VALUES (?, ?, ?)", (version, name, to_ms(now))
                )
                done.append(version)
            connection.execute("COMMIT")
        except sqlite3.Error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    return done


def record_run(
    connection: sqlite3.Connection,
    *,
    source: str,
    started_at: datetime,
    finished_at: datetime,
    rows_written: int | None,
    error: str | None,
) -> None:
    ok = error is None
    finished_ms = to_ms(finished_at)
    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            "INSERT INTO collection_runs "
            "(source, started_at_ms, finished_at_ms, ok, rows_written, error) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (source, to_ms(started_at), finished_ms, int(ok), rows_written, error),
        )
        connection.execute(
            "INSERT INTO source_status (source, last_success_at_ms, last_error_at_ms, "
            "last_error, consecutive_failures) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (source) DO UPDATE SET "
            "last_success_at_ms = coalesce(excluded.last_success_at_ms, last_success_at_ms), "
            "last_error_at_ms = coalesce(excluded.last_error_at_ms, last_error_at_ms), "
            "last_error = coalesce(excluded.last_error, last_error), "
            "consecutive_failures = CASE excluded.consecutive_failures "
            "WHEN 0 THEN 0 ELSE consecutive_failures + 1 END",
            (
                source,
                finished_ms if ok else None,
                None if ok else finished_ms,
                error,
                0 if ok else 1,
            ),
        )
        connection.execute("COMMIT")
    except sqlite3.Error:
        connection.execute("ROLLBACK")
        raise


def source_health(
    connection: sqlite3.Connection, *, at: datetime, stale_after_s: Mapping[str, float]
) -> list[SourceHealth]:
    """Свежесть каждого источника из конфига. Ни одного успеха: MISSING, а не «всё хорошо»."""
    rows = {row["source"]: row for row in connection.execute("SELECT * FROM source_status")}
    report = []
    for source, max_age_s in stale_after_s.items():
        row = rows.get(source)
        success_ms = None if row is None else row["last_success_at_ms"]
        success = None if success_ms is None else from_ms(success_ms)
        if success is None:
            status = DataStatus.MISSING
        elif at - success > timedelta(seconds=max_age_s):
            status = DataStatus.STALE
        else:
            status = DataStatus.OK
        report.append(
            SourceHealth(
                source=source,
                status=status,
                last_success_at=success,
                consecutive_failures=0 if row is None else row["consecutive_failures"],
                last_error=None if row is None else row["last_error"],
            )
        )
    return report
