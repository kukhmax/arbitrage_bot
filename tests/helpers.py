"""Управляемое время и заглушки сети: тесты не спят и не ходят в интернет."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from arb_scanner.core.config import HttpSettings, Limit, SourceSettings
from arb_scanner.core.http import SourceClient
from arb_scanner.core.limits import RateLimiter

BASE = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
HTTP = HttpSettings(
    user_agent="arb-scanner-test",
    max_attempts=3,
    backoff_base_s=1.0,
    backoff_max_s=30.0,
    max_retry_after_s=60.0,
)


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.seconds

    def utc(self) -> datetime:
        return BASE + timedelta(seconds=self.seconds)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.seconds += seconds


class Server:
    """Отвечает по очереди заготовленными ответами; последний повторяется."""

    def __init__(self, *replies: httpx.Response | Exception) -> None:
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def make_client(
    handler: Callable[[httpx.Request], httpx.Response],
    clock: FakeClock,
    *,
    name: str = "test",
    capacity: int = 100,
) -> SourceClient:
    source = SourceSettings.model_validate(
        {"base_url": "https://example.test/api", "limit": Limit(capacity=capacity, period_s=60)}
    )
    return SourceClient(
        name,
        source,
        HTTP,
        transport=httpx.MockTransport(handler),
        limiter=RateLimiter(name, capacity, 60, clock=clock.monotonic, sleep=clock.sleep),
        sleep=clock.sleep,
        jitter=lambda: 1.0,  # без случайности: пауза равна полной
        now=clock.utc,
    )
