"""HTTP-клиент источника: тайм-аут, повторы с нарастающей паузой, Retry-After, лимит."""

import asyncio
import json
import logging
import random
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, Self

import httpx

from arb_scanner.core.clock import utc_now
from arb_scanner.core.config import HttpSettings, SourceSettings
from arb_scanner.core.errors import (
    BadResponseError,
    HttpStatusError,
    RateLimitedError,
    SourceError,
    UnavailableError,
)
from arb_scanner.core.limits import RateLimiter, Sleep

log = logging.getLogger(__name__)


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Секунды из заголовка Retry-After: число или HTTP-дата. Мусор даёт None."""
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now).total_seconds())


def _reject_constant(value: str) -> None:
    raise ValueError(f"недопустимое число {value}")


class SourceClient:
    """Клиент одного источника. Запросы уходят только на base_url из конфига."""

    def __init__(
        self,
        name: str,
        source: SourceSettings,
        settings: HttpSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        limiter: RateLimiter | None = None,
        sleep: Sleep = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        now: Callable[[], datetime] = utc_now,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        self.name = name
        self._settings = settings
        self._sleep = sleep
        self._jitter = jitter
        self._now = now
        self._limiter = limiter or RateLimiter(
            name, source.limit.capacity, source.limit.period_s, sleep=sleep
        )
        self._client = httpx.AsyncClient(
            base_url=str(source.base_url),
            timeout=source.timeout_s,
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "application/json",
                **(headers or {}),
            },
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.aclose()

    async def get_json(
        self, path: str, *, params: Mapping[str, str | int] | None = None, weight: int = 1
    ) -> Any:
        return await self._request("GET", path, params=params, body=None, weight=weight)

    async def post_json(self, path: str, body: Any, *, weight: int = 1) -> Any:
        """POST нужен для чтения: Hyperliquid info, GraphQL Aave, JSON-RPC."""
        return await self._request("POST", path, params=None, body=body, weight=weight)

    def _backoff(self, attempt: int) -> float:
        delay = min(
            self._settings.backoff_base_s * 2 ** (attempt - 1), self._settings.backoff_max_s
        )
        return float(delay * (0.5 + self._jitter() / 2))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None,
        body: Any,
        weight: int,
    ) -> Any:
        if "://" in path or path.startswith("//"):
            raise ValueError("путь должен быть относительным")
        attempts = self._settings.max_attempts
        for attempt in range(1, attempts + 1):
            await self._limiter.acquire(weight, max_block_wait_s=self._settings.max_retry_after_s)
            error: SourceError
            pause = 0.0
            try:
                response = await self._client.request(method, path, params=params, json=body)
            except httpx.RequestError as exc:
                error = UnavailableError(self.name, type(exc).__name__)
                pause = self._backoff(attempt)
            else:
                status = response.status_code
                if 200 <= status < 300:
                    return self._parse(response)
                retry_after = parse_retry_after(response.headers.get("Retry-After"), self._now())
                if status == 429:
                    delay = max(self._backoff(attempt), retry_after or 0.0)
                    self._limiter.block_for(delay)  # паузу выждет следующий acquire
                    error = RateLimitedError(self.name, delay)
                    if delay > self._settings.max_retry_after_s:
                        raise error
                elif status >= 500:
                    error = UnavailableError(self.name, f"HTTP {status}")
                    pause = max(self._backoff(attempt), retry_after or 0.0)
                    pause = min(pause, self._settings.max_retry_after_s)
                else:
                    raise HttpStatusError(self.name, status)
            log.warning("попытка %d из %d не удалась: %s", attempt, attempts, error)
            if attempt == attempts:
                raise error
            if pause:
                await self._sleep(pause)
        raise AssertionError("недостижимо: цикл повторов завершается return или raise")

    def _parse(self, response: httpx.Response) -> Any:
        try:
            return json.loads(
                response.content, parse_float=Decimal, parse_constant=_reject_constant
            )
        except ValueError as exc:
            raise BadResponseError(self.name, f"ответ не разобран: {exc}") from exc
