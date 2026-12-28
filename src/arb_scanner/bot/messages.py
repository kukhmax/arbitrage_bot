"""Тексты бота по данным из базы. Без сети и без разметки: имена и ошибки идут как есть."""

import shutil
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from arb_scanner.analysis.coverage import ACCEPTED_GAP, VENUES, coverage, history_rows, period
from arb_scanner.core import db
from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.core.models import DataStatus
from arb_scanner.lst import signals as lst_signals
from arb_scanner.paper.report import short_time
from arb_scanner.pt import signals as pt_signals
from arb_scanner.sources import LST_JOBS, PT_JOBS, job_names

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


def job_group(name: str) -> str:
    if name in PT_JOBS:
        return "🔒 PT против займа"
    if name in LST_JOBS:
        return "💧 Стейкинг-токены"
    return "⚙️ Служебное" if name == "retention" else "💱 Биржи (фандинг)"


def health_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    items = health(connection, config, now)
    backup = backup_health(connection, config, now)
    fine = all(item.status == DataStatus.OK for item in [*items, backup])
    lines = [
        f"🩺 Состояние сбора · {format_warsaw(now)}",
        "✅ Всё работает."
        if fine
        else "⚠️ Не всё в порядке: смотрите строки с ⚠️ и ❔. Сбои сайтов обычно проходят сами.",
    ]
    group = ""
    for item in items:
        if job_group(item.source) != group:
            group = job_group(item.source)
            lines += ["", group]
        last = (
            "никогда" if item.last_success_at is None else short_time(to_ms(item.last_success_at))
        )
        line = f"{STATUS_MARK[item.status]} {item.source}: {STATUS_TEXT[item.status]}, успех {last}"
        if item.consecutive_failures:
            error = (item.last_error or "")[:ERROR_CHARS]
            line += f"; сбоев подряд {item.consecutive_failures}: {error}"
        lines.append(line)
    lines += ["", backup_line(backup)]
    return "\n".join(lines)


def backup_health(connection: sqlite3.Connection, config: Config, now: datetime) -> db.SourceHealth:
    limit_s = config.backup.stale_after_h * 3600
    (item,) = db.source_health(connection, at=now, stale_after_s={"backup": limit_s})
    return item


def backup_line(item: db.SourceHealth) -> str:
    mark = STATUS_MARK[item.status] if not item.consecutive_failures else "⚠️"
    line = f"{mark} копия базы: ещё не было"
    if item.last_success_at is not None:
        line = f"{mark} копия базы: последняя удачная {format_warsaw(item.last_success_at)}"
    if item.consecutive_failures:
        line += (
            f"; сбоев подряд {item.consecutive_failures}: {(item.last_error or '')[:ERROR_CHARS]}"
        )
    return line


def backup_text(item: db.SourceHealth) -> str:
    lines = ["⚠️ Копия базы не создаётся.", backup_line(item).removeprefix("⚠️ ").removeprefix("❔ ")]
    lines.append("ℹ️ Сбор данных это не останавливает, но без копии историю можно потерять.")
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


def progress(done: int, need: int) -> str:
    filled = min(10, max(0, done) * 10 // need)
    return "▰" * filled + "▱" * (10 - filled)


def trade_counts(connection: sqlite3.Connection, table: str) -> tuple[int, int]:
    """(открыто, закрыто)."""
    states = dict(
        connection.execute(f"SELECT state, count(*) FROM {table} GROUP BY state").fetchall()
    )
    return states.get("open", 0) + states.get("closing", 0), states.get("closed", 0)


def collection_lines(connection: sqlite3.Connection, config: Config, now: datetime) -> list[str]:
    """Как собираются данные за сутки."""
    silent = [item.source for item in health(connection, config, now) if item.status != "ok"]
    lines = [
        "🩺 Сбор данных",
        f"⚠️ Сбор: молчат {', '.join(listed(silent))}"
        if silent
        else f"✅ Сбор: все {len(job_names())} задач свежие",
    ]
    interval = config.collection.interval_s
    bounds = period(connection, now=now, hours=24, interval_s=interval)
    if bounds is None:
        return [*lines, "❔ Данных пока нет."]
    first, last = bounds
    gaps = []
    for table in ("perp_snapshots", "book_snapshots"):
        items = [coverage(connection, table, v, first, last, interval * 1000) for v in VENUES]
        expected = sum(item.expected for item in items)
        actual = sum(item.actual for item in items)
        gaps.append(None if not expected else 1 - actual / expected)
    covered = (last - first) / HOUR_MS + interval / 3600
    period_text = f"{covered:.1f}".replace(".", ",")
    small = all(gap is not None and gap <= ACCEPTED_GAP for gap in gaps)
    lines.append(
        f"{'✅' if small else '⚠️'} Пропуски за {period_text} ч: снимки {percent(gaps[0])}, "
        f"стаканы {percent(gaps[1])}"
        + ("" if small else " (сбор останавливался или сайт не отвечал)")
    )
    runs, failed = connection.execute(
        "SELECT count(*), coalesce(sum(1 - ok), 0) FROM collection_runs WHERE started_at_ms >= ?",
        (first,),
    ).fetchone()
    lines.append(f"▫️ Запуски задач: {runs}, сбоев {failed}")
    history = []
    for venue in VENUES:
        rows, wanted = history_rows(connection, venue, now=now, days=config.collection.history_days)
        history.append(f"{venue} {len(rows)}/{wanted}")
    lines.append("▫️ История фандинга, рынков: " + ", ".join(history))
    return lines


def summary_text(connection: sqlite3.Connection, config: Config, now: datetime) -> str:
    silent = any(item.status != "ok" for item in health(connection, config, now))
    backup = backup_health(connection, config, now)
    fine = not silent and backup.status == DataStatus.OK and not backup.consecutive_failures
    lines = [
        f"📊 Сводка за сутки · {format_warsaw(now)}",
        "✅ Всё работает, от вас ничего не требуется."
        if fine
        else "⚠️ Есть проблема: смотрите раздел «Сбор данных» ниже.",
        "",
        "💼 Виртуальные сделки (настоящих денег нет)",
    ]
    held, closed = trade_counts(connection, "paper_trades")
    lines.append(f"💱 Фандинг: открыто {held}, закрыто {closed} → /paper")
    _, pairs = pt_signals.load(connection)
    held, closed = trade_counts(connection, "pt_trades")
    lines.append(
        f"🔒 PT против займа: открыто {held}, закрыто {closed} · подходящих пар "
        f"{sum(x.passes for x in pairs)} из {len(pairs)} → /pt"
    )
    _, tokens = lst_signals.load(connection)
    held, closed = trade_counts(connection, "lst_trades")
    lines.append(
        f"💧 Скидки LST: открыто {held}, закрыто {closed} · сигналов "
        f"{sum(bool(x.signals) for x in tokens)} (токенов {len(tokens)}) → /lst"
    )

    days, need = (now - config.final.since).days, config.final.min_days
    lines += ["", f"⏳ {measurement_line(config, now)}", progress(days, need), ""]
    lines += collection_lines(connection, config, now)
    path = config.database_path
    free = shutil.disk_usage(path.parent).free
    coins = sorted({row["coin"] for row in blocked_pairs(connection)})
    lines += [
        backup_line(backup),
        f"▫️ База: {size(database_bytes(path))}, свободно на диске: {size(free)}",
        "🔒 Заблокированные пары: " + (", ".join(listed(coins)) if coins else "нет"),
        "",
        "📚 Непонятные слова: /info",
    ]
    return "\n".join(lines)


def info_text() -> str:
    """Словарик для новичка: три стратегии и термины из сообщений."""
    return "\n".join(
        [
            "📚 Что я делаю",
            "Проверяю три способа заработка в DeFi на бумаге. Настоящих денег, ключей и сделок "
            "здесь нет.",
            "",
            "💱 Фандинг. Открываем по одной монете противоположные позиции на двух биржах: шорт "
            "там, где за него платят больше, лонг на другой. Цена монеты почти не важна, доходом "
            "становится разница платежей.",
            "",
            "🔒 PT против займа. PT это токен, который к дате погашения стоит 1 единицу актива. "
            "Покупаем дешевле и ждём. «С плечом»: часть денег берём в долг.",
            "",
            "💧 Стейкинг-токены (LST). Токены застейканных ETH и SOL иногда продают дешевле, чем "
            "за них дают в самом протоколе. Покупаем со скидкой и меняем.",
            "",
            "📖 Слова",
            "• Шорт: зарабатывает, когда цена падает. Лонг: когда растёт.",
            "• Фандинг: платежи между шортами и лонгами, на этих биржах каждый час.",
            "• Спред: разница ставок двух бирж.",
            "• Годовых: сколько вышло бы за год, если так будет весь год. Обычно так долго не "
            "держится.",
            "• Чистыми: уже без комиссий и потерь на цене.",
            "• Номинал ноги: размер позиции на одной бирже.",
            "• Проскальзывание: насколько хуже выходит цена из-за размера заявки.",
            "• Окупаемость: за сколько доход вернёт расходы на вход и выход.",
            "• Ликвидация: биржа или протокол принудительно закрывает позицию, залог теряется.",
            "• HF: запас прочности займа. На 1,0 происходит ликвидация.",
            "• Плечо: во сколько раз позиция больше своих денег.",
            "• USDC в Aave: для сравнения, туда можно просто положить доллары под процент.",
            "• Дисконт: скидка к цене, которую за токен даёт сам протокол.",
            "• П.п.: процентные пункты. С 8% до 11% это +3 п.п.",
            "• Отвязка: актив перестал стоить столько, сколько должен.",
            "• Газ: плата сети за транзакцию.",
            "• σ: во сколько раз отклонение больше обычного разброса. 3σ это редкий случай.",
            "",
            "Значки: ✅ хорошо или подходит, ❌ убыток, ⚠️ внимание, ⏳ ждём.",
        ]
    )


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
    lines.append(
        "ℹ️ Часто это временный сбой на стороне сайта: я напишу, когда сбор восстановится. "
        "Если дольше часа, посмотрите журнал на сервере: docker compose logs --tail=50 scanner"
    )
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
    lines += [
        "ℹ️ Разные цены под одним названием могут означать разные монеты, поэтому пару не считаем.",
        "Проверьте, одна ли это монета. Разрешить: funding.unblocked_coins в config.yaml.",
    ]
    return "\n".join(lines)
