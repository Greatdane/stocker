"""How often each provider may be asked, and how long to stay away after it refuses.

Two separate things are kept for each provider:

* a token bucket, which spaces out the requests stocker sends so the provider has no
  reason to refuse, and
* a block, set when the provider refuses anyway, which grows with every refusal in a
  row and ends the requests until it has passed.

Time is read from the injected clock and waiting is done by the injected ``sleep``, so
a test decides both. Every number comes from the caller: the limits from ``configure``
and the back-off times from the constructor.

The clock is the wall clock, which can be set back (a time sync, a resume from sleep).
Each block therefore remembers how long it was meant to last, and one that seems to have
more than that left is counted again from now. A clock set forward ends a block early.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

from stocker.clock import Clock
from stocker.domain.errors import ProviderError, RateLimited

SECONDS_PER_MINUTE = 60
# Each refusal in a row multiplies the time to stay away by this.
BACKOFF_FACTOR = 2


class LocallyThrottled(RateLimited):
    """The limiter held a request back itself; the provider was never asked.

    Raised by ``RateLimiter.acquire`` only. A caller that sees it must not report a
    refusal (``RateLimiter.refused``) or a failure of the provider: nothing was sent.
    """


def one_failure(errors: list[ProviderError]) -> tuple[ProviderError, timedelta | None]:
    """The one error that stands for an answer in which every symbol failed with ``errors``,
    and how long the provider said to stay away, if it is a refusal. ``errors`` is not empty.

    A refusal by the provider outranks the rest, and the longest ``retry_after`` among
    the refusals is the one to respect. Next comes any other failure of the provider.
    Only when every request was held back by the limiter is that the error.
    """
    refusals = [
        error
        for error in errors
        if isinstance(error, RateLimited) and not isinstance(error, LocallyThrottled)
    ]
    if refusals:
        waits = [error.retry_after for error in refusals if error.retry_after is not None]
        longest = max(waits, default=None)
        named = next((error for error in refusals if error.retry_after == longest), refusals[0])
        return named, longest
    sent = [error for error in errors if not isinstance(error, LocallyThrottled)]
    return (sent or errors)[0], None


@dataclass(frozen=True)
class Limits:
    """What one provider is allowed: ``burst`` requests at once, ``per_minute`` sustained."""

    per_minute: int
    burst: int
    # A request waits its turn up to this long; a longer wait is refused instead.
    max_wait_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.per_minute < 1:
            raise ValueError(f"per_minute must be at least 1, not {self.per_minute}")
        if self.burst < 1:
            raise ValueError(f"burst must be at least 1, not {self.burst}")
        if self.max_wait_seconds < 0:
            raise ValueError(f"max_wait_seconds must not be negative: {self.max_wait_seconds}")

    @property
    def per_second(self) -> float:
        return self.per_minute / SECONDS_PER_MINUTE


Throttle = Callable[[], Awaitable[None]]


@dataclass
class _Bucket:
    limits: Limits
    # Below zero when requests are already waiting their turn: each has taken its token
    # in advance, so the next one queues behind them.
    tokens: float
    refilled_at: datetime


@dataclass
class _Block:
    until: datetime
    # How long the block was meant to last when it was set. More than this can only be
    # left of it if the clock was set back.
    length: timedelta


class RateLimiter:
    def __init__(
        self,
        clock: Clock,
        *,
        backoff_initial: timedelta,
        backoff_max: timedelta,
        backoff_ceiling: timedelta,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._backoff_ceiling = backoff_ceiling
        self._sleep = sleep
        self._buckets: dict[str, _Bucket] = {}
        self._blocks: dict[str, _Block] = {}
        # The back-off used for the latest block, kept until a success.
        self._backoff: dict[str, timedelta] = {}

    def configure(self, provider_id: str, limits: Limits) -> None:
        """Set, or replace, a provider's limits. A provider never configured is unlimited."""
        now = self._clock.now()
        bucket = self._buckets.get(provider_id)
        if bucket is None:
            self._buckets[provider_id] = _Bucket(limits, float(limits.burst), now)
            return
        # New limits are no fresh burst: what was already used stays used.
        self._refill(bucket, now)
        bucket.limits = limits
        bucket.tokens = min(bucket.tokens, float(limits.burst))

    def throttle(self, provider_id: str) -> Throttle:
        """Return ``acquire`` for one provider, to await once before each request it sends."""
        return partial(self.acquire, provider_id)

    async def acquire(self, provider_id: str) -> None:
        """Wait for this provider's turn, or raise ``LocallyThrottled`` if there is none.

        Raises at once, without waiting, while the provider is blocked after a refusal,
        and when the wait for a token would be longer than the limits allow.
        ``retry_after`` on the error says how long to stay away.
        """
        now = self._clock.now()
        self._raise_if_blocked(provider_id, now)
        bucket = self._buckets.get(provider_id)
        if bucket is None:
            return
        self._refill(bucket, now)
        wait = max(0.0, (1 - bucket.tokens) / bucket.limits.per_second)
        if wait > bucket.limits.max_wait_seconds:
            raise LocallyThrottled(
                f"{provider_id}: the next request is {wait:.0f} seconds away",
                retry_after=timedelta(seconds=wait),
            )
        bucket.tokens -= 1
        if wait > 0:
            await self._sleep(wait)
            # The provider may have refused another request in the meantime.
            self._raise_if_blocked(provider_id, self._clock.now())

    def refused(self, provider_id: str, retry_after: timedelta | None = None) -> datetime:
        """Record that the provider refused a request; return when it may be asked again.

        The first refusal after the provider could be asked starts a block, which grows
        with each such refusal in a row, up to the maximum. A refusal while the provider
        is already blocked belongs to the same incident (several requests were in
        flight): it does not grow the back-off. A ``retry_after`` from the provider
        longer than the block wins in either case, up to the ceiling, and a block is
        never shortened.
        """
        now = self._clock.now()
        asked_for = None if retry_after is None else min(retry_after, self._backoff_ceiling)
        block = self._block(provider_id, now)
        if block is None:
            previous = self._backoff.get(provider_id)
            backoff = self._backoff_initial if previous is None else previous * BACKOFF_FACTOR
            backoff = min(backoff, self._backoff_max)
            self._backoff[provider_id] = backoff
            length = backoff if asked_for is None else max(backoff, asked_for)
            block = self._blocks[provider_id] = _Block(now + length, length)
        elif asked_for is not None and now + asked_for > block.until:
            block.until = now + asked_for
            block.length = asked_for
        return block.until

    def succeeded(self, provider_id: str) -> None:
        """Record an answered request: the next refusal starts from the first back-off."""
        self._backoff.pop(provider_id, None)

    def blocked_until(self, provider_id: str) -> datetime | None:
        """When the provider may be asked again, or ``None`` if it may be asked now."""
        block = self._block(provider_id, self._clock.now())
        return None if block is None else block.until

    def _block(self, provider_id: str, now: datetime) -> _Block | None:
        """The provider's block if it is still running. Every reader goes through here."""
        block = self._blocks.get(provider_id)
        if block is None:
            return None
        if block.until <= now:
            del self._blocks[provider_id]
            return None
        if block.until - now > block.length:
            # The clock was set back. Without this the block would last that much longer.
            block.until = now + block.length
        return block

    def _raise_if_blocked(self, provider_id: str, now: datetime) -> None:
        block = self._block(provider_id, now)
        if block is not None:
            raise LocallyThrottled(
                f"{provider_id} is not asked again until {block.until.isoformat()}",
                retry_after=block.until - now,
            )

    @staticmethod
    def _refill(bucket: _Bucket, now: datetime) -> None:
        # A clock that was set back adds nothing, and counting starts again from there.
        elapsed = max(0.0, (now - bucket.refilled_at).total_seconds())
        bucket.tokens = min(
            float(bucket.limits.burst), bucket.tokens + elapsed * bucket.limits.per_second
        )
        bucket.refilled_at = now
