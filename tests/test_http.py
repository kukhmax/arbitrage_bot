import asyncio
from decimal import Decimal

import httpx
import pytest
from helpers import FakeClock, Server, make_client

from arb_scanner.core.errors import (
    BadResponseError,
    HttpStatusError,
    RateLimitedError,
    UnavailableError,
)
from arb_scanner.core.http import parse_retry_after


def ok(text: str = '{"rate": 0.0000125}') -> httpx.Response:
    return httpx.Response(200, text=text)


def limited(retry_after: str | None = None) -> httpx.Response:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return httpx.Response(429, headers=headers)


def fetch(server: Server, clock: FakeClock) -> object:
    async def scenario() -> object:
        async with make_client(server, clock) as client:
            return await client.get_json("rates")

    return asyncio.run(scenario())


def test_429_is_retried_after_retry_after() -> None:
    clock, server = FakeClock(), Server(limited("7"), ok())
    assert fetch(server, clock) == {"rate": Decimal("0.0000125")}
    assert len(server.requests) == 2
    assert clock.sleeps == [7.0]


def test_429_without_header_uses_growing_backoff() -> None:
    clock, server = FakeClock(), Server(limited(), limited(), ok())
    fetch(server, clock)
    assert clock.sleeps == [1.0, 2.0]


def test_429_forever_gives_error_after_max_attempts() -> None:
    clock, server = FakeClock(), Server(limited("1"))
    with pytest.raises(RateLimitedError):
        fetch(server, clock)
    assert len(server.requests) == 3


def test_long_retry_after_does_not_wait_and_blocks_the_source() -> None:
    clock, server = FakeClock(), Server(limited("600"), ok())

    async def scenario() -> None:
        async with make_client(server, clock) as client:
            with pytest.raises(RateLimitedError):
                await client.get_json("rates")
            with pytest.raises(RateLimitedError):  # пауза действует на весь источник
                await client.get_json("other")
            assert len(server.requests) == 1
            assert clock.sleeps == []
            clock.seconds += 600
            assert await client.get_json("rates")

    asyncio.run(scenario())
    assert len(server.requests) == 2


@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.ReadTimeout("slow")])
def test_server_error_and_timeout_are_retried(failure: httpx.Response | Exception) -> None:
    clock, server = FakeClock(), Server(failure, ok())
    assert fetch(server, clock)
    assert clock.sleeps == [1.0]


def test_dead_source_gives_unavailable() -> None:
    with pytest.raises(UnavailableError):
        fetch(Server(httpx.ConnectError("refused")), FakeClock())


@pytest.mark.parametrize("status", [301, 400, 401, 404])
def test_client_errors_are_not_retried(status: int) -> None:
    server = Server(httpx.Response(status))
    with pytest.raises(HttpStatusError):
        fetch(server, FakeClock())
    assert len(server.requests) == 1


@pytest.mark.parametrize("text", ["<html>", '{"rate": NaN}', '{"rate": Infinity}'])
def test_unreadable_answer_is_an_error_not_a_zero(text: str) -> None:
    with pytest.raises(BadResponseError):
        fetch(Server(ok(text)), FakeClock())


def test_user_agent_and_base_url() -> None:
    server = Server(ok())
    fetch(server, FakeClock())
    request = server.requests[0]
    assert str(request.url) == "https://example.test/api/rates"
    assert request.headers["User-Agent"] == "arb-scanner-test"


@pytest.mark.parametrize("path", ["https://evil.test/x", "//evil.test/x"])
def test_absolute_path_is_rejected(path: str) -> None:
    server = Server(ok())

    async def scenario() -> None:
        async with make_client(server, FakeClock()) as client:
            await client.get_json(path)

    with pytest.raises(ValueError):
        asyncio.run(scenario())
    assert server.requests == []


def test_retry_after_formats() -> None:
    now = FakeClock().utc()
    assert parse_retry_after("15", now) == 15.0
    assert parse_retry_after("Fri, 25 Dec 2026 12:00:30 GMT", now) == 30.0
    assert parse_retry_after("Fri, 25 Dec 2026 11:00:00 GMT", now) == 0.0
    assert parse_retry_after("soon", now) is None
    assert parse_retry_after(None, now) is None
