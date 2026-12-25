import asyncio

import pytest
from helpers import FakeClock

from arb_scanner.core.errors import RateLimitedError
from arb_scanner.core.limits import RateLimiter


def make(clock: FakeClock, capacity: int = 4, period: float = 10) -> RateLimiter:
    return RateLimiter("test", capacity, period, clock=clock.monotonic, sleep=clock.sleep)


def test_window_is_never_exceeded() -> None:
    clock = FakeClock()
    limiter = make(clock)
    moments = []

    async def scenario() -> None:
        for _ in range(9):
            await limiter.acquire(max_block_wait_s=60)
            moments.append(clock.seconds)

    asyncio.run(scenario())
    assert moments == [0, 0, 0, 0, 10, 10, 10, 10, 20]


def test_weight_counts() -> None:
    clock = FakeClock()
    limiter = make(clock)

    async def scenario() -> None:
        await limiter.acquire(3, max_block_wait_s=60)
        await limiter.acquire(2, max_block_wait_s=60)

    asyncio.run(scenario())
    assert clock.seconds == 10


@pytest.mark.parametrize("weight", [0, 5])
def test_impossible_weight_is_rejected(weight: int) -> None:
    with pytest.raises(ValueError):
        asyncio.run(make(FakeClock()).acquire(weight, max_block_wait_s=60))


def test_short_block_is_waited_long_block_raises() -> None:
    clock = FakeClock()
    limiter = make(clock)

    async def scenario() -> None:
        limiter.block_for(5)
        await limiter.acquire(max_block_wait_s=60)
        assert clock.seconds == 5
        limiter.block_for(600)
        with pytest.raises(RateLimitedError):
            await limiter.acquire(max_block_wait_s=60)
        assert clock.seconds == 5

    asyncio.run(scenario())
