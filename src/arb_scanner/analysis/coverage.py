"""Отчёт этапа 2: покрытие, пропуски, задержка, история, подозрительные сопоставления.

Пропуск: окно, в котором рынок должен был дать запись, а записи нет. Ожидаемые окна
считаются от первого появления рынка до конца периода, поэтому простой сканера или биржи
виден как пропуск, а не исчезает из знаменателя.
"""

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import combinations

from arb_scanner.core.clock import format_warsaw, from_ms, to_ms
from arb_scanner.core.config import Config
from arb_scanner.core.market import HOUR_MS
from arb_scanner.core.tickers import split_ticker

VENUES = ("hyperliquid", "lighter", "extended")
ACCEPTED_GAP = 0.01
TOP_SUSPICIOUS = 10


@dataclass(frozen=True)
class Coverage:
    markets: int
    expected: int
    actual: int

    @property
    def gap(self) -> float | None:
        return None if not self.expected else 1 - self.actual / self.expected


def period(
    connection: sqlite3.Connection, *, now: datetime, hours: int, interval_s: int
) -> tuple[int, int] | None:
    """(первый, последний) слот периода. Текущее окно не берётся: оно ещё собирается."""
    step = interval_s * 1000
    last = (to_ms(now) // step - 1) * step
    first_seen = connection.execute("SELECT min(slot_ms) FROM perp_snapshots").fetchone()[0]
    if first_seen is None:
        return None
    first = max(first_seen, last - hours * HOUR_MS + step)
    return None if first > last else (first, last)


def coverage(
    connection: sqlite3.Connection, table: str, venue: str, first: int, last: int, step: int
) -> Coverage:
    """table: perp_snapshots или book_snapshots."""
    since = "first_seen_ms" if table == "perp_snapshots" else "book_since_ms"
    latest = connection.execute(
        "SELECT max(last_seen_ms) FROM markets WHERE venue = ?", (venue,)
    ).fetchone()[0]
    markets = expected = actual = 0
    for row in connection.execute(
        f"SELECT symbol, {since} AS since, last_seen_ms FROM markets "
        f"WHERE venue = ? AND {since} IS NOT NULL",
        (venue,),
    ).fetchall():
        start = max(first, row["since"])
        # Биржа отвечала после того, как рынок пропал из списка: он снят с торгов.
        end = last if row["last_seen_ms"] >= (latest or 0) else min(last, row["last_seen_ms"])
        if start > end:
            continue
        markets += 1
        expected += (end - start) // step + 1
        actual += connection.execute(
            f"SELECT count(*) FROM {table} WHERE venue = ? AND symbol = ? "
            "AND slot_ms BETWEEN ? AND ?",
            (venue, row["symbol"], start, end),
        ).fetchone()[0]
    return Coverage(markets, expected, actual)


def percentile(ordered: Sequence[int], share: float) -> int:
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def latency(connection: sqlite3.Connection, table: str, venue: str, first: int, last: int) -> str:
    """Через сколько секунд после начала окна получены данные: медиана, p95, максимум."""
    values = [
        row[0]
        for row in connection.execute(
            f"SELECT observed_at_ms - slot_ms FROM {table} "
            "WHERE venue = ? AND slot_ms BETWEEN ? AND ? ORDER BY 1",
            (venue, first, last),
        )
    ]
    if not values:
        return "нет данных"
    return (
        f"{percentile(values, 0.5) / 1000:.0f} / {percentile(values, 0.95) / 1000:.0f} / "
        f"{values[-1] / 1000:.0f}"
    )


def missing_values(
    connection: sqlite3.Connection, venue: str, first: int, last: int
) -> dict[str, int]:
    row = connection.execute(
        "SELECT sum(funding_1h IS NULL), sum(mark_px IS NULL), sum(open_interest_usd IS NULL) "
        "FROM perp_snapshots WHERE venue = ? AND slot_ms BETWEEN ? AND ?",
        (venue, first, last),
    ).fetchone()
    return {"ставка": row[0] or 0, "цена": row[1] or 0, "открытый интерес": row[2] or 0}


def shallow_books(
    connection: sqlite3.Connection, venue: str, first: int, last: int, notionals: Sequence[Decimal]
) -> dict[str, tuple[int, int]]:
    """Номинал -> (сколько стаканов не вмещают заявку, сколько всего)."""
    result = {format(n, "f"): [0, 0] for n in notionals}
    for row in connection.execute(
        "SELECT slippage FROM book_snapshots WHERE venue = ? AND slot_ms BETWEEN ? AND ?",
        (venue, first, last),
    ):
        table = json.loads(row[0])
        for notional, counts in result.items():
            sides = table.get(notional)
            if sides is None:
                continue
            counts[1] += 1
            counts[0] += sides["buy"] is None or sides["sell"] is None
    return {notional: (bad, total) for notional, (bad, total) in result.items()}


@dataclass(frozen=True)
class Suspicious:
    coin: str
    markets: str
    max_mismatch: Decimal
    breaches: int
    samples: int
    blocked: bool
    notes: str

    @property
    def score(self) -> tuple[bool, Decimal, bool]:
        return (self.blocked, self.max_mismatch, bool(self.notes))


def suspicious_pairs(connection: sqlite3.Connection) -> list[Suspicious]:
    """Пары, которые стоит проверить глазами: сначала заблокированные, затем по расхождению."""
    markets = {
        (r["venue"], r["symbol"]): r for r in connection.execute("SELECT * FROM markets").fetchall()
    }
    found = []
    for row in connection.execute("SELECT * FROM pair_checks").fetchall():
        a = markets.get((row["venue_a"], row["symbol_a"]))
        b = markets.get((row["venue_b"], row["symbol_b"]))
        if a is None or b is None:
            continue
        notes = []
        if a["multiplier"] != b["multiplier"]:
            notes.append(f"множители {a['multiplier']} и {b['multiplier']}")
        if a["multiplier"] != 1 or b["multiplier"] != 1:
            names = {split_ticker(x["symbol"].removesuffix("-USD"))[0] for x in (a, b)}
            if len(names) > 1:
                notes.append("разные имена")
        found.append(
            Suspicious(
                coin=row["coin"],
                markets=f"{row['venue_a']} {row['symbol_a']} / {row['venue_b']} {row['symbol_b']}",
                max_mismatch=Decimal(row["max_mismatch"]),
                breaches=row["breaches"],
                samples=row["samples"],
                blocked=row["blocked_since_ms"] is not None,
                notes=", ".join(notes),
            )
        )
    return sorted(found, key=lambda x: x.score, reverse=True)


def common_coins(connection: sqlite3.Connection) -> dict[tuple[str, str], int]:
    result = {}
    for a, b in combinations(VENUES, 2):
        result[(a, b)] = connection.execute(
            "SELECT count(DISTINCT x.coin) FROM markets x JOIN markets y ON x.coin = y.coin "
            "WHERE x.venue = ? AND y.venue = ?",
            (a, b),
        ).fetchone()[0]
    return result


def history_rows(
    connection: sqlite3.Connection, venue: str, *, now: datetime, days: int
) -> tuple[list[sqlite3.Row], int]:
    """(отрезки загруженной истории по рынкам, скольким рынкам она нужна)."""
    target = (to_ms(now) // HOUR_MS - days * 24) * HOUR_MS
    rows = connection.execute(
        "SELECT min(hour_ms) AS low, max(hour_ms) AS high, count(*) AS n FROM funding_history "
        "WHERE venue = ? AND hour_ms >= ? GROUP BY symbol",
        (venue, target),
    ).fetchall()
    wanted = connection.execute(
        "SELECT count(*) FROM markets m WHERE venue = ? AND EXISTS "
        "(SELECT 1 FROM markets o WHERE o.coin = m.coin AND o.venue != m.venue)",
        (venue,),
    ).fetchone()[0]
    return rows, wanted


def history_summary(connection: sqlite3.Connection, venue: str, *, now: datetime, days: int) -> str:
    """Сколько часов истории есть и сколько дыр внутри загруженного отрезка."""
    rows, wanted = history_rows(connection, venue, now=now, days=days)
    if not rows:
        return f"рынков 0 из {wanted}"
    expected = sum((r["high"] - r["low"]) // HOUR_MS + 1 for r in rows)
    actual = sum(r["n"] for r in rows)
    depth = sorted((r["high"] - r["low"]) // HOUR_MS + 1 for r in rows)
    return (
        f"рынков {len(rows)} из {wanted}, часов {actual}, дыр внутри {expected - actual}, "
        f"глубина в днях: медиана {percentile(depth, 0.5) / 24:.0f}, "
        f"минимум {depth[0] / 24:.0f}, максимум {depth[-1] / 24:.0f}"
    )


def _share(value: float | None) -> str:
    return "нет данных" if value is None else f"{value:.2%}"


def build_report(
    connection: sqlite3.Connection, config: Config, *, now: datetime, hours: int
) -> str:
    interval = config.collection.interval_s
    bounds = period(connection, now=now, hours=hours, interval_s=interval)
    if bounds is None:
        return "Данных пока нет: дождитесь хотя бы одного завершённого пятиминутного окна."
    first, last = bounds
    step = interval * 1000
    covered = (last - first + step) / HOUR_MS
    lines = [
        f"Период: {format_warsaw(from_ms(first))} – {format_warsaw(from_ms(last + step))} "
        f"({covered:.1f} ч из запрошенных {hours})",
        "",
        "ПОКРЫТИЕ И ПРОПУСКИ",
    ]
    totals = {"perp_snapshots": [0, 0], "book_snapshots": [0, 0]}
    for table, title in (("perp_snapshots", "снимки"), ("book_snapshots", "стаканы")):
        for venue in VENUES:
            item = coverage(connection, table, venue, first, last, step)
            totals[table][0] += item.expected
            totals[table][1] += item.actual
            lines.append(
                f"  {title:8} {venue:12} рынков {item.markets:4}  записей {item.actual:7} "
                f"из {item.expected:7}  пропусков {_share(item.gap)}"
            )
    gaps = [None if not expected else 1 - actual / expected for expected, actual in totals.values()]
    lines.append(f"  всего: снимки {_share(gaps[0])}, стаканы {_share(gaps[1])}")
    if covered < 24:
        verdict = f"рано судить: собрано {covered:.1f} ч из 24"
    elif all(gap is not None and gap < ACCEPTED_GAP for gap in gaps):
        verdict = "условие выполнено: сутки собраны, пропусков меньше 1%"
    else:
        verdict = "условие НЕ выполнено"
    lines += [f"  приёмка этапа 2: {verdict}", "", "ПУСТЫЕ ЗНАЧЕНИЯ В СНИМКАХ"]
    for venue in VENUES:
        empty = missing_values(connection, venue, first, last)
        lines.append(f"  {venue:12} " + ", ".join(f"{k}: {v}" for k, v in empty.items()))

    lines += ["", "СТАКАН НЕ ВМЕЩАЕТ ЗАЯВКУ (проскальзывание неизвестно)"]
    for venue in VENUES:
        shallow = shallow_books(connection, venue, first, last, config.funding.notional_sizes_usd)
        parts = [
            f"{notional} USD: {_share(bad / total if total else None)}"
            for notional, (bad, total) in shallow.items()
        ]
        lines.append(f"  {venue:12} " + ", ".join(parts))

    lines += ["", "ЗАДЕРЖКА, секунд от начала окна: медиана / p95 / максимум"]
    for venue in VENUES:
        lines.append(
            f"  {venue:12} снимки {latency(connection, 'perp_snapshots', venue, first, last):15}"
            f" стаканы {latency(connection, 'book_snapshots', venue, first, last)}"
        )

    lines += ["", f"ИСТОРИЯ ФАНДИНГА (нужно {config.collection.history_days} дней)"]
    for venue in VENUES:
        summary = history_summary(connection, venue, now=now, days=config.collection.history_days)
        lines.append(f"  {venue:12} {summary}")

    lines += ["", "ОБЩИЕ МОНЕТЫ"]
    lines += [f"  {a} – {b}: {count}" for (a, b), count in common_coins(connection).items()]

    pairs = suspicious_pairs(connection)
    blocked = sum(pair.blocked for pair in pairs)
    lines += [
        "",
        f"ПОДОЗРИТЕЛЬНЫЕ СОПОСТАВЛЕНИЯ (пар всего {len(pairs)}, заблокировано {blocked}; "
        "за всё время сбора)",
    ]
    for number, pair in enumerate(pairs[:TOP_SUSPICIOUS], 1):
        state = "БЛОК" if pair.blocked else "ок"
        lines.append(
            f"  {number:2}. {pair.coin:10} {pair.markets:52} макс. {pair.max_mismatch:8.2%} "
            f"выше порога {pair.breaches}/{pair.samples}  {state}"
            + (f"  ({pair.notes})" if pair.notes else "")
        )

    lines += ["", "СБОИ ЗАДАЧ ЗА ПЕРИОД"]
    failures = connection.execute(
        "SELECT source, count(*) AS runs, sum(1 - ok) AS failed, "
        "max(CASE WHEN ok = 0 THEN error END) AS sample FROM collection_runs "
        "WHERE started_at_ms >= ? GROUP BY source ORDER BY source",
        (first,),
    ).fetchall()
    for row in failures:
        line = f"  {row['source']:20} запусков {row['runs']:4}, сбоев {row['failed']}"
        if row["failed"]:
            line += f"  пример: {row['sample'][:100]}"
        lines.append(line)
    return "\n".join(lines)
