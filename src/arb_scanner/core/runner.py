"""Цикл сбора: сбой или зависание одного источника не останавливает остальные."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from arb_scanner.core import db
from arb_scanner.core.clock import to_ms, utc_now
from arb_scanner.core.errors import SourceError

log = logging.getLogger(__name__)
Now = Callable[[], datetime]


@dataclass
class Cycle:
    """Один проход сбора. Задачи общаются только через отметки «шаг закончен»."""

    started_at: datetime
    slot_ms: int  # начало окна, общий ключ всех снимков цикла
    _steps: dict[str, asyncio.Event] = field(default_factory=dict)

    def _event(self, step: str) -> asyncio.Event:
        return self._steps.setdefault(step, asyncio.Event())

    def finish(self, step: str) -> None:
        self._event(step).set()

    async def wait(self, step: str, timeout_s: float) -> bool:
        """Дождаться шага соседней задачи. False: не дождались, работаем дальше."""
        try:
            async with asyncio.timeout(timeout_s):
                await self._event(step).wait()
        except TimeoutError:
            return False
        return True


def make_cycle(started_at: datetime, interval_s: float) -> Cycle:
    interval_ms = int(interval_s * 1000)
    return Cycle(started_at, to_ms(started_at) // interval_ms * interval_ms)


def seconds_to_next_slot(started_at: datetime, now: datetime, interval_s: float) -> float:
    """Пауза до начала окна, следующего за тем, в котором стартовал цикл.

    Небольшой запас после границы нужен, чтобы таймер не сработал чуть раньше неё.
    Цикл затянулся дольше окна: пауза нулевая.
    """
    interval_ms = int(interval_s * 1000)
    boundary = (to_ms(started_at) // interval_ms + 1) * interval_ms
    margin_ms = min(1000, interval_ms // 100)
    return max(0.0, (boundary + margin_ms - to_ms(now)) / 1000)


@dataclass(frozen=True)
class Job:
    source: str
    collect: Callable[[Cycle], Awaitable[int]]  # возвращает число записанных строк
    timeout_s: float | None = None  # None: общий тайм-аут из конфига


@dataclass(frozen=True)
class JobResult:
    source: str
    started_at: datetime
    finished_at: datetime
    rows_written: int | None
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None


async def run_job(job: Job, cycle: Cycle, *, timeout_s: float, now: Now = utc_now) -> JobResult:
    started = now()
    try:
        async with asyncio.timeout(job.timeout_s or timeout_s):
            rows = await job.collect(cycle)
    except Exception as error:  # изоляция источников: любой сбой остаётся внутри задачи
        text = f"{type(error).__name__}: {error}"[:500]
        if isinstance(error, SourceError | TimeoutError):
            log.error("источник %s: %s", job.source, text)
        else:  # неожиданная ошибка: нужен след вызовов
            log.exception("источник %s: %s", job.source, text)
        return JobResult(job.source, started, now(), None, text)
    return JobResult(job.source, started, now(), rows, None)


async def run_cycle(
    jobs: Sequence[Job],
    connection: sqlite3.Connection,
    *,
    timeout_s: float,
    interval_s: float,
    now: Now = utc_now,
) -> list[JobResult]:
    cycle = make_cycle(now(), interval_s)
    results = await asyncio.gather(
        *(run_job(job, cycle, timeout_s=timeout_s, now=now) for job in jobs)
    )
    for result in results:
        db.record_run(
            connection,
            source=result.source,
            started_at=result.started_at,
            finished_at=result.finished_at,
            rows_written=result.rows_written,
            error=result.error,
        )
    return results


async def run_forever(
    jobs: Sequence[Job],
    connection: sqlite3.Connection,
    *,
    interval_s: float,
    timeout_s: float,
    stop: asyncio.Event,
) -> None:
    """Цикл на каждое окно interval_s, пока не попросят остановиться (SIGTERM от Docker)."""
    stopping = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            started = utc_now()
            cycle = asyncio.create_task(
                run_cycle(jobs, connection, timeout_s=timeout_s, interval_s=interval_s)
            )
            await asyncio.wait({cycle, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if not cycle.done():  # остановка во время цикла: не ждём зависшие источники
                cycle.cancel()
                await asyncio.gather(cycle, return_exceptions=True)
                return
            results = cycle.result()
            log.info(
                "цикл завершён за %.0f с: задач %d, с ошибкой %d, строк %d",
                (utc_now() - started).total_seconds(),
                len(results),
                sum(not result.ok for result in results),
                sum(result.rows_written or 0 for result in results),
            )
            pause = seconds_to_next_slot(started, utc_now(), interval_s)
            await asyncio.wait({stopping}, timeout=pause)
    finally:
        stopping.cancel()
