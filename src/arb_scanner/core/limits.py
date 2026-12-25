"""Отдельный лимит на источник: скользящее окно с весами и пауза после 429."""

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable

from arb_scanner.core.errors import RateLimitedError

Sleep = Callable[[float], Awaitable[None]]
MIN_SLEEP_S = 0.001


class RateLimiter:
    def __init__(
        self,
        source: str,
        capacity: int,
        period_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._source = source
        self._capacity = capacity
        self._period_s = period_s
        self._clock = clock
        self._sleep = sleep
        self._spent: deque[tuple[float, int]] = deque()  # (когда, вес)
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()

    def block_for(self, seconds: float) -> None:
        """Остановить все запросы к источнику, а не только тот, что получил 429."""
        self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    async def acquire(self, weight: int = 1, *, max_block_wait_s: float) -> None:
        """Дождаться места в окне. Долгая пауза после 429 даёт RateLimitedError сразу."""
        if not 0 < weight <= self._capacity:
            raise ValueError(f"вес {weight} вне диапазона 1..{self._capacity}")
        async with self._lock:
            while True:
                now = self._clock()
                blocked = self._blocked_until - now
                if blocked > 0:
                    if blocked > max_block_wait_s:
                        raise RateLimitedError(self._source, blocked)
                    await self._sleep(max(blocked, MIN_SLEEP_S))
                    continue
                while self._spent and now - self._spent[0][0] >= self._period_s:
                    self._spent.popleft()
                if sum(spent for _, spent in self._spent) + weight <= self._capacity:
                    self._spent.append((now, weight))
                    return
                wait = self._spent[0][0] + self._period_s - now
                await self._sleep(max(wait, MIN_SLEEP_S))
