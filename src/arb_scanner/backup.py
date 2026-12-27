"""Ежедневная копия базы и восстановление из неё.

Копия это VACUUM INTO: один согласованный снимок, сборщик в это время продолжает писать. Перед
сжатием копия проверяется, а под окончательным именем на диске появляется только целый файл.
Копии лежат на том же диске: они спасают от порчи базы и удаления тома, но не от потери сервера.
"""

import asyncio
import contextlib
import gzip
import logging
import os
import re
import shutil
import signal
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from arb_scanner.core import db
from arb_scanner.core.clock import WARSAW, utc_now
from arb_scanner.core.config import Config
from arb_scanner.core.models import DataStatus
from arb_scanner.core.runner import Now

log = logging.getLogger(__name__)

SOURCE = "backup"  # имя в журнале запусков и в source_status
NAME = re.compile(r"arb-(\d{8}-\d{6})Z\.db\.gz")
STAMP = "%Y%m%d-%H%M%S"
COMPRESS_LEVEL = 1  # на 138 МБ: уровень 1 это 1,2 с и 36 МБ, уровень 6 это 4,6 с и 31 МБ
CHUNK = 1 << 20
FRESH = timedelta(hours=24)  # при запуске службы копия не моложе этого: новая не нужна
RETRY_S = 3600.0  # после неудачи


class BackupError(Exception):
    """Копию нельзя сделать или восстановить; текст объясняет почему."""


def backup_files(directory: Path) -> list[Path]:
    """Только наши копии, от старой к новой: чужие файлы в папке не трогаются."""
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if NAME.fullmatch(path.name))


def created_at(path: Path) -> datetime:
    match = NAME.fullmatch(path.name)
    if match is None:
        raise ValueError(f"не имя копии: {path.name}")
    return datetime.strptime(match[1], STAMP).replace(tzinfo=UTC)


def check_database(path: Path) -> None:
    connection = sqlite3.connect(path, autocommit=True)
    try:
        answer = connection.execute("PRAGMA quick_check").fetchone()[0]
    except sqlite3.DatabaseError as error:
        raise BackupError(f"это не целая база SQLite: {error}") from error
    finally:
        connection.close()
    if answer != "ok":
        raise BackupError(f"проверка базы не пройдена: {answer}")


def make_backup(database: Path, directory: Path, *, now: datetime) -> Path:
    if not database.exists():
        raise BackupError(f"базы нет: {database}")
    directory.mkdir(parents=True, exist_ok=True)
    if not os.access(directory, os.W_OK | os.X_OK):  # иначе SQLite скажет только «не открыть»
        raise PermissionError(f"нет прав на запись в папку {directory}")
    for leftover in directory.glob(".arb-*.tmp"):  # остатки прерванного запуска
        leftover.unlink()
    size = sum(
        path.stat().st_size
        for path in (database, database.with_name(database.name + "-wal"))
        if path.exists()
    )
    free = shutil.disk_usage(directory).free
    if free < 2 * size:  # несжатый снимок плюс архив, с запасом
        raise BackupError(f"мало места: свободно {free / 1e9:.1f} ГБ, нужно {2 * size / 1e9:.1f}")

    target = directory / f"arb-{now.astimezone(UTC):{STAMP}}Z.db.gz"
    copy = directory / f".{target.name}.copy.tmp"
    packed = directory / f".{target.name}.pack.tmp"
    try:
        source = db.connect(database)
        try:
            source.execute("VACUUM INTO ?", (str(copy),))
        finally:
            source.close()
        check_database(copy)
        with copy.open("rb") as raw, packed.open("wb") as file:
            with gzip.GzipFile(fileobj=file, mode="wb", compresslevel=COMPRESS_LEVEL) as out:
                shutil.copyfileobj(raw, out, CHUNK)
            file.flush()
            os.fsync(file.fileno())
        packed.replace(target)
    finally:
        copy.unlink(missing_ok=True)
        packed.unlink(missing_ok=True)
    return target


def prune(directory: Path, keep: int) -> list[Path]:
    old = backup_files(directory)[:-keep]
    for path in old:
        path.unlink()
    return old


def ensure_not_in_use(database: Path) -> None:
    """Монопольная блокировка не берётся, пока базу держит открытой хоть один процесс."""
    connection = sqlite3.connect(database, autocommit=True, timeout=1.0)
    try:
        connection.execute("PRAGMA locking_mode = EXCLUSIVE")
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("ROLLBACK")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # всё из WAL в основной файл
    except sqlite3.OperationalError as error:
        raise BackupError(
            f"база занята ({error}). Сначала остановите службы: "
            "docker compose stop scanner bot backup"
        ) from error
    finally:
        connection.close()


def restore(archive: Path, database: Path, *, now: datetime) -> Path | None:
    """Поставить базу из копии. Прежняя база не удаляется: возвращается её новое имя."""
    if not archive.is_file():
        raise BackupError(f"копии нет: {archive}")
    database.parent.mkdir(parents=True, exist_ok=True)
    unpacked = database.with_name(database.name + ".restoring")
    try:
        try:
            with gzip.open(archive, "rb") as source, unpacked.open("wb") as out:
                shutil.copyfileobj(source, out, CHUNK)
        except (gzip.BadGzipFile, EOFError) as error:
            raise BackupError(f"копия повреждена: {error}") from error
        check_database(unpacked)
        old = None
        if database.exists():
            ensure_not_in_use(database)
            old = database.with_name(f"{database.name}.before-restore-{now:{STAMP}}Z")
            database.rename(old)
        for suffix in ("-wal", "-shm"):  # от прежней базы: к новой они не относятся
            database.with_name(database.name + suffix).unlink(missing_ok=True)
        unpacked.rename(database)
    finally:
        unpacked.unlink(missing_ok=True)
    return old


def next_run(now: datetime, at: str) -> datetime:
    """Ближайшее время at (по Варшаве) строго после now."""
    hour, minute = map(int, at.split(":"))
    target = now.astimezone(WARSAW).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.astimezone(UTC)


async def run_once(
    config: Config, connection: sqlite3.Connection, *, now: Now = utc_now
) -> Path | None:
    """Одна копия и удаление лишних. Успех и неудача записываются: о них сообщит бот."""
    started = now()
    settings = config.backup
    path, error = None, None
    try:
        path = await asyncio.to_thread(make_backup, config.database_path, settings.dir, now=started)
        prune(settings.dir, settings.keep)
    except (OSError, sqlite3.Error, BackupError) as failure:
        error = f"{type(failure).__name__}: {failure}"[:500]
        log.error("копия базы не сделана: %s", error)
    db.record_run(
        connection,
        source=SOURCE,
        started_at=started,
        finished_at=now(),
        rows_written=None if error else 1,
        error=error,
    )
    if path is not None and error is None:
        log.info(
            "копия базы %s: %.0f МБ за %.0f с",
            path.name,
            path.stat().st_size / 1e6,
            (now() - started).total_seconds(),
        )
    return None if error else path


def needs_copy_at_start(config: Config, connection: sqlite3.Connection, at: datetime) -> bool:
    """Свежей копии нет на диске, или база о ней не знает (так бывает после восстановления)."""
    files = backup_files(config.backup.dir)
    if not files or at - created_at(files[-1]) >= FRESH:
        return True
    limit_s = config.backup.stale_after_h * 3600.0
    (known,) = db.source_health(connection, at=at, stale_after_s={SOURCE: limit_s})
    return known.status != DataStatus.OK or known.consecutive_failures > 0


async def run_loop(
    config: Config,
    connection: sqlite3.Connection,
    *,
    stop: asyncio.Event | None = None,
    now: Now = utc_now,
) -> None:
    """Служба: копия при запуске, если свежей нет, дальше раз в сутки в заданное время."""
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop.set)
    failed = False
    if needs_copy_at_start(config, connection, now()):
        failed = await run_once(config, connection, now=now) is None
    while not stop.is_set():
        moment = now()
        pause = (next_run(moment, config.backup.time) - moment).total_seconds()
        if failed:
            pause = min(pause, RETRY_S)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(pause):
                await stop.wait()
        if not stop.is_set():
            failed = await run_once(config, connection, now=now) is None
