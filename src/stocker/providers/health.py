"""How each provider has been answering: fine, failing, or left alone after a refusal.

The board is told the outcome of every request and keeps one ``Health`` per
provider. It decides nothing about who is asked: the rate limiter owns the
block, and the board only reports it.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from stocker.clock import Clock
from stocker.domain.errors import (
    CapabilityNotSupported,
    ProviderError,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.ratelimit import LocallyThrottled

# The one definition of this vocabulary: ``provider_health.state`` stores these words.
HealthState = Literal["ok", "failing", "backing_off"]
# This many failures in a row, with no answer in between, make a provider failing.
FAILING_AFTER = 3

# Errors that say something about the request, or that never reached the provider.
_NOT_THE_PROVIDERS_FAULT = (SymbolNotSupported, CapabilityNotSupported, LocallyThrottled)


@dataclass(frozen=True)
class Health:
    state: HealthState
    # Refusals for asking too often are not counted: they are ``backing_off``.
    consecutive_failures: int
    last_success_at: datetime | None
    last_failure_at: datetime | None
    # The class name of the last error. Never its message, which may hold an address or key.
    last_error: str | None
    # While ``backing_off``: when the provider may be asked again, if that is known.
    blocked_until: datetime | None


_UNKNOWN = Health(
    state="ok",
    consecutive_failures=0,
    last_success_at=None,
    last_failure_at=None,
    last_error=None,
    blocked_until=None,
)


class HealthBoard:
    """The health of every provider that has been asked something.

    ``on_change`` is called with the provider's id and its new health whenever its
    ``state`` becomes a different one, and at no other time.
    """

    def __init__(
        self, clock: Clock, on_change: Callable[[str, Health], None] | None = None
    ) -> None:
        self._clock = clock
        self._on_change = on_change
        self._health: dict[str, Health] = {}

    def success(self, provider_id: str) -> None:
        """Record an answer. The provider is ok, unless a block after a refusal still runs.

        An answer can arrive after a refusal, to a request sent before it. The block
        stands until its time is up, as it does in the rate limiter.
        """
        now = self._clock.now()
        before = self.get(provider_id)
        blocked_until = _still_blocked(before, now)
        self._set(
            provider_id,
            replace(
                before,
                state="ok" if blocked_until is None else "backing_off",
                consecutive_failures=0,
                last_success_at=now,
                blocked_until=blocked_until,
            ),
        )

    def failure(
        self, provider_id: str, error: ProviderError, blocked_until: datetime | None = None
    ) -> None:
        """Record a failed request.

        An unknown symbol, a missing capability and a request the limiter held back say
        nothing about the provider and change nothing. A refusal for asking too often
        means backing off, until ``blocked_until`` when the caller knows it, or until the
        end of a block already recorded if that is later. Anything else counts towards
        failing.
        """
        if isinstance(error, _NOT_THE_PROVIDERS_FAULT):
            return
        now = self._clock.now()
        before = self.get(provider_id)
        failed = replace(before, last_failure_at=now, last_error=type(error).__name__)
        still_blocked = _still_blocked(before, now)
        if isinstance(error, RateLimited):
            # A block that is still running is never shortened or forgotten: a refusal
            # that comes without a time says nothing about the one already known.
            known = [until for until in (still_blocked, blocked_until) if until is not None]
            self._set(
                provider_id,
                replace(failed, state="backing_off", blocked_until=max(known, default=None)),
            )
            return
        count = before.consecutive_failures + 1
        state: HealthState
        if count >= FAILING_AFTER:
            state = "failing"
        elif still_blocked is not None:
            state = "backing_off"
        else:
            state = "ok"
        self._set(
            provider_id,
            replace(failed, state=state, consecutive_failures=count, blocked_until=still_blocked),
        )

    def get(self, provider_id: str) -> Health:
        """The provider's health. One that nothing is known about is ok."""
        return self._health.get(provider_id, _UNKNOWN)

    def snapshot(self) -> dict[str, Health]:
        """The health of every provider something has been recorded for."""
        return dict(self._health)

    def _set(self, provider_id: str, health: Health) -> None:
        before = self.get(provider_id)
        self._health[provider_id] = health
        if self._on_change is not None and health.state != before.state:
            self._on_change(provider_id, health)


def _still_blocked(health: Health, now: datetime) -> datetime | None:
    """When the block recorded in ``health`` ends, or None if there is none or it is over."""
    if health.blocked_until is not None and health.blocked_until > now:
        return health.blocked_until
    return None
