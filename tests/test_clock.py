from datetime import UTC, timedelta

from stocker.clock import Clock, SystemClock


def test_system_clock_is_timezone_aware_utc() -> None:
    clock: Clock = SystemClock()
    now = clock.now()
    assert now.tzinfo is UTC
    assert now.utcoffset() == timedelta(0)
