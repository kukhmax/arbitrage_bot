"""Источники данных: по одному файлу на источник."""

import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager

from arb_scanner.collector import build_jobs
from arb_scanner.core.clock import utc_now
from arb_scanner.core.config import Config
from arb_scanner.core.http import SourceClient
from arb_scanner.core.market import Venue
from arb_scanner.core.runner import Job
from arb_scanner.sources.aave import Aave
from arb_scanner.sources.ethereum import EthereumRpc
from arb_scanner.sources.extended import Extended
from arb_scanner.sources.hyperliquid import Hyperliquid
from arb_scanner.sources.lighter import Lighter
from arb_scanner.sources.morpho import Morpho
from arb_scanner.sources.pendle import Pendle

PERP_VENUES: dict[str, Callable[[SourceClient], Venue]] = {
    "hyperliquid": Hyperliquid,
    "lighter": Lighter,
    "extended": Extended,
}


PT_SOURCES = ("pendle", "morpho", "aave", "ethereum_rpc")
PT_JOBS = (*PT_SOURCES, "pt")


def job_names() -> list[str]:
    """Имена задач в порядке вывода команды health."""
    perps = [name for venue in PERP_VENUES for name in (venue, f"{venue}_history")]
    return [*perps, "matching", "paper", *PT_JOBS, "retention"]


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
    # Импорт здесь: модуль B сам берёт источники из этого пакета.
    from arb_scanner.pt import collect as pt_collect

    async with open_venues(config) as venues, AsyncExitStack() as stack:
        clients = {
            name: await stack.enter_async_context(
                SourceClient(name, config.sources[name], config.http)
            )
            for name in PT_SOURCES
        }
        apis = pt_collect.Apis(
            pendle=Pendle(clients["pendle"]),
            morpho=Morpho(clients["morpho"]),
            aave=Aave(clients["aave"]),
            rpc=EthereumRpc(clients["ethereum_rpc"]),
        )
        jobs = build_jobs(config, connection, venues)
        jobs[-1:-1] = pt_collect.build_jobs(config, connection, apis, now=utc_now)
        yield jobs
