"""Команды: check-config, migrate, run, health, report, bot, candles, backtest, paper,
backup, restore, pt, lst, final."""

import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys
from pathlib import Path

from arb_scanner import backup
from arb_scanner.analysis import final_report, funding_report, lst_analysis, pt_analysis
from arb_scanner.analysis.coverage import build_report
from arb_scanner.bot import lst_cards, pt_cards
from arb_scanner.candles import download
from arb_scanner.core import db
from arb_scanner.core.clock import format_warsaw, utc_now
from arb_scanner.core.config import Config, load_config, secret_values
from arb_scanner.core.log import setup_logging
from arb_scanner.core.models import DataStatus
from arb_scanner.core.runner import run_cycle, run_forever
from arb_scanner.lst import report as lst_report
from arb_scanner.paper import report as paper_report
from arb_scanner.pt import report as pt_paper_report
from arb_scanner.sources import job_names, open_jobs, open_venues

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
    report = commands.add_parser("report", help="покрытие, пропуски, задержка, сопоставление")
    report.add_argument("--hours", type=int, default=24, help="за сколько последних часов")
    commands.add_parser("bot", help="Telegram-бот: состояние сбора")
    commands.add_parser("candles", help="загрузить свечи за 90 дней для бэктеста")
    backtest = commands.add_parser("backtest", help="расчёт и бэктест фандинга (этап 3)")
    backtest.add_argument("--out", type=Path, help="записать отчёт в файл, а не на экран")
    paper = commands.add_parser("paper", help="виртуальный счёт (этап 4)")
    paper.add_argument("--trade", type=int, help="разбор одной сделки: все строки и проверка")
    pt = commands.add_parser("pt", help="PT против займа (этап 6)")
    pt.add_argument("--trade", type=int, help="разбор одной PT-сделки с отметками и проверкой")
    pt.add_argument("--analysis", action="store_true", help="отчёт docs/ANALYSIS_PT.md")
    pt.add_argument("--out", type=Path, help="записать отчёт в файл, а не на экран")
    lst = commands.add_parser("lst", help="дисконты стейкинг-токенов (этап 7)")
    lst.add_argument("--trade", type=int, help="разбор одной LST-сделки с проверкой")
    lst.add_argument("--analysis", action="store_true", help="отчёт docs/ANALYSIS_LST.md")
    lst.add_argument("--out", type=Path, help="записать отчёт в файл, а не на экран")
    final = commands.add_parser("final", help="итоговый отчёт по всем модулям (этап 8)")
    final.add_argument("--out", type=Path, help="записать отчёт в файл, а не на экран")
    copy = commands.add_parser("backup", help="копия базы сейчас")
    copy.add_argument("--loop", action="store_true", help="служба: копия раз в сутки")
    back = commands.add_parser("restore", help="поставить базу из копии; службы остановить")
    back.add_argument("archive", type=Path, help="например backups/arb-20261227-032000Z.db.gz")
    return parser.parse_args(argv)


async def run(config: Config, connection: sqlite3.Connection, *, once: bool) -> None:
    async with open_jobs(config, connection) as jobs:
        if once:
            await run_cycle(
                jobs,
                connection,
                timeout_s=config.collection.job_timeout_s,
                interval_s=config.collection.interval_s,
            )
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


async def load_candles(config: Config, connection: sqlite3.Connection) -> int:
    async with open_venues(config) as venues:
        written, failed = await download(config, connection, venues)
    log.info("свечи: новых %d, рынков с ошибкой %d", written, failed)
    return 1 if failed else 0


def restore(config: Config, archive: Path) -> int:
    try:
        old = backup.restore(archive, config.database_path, now=utc_now())
    except (OSError, sqlite3.Error, backup.BackupError) as error:
        print(f"база не восстановлена: {error}", file=sys.stderr)
        return 1
    print(f"база восстановлена из {archive}")
    if old is not None:
        print(f"прежняя база сохранена как {old}; проверьте новую и удалите старую")
    return 0


def make_backups(config: Config, connection: sqlite3.Connection, *, loop: bool) -> int:
    if loop:
        asyncio.run(backup.run_loop(config, connection))
        return 0
    path = asyncio.run(backup.run_once(config, connection))
    if path is None:
        return 1
    for item in backup.backup_files(config.backup.dir):
        print(f"{item.name}  {item.stat().st_size / 1e6:.0f} МБ")
    return 0


def print_health(config: Config, connection: sqlite3.Connection) -> None:
    # Свежесть задачи сбора считается по настройке её источника.
    stale_after = {
        name: config.sources[name.removesuffix("_history")].stale_after_s
        if name.removesuffix("_history") in config.sources
        else 2.0 * config.collection.interval_s
        for name in job_names()
    }
    stale_after[backup.SOURCE] = config.backup.stale_after_h * 3600.0
    for item in db.source_health(connection, at=utc_now(), stale_after_s=stale_after):
        last = "никогда" if item.last_success_at is None else format_warsaw(item.last_success_at)
        line = f"{item.source:20} {STATUS_TEXT[item.status]:12} последний успех: {last}"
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
    if args.command == "restore":  # до открытия базы: иначе мы сами её и займём
        return restore(config, args.archive)

    connection = db.connect(config.database_path)
    try:
        applied = db.migrate(connection, now=utc_now())
        if applied:
            log.info("применены миграции: %s", applied)
        if args.command == "run":
            asyncio.run(run(config, connection, once=args.once))
        elif args.command == "health":
            print_health(config, connection)
        elif args.command == "report":
            print(build_report(connection, config, now=utc_now(), hours=args.hours))
        elif args.command == "backtest":
            text = funding_report.build(connection, config, now=utc_now())
            if args.out:
                args.out.write_text(text, encoding="utf-8")
            else:
                print(text)
        elif args.command == "pt":
            if args.analysis:
                text = pt_analysis.build(connection, config, now=utc_now())
                if args.out:
                    args.out.write_text(text, encoding="utf-8")
                else:
                    print(text)
            elif args.trade is None:
                print(pt_cards.pt_text(connection, config, utc_now()))
            else:
                print(pt_paper_report.trade_text(connection, args.trade, full=True))
        elif args.command == "lst":
            if args.analysis:
                text = lst_analysis.build(connection, config, now=utc_now())
                if args.out:
                    args.out.write_text(text, encoding="utf-8")
                else:
                    print(text)
            elif args.trade is None:
                print(lst_cards.lst_text(connection, config, utc_now()))
            else:
                print(lst_report.trade_text(connection, args.trade))
        elif args.command == "final":
            text = final_report.build(connection, config, now=utc_now())
            if args.out:
                args.out.write_text(text, encoding="utf-8")
            else:
                print(text)
        elif args.command == "paper":
            if args.trade is None:
                print(paper_report.account_text(connection, config, utc_now()))
                print()
                print("\n".join(pt_paper_report.account_lines(connection)))
                print()
                print("\n".join(lst_report.account_lines(connection)))
            else:
                print(paper_report.trade_text(connection, config, args.trade, full=True))
        elif args.command == "backup":
            return make_backups(config, connection, loop=args.loop)
        elif args.command == "candles":
            return asyncio.run(load_candles(config, connection))
        elif args.command == "bot":
            # Импорт здесь: сборщику библиотека Telegram не нужна и не должна занимать память.
            from arb_scanner.bot.app import serve

            asyncio.run(serve(config, connection, os.environ))
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
