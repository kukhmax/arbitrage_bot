"""Критерии этапа 1: сбой одного источника не трогает остальные."""

import asyncio
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from helpers import BASE, FakeClock, Server, make_client

from arb_scanner.core import db
from arb_scanner.core.clock import to_ms
from arb_scanner.core.models import DataStatus
from arb_scanner.core.runner import (
    Cycle,
    Job,
    JobResult,
    make_cycle,
    run_cycle,
    run_forever,
    seconds_to_next_slot,
)


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = db.connect(tmp_path / "test.db")
    db.migrate(conn, now=BASE)
    yield conn
    conn.close()


async def good(cycle: Cycle) -> int:
    return 3


async def broken(cycle: Cycle) -> int:
    raise KeyError("funding")


async def hanging(cycle: Cycle) -> int:
    await asyncio.Event().wait()
    return 0


def test_429_and_crash_and_hang_do_not_stop_other_sources(connection: sqlite3.Connection) -> None:
    clock = FakeClock()

    async def scenario() -> list[JobResult]:
        limited = Server(httpx.Response(429, headers={"Retry-After": "1"}))
        healthy = Server(httpx.Response(200, json=[1, 2]))
        async with (
            make_client(limited, clock, name="limited") as bad_client,
            make_client(healthy, clock, name="healthy") as good_client,
        ):

            async def from_limited(cycle: Cycle) -> int:
                return len(await bad_client.get_json("x"))

            async def from_healthy(cycle: Cycle) -> int:
                return len(await good_client.get_json("x"))

            jobs = [
                Job("limited", from_limited),
                Job("broken", broken),
                Job("hanging", hanging),
                Job("healthy", from_healthy),
            ]
            await run_cycle(jobs, connection, timeout_s=0.05, interval_s=300)
            return await run_cycle(
                jobs, connection, timeout_s=0.05, interval_s=300
            )  # следующий цикл идёт

    results = {result.source: result for result in asyncio.run(scenario())}
    assert results["healthy"].ok and results["healthy"].rows_written == 2
    assert results["limited"].error and "RateLimitedError" in results["limited"].error
    assert results["broken"].error and "KeyError" in results["broken"].error
    assert results["hanging"].error and "TimeoutError" in results["hanging"].error
    assert all(results[name].rows_written is None for name in ("limited", "broken", "hanging"))

    runs = connection.execute("SELECT count(*) FROM collection_runs").fetchone()[0]
    assert runs == 8
    failures = dict(
        connection.execute("SELECT source, consecutive_failures FROM source_status").fetchall()
    )
    assert failures == {"limited": 2, "broken": 2, "hanging": 2, "healthy": 0}


def test_silent_source_is_marked_stale(connection: sqlite3.Connection) -> None:
    clock = FakeClock()

    async def scenario() -> None:
        await run_cycle([Job("a", good)], connection, timeout_s=1, interval_s=300, now=clock.utc)
        clock.seconds += 700
        await run_cycle([Job("a", broken)], connection, timeout_s=1, interval_s=300, now=clock.utc)

    asyncio.run(scenario())
    health = {
        item.source: item
        for item in db.source_health(
            connection, at=clock.utc(), stale_after_s={"a": 600, "never_ran": 600}
        )
    }
    assert health["a"].status is DataStatus.STALE
    assert health["a"].consecutive_failures == 1
    assert health["a"].last_success_at == BASE
    assert health["never_ran"].status is DataStatus.MISSING


def test_success_resets_failures(connection: sqlite3.Connection) -> None:
    async def scenario() -> None:
        await run_cycle([Job("a", broken)], connection, timeout_s=1, interval_s=300)
        await run_cycle([Job("a", good)], connection, timeout_s=1, interval_s=300)

    asyncio.run(scenario())
    [item] = db.source_health(connection, at=BASE, stale_after_s={"a": 600})
    assert item.consecutive_failures == 0
    assert item.status is DataStatus.OK


def test_stop_interrupts_a_hanging_cycle(connection: sqlite3.Connection) -> None:
    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(
            run_forever(
                [Job("hanging", hanging)], connection, interval_s=300, timeout_s=240, stop=stop
            )
        )
        await asyncio.sleep(0.01)
        stop.set()
        async with asyncio.timeout(1):
            await task

    asyncio.run(scenario())


def test_job_own_timeout_overrides_common_one(connection: sqlite3.Connection) -> None:
    async def slow(cycle: Cycle) -> int:
        await asyncio.sleep(0.05)
        return 1

    async def scenario() -> list[JobResult]:
        jobs = [Job("short", slow), Job("long", slow, timeout_s=1)]
        return await run_cycle(jobs, connection, timeout_s=0.01, interval_s=300)

    short, long = asyncio.run(scenario())
    assert short.error is not None and long.rows_written == 1


def test_cycles_are_aligned_to_slots() -> None:
    started = BASE + timedelta(minutes=4, seconds=50)  # 12:04:50
    assert make_cycle(started, 300).slot_ms == to_ms(BASE)
    # Цикл кончился быстро: ждём границу 12:05 и секунду запаса.
    assert seconds_to_next_slot(started, started + timedelta(seconds=5), 300) == 6.0
    # Цикл затянулся за границу: следующий начинается сразу.
    assert seconds_to_next_slot(started, started + timedelta(seconds=200), 300) == 0.0
