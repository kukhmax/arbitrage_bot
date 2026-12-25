"""Цикл сбора: сбой или зависание одного источника не останавливает остальные."""

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from arb_scanner.core import db
from arb_scanner.core.clock import utc_now
from arb_scanner.core.errors import SourceError

log = logging.getLogger(__name__)
Now = Callable[[], datetime]


@dataclass(frozen=True)
class Job:
    source: str
    collect: Callable[[], Awaitable[int]]  # возвращает число записанных строк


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


async def run_job(job: Job, *, timeout_s: float, now: Now = utc_now) -> JobResult:
    started = now()
    try:
        async with asyncio.timeout(timeout_s):
            rows = await job.collect()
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
    now: Now = utc_now,
) -> list[JobResult]:
    results = await asyncio.gather(*(run_job(job, timeout_s=timeout_s, now=now) for job in jobs))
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
    """Циклы раз в interval_s, пока не попросят остановиться (SIGTERM от Docker)."""
    loop = asyncio.get_running_loop()
    stopping = asyncio.create_task(stop.wait())
    try:
        while not stop.is_set():
            started = loop.time()
            cycle = asyncio.create_task(run_cycle(jobs, connection, timeout_s=timeout_s))
            await asyncio.wait({cycle, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if not cycle.done():  # остановка во время цикла: не ждём зависшие источники
                cycle.cancel()
                await asyncio.gather(cycle, return_exceptions=True)
                return
            results = cycle.result()
            log.info(
                "цикл завершён: источников %d, с ошибкой %d",
                len(results),
                sum(not result.ok for result in results),
            )
            pause = max(0.0, interval_s - (loop.time() - started))
            await asyncio.wait({stopping}, timeout=pause)
    finally:
        stopping.cancel()
