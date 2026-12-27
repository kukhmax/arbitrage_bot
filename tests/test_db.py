import sqlite3
from pathlib import Path

import pytest
from helpers import BASE

from arb_scanner.core import db


def test_migrations_apply_once_and_enable_wal(tmp_path: Path) -> None:
    connection = db.connect(tmp_path / "sub" / "test.db")
    assert db.migrate(connection, now=BASE) == [1, 2, 3, 4, 5, 6, 7]
    assert db.migrate(connection, now=BASE) == []
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    connection.close()


def test_failed_migration_is_rolled_back(tmp_path: Path) -> None:
    (tmp_path / "0001_ok.sql").write_text("CREATE TABLE a (x INTEGER);")
    (tmp_path / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER); SELECT * FROM nothing;")
    connection = db.connect(tmp_path / "test.db")
    with pytest.raises(sqlite3.Error):
        db.migrate(connection, now=BASE, directory=tmp_path)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "a" in tables and "b" not in tables
    assert [row[0] for row in connection.execute("SELECT version FROM schema_migrations")] == [1]
    connection.close()


def test_bad_migration_name_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "1_x.sql").write_text("SELECT 1;")
    connection = db.connect(tmp_path / "test.db")
    with pytest.raises(ValueError):
        db.migrate(connection, now=BASE, directory=tmp_path)
    connection.close()
