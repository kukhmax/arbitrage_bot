"""Тексты бота по данным из базы. Без сети и без разметки: имена и ошибки идут как есть."""

import shutil
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from arb_scanner.analysis.coverage import VENUES, coverage, history_rows, period
from arb_scanner.core import db
from arb_scanner.core.clock import format_warsaw, from_ms
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.core.models import DataStatus
from arb_scanner.lst import signals as lst_signals
from arb_scanner.pt import signals as pt_signals
from arb_scanner.sources import job_names

MAX_LISTED = 10  # длинный список обрезается, чтобы сообщение влезло в лимит Telegram
ERROR_CHARS = 150

STATUS_MARK = {DataStatus.OK: "✅", DataStatus.STALE: "⚠️", DataStatus.MISSING: "❔"}
STATUS_TEXT = {
    DataStatus.OK: "свежие",
    DataStatus.STALE: "молчит",
    DataStatus.MISSING: "нет данных",
}


def percent(value: float | None) -> str:
    return "нет данных" if value is None else f"{value:.2%}".replace(".", ",")


def size(bytes_count: int) -> str:
    if bytes_count >= 1e9:
        return f"{bytes_count / 1e9:.1f} ГБ".replace(".", ",")
    return f"{bytes_count / 1e6:.0f} МБ"


def listed(lines: Sequence[str]) -> list[str]:
    if len(lines) <= MAX_LISTED:
        return list(lines)
    return [*lines[:MAX_LISTED], f"… и ещё {len(lines) - MAX_LISTED}"]


def health(connection: sqlite3.Connection, config: Config, now: datetime) -> list[db.SourceHealth]:
    """Свежесть задач по тому же порогу, по которому бот поднимает тревогу."""
    limit_s = config.alerts.stale_after_min * 60
    return db.source_health(connection, at=now, stale_after_s={n: limit_s for n in job_names()})


def health_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    lines = [f"Состояние сбора · {format_warsaw(now)}"]
    for item in health(connection, config, now):
        last = "никогда" if item.last_success_at is None else format_warsaw(item.last_success_at)
        line = f"{STATUS_MARK[item.status]} {item.source}: {STATUS_TEXT[item.status]}, успех {last}"
        if item.consecutive_failures:
            error = (item.last_error or "")[:ERROR_CHARS]
            line += f"; сбоев подряд {item.consecutive_failures}: {error}"
        lines.append(line)
    lines.append(backup_line(backup_health(connection, config, now)))
    return "\n".join(lines)


def backup_health(connection: sqlite3.Connection, config: Config, now: datetime) -> db.SourceHealth:
    limit_s = config.backup.stale_after_h * 3600
    (item,) = db.source_health(connection, at=now, stale_after_s={"backup": limit_s})
    return item


def backup_line(item: db.SourceHealth) -> str:
    last = "ещё не было" if item.last_success_at is None else format_warsaw(item.last_success_at)
    mark = STATUS_MARK[item.status] if not item.consecutive_failures else "⚠️"
    line = f"{mark} копия базы: последняя удачная {last}"
    if item.consecutive_failures:
        line += (
            f"; сбоев подряд {item.consecutive_failures}: {(item.last_error or '')[:ERROR_CHARS]}"
        )
    return line


def backup_text(item: db.SourceHealth) -> str:
    lines = ["⚠️ Копия базы не создаётся.", backup_line(item).removeprefix("⚠️ ").removeprefix("❔ ")]
    if "PermissionError" in (item.last_error or ""):
        lines.append("На сервере в папке проекта: sudo chown 10001:10001 backups")
    lines.append("Журнал: docker compose logs --tail=20 backup")
    return "\n".join(lines)


def blocked_pairs(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute(
        "SELECT * FROM pair_checks WHERE blocked_since_ms IS NOT NULL "
        "ORDER BY coin, venue_a, venue_b"
    ).fetchall()


def database_bytes(path: Path) -> int:
    files = (path, path.with_name(path.name + "-wal"))
    return sum(file.stat().st_size for file in files if file.exists())


def measurement_line(config: Config, now: datetime) -> str:
    """Сколько дней набрано для итогового решения: чтобы о нём не забыть."""
    days, need = (now - config.final.since).days, config.final.min_days
    if days >= need:
        return f"Замер: {days} дн., пора строить итоговый отчёт командой final"
    return f"Замер для итогового решения: день {max(0, days)} из {need}"


def summary_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    lines = [f"📊 Сводка за сутки · {format_warsaw(now)}"]

    silent = [item.source for item in health(connection, config, now) if item.status != "ok"]
    lines.append(
        f"Сбор: ⚠️ молчат {', '.join(silent)}"
        if silent
        else f"Сбор: все {len(job_names())} задач свежие"
    )

    interval = config.collection.interval_s
    bounds = period(connection, now=now, hours=24, interval_s=interval)
    if bounds is None:
        lines.append("Данных пока нет.")
    else:
        first, last = bounds
        gaps = []
        for table in ("perp_snapshots", "book_snapshots"):
            items = [coverage(connection, table, v, first, last, interval * 1000) for v in VENUES]
            expected = sum(item.expected for item in items)
            actual = sum(item.actual for item in items)
            gaps.append(None if not expected else 1 - actual / expected)
        covered = (last - first) / HOUR_MS + interval / 3600
        period_text = f"{covered:.1f}".replace(".", ",")
        lines.append(
            f"Пропуски за {period_text} ч: снимки {percent(gaps[0])}, стаканы {percent(gaps[1])}"
        )
        runs, failed = connection.execute(
            "SELECT count(*), coalesce(sum(1 - ok), 0) FROM collection_runs "
            "WHERE started_at_ms >= ?",
            (first,),
        ).fetchone()
        lines.append(f"Запуски задач: {runs}, сбоев {failed}")

        history = []
        for venue in VENUES:
            rows, wanted = history_rows(
                connection, venue, now=now, days=config.collection.history_days
            )
            history.append(f"{venue} {len(rows)}/{wanted}")
        lines.append("История фандинга, рынков: " + ", ".join(history))

    coins = sorted({row["coin"] for row in blocked_pairs(connection)})
    lines.append("Заблокированные пары: " + (", ".join(listed(coins)) if coins else "нет"))

    lines.append(backup_line(backup_health(connection, config, now)))
    lines.append(measurement_line(config, now))
    path = config.database_path
    free = shutil.disk_usage(path.parent).free
    lines.append(f"База: {size(database_bytes(path))}, свободно на диске: {size(free)}")
    states = dict(
        connection.execute("SELECT state, count(*) FROM paper_trades GROUP BY state").fetchall()
    )
    held = states.get("open", 0) + states.get("closing", 0)
    lines.append(
        f"Виртуально: открыто {held}, закрыто {states.get('closed', 0)}. Подробнее: /paper"
    )
    _, pairs = pt_signals.load(connection)
    pt_states = dict(
        connection.execute("SELECT state, count(*) FROM pt_trades GROUP BY state").fetchall()
    )
    lines.append(
        f"PT против займа: пар {len(pairs)}, прошли пороги {sum(x.passes for x in pairs)}; "
        f"сделок открыто {pt_states.get('open', 0)}, закрыто {pt_states.get('closed', 0)}. "
        "Подробнее: /pt"
    )
    _, tokens = lst_signals.load(connection)
    lst_states = dict(
        connection.execute("SELECT state, count(*) FROM lst_trades GROUP BY state").fetchall()
    )
    lines.append(
        f"Дисконты LST: токенов {len(tokens)}, сигналов {sum(bool(x.signals) for x in tokens)}; "
        f"сделок открыто {lst_states.get('open', 0)}, закрыто {lst_states.get('closed', 0)}. "
        "Подробнее: /lst"
    )
    return "\n".join(lines)


def stale_text(
    items: Sequence[tuple[str, int | None, int, str | None]], stale_after_min: int
) -> str:
    """items: (задача, время успеха в мс или None, сбоев подряд, текст ошибки)."""
    lines = [f"⚠️ Нет успешного сбора дольше {stale_after_min} мин:"]
    for source, success_ms, failures, error in items:
        if success_ms is None:
            line = f"• {source}: успехов ещё не было"
        else:
            line = f"• {source}: последний успех {format_warsaw(from_ms(success_ms))}"
        if failures:
            line += f"; сбоев подряд {failures}: {(error or '')[:ERROR_CHARS]}"
        lines.append(line)
    lines.append("Журнал на сервере: docker compose logs --tail=50 scanner")
    return "\n".join(lines)


def blocked_text(rows: Sequence[sqlite3.Row], max_mismatch: float) -> str:
    lines = [
        f"🔒 Цены разошлись больше чем на {percent(max_mismatch)}, пары исключены из расчётов:"
    ]
    lines += listed(
        [
            f"• {row['coin']}: {row['venue_a']} {row['symbol_a']} / "
            f"{row['venue_b']} {row['symbol_b']}, сейчас {percent(float(row['last_mismatch']))}"
            for row in rows
        ]
    )
    lines.append("Проверьте, одна ли это монета. Разрешить: funding.unblocked_coins в config.yaml.")
    return "\n".join(lines)
