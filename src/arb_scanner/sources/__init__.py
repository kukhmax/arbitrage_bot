"""Источники данных: по одному файлу на источник."""

import os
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
from arb_scanner.sources.jupiter import Jupiter
from arb_scanner.sources.lido import Lido
from arb_scanner.sources.lighter import Lighter
from arb_scanner.sources.morpho import Morpho
from arb_scanner.sources.pendle import Pendle
from arb_scanner.sources.solana import SolanaRpc

PERP_VENUES: dict[str, Callable[[SourceClient], Venue]] = {
    "hyperliquid": Hyperliquid,
    "lighter": Lighter,
    "extended": Extended,
}


PT_SOURCES = ("pendle", "morpho", "aave", "ethereum_rpc")
PT_JOBS = (*PT_SOURCES, "pt")
# Клиенты модуля C; ethereum_rpc общий с модулем B.
LST_SOURCES = ("lido", "jupiter", "solana_rpc")
LST_JOBS = ("lido", "lst_eth", "lst_sol", "lst")


def job_names() -> list[str]:
    """Имена задач в порядке вывода команды health."""
    perps = [name for venue in PERP_VENUES for name in (venue, f"{venue}_history")]
    return [*perps, "matching", "paper", *PT_JOBS, *LST_JOBS, "retention"]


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
    # Импорт здесь: модули B и C сами берут источники из этого пакета.
    from arb_scanner.lst import collect as lst_collect
    from arb_scanner.pt import collect as pt_collect

    async with open_venues(config) as venues, AsyncExitStack() as stack:
        clients = {
            name: await stack.enter_async_context(
                SourceClient(name, config.sources[name], config.http)
            )
            for name in PT_SOURCES
        }
        # Бесплатный ключ Jupiter не обязателен: без него лимит строже.
        key = os.environ.get("JUPITER_API_KEY", "").strip()
        for name in LST_SOURCES:
            headers = {"x-api-key": key} if name == "jupiter" and key else None
            clients[name] = await stack.enter_async_context(
                SourceClient(name, config.sources[name], config.http, headers=headers)
            )
        apis = pt_collect.Apis(
            pendle=Pendle(clients["pendle"]),
            morpho=Morpho(clients["morpho"]),
            aave=Aave(clients["aave"]),
            rpc=EthereumRpc(clients["ethereum_rpc"]),
        )
        lst_apis = lst_collect.Apis(
            lido=Lido(clients["lido"]),
            jupiter=Jupiter(clients["jupiter"]),
            rpc=EthereumRpc(clients["ethereum_rpc"]),
            solana=SolanaRpc(clients["solana_rpc"]),
        )
        jobs = build_jobs(config, connection, venues)
        jobs[-1:-1] = [
            *pt_collect.build_jobs(config, connection, apis, now=utc_now),
            *lst_collect.build_jobs(config, connection, lst_apis, now=utc_now),
        ]
        yield jobs
