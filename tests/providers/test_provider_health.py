"""Provider health: how answers and failures add up to a state."""

from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.health import FAILING_AFTER, Health, HealthBoard, HealthState
from stocker.providers.ratelimit import LocallyThrottled

START = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
# Made up, and long enough to be recognised if it ever leaked into ``last_error``.
SECRET = "made-up-key-0123456789"


class ManualClock:
    def __init__(self) -> None:
        self.moment = START

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def changes() -> list[tuple[str, Health]]:
    return []


@pytest.fixture
def board(clock: ManualClock, changes: list[tuple[str, Health]]) -> HealthBoard:
    return HealthBoard(clock, on_change=lambda provider, health: changes.append((provider, health)))


def test_the_states_are_these_three() -> None:
    assert set(get_args(HealthState)) == {"ok", "failing", "backing_off"}
    assert FAILING_AFTER == 3


def test_a_provider_nothing_is_known_about_is_ok(board: HealthBoard) -> None:
    assert board.get("made_up") == Health(
        state="ok",
        consecutive_failures=0,
        last_success_at=None,
        last_failure_at=None,
        last_error=None,
        blocked_until=None,
    )
    assert board.snapshot() == {}


def test_three_failures_in_a_row_mean_failing_and_one_success_means_ok(
    board: HealthBoard, clock: ManualClock
) -> None:
    for expected_count in (1, 2):
        board.failure("made_up", ProviderUnavailable("down"))
        assert board.get("made_up").state == "ok"
        assert board.get("made_up").consecutive_failures == expected_count
        clock.advance(60)
    board.failure("made_up", ProviderUnavailable("down"))
    failing = board.get("made_up")
    assert (failing.state, failing.consecutive_failures) == ("failing", 3)
    assert failing.last_failure_at == START + timedelta(seconds=120)
    assert failing.last_success_at is None

    clock.advance(60)
    board.success("made_up")
    assert board.get("made_up") == Health(
        state="ok",
        consecutive_failures=0,
        last_success_at=START + timedelta(seconds=180),
        # What last went wrong stays on record.
        last_failure_at=START + timedelta(seconds=120),
        last_error="ProviderUnavailable",
        blocked_until=None,
    )


def test_a_success_in_between_starts_the_count_again(board: HealthBoard) -> None:
    board.failure("made_up", ProviderUnavailable())
    board.failure("made_up", ProviderUnavailable())
    board.success("made_up")
    board.failure("made_up", ProviderUnavailable())
    board.failure("made_up", ProviderUnavailable())
    assert board.get("made_up").state == "ok"
    assert board.get("made_up").consecutive_failures == 2


def test_failures_of_different_kinds_count_together(board: HealthBoard) -> None:
    board.failure("made_up", ProviderUnavailable())
    board.failure("made_up", AuthError())
    board.failure("made_up", ProviderError())
    assert board.get("made_up").state == "failing"
    assert board.get("made_up").last_error == "ProviderError"


def test_a_refusal_means_backing_off_until_the_block_ends(
    board: HealthBoard, clock: ManualClock
) -> None:
    until = START + timedelta(minutes=5)
    board.failure("made_up", RateLimited("slow down"), blocked_until=until)
    refused = board.get("made_up")
    assert refused.state == "backing_off"
    assert refused.blocked_until == until
    assert refused.last_failure_at == START
    assert refused.last_error == "RateLimited"
    # A refusal is not one of the three failures that make a provider failing.
    assert refused.consecutive_failures == 0

    # An answer to a request sent before the refusal does not end the block.
    clock.advance(60)
    board.success("made_up")
    still = board.get("made_up")
    assert (still.state, still.blocked_until) == ("backing_off", until)
    assert still.last_success_at == START + timedelta(seconds=60)

    clock.advance(240)
    board.success("made_up")
    assert board.get("made_up").state == "ok"
    assert board.get("made_up").blocked_until is None


def test_refusals_alone_never_make_a_provider_failing(board: HealthBoard) -> None:
    for _ in range(5):
        board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=1))
    assert board.get("made_up").state == "backing_off"
    assert board.get("made_up").consecutive_failures == 0


def test_a_refusal_without_a_time_is_still_backing_off(board: HealthBoard) -> None:
    board.failure("made_up", RateLimited())
    assert board.get("made_up").state == "backing_off"
    assert board.get("made_up").blocked_until is None
    board.success("made_up")
    assert board.get("made_up").state == "ok"


def test_a_refusal_without_a_time_keeps_the_block_already_known(
    board: HealthBoard, clock: ManualClock
) -> None:
    until = START + timedelta(minutes=5)
    board.failure("made_up", RateLimited(), blocked_until=until)
    clock.advance(10)
    board.failure("made_up", RateLimited())
    again = board.get("made_up")
    assert (again.state, again.blocked_until) == ("backing_off", until)
    assert again.last_failure_at == START + timedelta(seconds=10)

    # Nor does an earlier time shorten it; a later one extends it.
    board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=1))
    assert board.get("made_up").blocked_until == until
    longer = START + timedelta(minutes=9)
    board.failure("made_up", RateLimited(), blocked_until=longer)
    assert board.get("made_up").blocked_until == longer


def test_a_refusal_without_a_time_after_the_block_ended_has_no_time(
    board: HealthBoard, clock: ManualClock
) -> None:
    board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=1))
    clock.advance(61)
    board.failure("made_up", RateLimited())
    assert board.get("made_up").state == "backing_off"
    assert board.get("made_up").blocked_until is None


def test_a_failure_after_the_block_ended_counts_from_where_it_was(
    board: HealthBoard, clock: ManualClock
) -> None:
    board.failure("made_up", ProviderUnavailable())
    board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=1))
    clock.advance(61)
    board.failure("made_up", ProviderUnavailable())
    after = board.get("made_up")
    assert (after.state, after.consecutive_failures, after.blocked_until) == ("ok", 2, None)
    board.failure("made_up", ProviderUnavailable())
    assert board.get("made_up").state == "failing"


def test_a_failure_during_a_block_leaves_the_block_standing(
    board: HealthBoard, clock: ManualClock
) -> None:
    until = START + timedelta(minutes=5)
    board.failure("made_up", RateLimited(), blocked_until=until)
    clock.advance(10)
    board.failure("made_up", ProviderUnavailable())
    during = board.get("made_up")
    assert (during.state, during.consecutive_failures, during.blocked_until) == (
        "backing_off",
        1,
        until,
    )


@pytest.mark.parametrize(
    "error",
    [
        SymbolNotSupported("ZZZT"),
        CapabilityNotSupported("splits"),
        # The limiter held the request back: the provider was never asked.
        LocallyThrottled("made_up", retry_after=timedelta(seconds=30)),
    ],
)
def test_an_unknown_symbol_says_nothing_about_the_provider(
    board: HealthBoard, changes: list[tuple[str, Health]], error: ProviderError
) -> None:
    board.failure("made_up", ProviderUnavailable())
    board.failure("made_up", ProviderUnavailable())
    before = board.get("made_up")
    for _ in range(5):
        board.failure("made_up", error)
    assert board.get("made_up") == before
    assert changes == []
    # And on a provider not heard of before, it leaves no trace at all.
    board.failure("another", error)
    assert board.snapshot().keys() == {"made_up"}


def test_on_change_fires_once_per_state_change(
    board: HealthBoard, changes: list[tuple[str, Health]]
) -> None:
    for _ in range(5):
        board.failure("made_up", ProviderUnavailable())
    assert [(provider, health.state) for provider, health in changes] == [("made_up", "failing")]
    # Called on the third, with the health as it was then.
    assert changes[0][1].consecutive_failures == 3

    board.success("made_up")
    board.success("made_up")
    board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=1))
    board.failure("made_up", RateLimited(), blocked_until=START + timedelta(minutes=2))
    assert [health.state for _, health in changes] == ["failing", "ok", "backing_off"]


def test_a_healthy_provider_answering_changes_nothing_to_report(
    board: HealthBoard, changes: list[tuple[str, Health]]
) -> None:
    board.success("made_up")
    board.success("made_up")
    assert changes == []
    assert board.get("made_up").last_success_at == START


def test_each_provider_has_its_own_health(board: HealthBoard) -> None:
    for _ in range(3):
        board.failure("one", ProviderUnavailable())
    board.success("two")
    assert {provider: health.state for provider, health in board.snapshot().items()} == {
        "one": "failing",
        "two": "ok",
    }


def test_the_snapshot_is_a_copy(board: HealthBoard) -> None:
    board.success("one")
    board.snapshot().clear()
    assert board.snapshot().keys() == {"one"}


def test_a_board_without_a_listener_works(clock: ManualClock) -> None:
    board = HealthBoard(clock)
    for _ in range(3):
        board.failure("made_up", ProviderUnavailable())
    assert board.get("made_up").state == "failing"


@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailable(f"https://example.com/quote?token={SECRET}"),
        AuthError(f"key {SECRET} refused"),
        RateLimited(f"key {SECRET} asked too often"),
    ],
)
def test_the_error_is_kept_by_class_name_never_by_message(
    board: HealthBoard, error: ProviderError
) -> None:
    board.failure("made_up", error)
    health = board.get("made_up")
    assert health.last_error == type(error).__name__
    assert SECRET not in repr(health)
