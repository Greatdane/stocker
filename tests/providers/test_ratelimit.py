"""The rate limiter: a token bucket per provider, and a back-off after refusals.

Time comes from a clock the tests move by hand, and the limiter's sleep moves the same
clock, so nothing here really waits.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from stocker.domain.errors import RateLimited
from stocker.providers.ratelimit import Limits, LocallyThrottled, RateLimiter

START = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
INITIAL = timedelta(seconds=60)
MAXIMUM = timedelta(seconds=3600)
CEILING = timedelta(hours=24)


class ManualClock:
    def __init__(self, moment: datetime = START) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def limiter(clock: ManualClock, sleeps: list[float]) -> RateLimiter:
    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    return RateLimiter(
        clock,
        backoff_initial=INITIAL,
        backoff_max=MAXIMUM,
        backoff_ceiling=CEILING,
        sleep=sleep,
    )


# --- the token bucket ---------------------------------------------------------------


async def test_burst_passes_then_waits_for_the_refill(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=2))
    await limiter.acquire("p")
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(1.0)]


async def test_the_refill_follows_the_configured_rate(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=30, burst=1))
    await limiter.acquire("p")
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(2.0), pytest.approx(2.0)]


async def test_time_that_passes_refills_the_bucket(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=2))
    await limiter.acquire("p")
    await limiter.acquire("p")
    clock.advance(1.5)
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(0.5)]


async def test_the_bucket_never_holds_more_than_the_burst(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=2))
    clock.advance(3600)
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == []
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(1.0)]


async def test_a_wait_longer_than_the_maximum_is_refused_instead(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=1, burst=1, max_wait_seconds=10))
    await limiter.acquire("p")
    with pytest.raises(RateLimited) as e:
        await limiter.acquire("p")
    assert e.value.retry_after == pytest.approx(timedelta(seconds=60), abs=timedelta(seconds=1))
    assert sleeps == []


async def test_a_wait_of_exactly_the_maximum_is_waited(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=6, burst=1, max_wait_seconds=10))
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(10.0)]


async def test_a_refused_wait_takes_no_token(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=1, burst=1, max_wait_seconds=10))
    await limiter.acquire("p")
    for _ in range(5):
        with pytest.raises(RateLimited):
            await limiter.acquire("p")
    clock.advance(60)
    await limiter.acquire("p")  # the five refused calls did not push this one back
    assert sleeps == []


async def test_a_refused_wait_is_marked_as_the_limiters_own_doing(limiter: RateLimiter) -> None:
    # Preflight item 9: the router must be able to tell this from a provider's refusal.
    limiter.configure("p", Limits(per_minute=1, burst=1, max_wait_seconds=10))
    await limiter.acquire("p")
    with pytest.raises(LocallyThrottled):
        await limiter.acquire("p")
    assert limiter.blocked_until("p") is None  # and it starts no back-off


async def test_callers_at_the_same_moment_queue_one_behind_the_other(
    clock: ManualClock,
) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        await asyncio.sleep(0)  # lets the other callers in; the clock stands still

    limiter = RateLimiter(
        clock,
        backoff_initial=INITIAL,
        backoff_max=MAXIMUM,
        backoff_ceiling=CEILING,
        sleep=sleep,
    )
    limiter.configure("p", Limits(per_minute=60, burst=1))
    await asyncio.gather(*(limiter.acquire("p") for _ in range(4)))
    assert waits == [pytest.approx(1.0), pytest.approx(2.0), pytest.approx(3.0)]


async def test_a_clock_set_back_does_not_break_the_bucket(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=1))
    await limiter.acquire("p")
    clock.advance(-3600)
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(1.0)]


async def test_one_provider_never_slows_another(limiter: RateLimiter, sleeps: list[float]) -> None:
    limiter.configure("slow", Limits(per_minute=1, burst=1, max_wait_seconds=10))
    limiter.configure("quick", Limits(per_minute=60, burst=1))
    await limiter.acquire("slow")
    limiter.refused("slow")
    await limiter.acquire("quick")
    assert sleeps == []
    assert limiter.blocked_until("quick") is None
    with pytest.raises(RateLimited):
        await limiter.acquire("slow")


async def test_unconfigured_provider_is_unlimited(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    for _ in range(1000):
        await limiter.acquire("nobody-set-this-up")
    assert sleeps == []


async def test_throttle_is_acquire_for_one_provider(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=1))
    throttle = limiter.throttle("p")
    await throttle()
    await throttle()
    assert sleeps == [pytest.approx(1.0)]


async def test_new_limits_replace_the_old(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=5))
    limiter.configure("p", Limits(per_minute=30, burst=1))
    await limiter.acquire("p")
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(2.0)]


async def test_setting_limits_again_hands_out_no_fresh_burst(
    limiter: RateLimiter, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=60, burst=2))
    await limiter.acquire("p")
    await limiter.acquire("p")
    limiter.configure("p", Limits(per_minute=60, burst=2))
    await limiter.acquire("p")
    assert sleeps == [pytest.approx(1.0)]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"per_minute": 0, "burst": 1},
        {"per_minute": -5, "burst": 1},
        {"per_minute": 60, "burst": 0},
        {"per_minute": 60, "burst": 1, "max_wait_seconds": -1.0},
    ],
)
def test_limits_that_could_never_work_are_refused(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        Limits(**kwargs)  # type: ignore[arg-type]


# --- back-off after a refusal ---------------------------------------------------------


async def test_refusals_back_off_and_recover(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    start = clock.now()
    assert limiter.refused("p") == start + timedelta(seconds=60)
    with pytest.raises(RateLimited):
        await limiter.acquire("p")  # no sleep, no request
    assert sleeps == []
    clock.advance(61)
    await limiter.acquire("p")
    assert limiter.refused("p") == clock.now() + timedelta(seconds=120)  # second in a row doubles
    clock.advance(121)
    await limiter.acquire("p")
    limiter.succeeded("p")
    assert limiter.refused("p") == clock.now() + timedelta(seconds=60)  # back to the start


async def test_a_blocked_provider_says_how_long_is_left(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    limiter.refused("p")
    clock.advance(45)
    with pytest.raises(LocallyThrottled) as e:
        await limiter.acquire("p")
    assert e.value.retry_after == timedelta(seconds=15)


async def test_a_blocked_provider_keeps_its_tokens(
    limiter: RateLimiter, clock: ManualClock, sleeps: list[float]
) -> None:
    limiter.configure("p", Limits(per_minute=1, burst=1))
    limiter.refused("p")
    with pytest.raises(RateLimited):
        await limiter.acquire("p")
    clock.advance(60)
    await limiter.acquire("p")
    assert sleeps == []


def test_back_off_is_capped(limiter: RateLimiter, clock: ManualClock) -> None:
    for _ in range(10):
        until = limiter.refused("p")
        assert until <= clock.now() + timedelta(seconds=3600)
        clock.advance((until - clock.now()).total_seconds() + 1)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=3600)


def test_back_off_uses_the_times_it_was_given(clock: ManualClock) -> None:
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=5),
        backoff_max=timedelta(seconds=12),
        backoff_ceiling=CEILING,
    )
    for expected in (5, 10, 12, 12):
        until = limiter.refused("p")
        assert until == clock.now() + timedelta(seconds=expected)
        clock.advance(expected)  # the block has just ended


def test_a_first_step_longer_than_the_cap_is_capped(clock: ManualClock) -> None:
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=60),
        backoff_max=timedelta(seconds=30),
        backoff_ceiling=CEILING,
    )
    assert limiter.refused("p") == START + timedelta(seconds=30)


def test_many_refusals_in_a_row_do_not_overflow(limiter: RateLimiter, clock: ManualClock) -> None:
    for _ in range(5000):
        limiter.refused("p")
        clock.advance(3601)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=3600)


def test_a_longer_retry_after_wins(limiter: RateLimiter, clock: ManualClock) -> None:
    assert limiter.refused("p", timedelta(minutes=20)) == clock.now() + timedelta(minutes=20)
    assert limiter.blocked_until("p") == clock.now() + timedelta(minutes=20)


def test_a_retry_after_longer_than_the_cap_still_wins(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    assert limiter.refused("p", timedelta(hours=3)) == clock.now() + timedelta(hours=3)


def test_a_shorter_retry_after_loses(limiter: RateLimiter, clock: ManualClock) -> None:
    assert limiter.refused("p", timedelta(seconds=5)) == clock.now() + timedelta(seconds=60)


def test_a_later_refusal_never_shortens_a_block(limiter: RateLimiter, clock: ManualClock) -> None:
    long = limiter.refused("p", timedelta(minutes=20))
    clock.advance(10)
    assert limiter.refused("p") == long
    assert limiter.blocked_until("p") == long


def test_blocked_until_is_none_once_the_block_has_passed(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    # Preflight item 9: the limiter owns the clock, so callers need none to read this.
    assert limiter.blocked_until("p") is None
    until = limiter.refused("p")
    assert limiter.blocked_until("p") == until
    clock.advance(59)
    assert limiter.blocked_until("p") == until
    clock.advance(1)
    assert limiter.blocked_until("p") is None


async def test_success_does_not_lift_a_block_already_set(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    until = limiter.refused("p")
    limiter.succeeded("p")
    assert limiter.blocked_until("p") == until
    with pytest.raises(RateLimited):
        await limiter.acquire("p")


async def test_a_block_set_during_the_wait_stops_the_request(
    clock: ManualClock,
) -> None:
    limiter: RateLimiter

    async def sleep(seconds: float) -> None:
        clock.advance(seconds)
        limiter.refused("p")  # another request was refused while this one waited

    limiter = RateLimiter(
        clock,
        backoff_initial=INITIAL,
        backoff_max=MAXIMUM,
        backoff_ceiling=CEILING,
        sleep=sleep,
    )
    limiter.configure("p", Limits(per_minute=60, burst=1))
    await limiter.acquire("p")
    with pytest.raises(LocallyThrottled):
        await limiter.acquire("p")


# --- review fixes: one doubling per block, a bounded retry-after, a clock set back ----


def test_refusals_at_the_same_moment_count_once(limiter: RateLimiter, clock: ManualClock) -> None:
    # Four requests in flight can all be refused by one incident.
    first = limiter.refused("p")
    for _ in range(4):
        assert limiter.refused("p") == first
    assert first == clock.now() + timedelta(seconds=60)
    assert limiter.blocked_until("p") == first
    clock.advance(60)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=120)  # doubles as before


def test_refusals_during_a_block_do_not_advance_the_doubling(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    limiter.refused("p")
    clock.advance(30)
    limiter.refused("p")
    limiter.refused("p")
    clock.advance(30)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=120)  # not 240 or 480


def test_a_refusal_during_a_block_can_lengthen_it_by_retry_after_only(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    first = limiter.refused("p")
    assert limiter.refused("p", timedelta(seconds=5)) == first
    longer = limiter.refused("p", timedelta(minutes=20))
    assert longer == clock.now() + timedelta(minutes=20)
    assert limiter.blocked_until("p") == longer
    clock.advance(20 * 60)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=120)  # still the second


def test_an_absurd_retry_after_is_cut_to_the_ceiling(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    assert limiter.refused("p", timedelta(days=3650)) == clock.now() + CEILING
    clock.advance(CEILING.total_seconds())
    assert limiter.blocked_until("p") is None


def test_an_absurd_retry_after_during_a_block_is_cut_too(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    limiter.refused("p")
    assert limiter.refused("p", timedelta(days=3650)) == clock.now() + CEILING


def test_the_longest_retry_after_there_is_does_not_overflow(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    assert limiter.refused("p", timedelta.max) == clock.now() + CEILING
    assert limiter.refused("p", timedelta.max) == clock.now() + CEILING  # while blocked, too


def test_the_ceiling_is_the_one_it_was_given(clock: ManualClock) -> None:
    limiter = RateLimiter(
        clock, backoff_initial=INITIAL, backoff_max=MAXIMUM, backoff_ceiling=timedelta(hours=2)
    )
    assert limiter.refused("p", timedelta(hours=1, minutes=30)) == START + timedelta(minutes=90)
    clock.advance(90 * 60)
    assert limiter.refused("p", timedelta(hours=5)) == clock.now() + timedelta(hours=2)


async def test_a_clock_set_back_does_not_stretch_a_block(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    limiter.refused("p")  # 60 seconds
    clock.advance(-3600)
    until = limiter.blocked_until("p")
    assert until is not None
    assert until <= clock.now() + timedelta(seconds=60)
    with pytest.raises(LocallyThrottled) as e:
        await limiter.acquire("p")
    assert e.value.retry_after is not None
    assert e.value.retry_after <= timedelta(seconds=60)
    clock.advance(59)
    assert limiter.blocked_until("p") is not None
    clock.advance(1)
    assert limiter.blocked_until("p") is None
    await limiter.acquire("p")


def test_a_clock_set_back_does_not_stretch_a_block_seen_by_a_refusal(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    limiter.refused("p")
    clock.advance(-3600)
    assert limiter.refused("p") == clock.now() + timedelta(seconds=60)


def test_a_clock_set_back_a_little_leaves_the_block_alone(
    limiter: RateLimiter, clock: ManualClock
) -> None:
    until = limiter.refused("p")
    clock.advance(30)
    clock.advance(-10)  # 40 seconds left of 60: nothing to correct
    assert limiter.blocked_until("p") == until
