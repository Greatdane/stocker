"""Whether an exchange is open, from the real calendar library and the user's own days.

Every date and time here is a fact about the exchange it names, checked against
the library on 2026-11-18. Times are in UTC unless a line says otherwise.
"""

import logging
import subprocess
import sys
import warnings
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from stocker.domain.exchanges import load_exchange_table
from stocker.services import calendars as calendars_module
from stocker.services.calendars import (
    CLOSING_GRACE,
    LOOK_AHEAD,
    OVERRIDE_FILE,
    CalendarService,
    Trading,
)

# The exchanges whose calendar the library cannot build, with the pandas installed, when
# it is asked for from 2 October 2025, as the clock of these tests has it asked. Up to
# exchange_calendars 4.13.2 these were Athens, Bucharest and Tel Aviv; 4.13.4 builds all.
CANNOT_LOAD: list[str] = []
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


def test_a_friday_in_tel_aviv_is_short_every_week_and_does_not_close_early(
    calendars: CalendarService,
) -> None:
    # Tel Aviv trades until 17:15 from Monday to Thursday and until 13:50 on a Friday.
    for friday in ("2026-03-06 09:00", "2026-07-10 09:00", "2026-11-13 09:00"):
        status = calendars.status("XTAE", at(friday))
        assert (status.state, status.closes_early) == ("open", False), friday
    assert calendars.status("XTAE", at("2026-03-06 09:00")).next_change == at("2026-03-06 11:50")
    # The Monday before Passover ends at 14:15: that is earlier than a Monday does.
    eve = calendars.status("XTAE", at("2026-04-06 09:00"))
    assert (eve.state, eve.closes_early, eve.next_change) == (
        "open",
        True,
        at("2026-04-06 11:15"),
    )
    assert not calendars.status("XTAE", at("2026-04-13 09:00")).closes_early
    # The Friday before Passover ends at 14:15 too, which is no earlier than a Friday does.
    assert not calendars.status("XTAE", at("2026-04-03 09:00")).closes_early


def test_only_tel_aviv_has_fewer_early_days_than_the_library_gives_it(
    calendars: CalendarService,
) -> None:
    import exchange_calendars

    table = load_exchange_table()
    start = (CLOCK.now() - timedelta(days=30)).date()
    fewer: dict[str, int] = {}
    by_calendar = {exchange.calendar: exchange for exchange in table.all() if exchange.calendar}
    for name, exchange in sorted(by_calendar.items()):
        read = calendars._calendar(exchange)
        assert read is not None, name
        ours = {day for day, trading in read.sessions.items() if trading.early}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            library = exchange_calendars.get_calendar(name, start=start.isoformat())
            theirs = {session.date() for session in library.early_closes}
        # Never a day the library does not have as shortened.
        assert ours <= theirs, name
        if ours != theirs:
            fewer[name] = len(theirs - ours)
    assert list(fewer) == ["XTAE"]


def test_the_usual_close_is_the_one_a_weekday_has_most_often_and_the_later_of_two() -> None:
    monday, friday = date(2026, 3, 2), date(2026, 3, 6)
    week = timedelta(days=7)
    closes = {
        **{monday + week * n: time(17, 15) for n in range(4)},
        **{friday + week * n: time(13, 50) for n in range(4)},
    }
    closes[monday + week * 3] = time(14, 15)
    closes[friday + week * 3] = time(12, 0)
    assert calendars_module._usual_closes(closes) == {0: time(17, 15), 4: time(13, 50)}
    shortened = set(closes) - {monday}
    assert calendars_module._early_days(shortened, closes) == {
        monday + week * 3,
        friday + week * 3,
    }
    # As many days at one close as at the other: the later is the usual one.
    halves = {monday: time(16, 0), monday + week: time(17, 0)}
    assert calendars_module._usual_closes(halves) == {0: time(17, 0)}
    assert calendars_module._early_days(set(halves), halves) == {monday}


def test_a_holiday_is_not_a_weekend(calendars: CalendarService) -> None:
    thanksgiving = calendars.status("XNYS", at("2025-11-27 15:00"))
    assert (thanksgiving.state, thanksgiving.next_change) == ("holiday", at("2025-11-28 14:30"))
    assert calendars.status("XLON", at("2025-12-25 10:00")).state == "holiday"
    # A Saturday.
    saturday = calendars.status("XNYS", at("2026-03-07 15:00"))
    assert (saturday.state, saturday.next_change) == ("closed", at("2026-03-09 13:30"))


def test_the_session_before_a_day_skips_weekends_and_holidays(calendars: CalendarService) -> None:
    # Monday 9 March 2026: the session before it was Friday's.
    assert calendars.session_before("XNYS", date(2026, 3, 9)) == date(2026, 3, 6)
    assert calendars.session_before("XNYS", date(2026, 3, 6)) == date(2026, 3, 5)
    # Asked of a Sunday, it is Friday's too; and the Friday after Thanksgiving follows
    # the Wednesday before it.
    assert calendars.session_before("XNYS", date(2026, 3, 8)) == date(2026, 3, 6)
    assert calendars.session_before("XNYS", date(2025, 11, 28)) == date(2025, 11, 26)
    # Riyadh's Sunday follows its Thursday.
    assert calendars.session_before("XSAU", date(2026, 3, 1)) == date(2026, 2, 26)


@pytest.mark.parametrize("mic", ["XKUW", "ZZZZ"])
def test_there_is_no_saying_which_session_came_before_where_the_hours_are_unknown(
    calendars: CalendarService, mic: str
) -> None:
    assert calendars.session_before(mic, date(2026, 3, 9)) is None


def test_no_session_is_looked_for_before_the_calendar_was_read_from(
    calendars: CalendarService,
) -> None:
    # Read from 2 October 2025: a day earlier than that is not known, and nothing raises.
    assert calendars.session_before("XNYS", date(2025, 10, 2)) is None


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


# --- days stocker itself closes, where the library is wrong ---------------------------------


def test_bucharest_is_closed_on_6_and_7_january(calendars: CalendarService) -> None:
    # Wednesday and Thursday, public holidays in Romania since 2024, which the library has
    # as trading days. Bucharest trades 10:00-17:45, which in January is 08:00-15:45 UTC.
    epiphany = calendars.status("XBSE", at("2027-01-06 10:00"))
    assert (epiphany.state, epiphany.next_change) == ("holiday", at("2027-01-08 08:00"))
    st_john = calendars.status("XBSE", at("2027-01-07 10:00"))
    assert (st_john.state, st_john.next_change) == ("holiday", at("2027-01-08 08:00"))
    assert calendars.is_open("XBSE", at("2027-01-06 10:00")) is False
    assert calendars.trading_at("XBSE", at("2027-01-06 10:00")).state == "outside"
    # Friday the 8th is an ordinary day.
    friday = calendars.status("XBSE", at("2027-01-08 10:00"))
    assert (friday.state, friday.next_change) == ("open", at("2027-01-08 15:45"))
    assert calendars.trading_at("XBSE", at("2027-01-08 10:00")).state == "session"
    # Tuesday the 5th, after the close: the next open is Friday's.
    tuesday = calendars.status("XBSE", at("2027-01-05 16:00"))
    assert (tuesday.state, tuesday.next_change) == ("closed", at("2027-01-08 08:00"))
    # And in 2026, a Tuesday and a Wednesday.
    assert calendars.status("XBSE", at("2026-01-06 10:00")).state == "holiday"
    assert calendars.status("XBSE", at("2026-01-07 10:00")).state == "holiday"
    # Nobody else's day changed.
    assert calendars.status("XWAR", at("2027-01-07 10:00")).state == "open"


def test_a_day_stocker_closes_on_a_weekend_is_still_a_weekend() -> None:
    # 6 and 7 January 2024 were a Saturday and a Sunday.
    clock = FixedClock(datetime(2024, 1, 2, tzinfo=UTC))
    calendars = CalendarService(load_exchange_table(), None, clock)
    saturday = calendars.status("XBSE", at("2024-01-06 10:00"))
    assert (saturday.state, saturday.next_change) == ("closed", at("2024-01-08 08:00"))
    assert calendars.status("XBSE", at("2024-01-07 10:00")).state == "closed"


def test_the_users_hours_open_a_day_stocker_closes(tmp_path: Path) -> None:
    # 10:00-14:00 in Bucharest in January is 08:00-12:00 UTC.
    calendars = with_overrides(tmp_path, '[XBSE.hours]\n"2027-01-06" = "10:00-14:00"\n')
    opened = calendars.status("XBSE", at("2027-01-06 10:00"))
    assert (opened.state, opened.next_change) == ("open", at("2027-01-06 12:00"))
    assert calendars.trading_at("XBSE", at("2027-01-06 10:00")).state == "session"
    # The day the user said nothing about is still closed.
    assert calendars.status("XBSE", at("2027-01-07 10:00")).state == "holiday"


def test_a_day_stocker_closes_is_not_known_past_the_calendars_end(
    calendars: CalendarService,
) -> None:
    # Only the calendar says which days are weekends, so past its end nothing is said.
    assert calendars.status("XBSE", at("2031-01-06 10:00")).unknown == "calendar_ended"


BUCHAREST_OF_THE_USERS = (
    '[XBSE]\nname = "Bucharest"\ncountry = "RO"\ntimezone = "Europe/Bucharest"\n'
    'currency = "RON"\ncalendar = "XBSE"\n'
)


def test_a_users_own_entry_for_bucharest_is_still_closed_on_6_january(tmp_path: Path) -> None:
    (tmp_path / "exchanges.toml").write_text(BUCHAREST_OF_THE_USERS, encoding="utf-8")
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XBSE", at("2027-01-06 10:00")).state == "holiday"
    assert calendars.status("XBSE", at("2027-01-07 10:00")).state == "holiday"


def test_a_users_own_entry_with_an_empty_table_of_closed_days_opens_them(
    tmp_path: Path,
) -> None:
    (tmp_path / "exchanges.toml").write_text(
        BUCHAREST_OF_THE_USERS + "[XBSE.closed_yearly]\n", encoding="utf-8"
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XBSE", at("2027-01-06 10:00")).state == "open"


def test_a_users_own_entry_for_the_exchange_closes_a_day_every_year(tmp_path: Path) -> None:
    (tmp_path / "exchanges.toml").write_text(
        '[XWAR]\nname = "Warsaw"\ncountry = "PL"\ntimezone = "Europe/Warsaw"\n'
        'currency = "PLN"\ncalendar = "XWAR"\n[XWAR.closed_yearly]\n"01-07" = 2027\n',
        encoding="utf-8",
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XWAR", at("2027-01-07 10:00")).state == "holiday"
    assert calendars.status("XWAR", at("2026-01-07 10:00")).state == "open"


# --- single days stocker itself closes, which an exchange announced after the library --------


def test_bangkok_is_closed_on_16_december_2026(calendars: CalendarService) -> None:
    # A Wednesday the SET made a special holiday, which the library has as a trading day.
    # Bangkok trades 10:00-16:30 by the library, which is 03:00-09:30 UTC.
    holiday = calendars.status("XBKK", at("2026-12-16 04:00"))
    assert (holiday.state, holiday.next_change) == ("holiday", at("2026-12-17 03:00"))
    assert calendars.is_open("XBKK", at("2026-12-16 04:00")) is False
    assert calendars.trading_at("XBKK", at("2026-12-16 04:00")).state == "outside"
    # The day before, after the close: the next open is Thursday's.
    tuesday = calendars.status("XBKK", at("2026-12-15 10:00"))
    assert (tuesday.state, tuesday.next_change) == ("closed", at("2026-12-17 03:00"))
    # The day after is an ordinary day.
    thursday = calendars.status("XBKK", at("2026-12-17 04:00"))
    assert (thursday.state, thursday.next_change) == ("open", at("2026-12-17 09:30"))
    assert calendars.trading_at("XBKK", at("2026-12-17 04:00")).state == "session"
    # Nobody else's day changed.
    assert calendars.status("XKLS", at("2026-12-16 04:00")).state == "open"


def test_bucharest_is_closed_on_24_and_31_december_2026(calendars: CalendarService) -> None:
    # Two Thursdays the BVB decided not to trade on. 10:00-17:45 there is 08:00-15:45 UTC.
    # Friday the 25th and Friday 1 January are holidays the library has.
    christmas_eve = calendars.status("XBSE", at("2026-12-24 10:00"))
    assert (christmas_eve.state, christmas_eve.next_change) == ("holiday", at("2026-12-28 08:00"))
    new_years_eve = calendars.status("XBSE", at("2026-12-31 10:00"))
    assert (new_years_eve.state, new_years_eve.next_change) == ("holiday", at("2027-01-04 08:00"))
    assert calendars.trading_at("XBSE", at("2026-12-24 10:00")).state == "outside"
    assert calendars.trading_at("XBSE", at("2026-12-31 10:00")).state == "outside"
    # The days around them trade: the 23rd, the 28th, and the 30th, the year's last.
    for day in ("2026-12-23", "2026-12-28", "2026-12-30"):
        assert calendars.status("XBSE", at(f"{day} 10:00")).state == "open", day
    assert calendars.status("XBSE", at("2027-01-04 10:00")).state == "open"
    # The last day it traded before Monday 4 January is the 30th.
    assert calendars.session_before("XBSE", date(2027, 1, 4)) == date(2026, 12, 30)


def test_the_users_hours_open_a_single_day_stocker_closes(tmp_path: Path) -> None:
    # 10:00-12:30 in Bangkok is 03:00-05:30 UTC.
    calendars = with_overrides(tmp_path, '[XBKK.hours]\n"2026-12-16" = "10:00-12:30"\n')
    opened = calendars.status("XBKK", at("2026-12-16 04:00"))
    assert (opened.state, opened.next_change) == ("open", at("2026-12-16 05:30"))
    assert calendars.trading_at("XBKK", at("2026-12-16 04:00")).state == "session"
    # Bucharest, which the user said nothing about, is still closed.
    assert calendars.status("XBSE", at("2026-12-24 10:00")).state == "holiday"


def test_a_single_day_stocker_closes_on_a_weekend_is_still_a_weekend(tmp_path: Path) -> None:
    # 19 December 2026 is a Saturday.
    (tmp_path / "exchanges.toml").write_text(
        BUCHAREST_OF_THE_USERS + 'closed = ["2026-12-19"]\n', encoding="utf-8"
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    saturday = calendars.status("XBSE", at("2026-12-19 10:00"))
    assert (saturday.state, saturday.next_change) == ("closed", at("2026-12-21 08:00"))
    # And the bundled Saturdays and Sundays around the days stocker closes are weekends.
    assert service().status("XBKK", at("2026-12-19 04:00")).state == "closed"
    assert service().status("XBSE", at("2026-12-26 10:00")).state == "closed"


def test_a_single_day_stocker_closes_is_not_known_past_the_calendars_end(
    tmp_path: Path,
) -> None:
    (tmp_path / "exchanges.toml").write_text(
        BUCHAREST_OF_THE_USERS + 'closed = ["2031-01-08"]\n', encoding="utf-8"
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XBSE", at("2031-01-08 10:00")).unknown == "calendar_ended"


def test_a_users_own_entry_for_bucharest_is_still_closed_on_24_december(tmp_path: Path) -> None:
    (tmp_path / "exchanges.toml").write_text(BUCHAREST_OF_THE_USERS, encoding="utf-8")
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XBSE", at("2026-12-24 10:00")).state == "holiday"
    assert calendars.status("XBSE", at("2026-12-31 10:00")).state == "holiday"


def test_a_users_own_entry_with_an_empty_list_of_closed_days_opens_them(tmp_path: Path) -> None:
    (tmp_path / "exchanges.toml").write_text(
        BUCHAREST_OF_THE_USERS + "closed = []\n", encoding="utf-8"
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XBSE", at("2026-12-24 10:00")).state == "open"
    assert calendars.status("XBSE", at("2026-12-31 10:00")).state == "open"
    # The days closed every year are another key, and stay closed.
    assert calendars.status("XBSE", at("2027-01-06 10:00")).state == "holiday"


def test_a_users_own_entry_for_the_exchange_closes_a_single_day(tmp_path: Path) -> None:
    (tmp_path / "exchanges.toml").write_text(
        '[XWAR]\nname = "Warsaw"\ncountry = "PL"\ntimezone = "Europe/Warsaw"\n'
        'currency = "PLN"\ncalendar = "XWAR"\nclosed = ["2026-12-16"]\n',
        encoding="utf-8",
    )
    calendars = CalendarService(load_exchange_table(tmp_path), tmp_path, CLOCK)
    assert calendars.status("XWAR", at("2026-12-16 10:00")).state == "holiday"
    assert calendars.status("XWAR", at("2026-12-17 10:00")).state == "open"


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


# --- was it trading when a price was made --------------------------------------------------

# Wednesday 4 March 2026, winter time in New York: it trades 14:30-21:00 UTC.
TRADING_CLOCK = FixedClock(datetime(2026, 3, 4, 12, 0, tzinfo=UTC))
NOW = TRADING_CLOCK.now()
SECOND = timedelta(seconds=1)


def utc(text: str) -> datetime:
    """``"2026-03-04 14:29:59"`` or ``"2026-03-04 14:30"`` as that moment in UTC."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def trading_service(data_dir: Path | None = None) -> CalendarService:
    return CalendarService(load_exchange_table(), data_dir, TRADING_CLOCK)


@pytest.fixture(scope="module")
def sessions() -> Iterator[CalendarService]:
    """One service whose clock stands at noon UTC on 4 March 2026, set before it is asked."""
    yield trading_service()


def tokyo_stretches(sessions: CalendarService) -> tuple[datetime, datetime, datetime, datetime]:
    """Tokyo's two stretches on 4 March 2026, as the service itself has them."""
    # Midnight in Tokyo on the 4th is 15:00 UTC on the 3rd.
    moment = utc("2026-03-03 15:00")
    changes = []
    for _ in range(4):
        change = sessions.status("XTKS", moment).next_change
        assert change is not None
        changes.append(change)
        moment = change
    opens, lunch, back, closes = changes
    assert sessions.status("XTKS", lunch).state == "break"
    assert closes < utc("2026-03-04 15:00")
    return opens, lunch, back, closes


@pytest.mark.parametrize(
    ("at_time", "state"),
    [
        ("14:29:59", "outside"),
        ("14:30:00", "session"),
        ("20:59:59", "session"),
        ("21:00:00", "session"),
        ("21:10:00", "session"),
        ("21:10:01", "outside"),
    ],
)
def test_a_moment_is_in_the_session_or_within_ten_minutes_of_its_close(
    sessions: CalendarService, at_time: str, state: str
) -> None:
    trading = sessions.trading_at("XNYS", utc(f"2026-03-04 {at_time}"))
    assert trading.state == state
    # The open is said only of a session.
    assert trading.opened_at == (utc("2026-03-04 14:30") if state == "session" else None)


def test_the_closing_grace_is_ten_minutes() -> None:
    assert timedelta(minutes=10) == CLOSING_GRACE


def test_the_open_is_when_the_days_first_stretch_began(sessions: CalendarService) -> None:
    assert sessions.trading_at("XNYS", utc("2026-03-04 15:00")) == Trading(
        state="session", opened_at=utc("2026-03-04 14:30")
    )


def test_after_a_lunch_break_the_open_is_still_the_mornings(sessions: CalendarService) -> None:
    opens, lunch, back, closes = tokyo_stretches(sessions)
    assert opens < lunch < back < closes
    for moment in (opens, lunch - SECOND, back, closes - SECOND, closes + CLOSING_GRACE):
        assert sessions.trading_at("XTKS", moment) == Trading("session", opens), moment
    assert sessions.trading_at("XTKS", opens - SECOND) == Trading("outside", None)


def test_more_than_ten_minutes_into_a_lunch_break_is_outside(sessions: CalendarService) -> None:
    opens, lunch, back, _ = tokyo_stretches(sessions)
    # The break is longer than the grace, or this would say nothing.
    assert back - lunch > CLOSING_GRACE + SECOND
    assert sessions.trading_at("XTKS", lunch + CLOSING_GRACE) == Trading("session", opens)
    assert sessions.trading_at("XTKS", lunch + CLOSING_GRACE + SECOND) == Trading("outside", None)
    assert sessions.trading_at("XTKS", back - SECOND) == Trading("outside", None)


def test_a_weekend_and_a_holiday_are_outside(sessions: CalendarService) -> None:
    outside = Trading(state="outside", opened_at=None)
    assert sessions.trading_at("XNYS", utc("2026-03-07 15:00")) == outside
    # Good Friday.
    assert sessions.status("XNYS", utc("2026-04-03 15:00")).state == "holiday"
    assert sessions.trading_at("XNYS", utc("2026-04-03 15:00")) == outside


def test_a_stretch_that_ended_the_day_before_is_not_looked_at(tmp_path: Path) -> None:
    # Hours that run to a minute before midnight: five minutes later it is the next day.
    (tmp_path / OVERRIDE_FILE).write_text(
        '[XLON]\nclosed = ["2026-03-05"]\n[XLON.hours]\n"2026-03-04" = "08:00-23:59"\n',
        encoding="utf-8",
    )
    calendars = trading_service(tmp_path)
    assert calendars.trading_at("XLON", utc("2026-03-04 23:59:30")).state == "session"
    assert calendars.trading_at("XLON", utc("2026-03-05 00:04")) == Trading("outside", None)


def test_an_exchange_with_no_calendar_has_unknown_trading(
    sessions: CalendarService, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = Trading(state="unknown", opened_at=None)
    # No calendar.
    assert sessions.status("XMUN", NOW).unknown == "no_calendar"
    assert sessions.trading_at("XMUN", utc("2026-03-04 15:00")) == unknown
    assert sessions.trading_at("XZZZ", utc("2026-03-04 15:00")) == unknown
    # The calendar has ended.
    assert sessions.status("XNYS", utc("2031-01-06 15:00")).unknown == "calendar_ended"
    assert sessions.trading_at("XNYS", utc("2031-01-06 15:00")) == unknown
    # The calendar failed.
    import exchange_calendars

    def get_calendar(name: str, **more: Any) -> Any:
        raise RuntimeError("made-up fault")

    monkeypatch.setattr(exchange_calendars, "get_calendar", get_calendar)
    failing = trading_service()
    assert failing.status("XLON", utc("2026-03-04 10:00")).unknown == "calendar_failed"
    assert failing.trading_at("XLON", utc("2026-03-04 10:00")) == unknown


def test_a_coin_and_a_stock_with_no_exchange_have_no_trading_to_ask_about(
    sessions: CalendarService,
) -> None:
    assert sessions.trading_of("crypto", "XNYS", NOW) is None
    # A fund is priced once a day, after the close: it is never asked about either.
    assert sessions.trading_of("fund", "XNYS", NOW) is None
    assert sessions.trading_of("share", None, NOW) is None
    assert sessions.trading_of("crypto", None, NOW) is None
    in_session = Trading("session", utc("2026-03-04 14:30"))
    assert sessions.trading_of("share", "XNYS", utc("2026-03-04 15:00")) == in_session
    assert sessions.trading_of("etf", "XNYS", utc("2026-03-04 15:00")) == in_session
    assert sessions.trading_of("share", "XMUN", NOW) == Trading("unknown", None)


def test_hours_the_user_gave_are_the_session(tmp_path: Path) -> None:
    # Munich has no calendar. 09:00-17:30 in Munich in March is 08:00-16:30 UTC.
    (tmp_path / OVERRIDE_FILE).write_text(
        '[XMUN]\nclosed = ["2026-03-05"]\n[XMUN.hours]\n"2026-03-04" = "09:00-17:30"\n'
        '[XNYS.hours]\n"2026-03-04" = "10:00-12:00"\n',
        encoding="utf-8",
    )
    calendars = trading_service(tmp_path)
    opened = utc("2026-03-04 08:00")
    assert calendars.trading_at("XMUN", utc("2026-03-04 07:59:59")) == Trading("outside", None)
    assert calendars.trading_at("XMUN", opened) == Trading("session", opened)
    assert calendars.trading_at("XMUN", utc("2026-03-04 16:40")) == Trading("session", opened)
    assert calendars.trading_at("XMUN", utc("2026-03-04 16:40:01")) == Trading("outside", None)
    # A day the user closed is outside, and a day nobody knows is unknown.
    assert calendars.trading_at("XMUN", utc("2026-03-05 10:00")) == Trading("outside", None)
    assert calendars.trading_at("XMUN", utc("2026-03-06 10:00")) == Trading("unknown", None)
    # The user's hours replace the calendar's: 10:00-12:00 in New York is 15:00-17:00 UTC.
    assert calendars.trading_at("XNYS", utc("2026-03-04 14:45")) == Trading("outside", None)
    assert calendars.trading_at("XNYS", utc("2026-03-04 17:10")) == Trading(
        "session", utc("2026-03-04 15:00")
    )
    assert calendars.trading_at("XNYS", utc("2026-03-04 20:00")) == Trading("outside", None)


def test_trading_raises_as_the_status_does(sessions: CalendarService) -> None:
    with pytest.raises(ValueError, match="zone"):
        sessions.trading_at("XNYS", datetime(2026, 3, 4, 15, 0))
    # The calendar starts 30 days before the clock's now.
    with pytest.raises(ValueError, match="XNYS"):
        sessions.trading_at("XNYS", utc("2026-01-05 15:00"))
    with pytest.raises(ValueError, match="XNYS"):
        sessions.trading_of("share", "XNYS", utc("2026-01-05 15:00"))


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
