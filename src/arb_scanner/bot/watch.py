"""Что и когда бот пишет сам. Без сети: решение по базе, отправка снаружи.

Отметка «уже сообщал» ставится только после успешной отправки. Если Telegram недоступен,
то же самое сообщение будет предложено на следующей проверке.
"""

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from arb_scanner.bot import messages
from arb_scanner.core.clock import WARSAW, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.sources import job_names


@dataclass(frozen=True)
class Notice:
    text: str
    remember: Mapping[str, str] = field(default_factory=dict)  # записать после отправки
    forget: Sequence[str] = ()


def get_state(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def set_state(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute("INSERT OR REPLACE INTO bot_state VALUES (?, ?)", (key, value))


def drop_state(connection: sqlite3.Connection, key: str) -> None:
    connection.execute("DELETE FROM bot_state WHERE key = ?", (key,))


def commit(connection: sqlite3.Connection, notice: Notice) -> None:
    for key, value in notice.remember.items():
        set_state(connection, key, value)
    for key in notice.forget:
        drop_state(connection, key)


def muted_until(connection: sqlite3.Connection, now: datetime) -> datetime | None:
    value = get_state(connection, "mute_until_ms")
    if value is None or int(value) <= to_ms(now):
        return None
    return from_ms(int(value))


def mute(connection: sqlite3.Connection, now: datetime, hours: int) -> datetime | None:
    """hours=0 снимает тишину."""
    if hours <= 0:
        drop_state(connection, "mute_until_ms")
        return None
    until = now + timedelta(hours=hours)
    set_state(connection, "mute_until_ms", str(to_ms(until)))
    return until


def source_notices(
    connection: sqlite3.Connection, config: Config, now: datetime, started_at: datetime
) -> list[Notice]:
    """Задача молчит дольше порога: одно сообщение обо всех, напоминание через cooldown.

    Отсчёт не раньше запуска бота: после перезагрузки сервера сбору нужно время, чтобы
    отметиться, и это не повод для тревоги.
    """
    rows = {row["source"]: row for row in connection.execute("SELECT * FROM source_status")}
    limit_ms = config.alerts.stale_after_min * 60_000
    cooldown_ms = int(config.alerts.cooldown_hours * 3_600_000)
    now_ms, start_ms = to_ms(now), to_ms(started_at)

    stale: list[tuple[str, int | None, int, str | None]] = []
    recovered: list[str] = []
    due = False
    for name in job_names():
        row = rows.get(name)
        success = None if row is None else row["last_success_at_ms"]
        alerted = get_state(connection, f"stale:{name}")
        if success is not None and now_ms - success <= limit_ms:
            if alerted is not None:
                recovered.append(name)
            continue
        if now_ms - max(success or start_ms, start_ms) <= limit_ms:
            continue
        failures = 0 if row is None else row["consecutive_failures"]
        stale.append((name, success, failures, None if row is None else row["last_error"]))
        due = due or alerted is None or now_ms - int(alerted) >= cooldown_ms

    notices = []
    if due:
        text = messages.stale_text(stale, config.alerts.stale_after_min)
        notices.append(Notice(text, remember={f"stale:{item[0]}": str(now_ms) for item in stale}))
    if recovered:
        notices.append(
            Notice(
                "✅ Сбор восстановился: " + ", ".join(recovered),
                forget=[f"stale:{name}" for name in recovered],
            )
        )
    return notices


def pair_notices(connection: sqlite3.Connection, config: Config) -> list[Notice]:
    """Сообщить о парах, заблокированных после запуска бота."""
    rows = {
        f"pair:{r['venue_a']}:{r['symbol_a']}:{r['venue_b']}:{r['symbol_b']}": r
        for r in messages.blocked_pairs(connection)
    }
    known = {
        row[0] for row in connection.execute("SELECT key FROM bot_state WHERE key LIKE 'pair:%'")
    }
    if get_state(connection, "pairs_seen") is None:
        # Первый запуск: прежние блокировки не новость, они видны в сводке.
        for key in rows:
            set_state(connection, key, "1")
        set_state(connection, "pairs_seen", "1")
        return []
    for key in known - rows.keys():  # разблокирована: следующая блокировка снова новость
        drop_state(connection, key)
    fresh = {key: row for key, row in rows.items() if key not in known}
    if not fresh:
        return []
    text = messages.blocked_text(list(fresh.values()), float(config.funding.max_price_mismatch))
    return [Notice(text, remember=dict.fromkeys(fresh, "1"))]


def summary_notices(connection: sqlite3.Connection, config: Config, now: datetime) -> list[Notice]:
    local = now.astimezone(WARSAW)
    today = local.date().isoformat()
    if local.strftime("%H:%M") < config.alerts.daily_summary_time:
        return []
    if get_state(connection, "summary_date") == today:
        return []
    text = messages.summary_text(connection, config, now)
    return [Notice(text, remember={"summary_date": today})]


def pending(
    connection: sqlite3.Connection, config: Config, now: datetime, started_at: datetime
) -> list[Notice]:
    """Все сообщения, которые пора отправить. В тишине не отправляется и не помечается ничего."""
    if muted_until(connection, now) is not None:
        return []
    return [
        *source_notices(connection, config, now, started_at),
        *pair_notices(connection, config),
        *summary_notices(connection, config, now),
    ]
