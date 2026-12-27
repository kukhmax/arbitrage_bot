"""Этап 5: копия базы, восстановление из неё, расписание и сообщения о сбоях."""

import asyncio
import gzip
import logging
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from helpers import BASE, FakeClock
from test_collect import CONFIG_PATH

from arb_scanner import __main__, backup
from arb_scanner.bot import messages, watch
from arb_scanner.core import db
from arb_scanner.core.config import Config, load_config


@pytest.fixture
def config(tmp_path: Path) -> Config:
    loaded = load_config(CONFIG_PATH)
    settings = loaded.backup.model_copy(update={"dir": tmp_path / "backups", "keep": 2})
    return loaded.model_copy(
        update={"backup": settings, "database_path": tmp_path / "data" / "arb.db"}
    )


@pytest.fixture
def connection(config: Config) -> Iterator[sqlite3.Connection]:
    conn = db.connect(config.database_path)
    db.migrate(conn, now=BASE)
    conn.execute("INSERT INTO bot_state VALUES ('marker', 'первая')")
    yield conn
    conn.close()


def marker(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute("SELECT value FROM bot_state WHERE key = 'marker'").fetchone()
        return str(row[0])
    finally:
        conn.close()


def test_copy_is_whole_while_the_database_is_in_use(
    connection: sqlite3.Connection, config: Config, tmp_path: Path
) -> None:
    path = backup.make_backup(config.database_path, config.backup.dir, now=BASE)
    assert path.name == "arb-20261225-120000Z.db.gz"
    assert backup.created_at(path) == BASE
    assert [p.name for p in config.backup.dir.iterdir()] == [path.name]  # без временных файлов
    unpacked = tmp_path / "copy.db"
    unpacked.write_bytes(gzip.decompress(path.read_bytes()))
    backup.check_database(unpacked)
    assert marker(unpacked) == "первая"


def test_only_old_copies_of_ours_are_removed(tmp_path: Path) -> None:
    names = [f"arb-202612{day}-012000Z.db.gz" for day in (21, 22, 23)]
    for name in [*names, "заметки.txt", "arb-manual.db.gz"]:
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in backup.prune(tmp_path, 2)] == names[:1]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["arb-manual.db.gz", "заметки.txt", *names[1:]]
    )


def test_restore_returns_old_data_and_keeps_the_replaced_base(
    connection: sqlite3.Connection, config: Config
) -> None:
    path = backup.make_backup(config.database_path, config.backup.dir, now=BASE)
    connection.execute("UPDATE bot_state SET value = 'вторая' WHERE key = 'marker'")

    with pytest.raises(backup.BackupError, match="база занята"):  # открыта этим же тестом
        backup.restore(path, config.database_path, now=BASE)
    assert marker(config.database_path) == "вторая"
    connection.close()

    old = backup.restore(path, config.database_path, now=BASE)
    assert marker(config.database_path) == "первая"
    assert old is not None and marker(old) == "вторая"
    assert sorted(p.name for p in config.database_path.parent.iterdir()) == ["arb.db", old.name]


def test_broken_copy_does_not_touch_the_database(
    connection: sqlite3.Connection, config: Config, tmp_path: Path
) -> None:
    connection.close()
    cut = tmp_path / "arb-20261225-120000Z.db.gz"
    good = backup.make_backup(config.database_path, config.backup.dir, now=BASE)
    cut.write_bytes(good.read_bytes()[:-20])
    garbage = tmp_path / "arb-20261225-130000Z.db.gz"
    garbage.write_bytes(gzip.compress(b"not a database" * 100))
    for archive, reason in ((cut, "повреждена"), (garbage, "не целая база")):
        with pytest.raises(backup.BackupError, match=reason):
            backup.restore(archive, config.database_path, now=BASE)
    assert marker(config.database_path) == "первая"
    assert [p.name for p in config.database_path.parent.iterdir()] == ["arb.db"]


def test_no_copy_without_room_on_disk(
    connection: sqlite3.Connection, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("shutil.disk_usage", lambda _: type("U", (), {"free": 10})())
    with pytest.raises(backup.BackupError, match="мало места"):
        backup.make_backup(config.database_path, config.backup.dir, now=BASE)
    assert backup.backup_files(config.backup.dir) == []


def test_unwritable_folder_is_named_as_such(
    connection: sqlite3.Connection, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Docker создаёт ./backups от root: сообщение должно назвать причину и команду."""
    monkeypatch.setattr("os.access", lambda *_: False)
    assert asyncio.run(backup.run_once(config, connection, now=lambda: BASE)) is None
    text = messages.backup_text(messages.backup_health(connection, config, BASE))
    assert "нет прав на запись в папку" in text
    assert "sudo chown 10001:10001 backups" in text


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-12-27T02:00:00", "2026-12-27T03:20:00"),  # зимой 04:20 Варшавы это 03:20 UTC
        ("2026-12-27T03:20:00", "2026-12-28T03:20:00"),
        ("2027-06-01T12:00:00", "2027-06-02T02:20:00"),  # летом на час раньше по UTC
        ("2027-03-27T22:00:00", "2027-03-28T02:20:00"),  # ночь перевода часов
    ],
)
def test_next_run_is_in_warsaw_time(now: str, expected: str) -> None:
    moment = datetime.fromisoformat(now).replace(tzinfo=UTC)
    assert backup.next_run(moment, "04:20") == datetime.fromisoformat(expected).replace(tzinfo=UTC)


def test_service_copies_at_start_only_without_a_fresh_copy(
    connection: sqlite3.Connection, config: Config
) -> None:
    def start(at: datetime) -> int:
        async def scenario() -> None:
            stop = asyncio.Event()
            stop.set()  # только стартовая часть
            await backup.run_loop(config, connection, stop=stop, now=lambda: at)

        asyncio.run(scenario())
        return len(backup.backup_files(config.backup.dir))

    assert start(BASE) == 1
    assert start(BASE + timedelta(hours=5)) == 1  # перезапуск: копия ещё свежая
    assert start(BASE + timedelta(hours=25)) == 2
    assert start(BASE + timedelta(hours=50)) == 2  # keep = 2
    assert backup.backup_files(config.backup.dir)[0].name.startswith("arb-20261226")
    assert messages.backup_health(connection, config, BASE + timedelta(hours=51)).status == "ok"


def test_copy_is_made_at_start_when_the_base_does_not_know_about_the_last_one(
    connection: sqlite3.Connection, config: Config
) -> None:
    backup.make_backup(config.database_path, config.backup.dir, now=BASE)  # без записи в журнал
    assert backup.needs_copy_at_start(config, connection, BASE + timedelta(hours=1))
    asyncio.run(backup.run_once(config, connection, now=lambda: BASE + timedelta(hours=1)))
    assert not backup.needs_copy_at_start(config, connection, BASE + timedelta(hours=2))


def test_service_retries_in_an_hour_after_a_failure(
    connection: sqlite3.Connection, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    pauses: list[float] = []
    stop = asyncio.Event()

    def refuse(*args: object, **kwargs: object) -> Path:
        raise PermissionError("backups")

    class Timeout:
        def __init__(self, seconds: float) -> None:
            pauses.append(seconds)
            clock.seconds += seconds
            if len(pauses) == 2:
                stop.set()

        async def __aenter__(self) -> None:
            raise TimeoutError

        async def __aexit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(backup, "make_backup", refuse)
    monkeypatch.setattr("asyncio.timeout", Timeout)
    asyncio.run(backup.run_loop(config, connection, stop=stop, now=clock.utc))
    assert pauses == [3600.0, 3600.0]


def test_failure_is_reported_daily_and_recovery_once(
    connection: sqlite3.Connection, config: Config, caplog: pytest.LogCaptureFixture
) -> None:
    started = BASE - timedelta(hours=2)

    def check(at: datetime) -> list[str]:
        notices = watch.backup_notices(connection, config, at, started)
        for notice in notices:
            watch.commit(connection, notice)
        return [n.text for n in notices]

    assert check(BASE - timedelta(minutes=90)) == []  # только что запустились
    (never,) = check(BASE)
    assert "последняя удачная ещё не было" in never

    connection.execute("DELETE FROM bot_state WHERE key = 'backup_alert'")
    readonly = config.backup.model_copy(update={"dir": config.database_path / "inside-a-file"})
    broken = config.model_copy(update={"backup": readonly})
    with caplog.at_level(logging.ERROR):
        assert asyncio.run(backup.run_once(broken, connection, now=lambda: BASE)) is None
    (failed,) = check(BASE)
    assert "сбоев подряд 1" in failed and "docker compose logs" in failed
    assert check(BASE + timedelta(hours=23)) == []
    assert len(check(BASE + timedelta(hours=24))) == 1

    later = BASE + timedelta(hours=25)
    assert asyncio.run(backup.run_once(config, connection, now=lambda: later)) is not None
    assert check(later) == ["✅ Копия базы снова создаётся."]
    assert check(later + timedelta(hours=29)) == []
    (stale,) = check(later + timedelta(hours=31))
    assert "Копия базы не создаётся" in stale


def test_permission_error_tells_how_to_fix(connection: sqlite3.Connection, config: Config) -> None:
    db.record_run(
        connection,
        source="backup",
        started_at=BASE,
        finished_at=BASE,
        rows_written=None,
        error="PermissionError: [Errno 13] Permission denied: 'backups/x'",
    )
    text = messages.backup_text(messages.backup_health(connection, config, BASE))
    assert "sudo chown 10001:10001 backups" in text
    assert "копия базы" in messages.health_text(connection, config, BASE)
    assert "копия базы" in messages.summary_text(connection, config, BASE)


def test_commands_backup_and_restore(
    config: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = CONFIG_PATH.read_text(encoding="utf-8")
    text = text.replace("database_path: data/arb.db", f"database_path: {config.database_path}")
    text = text.replace("dir: backups ", f"dir: {config.backup.dir} ")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")

    def run(*args: str) -> int:
        return __main__.main(["--config", str(path), *args])

    assert run("backup") == 0
    (archive,) = backup.backup_files(config.backup.dir)
    assert archive.name in capsys.readouterr().out
    assert run("restore", str(archive)) == 0
    assert "прежняя база сохранена" in capsys.readouterr().out
    assert run("restore", str(tmp_path / "нет.db.gz")) == 1
    assert "копии нет" in capsys.readouterr().err
