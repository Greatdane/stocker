"""Whether an exchange is open, from the real calendar library and the user's own days.

Every date and time here is a fact about the exchange it names, checked against
the library on 2026-11-18. Times are in UTC unless a line says otherwise.
"""

import logging
import subprocess
import sys
import warnings
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from stocker.domain.exchanges import load_exchange_table
from stocker.services import calendars as calendars_module
from stocker.services.calendars import LOOK_AHEAD, OVERRIDE_FILE, CalendarService

# The exchanges whose calendar the library cannot build, with the pandas installed, when
# it is asked for from 2 October 2025, as the clock of these tests has it asked. Tel
# Aviv's (XTAE) it can build from a later day; the other two it cannot build at all.
CANNOT_LOAD = ["ASEX", "XBSE", "XTAE"]
NO_CALENDAR = ["DSMD", "XDFM", "XHAN", "XKUW", "XMUN", "XSTC"]


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now


CLOCK = FixedClock(datetime(2025, 11, 1, tzinfo=UTC))


def at(text: str) -> datetime:
    """``"2026-03-06 14:29"`` as that minute in UTC."""
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)


def service(data_dir: Path | None = None) -> CalendarService:
    return CalendarService(load_exchange_table(), data_dir, CLOCK)


def with_overrides(tmp_path: Path, text: str) -> CalendarService:
    (tmp_path / OVERRIDE_FILE).write_text(text, encoding="utf-8")
    return service(tmp_path)


@pytest.fixture(scope="module")
def calendars() -> Iterator[CalendarService]:
    """One service for the tests that only ask: each calendar is loaded once for them all."""
    yield service()


# --- the library's hours -----------------------------------------------------------------


def test_new_york_opens_an_hour_earlier_in_utc_once_its_clocks_change(
    calendars: CalendarService,
) -> None:
    assert calendars.status("XNYS", at("2026-03-06 14:29")).state == "closed"
    assert calendars.status("XNYS", at("2026-03-06 14:30")).state == "open"
    assert calendars.status("XNYS", at("2026-03-09 13:30")).state == "open"
    assert calendars.status("XNYS", at("2026-03-09 13:29")).next_change == at("2026-03-09 13:30")


def test_london_and_new_york_change_their_clocks_three_weeks_apart(
    calendars: CalendarService,
) -> None:
    # Still winter time in London.
    assert calendars.status("XLON", at("2026-03-27 07:30")).state == "closed"
    assert calendars.status("XLON", at("2026-03-30 07:00")).state == "open"


def test_tokyo_has_a_lunch_break(calendars: CalendarService) -> None:
    morning = calendars.status("XTKS", at("2026-03-02 02:29"))
    assert (morning.state, morning.next_change) == ("open", at("2026-03-02 02:30"))
    lunch = calendars.status("XTKS", at("2026-03-02 03:00"))
    # Not tomorrow's open.
    assert (lunch.state, lunch.next_change) == ("break", at("2026-03-02 03:30"))
    assert not lunch.closes_early
    afternoon = calendars.status("XTKS", at("2026-03-02 03:30"))
    assert (afternoon.state, afternoon.next_change) == ("open", at("2026-03-02 06:30"))
    assert calendars.status("XTKS", at("2026-03-02 06:30")).state == "closed"


def test_a_half_day_closes_early(calendars: CalendarService) -> None:
    half = calendars.status("XNYS", at("2025-11-28 17:00"))
    assert (half.state, half.closes_early, half.next_change) == (
        "open",
        True,
        at("2025-11-28 18:00"),
    )
    after = calendars.status("XNYS", at("2025-11-28 18:00"))
    assert (after.state, after.closes_early) == ("closed", False)
    # An ordinary day does not close early.
    assert not calendars.status("XNYS", at("2025-11-26 17:00")).closes_early


def test_a_holiday_is_not_a_weekend(calendars: CalendarService) -> None:
    thanksgiving = calendars.status("XNYS", at("2025-11-27 15:00"))
    assert (thanksgiving.state, thanksgiving.next_change) == ("holiday", at("2025-11-28 14:30"))
    assert calendars.status("XLON", at("2025-12-25 10:00")).state == "holiday"
    # A Saturday.
    saturday = calendars.status("XNYS", at("2026-03-07 15:00"))
    assert (saturday.state, saturday.next_change) == ("closed", at("2026-03-09 13:30"))


def test_riyadh_trades_on_sunday_and_not_on_friday(calendars: CalendarService) -> None:
    # A Friday: its weekend, not a holiday.
    assert calendars.status("XSAU", at("2026-03-06 09:00")).state == "closed"
    sunday = calendars.status("XSAU", at("2026-03-01 00:00")).next_change
    assert sunday is not None and sunday.date() == date(2026, 3, 1)


def test_the_day_is_the_exchanges_own_and_not_the_one_in_utc(calendars: CalendarService) -> None:
    # 23:00 UTC on Sunday the 1st is 08:00 on Monday the 2nd in Tokyo: an hour before it opens.
    early = calendars.status("XTKS", at("2026-03-01 23:00"))
    assert (early.state, early.next_change) == ("closed", at("2026-03-02 00:00"))
    # 01:00 UTC on Friday the 28th is still Thanksgiving evening in New York.
    assert calendars.status("XNYS", at("2025-11-28 01:00")).state == "holiday"


def test_the_time_asked_about_defaults_to_the_clocks(calendars: CalendarService) -> None:
    # The clock stands at midnight UTC on Saturday 1 November 2025: Friday evening in New York.
    assert calendars.status("XNYS") == calendars.status("XNYS", CLOCK.now())
    assert calendars.status("XNYS").next_change == at("2025-11-03 14:30")


def test_is_open_is_yes_no_or_cannot_say(calendars: CalendarService) -> None:
    assert calendars.is_open("XNYS", at("2026-03-06 14:30")) is True
    assert calendars.is_open("XNYS", at("2026-03-06 14:29")) is False
    assert calendars.is_open("XTKS", at("2026-03-02 03:00")) is False
    assert calendars.is_open("XNYS", at("2025-11-27 15:00")) is False
    assert calendars.is_open("XMUN", at("2026-03-06 14:30")) is None
    assert calendars.is_open("XNYS", at("2031-01-06 15:00")) is None


def test_a_time_with_no_zone_is_refused(calendars: CalendarService) -> None:
    with pytest.raises(ValueError, match="zone"):
        calendars.status("XNYS", datetime(2026, 3, 6, 14, 30))


def test_a_time_before_the_calendar_starts_is_refused(calendars: CalendarService) -> None:
    # The calendar starts 30 days before the clock's now: it cannot be asked about by the app.
    with pytest.raises(ValueError, match="XNYS"):
        calendars.status("XNYS", at("2025-09-01 15:00"))


# --- what cannot be known ----------------------------------------------------------------


@pytest.mark.parametrize("mic", NO_CALENDAR)
def test_an_exchange_with_no_calendar_is_unknown(calendars: CalendarService, mic: str) -> None:
    status = calendars.status(mic, at("2026-03-06 14:30"))
    assert (status.state, status.unknown, status.next_change, status.closes_early) == (
        "unknown",
        "no_calendar",
        None,
        False,
    )


def test_an_exchange_nobody_knows_is_unknown(calendars: CalendarService) -> None:
    status = calendars.status("XZZZ", at("2026-03-06 14:30"))
    assert (status.mic, status.state, status.unknown) == ("XZZZ", "unknown", "no_calendar")


def test_a_calendar_that_fails_to_load_is_unknown_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import exchange_calendars

    real = exchange_calendars.get_calendar
    asked: list[str] = []

    def get_calendar(name: str, **more: Any) -> Any:
        asked.append(name)
        if name == "XLON":
            raise RuntimeError("made-up fault holding what must not be logged")
        return real(name, **more)

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    calendars = service()
    with caplog.at_level(logging.WARNING, logger=calendars_module.__name__):
        first = calendars.status("XLON", at("2026-03-30 07:00"))
        second = calendars.status("XLON", at("2026-03-31 07:00"))
        assert calendars.status("XNYS", at("2026-03-06 14:30")).state == "open"
    for status in (first, second):
        assert (status.state, status.unknown, status.next_change) == (
            "unknown",
            "calendar_failed",
            None,
        )
    # Asked for once, and said once, with the calendar's name and the class of the error.
    assert asked == ["XLON", "XNYS"]
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert "XLON" in record.getMessage() and "RuntimeError" in record.getMessage()
    assert "made-up fault" not in record.getMessage()


def test_exchanges_that_share_a_calendar_load_it_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import exchange_calendars

    real = exchange_calendars.get_calendar
    asked: list[str] = []

    def get_calendar(name: str, **more: Any) -> Any:
        asked.append(name)
        return real(name, **more)

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    table = load_exchange_table()
    by_calendar: dict[str, list[str]] = {}
    for exchange in table.all():
        if exchange.calendar is not None:
            by_calendar.setdefault(exchange.calendar, []).append(exchange.mic)
    name, sharing = next((n, m) for n, m in sorted(by_calendar.items()) if len(m) > 1)
    calendars = service()
    states = {calendars.status(mic, at("2026-03-04 12:00")).state for mic in sharing}
    assert "unknown" not in states
    assert asked == [name]


def test_a_time_past_the_calendars_end_is_unknown(calendars: CalendarService) -> None:
    status = calendars.status("XNYS", at("2031-01-06 15:00"))
    assert (status.state, status.unknown, status.next_change) == ("unknown", "calendar_ended", None)


def test_every_exchange_in_the_table_answers_and_at_least_sixty_calendars_load(
    calendars: CalendarService,
) -> None:
    statuses = [
        calendars.status(e.mic, at("2026-11-18 12:00")) for e in load_exchange_table().all()
    ]
    failed = sorted(s.mic for s in statuses if s.unknown == "calendar_failed")
    assert len([s for s in statuses if s.state != "unknown"]) >= 60, failed
    # When one of these loads here, this fails: take it out of the list.
    assert failed == CANNOT_LOAD
    assert sorted(s.mic for s in statuses if s.unknown == "no_calendar") == NO_CALENDAR
    for status in statuses:
        assert (status.next_change is None) == (status.state == "unknown"), status.mic
        if status.next_change is not None:
            assert (
                at("2026-11-18 12:00") < status.next_change <= at("2026-11-18 12:00") + LOOK_AHEAD
            )


def test_crypto_never_has_an_exchange_status(calendars: CalendarService) -> None:
    assert calendars.status_of("crypto", None) is None
    # Not even when something gives it an exchange.
    assert calendars.status_of("crypto", "XLON", at("2026-03-30 07:00")) is None
    assert calendars.status_of("fx", None) is None
    share = calendars.status_of("share", "XLON", at("2026-03-30 07:00"))
    assert share is not None and share.state == "open"


# --- the user's own days -----------------------------------------------------------------


def test_a_closed_day_of_the_users_closes_it(tmp_path: Path) -> None:
    calendars = with_overrides(tmp_path, '[XLON]\nclosed = ["2026-03-30"]\n')
    closed = calendars.status("XLON", at("2026-03-30 10:00"))
    assert (closed.state, closed.next_change) == ("holiday", at("2026-03-31 07:00"))
    # The Friday before, after the close: the next open is Tuesday's, not Monday's.
    assert calendars.status("XLON", at("2026-03-27 17:00")).next_change == at("2026-03-31 07:00")
    # Nobody else's day changed.
    assert calendars.status("XPAR", at("2026-03-30 10:00")).state == "open"


def test_the_users_hours_replace_the_days_and_can_open_a_closed_day(tmp_path: Path) -> None:
    calendars = with_overrides(
        tmp_path,
        '[XLON.hours]\n"2025-12-25" = "09:00-12:00"\n"2026-07-01" = "10:00-11:00"\n',
    )
    christmas = calendars.status("XLON", at("2025-12-25 10:00"))
    assert (christmas.state, christmas.closes_early, christmas.next_change) == (
        "open",
        True,
        at("2025-12-25 12:00"),
    )
    assert calendars.status("XLON", at("2025-12-25 12:00")).state == "closed"
    assert calendars.status("XLON", at("2025-12-24 13:00")).next_change == at("2025-12-25 09:00")
    # The hours are in London's own time: 10:00 in July is 09:00 UTC.
    assert calendars.status("XLON", at("2026-07-01 08:30")).state == "closed"
    summer = calendars.status("XLON", at("2026-07-01 09:00"))
    assert (summer.state, summer.next_change) == ("open", at("2026-07-01 10:00"))


def test_a_day_both_closed_and_given_hours_is_closed(tmp_path: Path) -> None:
    calendars = with_overrides(
        tmp_path, '[XLON]\nclosed = ["2026-03-30"]\n[XLON.hours]\n"2026-03-30" = "09:00-12:00"\n'
    )
    assert calendars.status("XLON", at("2026-03-30 10:00")).state == "holiday"


def test_the_users_days_are_known_where_there_is_no_calendar(tmp_path: Path) -> None:
    # Munich has no calendar. 09:00-17:30 in Munich in March is 08:00-16:30 UTC.
    calendars = with_overrides(
        tmp_path,
        '[XMUN]\nclosed = ["2026-03-05"]\n[XMUN.hours]\n"2026-03-04" = "09:00-17:30"\n',
    )
    trading = calendars.status("XMUN", at("2026-03-04 10:00"))
    assert (trading.state, trading.unknown, trading.next_change) == (
        "open",
        None,
        at("2026-03-04 16:30"),
    )
    before = calendars.status("XMUN", at("2026-03-04 07:00"))
    assert (before.state, before.next_change) == ("closed", at("2026-03-04 08:00"))
    assert calendars.status("XMUN", at("2026-03-05 10:00")).state == "holiday"
    # After the close the next change is on a day nobody knows.
    after = calendars.status("XMUN", at("2026-03-05 18:00"))
    assert (after.state, after.next_change) == ("holiday", None)
    other = calendars.status("XMUN", at("2026-03-06 10:00"))
    assert (other.state, other.unknown) == ("unknown", "no_calendar")


def test_the_users_days_are_known_past_the_calendars_end(tmp_path: Path) -> None:
    calendars = with_overrides(tmp_path, '[XNYS.hours]\n"2031-01-06" = "09:30-16:00"\n')
    assert calendars.status("XNYS", at("2031-01-06 15:00")).state == "open"
    assert calendars.status("XNYS", at("2031-01-07 15:00")).unknown == "calendar_ended"


BROKEN = [
    ("[XLON\n", "TOML"),
    ('[XLON]\nclosed = ["2026-02-30"]\n', "2026-02-30"),
    ('[XLON]\nclosed = "2026-03-30"\n', "closed"),
    ("[XLON]\nclosed = [20260330]\n", "closed"),
    ('[XLON]\nshut = ["2026-03-30"]\n', "shut"),
    ('XLON = "closed"\n', "XLON"),
    ('[XLON]\nhours = "09:00-12:00"\n', "hours"),
    ('[XLON.hours]\n"25 Dec" = "09:00-12:00"\n', "25 Dec"),
    ('[XLON.hours]\n"2025-12-25" = "9-12"\n', "9-12"),
    ('[XLON.hours]\n"2025-12-25" = "09:00-25:00"\n', "09:00-25:00"),
    ('[XLON.hours]\n"2025-12-25" = "12:00-09:00"\n', "12:00-09:00"),
    ('[XLON.hours]\n"2025-12-25" = "09:00-09:00"\n', "09:00-09:00"),
    ('[XLON.hours]\n"2025-12-25" = 9\n', "2025-12-25"),
]


@pytest.mark.parametrize(("fault", "named"), BROKEN)
def test_a_broken_overrides_file_is_ignored_whole_and_said_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, fault: str, named: str
) -> None:
    # A good entry for Paris first: it goes with the rest of the file.
    good = '[XPAR]\nclosed = ["2026-03-30"]\n'
    with caplog.at_level(logging.WARNING, logger=calendars_module.__name__):
        calendars = with_overrides(tmp_path, good + fault)
        assert calendars.status("XPAR", at("2026-03-30 10:00")).state == "open"
        assert calendars.status("XLON", at("2026-03-30 10:00")).state == "open"
        assert calendars.status("XLON", at("2025-12-25 10:00")).state == "holiday"
    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    message = record.getMessage()
    assert str(tmp_path / OVERRIDE_FILE) in message and named in message


def test_an_overrides_file_that_cannot_be_read_is_ignored_and_said_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / OVERRIDE_FILE).write_bytes(b"[XLON]\nclosed = [\xff]\n")
    with caplog.at_level(logging.WARNING, logger=calendars_module.__name__):
        calendars = service(tmp_path)
        assert calendars.status("XLON", at("2026-03-30 10:00")).state == "open"
    (record,) = caplog.records
    assert record.levelno == logging.ERROR and str(tmp_path / OVERRIDE_FILE) in record.getMessage()


def test_no_overrides_file_is_nothing_to_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=calendars_module.__name__):
        calendars = service(tmp_path)
        assert calendars.status("XLON", at("2026-03-30 10:00")).state == "open"
    assert caplog.records == []


def test_an_override_for_an_exchange_nobody_knows_is_skipped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=calendars_module.__name__):
        calendars = with_overrides(
            tmp_path, '[XZZZ]\nclosed = ["2026-03-30"]\n[XLON]\nclosed = ["2026-03-30"]\n'
        )
        # The rest of the file is used.
        assert calendars.status("XLON", at("2026-03-30 10:00")).state == "holiday"
    (record,) = caplog.records
    assert record.levelno == logging.WARNING and "XZZZ" in record.getMessage()
    assert calendars.status("XZZZ", at("2026-03-30 10:00")).unknown == "no_calendar"


# --- the library is kept out of the way --------------------------------------------------


def test_importing_the_service_loads_neither_the_library_nor_pandas() -> None:
    code = (
        "import sys\n"
        "import stocker.services.calendars\n"
        "import stocker.datalayer\n"
        "loaded = {'exchange_calendars', 'pandas'} & set(sys.modules)\n"
        "sys.exit(1 if loaded else 0)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_building_the_service_loads_no_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    import exchange_calendars

    def get_calendar(name: str, **more: Any) -> Any:
        raise AssertionError(f"{name} was loaded before anything asked for it")

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    calendars = service()
    # Nor does asking about an exchange with no calendar, or about crypto.
    assert calendars.status("XMUN", at("2026-03-06 14:30")).state == "unknown"
    assert calendars.status_of("crypto", None) is None


def test_loading_raises_no_warning_into_the_caller() -> None:
    calendars = service()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for mic in ("XNYS", "XTKS", "XTAE", "XSAU"):
            calendars.status(mic, at("2026-03-06 14:30"))
        # The filters are the caller's again: nothing was left switched off.
        with pytest.raises(UserWarning):
            warnings.warn("made-up warning", UserWarning, stacklevel=1)


def test_a_calendar_starts_thirty_days_before_the_clocks_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import exchange_calendars

    real = exchange_calendars.get_calendar
    starts: list[Any] = []

    def get_calendar(name: str, **more: Any) -> Any:
        starts.append(more.get("start"))
        return real(name, **more)

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    calendars = service()
    calendars.status("XNYS", at("2026-03-06 14:30"))
    (start,) = starts
    assert str(start)[:10] == (CLOCK.now() - timedelta(days=30)).date().isoformat()
    # The first day it covers, in New York.
    assert calendars.status("XNYS", at("2025-10-02 15:00")).state == "open"
