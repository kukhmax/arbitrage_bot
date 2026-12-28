"""Что и когда бот пишет сам. Без сети: решение по базе, отправка снаружи.

Отметка «уже сообщал» ставится только после успешной отправки. Если Telegram недоступен,
то же самое сообщение будет предложено на следующей проверке.
"""

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from arb_scanner.bot import cards, lst_cards, messages, pt_cards
from arb_scanner.core.clock import WARSAW, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.models import DataStatus
from arb_scanner.lst import report as lst_report
from arb_scanner.lst import signals as lst_signals
from arb_scanner.paper import report
from arb_scanner.paper.signals import Signal, best_by_coin, load, net_apr
from arb_scanner.pt import report as pt_report
from arb_scanner.pt import signals as pt_signals
from arb_scanner.sources import job_names

MESSAGE_CHARS = 4000  # предел Telegram 4096
CLOSE_WAIT_MS = 6 * 3_600_000  # столько ждать ставки перед сообщением о закрытии
BACKUP_GRACE = timedelta(hours=1)
BACKUP_REMIND_MS = 24 * 3_600_000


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


def joined(parts: Sequence[str]) -> list[str]:
    """Склеить части в столько сообщений, сколько нужно под предел Telegram."""
    chunks: list[str] = []
    for part in parts:
        if chunks and len(chunks[-1]) + len(part) + 2 <= MESSAGE_CHARS:
            chunks[-1] += f"\n\n{part}"
        else:
            chunks.append(part)
    return chunks


def chunks(text: str) -> list[str]:
    """Длинный текст на сообщения Telegram: по пустым строкам, большой блок по строкам."""
    parts: list[str] = []
    for block in text.split("\n\n"):
        if len(block) <= MESSAGE_CHARS:
            parts.append(block)
            continue
        piece = ""
        for line in block.split("\n"):
            if piece and len(piece) + len(line) + 1 > MESSAGE_CHARS:
                parts.append(piece)
                piece = ""
            piece = f"{piece}\n{line}" if piece else line
        parts.append(piece)
    return joined(parts)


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


def backup_notices(
    connection: sqlite3.Connection, config: Config, now: datetime, started_at: datetime
) -> list[Notice]:
    """Копия не удалась или давно не делалась: раз в сутки, и когда всё наладилось."""
    item = messages.backup_health(connection, config, now)
    alerted = get_state(connection, "backup_alert")
    if item.status == DataStatus.OK and not item.consecutive_failures:
        if alerted is None:
            return []
        return [Notice("✅ Копия базы снова создаётся.", forget=["backup_alert"])]
    if not item.consecutive_failures and now - started_at < BACKUP_GRACE:
        return []  # после перезагрузки служба копий сама сделает копию в первые минуты
    now_ms = to_ms(now)
    if alerted is not None and now_ms - int(alerted) < BACKUP_REMIND_MS:
        return []
    return [Notice(messages.backup_text(item), remember={"backup_alert": str(now_ms)})]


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


def is_due(state: str | None, value: Decimal, now_ms: int, config: Config) -> bool:
    """state это «когда послано:доходность:держался ли с тех пор».

    Повтор по монете не раньше cooldown_hours и только если сигнал пропадал или доходность
    изменилась на resend_if_change и больше.
    """
    if state is None:
        return True
    sent_ms, sent_value, active = state.split(":")
    if now_ms - int(sent_ms) < config.alerts.cooldown_hours * 3_600_000:
        return False
    before = Decimal(sent_value)
    return active == "0" or abs(value / before - 1) >= config.alerts.resend_if_change


def due_marks(
    connection: sqlite3.Connection,
    config: Config,
    level: str,
    values: Mapping[str, Decimal],
    now_ms: int,
) -> list[str]:
    """Какие сигналы пора отправить. Заодно отмечает, какие пропали и какие вернулись."""
    prefix = f"sig:{level}:"
    states = dict(
        connection.execute(
            "SELECT key, value FROM bot_state WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        ).fetchall()
    )
    due = [
        key
        for key, value in sorted(values.items())
        if is_due(states.get(prefix + key), value, now_ms, config)
    ]
    sending = {prefix + key for key in due}
    for key, value in states.items():
        flag = "1" if key.removeprefix(prefix) in values else "0"
        if key not in sending and not value.endswith(flag):
            set_state(connection, key, f"{value[:-1]}{flag}")
    return due


def due_signals(
    connection: sqlite3.Connection,
    config: Config,
    level: str,
    active: Mapping[str, Signal],
    now_ms: int,
) -> list[Signal]:
    values = {coin: net_apr(signal, config) for coin, signal in active.items()}
    return [active[coin] for coin in due_marks(connection, config, level, values, now_ms)]


def pt_notices(connection: sqlite3.Connection, config: Config, now: datetime) -> list[Notice]:
    """Сигналы PT: по одной карточке на рынок, повтор по тем же правилам, что у фандинга."""
    now_ms = to_ms(now)
    computed, items = pt_signals.load(connection)
    if computed is None or now_ms - computed > 2 * config.collection.interval_s * 1000:
        return []
    best = {
        f"{chain}:{market}": item
        for (chain, market), item in pt_signals.best_by_market(items).items()
        if item.net_levered is not None
    }
    values = {key: item.net_levered for key, item in best.items() if item.net_levered is not None}
    notices = []
    for key in due_marks(connection, config, "pt", values, now_ms):
        mark = f"{now_ms}:{values[key]:f}:1"
        text = pt_cards.card(best[key], now_ms)
        notices.append(Notice(text, remember={f"sig:pt:{key}": mark}))
    return notices


def pt_paper_notices(connection: sqlite3.Connection) -> list[Notice]:
    """Открытие и закрытие каждой PT-сделки, по одному разу."""
    notices = []
    for trade in connection.execute(
        "SELECT * FROM pt_trades WHERE entry_ms IS NOT NULL ORDER BY id"
    ).fetchall():
        key = f"pt:{trade['id']}"
        if get_state(connection, f"{key}:open") is None:
            notices.append(Notice(pt_report.opened_text(trade), remember={f"{key}:open": "1"}))
        if trade["state"] == "closed" and get_state(connection, f"{key}:close") is None:
            notices.append(Notice(pt_report.closed_text(trade), remember={f"{key}:close": "1"}))
    return notices


def lst_notices(connection: sqlite3.Connection, config: Config, now: datetime) -> list[Notice]:
    """Сигналы LST по порогу или отклонению, повтор по тем же правилам."""
    now_ms = to_ms(now)
    computed, items = lst_signals.load(connection)
    if computed is None or now_ms - computed > 2 * config.collection.interval_s * 1000:
        return []
    found = {item.inputs.token: item for item in items if item.signals}
    values = {}
    for key, item in found.items():  # без пути погашения сравниваем повторы по дисконту
        value = item.net if item.net is not None else item.discount
        assert value is not None
        values[key] = value
    return [
        Notice(
            lst_cards.card(found[key], config, now_ms),
            remember={f"sig:lst:{key}": f"{now_ms}:{values[key]:f}:1"},
        )
        for key in due_marks(connection, config, "lst", values, now_ms)
    ]


def lst_paper_notices(connection: sqlite3.Connection) -> list[Notice]:
    """Открытие и закрытие каждой LST-сделки, по одному разу."""
    notices = []
    for trade in connection.execute(
        "SELECT * FROM lst_trades WHERE entry_ms IS NOT NULL ORDER BY id"
    ).fetchall():
        key = f"lst:{trade['id']}"
        if get_state(connection, f"{key}:open") is None:
            notices.append(Notice(lst_report.opened_text(trade), remember={f"{key}:open": "1"}))
        if trade["state"] == "closed" and get_state(connection, f"{key}:close") is None:
            notices.append(Notice(lst_report.closed_text(trade), remember={f"{key}:close": "1"}))
    return notices


def sent_mark(signal: Signal, config: Config, now_ms: int) -> str:
    return f"{now_ms}:{net_apr(signal, config):f}:1"


def signal_notices(connection: sqlite3.Connection, config: Config, now: datetime) -> list[Notice]:
    now_ms = to_ms(now)
    computed, signals = load(connection)
    if computed is None or now_ms - computed > 2 * config.collection.interval_s * 1000:
        return []  # расчёт старый: сбор стоит, об этом сообщит source_notices

    notices = []
    stable = best_by_coin(signals, "stable", config)
    text = ""
    remember: dict[str, str] = {}
    for signal in due_signals(connection, config, "stable", stable, now_ms):
        card = cards.card(signal, config, now_ms)
        if text and len(text) + len(card) + 2 > MESSAGE_CHARS:
            notices.append(Notice(text, remember=remember))
            text, remember = "", {}
        text = f"{text}\n\n{card}" if text else card
        remember[f"sig:stable:{signal.coin}"] = sent_mark(signal, config, now_ms)
    if text:
        notices.append(Notice(text, remember=remember))

    if not config.alerts.hot_digest_min:
        return notices
    hot = due_signals(connection, config, "now", best_by_coin(signals, "now", config), now_ms)
    last = get_state(connection, "hot_digest_ms")
    if hot and (last is None or now_ms - int(last) >= config.alerts.hot_digest_min * 60_000):
        marks = {f"sig:now:{s.coin}": sent_mark(s, config, now_ms) for s in hot}
        notices.append(
            Notice(cards.hot_text(hot, config), remember={**marks, "hot_digest_ms": str(now_ms)})
        )
    return notices


def paper_notices(connection: sqlite3.Connection, now: datetime) -> list[Notice]:
    """Открытие и закрытие каждой виртуальной сделки, по одному разу."""
    notices = []
    for trade in connection.execute(
        "SELECT * FROM paper_trades WHERE entry_ms IS NOT NULL ORDER BY id"
    ).fetchall():
        key = f"paper:{trade['id']}"
        if get_state(connection, f"{key}:open") is None:
            text = report.opened_text(connection, trade)
            notices.append(Notice(text, remember={f"{key}:open": "1"}))
        if (
            trade["state"] == "closed"
            and get_state(connection, f"{key}:close") is None
            and (trade["funding_complete"] or to_ms(now) - trade["exit_ms"] > CLOSE_WAIT_MS)
        ):
            text = report.closed_text(connection, trade)
            if not trade["funding_complete"]:
                text += "\nНе все ставки за эти часы получены: в итоги счёта сделка не входит."
            notices.append(Notice(text, remember={f"{key}:close": "1"}))
    return notices


def pending(
    connection: sqlite3.Connection, config: Config, now: datetime, started_at: datetime
) -> list[Notice]:
    """Все сообщения, которые пора отправить. В тишине не отправляется и не помечается ничего."""
    if muted_until(connection, now) is not None:
        return []
    return [
        *source_notices(connection, config, now, started_at),
        *backup_notices(connection, config, now, started_at),
        *pair_notices(connection, config),
        *paper_notices(connection, now),
        *pt_paper_notices(connection),
        *lst_paper_notices(connection),
        *signal_notices(connection, config, now),
        *pt_notices(connection, config, now),
        *lst_notices(connection, config, now),
        *summary_notices(connection, config, now),
    ]
