"""Команды: check-config, migrate, run, health."""

import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys
from pathlib import Path

from arb_scanner.core import db
from arb_scanner.core.clock import format_warsaw, utc_now
from arb_scanner.core.config import Config, load_config, secret_values
from arb_scanner.core.log import setup_logging
from arb_scanner.core.models import DataStatus
from arb_scanner.core.runner import run_cycle, run_forever
from arb_scanner.sources import build_jobs

log = logging.getLogger("arb_scanner")

STATUS_TEXT = {
    DataStatus.OK: "свежие",
    DataStatus.STALE: "УСТАРЕЛИ",
    DataStatus.MISSING: "данных нет",
}


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="arb_scanner", description="Сканер DeFi-арбитража")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check-config", help="проверить конфиг")
    commands.add_parser("migrate", help="применить миграции базы")
    run = commands.add_parser("run", help="сбор данных по расписанию")
    run.add_argument("--once", action="store_true", help="один цикл и выход")
    commands.add_parser("health", help="свежесть данных по источникам")
    return parser.parse_args(argv)


async def run(config: Config, connection: sqlite3.Connection, *, once: bool) -> None:
    jobs = build_jobs(config, connection)
    if not jobs:
        log.warning("источников сбора пока нет: они появятся на этапе 2")
    if once:
        await run_cycle(jobs, connection, timeout_s=config.collection.job_timeout_s)
        return
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stop.set)
    log.info("запуск, интервал %d с", config.collection.interval_s)
    await run_forever(
        jobs,
        connection,
        interval_s=config.collection.interval_s,
        timeout_s=config.collection.job_timeout_s,
        stop=stop,
    )
    log.info("остановлен")


def print_health(config: Config, connection: sqlite3.Connection) -> None:
    stale_after = {name: source.stale_after_s for name, source in config.sources.items()}
    for item in db.source_health(connection, at=utc_now(), stale_after_s=stale_after):
        last = "никогда" if item.last_success_at is None else format_warsaw(item.last_success_at)
        line = f"{item.source:14} {STATUS_TEXT[item.status]:12} последний успех: {last}"
        if item.consecutive_failures:
            line += f"; сбоев подряд: {item.consecutive_failures} ({item.last_error})"
        print(line)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config)
    except (OSError, ValueError) as error:
        print(f"ошибка конфига {args.config}: {error}", file=sys.stderr)
        return 2
    setup_logging(config.log_level, secret_values(os.environ))
    if args.command == "check-config":
        print("конфиг в порядке")
        return 0

    connection = db.connect(config.database_path)
    try:
        applied = db.migrate(connection, now=utc_now())
        if applied:
            log.info("применены миграции: %s", applied)
        if args.command == "run":
            asyncio.run(run(config, connection, once=args.once))
        elif args.command == "health":
            print_health(config, connection)
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
