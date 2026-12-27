"""Источники данных: по одному файлу на источник."""

import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager

from arb_scanner.collector import build_jobs
from arb_scanner.core.config import Config
from arb_scanner.core.http import SourceClient
from arb_scanner.core.market import Venue
from arb_scanner.core.runner import Job
from arb_scanner.sources.extended import Extended
from arb_scanner.sources.hyperliquid import Hyperliquid
from arb_scanner.sources.lighter import Lighter

PERP_VENUES: dict[str, Callable[[SourceClient], Venue]] = {
    "hyperliquid": Hyperliquid,
    "lighter": Lighter,
    "extended": Extended,
}


def job_names() -> list[str]:
    """Имена задач в порядке вывода команды health."""
    perps = [name for venue in PERP_VENUES for name in (venue, f"{venue}_history")]
    return [*perps, "matching", "paper", "retention"]


@asynccontextmanager
async def open_venues(config: Config) -> AsyncIterator[list[Venue]]:
    """Перп-биржи с открытыми HTTP-клиентами; клиенты закрываются на выходе."""
    async with AsyncExitStack() as stack:
        venues: list[Venue] = []
        for name, venue_class in PERP_VENUES.items():
            client = SourceClient(name, config.sources[name], config.http)
            venues.append(venue_class(await stack.enter_async_context(client)))
        yield venues


@asynccontextmanager
async def open_jobs(config: Config, connection: sqlite3.Connection) -> AsyncIterator[list[Job]]:
    """Задачи сбора с открытыми HTTP-клиентами."""
    async with open_venues(config) as venues:
        yield build_jobs(config, connection, venues)
