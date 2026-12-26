"""Общий запрет на сеть: тесты работают только на сохранённых ответах и заглушках."""

import aiohttp
import httpx
import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"тест пошёл в сеть: {request.url.host}")

    async def refuse_aiohttp(self: aiohttp.ClientSession, *args: object, **kwargs: object) -> None:
        raise AssertionError("тест пошёл в сеть через aiohttp")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    monkeypatch.setattr(aiohttp.ClientSession, "_request", refuse_aiohttp)
