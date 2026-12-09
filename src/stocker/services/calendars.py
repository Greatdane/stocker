"""Whether an exchange is open: its calendar, and the days the user says otherwise.

The opening hours come from the ``exchange_calendars`` library, by the calendar
each exchange in the table names: holidays, half days, lunch breaks and the
exchange's own daylight saving are all in it. A day closes early when the library has
it as shortened and it ends before the close its day of the week usually has, so a
Friday in Tel Aviv, short every week, is an ordinary day. The library is heavy, so it is
imported only when the first calendar is wanted, and a calendar is read once, on
the first question about an exchange that uses it. That first answer can take a
second, so ``CalendarService.status`` is for a worker thread, not the event loop.

A file named ``calendars.toml`` in the data directory can close a day or give a
day its own hours, for when the library is wrong or has not caught up::

    [XLON]
    closed = ["2026-12-28"]

    [XLON.hours]
    "2026-12-24" = "08:00-12:30"

The exchange table can close a day of every year that the library has as a trading
day (``closed_yearly``): Bucharest on 6 and 7 January. It can close a single day the
same way (``closed``), for a closure an exchange announced after the library was
written: Bangkok on 16 December 2026. The user's own days come first, so hours the
user gives such a day open it.

Nothing here ever guesses. An exchange with no calendar, one whose calendar the
library cannot build, and a time after a calendar's last day all read as
``unknown``, with the reason.

Crypto trades on no exchange and never has a status: ``status_of`` is None for it.

``trading_at`` is the same knowledge asked another way, for a price rather than a
page: was the exchange in regular trading at the moment the price was made, or no
more than ``CLOSING_GRACE`` after a stretch of it ended.
"""

import logging
import re
import threading
import tomllib
import warnings
from collections import Counter
from collections.abc import Mapping, Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from stocker.clock import Clock
from stocker.domain.exchanges import Exchange, ExchangeTable
from stocker.domain.types import InstrumentKind

logger = logging.getLogger(__name__)

# The user's own days, in the data directory.
OVERRIDE_FILE = "calendars.toml"
# How far ahead the next change is looked for.
LOOK_AHEAD = timedelta(days=14)
# How long before the clock's now a calendar starts when it is read.
_LOOK_BACK = timedelta(days=30)
# How long after a stretch of trading ends a price still counts as that stretch's: the
# closing print, and the last delayed prices, are stamped a little after the bell.
CLOSING_GRACE = timedelta(minutes=10)

State = Literal["open", "break", "closed", "holiday", "unknown"]
Unknown = Literal["no_calendar", "calendar_failed", "calendar_ended"]

_ONE_DAY = timedelta(days=1)
_EVERY_WEEKDAY = frozenset(range(7))
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_HOURS = re.compile(r"(\d{2}:\d{2})-(\d{2}:\d{2})", re.ASCII)
_OVERRIDE_KEYS = frozenset({"closed", "hours"})

# A stretch of trading: from its first moment up to, and not including, its last. In UTC.
_Interval = tuple[datetime, datetime]


@dataclass(frozen=True)
class ExchangeStatus:
    mic: str
    state: State
    # Open or on its break, on a day that ends before the usual time.
    closes_early: bool
    # UTC: when the state next changes. None when unknown, or none is found in LOOK_AHEAD.
    next_change: datetime | None
    # Why, when the state is "unknown".
    unknown: Unknown | None


@dataclass(frozen=True)
class Trading:
    """Whether an exchange was in regular trading at a moment."""

    # "session": inside a stretch of regular trading, or no more than CLOSING_GRACE after
    # one ended. "outside": not. "unknown": the hours are not known (ExchangeStatus.unknown
    # is set).
    state: Literal["session", "outside", "unknown"]
    # UTC: when the first stretch of that day at the exchange began. None unless "session".
    opened_at: datetime | None


@dataclass(frozen=True)
class _Day:
    """One day at an exchange: none, one or two stretches of trading."""

    intervals: tuple[_Interval, ...]
    # It ends before the usual time for its day of the week, or its hours are the user's own.
    early: bool


@dataclass(frozen=True)
class _Calendar:
    """What was read from the library for one calendar. Nothing of the library's is kept."""

    # The days it covers, both included.
    first: date
    last: date
    # The days of the week it trades on, Monday being 0.
    weekdays: frozenset[int]
    # By the day at the exchange. A day it covers that is not here has no trading.
    sessions: Mapping[date, _Day]


@dataclass(frozen=True)
class _Override:
    """The user's own days for one exchange."""

    closed: frozenset[date]
    # The day's hours, in the exchange's own time.
    hours: Mapping[date, tuple[time, time]]


class _OverrideError(Exception):
    """The overrides file cannot be used. The message says what is wrong."""


class CalendarService:
    """Answers whether an exchange is open at a moment, and when that next changes.

    The user's overrides are read once, here. A calendar is read from the library the
    first time an exchange that uses it is asked about, starting 30 days before the
    clock's now, and kept: exchanges that share a calendar share the one reading, and
    one that cannot be read is not tried again.
    """

    def __init__(self, exchanges: ExchangeTable, data_dir: Path | None, clock: Clock) -> None:
        self._exchanges = exchanges
        self._clock = clock
        self._overrides = _read_overrides(data_dir, exchanges)
        # By the calendar's name. None is a calendar that could not be read.
        self._calendars: dict[str, _Calendar | None] = {}
        self._lock = threading.Lock()

    def status(self, mic: str, at: datetime | None = None) -> ExchangeStatus:
        """The state of the exchange ``mic`` at the moment ``at``, or now.

        Never raises for what it cannot know: that is the state ``unknown``. Raises
        ``ValueError`` for a moment with no time zone, and for one before the day the
        calendar was read from, which the running app never asks about.

        It reads no database, but the first call for a calendar takes about a second:
        call it from a worker thread.
        """
        known = self._known(mic, self._clock.now() if at is None else at)
        if isinstance(known, ExchangeStatus):
            return known
        state = _state(known.day, known.moment, known.today.weekday() in known.days.weekdays)
        return ExchangeStatus(
            mic=mic,
            state=state,
            closes_early=known.day.early and state in ("open", "break"),
            next_change=known.days.next_change(known.today, known.moment),
            unknown=None,
        )

    def trading_at(self, mic: str, at: datetime) -> Trading:
        """Whether the exchange ``mic`` was in regular trading at the moment ``at``.

        ``at`` is the moment a price was made, not now. It is a session price inside a
        stretch of trading, and for ``CLOSING_GRACE`` after the stretch ends, both ends
        included: the grace follows the morning's stretch before a lunch break as it
        follows the day's last. The day is ``at``'s day at the exchange, and only that
        day's stretches are looked at: one that ended on the day before is not. Hours
        the user gave for a day are that day's one stretch.

        Unknown hours are "unknown", never a guess. Raises as ``status`` does, and like
        it is for a worker thread.
        """
        known = self._known(mic, at)
        if isinstance(known, ExchangeStatus):
            return Trading(state="unknown", opened_at=None)
        intervals = known.day.intervals
        if any(opens <= known.moment <= closes + CLOSING_GRACE for opens, closes in intervals):
            return Trading(state="session", opened_at=intervals[0][0])
        return Trading(state="outside", opened_at=None)

    def trading_of(self, kind: InstrumentKind, mic: str | None, at: datetime) -> Trading | None:
        """``trading_at`` for the exchange an instrument trades on, or None if there is no asking.

        None for crypto, which trades on no exchange whatever ``mic`` it comes with; for
        a fund, which is priced once a day after its exchange has closed, so its price
        is never a session's; and for anything with no exchange.
        """
        if kind in ("crypto", "fund") or mic is None:
            return None
        return self.trading_at(mic, at)

    def session_before(self, mic: str, day: date) -> date | None:
        """The last day before ``day`` that the exchange ``mic`` traded on.

        None when that is not known: an exchange nobody knows, one with no calendar or
        one that could not be read, a day before the calendar was read from, and no
        trading day within ``LOOK_AHEAD`` before ``day``. Never raises. Like ``status``
        it is for a worker thread.
        """
        exchange = self._exchanges.get(mic)
        if exchange is None:
            return None
        days = _Days(exchange, self._calendar(exchange), self._overrides.get(mic))
        before = day - _ONE_DAY
        for _ in range(LOOK_AHEAD.days):
            known = days.on(before)
            if known is None:
                return None
            if known.intervals:
                return before
            before -= _ONE_DAY
        return None

    def _known(self, mic: str, at: datetime) -> "_Known | ExchangeStatus":
        """The day ``at`` falls on at the exchange ``mic``, or the unknown status if none is known.

        Raises ``ValueError`` as ``status`` says.
        """
        if at.utcoffset() is None:
            raise ValueError("the moment to give an exchange's status for needs a time zone")
        moment = at.astimezone(UTC)
        exchange = self._exchanges.get(mic)
        if exchange is None:
            return _unknown(mic, "no_calendar")
        calendar = self._calendar(exchange)
        days = _Days(exchange, calendar, self._overrides.get(mic))
        today = moment.astimezone(days.zone).date()
        day = days.on(today)
        if day is None:
            if calendar is not None:
                if today < calendar.first:
                    raise ValueError(
                        f"the calendar of {mic} was read from {calendar.first}, "
                        f"and cannot say what happened on {today}"
                    )
                return _unknown(mic, "calendar_ended")
            if exchange.calendar is None:
                return _unknown(mic, "no_calendar")
            return _unknown(mic, "calendar_failed")
        return _Known(moment=moment, today=today, days=days, day=day)

    def status_of(
        self, kind: InstrumentKind, mic: str | None, at: datetime | None = None
    ) -> ExchangeStatus | None:
        """The status of the exchange an instrument trades on, or None if it trades on none.

        Crypto never has an exchange status, whatever ``mic`` it comes with.
        """
        if kind == "crypto" or mic is None:
            return None
        return self.status(mic, at)

    def is_open(self, mic: str, at: datetime | None = None) -> bool | None:
        """True when the exchange is trading at ``at``, or now. None when that is not known."""
        state = self.status(mic, at).state
        return None if state == "unknown" else state == "open"

    def _calendar(self, exchange: Exchange) -> _Calendar | None:
        """The calendar ``exchange`` names, read on first use. None if it has or reads none."""
        name = exchange.calendar
        if name is None:
            return None
        # One reading at a time: no calendar is read twice, and the warnings that are
        # switched off while the library works are switched off by one thread only.
        with self._lock:
            if name not in self._calendars:
                self._calendars[name] = self._read(name)
            return self._calendars[name]

    def _read(self, name: str) -> _Calendar | None:
        start = (self._clock.now() - _LOOK_BACK).date()
        try:
            return _read_calendar(name, start)
        except Exception as error:
            # Only the class: the library's messages run to every date it choked on.
            logger.warning(
                "The calendar %s could not be read (%s): the opening hours of every "
                "exchange that follows it are unknown",
                name,
                type(error).__name__,
            )
            return None


class _Days:
    """The days of one exchange: the user's own where there are any, else the calendar's
    without the days the exchange table closes, every year or once."""

    def __init__(
        self, exchange: Exchange, calendar: _Calendar | None, override: _Override | None
    ) -> None:
        self.zone = ZoneInfo(exchange.timezone)
        self._exchange = exchange
        self._calendar = calendar
        self._override = override
        # With no calendar, the only closed days known are ones the user named: holidays.
        self.weekdays = _EVERY_WEEKDAY if calendar is None else calendar.weekdays

    def on(self, day: date) -> _Day | None:
        """The trading on ``day`` at the exchange. None when that is not known."""
        override = self._override
        if override is not None:
            if day in override.closed:
                return _Day(intervals=(), early=False)
            hours = override.hours.get(day)
            if hours is not None:
                opens, closes = (
                    datetime.combine(day, at, tzinfo=self.zone).astimezone(UTC) for at in hours
                )
                return _Day(intervals=((opens, closes),), early=True)
        calendar = self._calendar
        if calendar is None or not calendar.first <= day <= calendar.last:
            return None
        # A day the exchange table closes, every year or once, which the library has as a
        # trading day. Only where the calendar reaches: it is the calendar that knows a
        # weekend.
        if self._exchange.closed_on(day):
            return _Day(intervals=(), early=False)
        return calendar.sessions.get(day, _Day(intervals=(), early=False))

    def next_change(self, today: date, moment: datetime) -> datetime | None:
        """The first time after ``moment`` that trading starts or stops, within LOOK_AHEAD.

        None if there is none that soon, or a day that is not known comes first.
        """
        limit = moment + LOOK_AHEAD
        day = today
        # A day at an exchange can start a day ahead of the same day in UTC.
        for _ in range(LOOK_AHEAD.days + 2):
            known = self.on(day)
            if known is None:
                return None
            for interval in known.intervals:
                for change in interval:
                    if change > moment:
                        return change if change <= limit else None
            day += _ONE_DAY
        return None


@dataclass(frozen=True)
class _Known:
    """A moment on a day whose trading is known."""

    # In UTC.
    moment: datetime
    # The moment's day at the exchange.
    today: date
    days: _Days
    day: _Day


def _state(day: _Day, moment: datetime, trades_that_weekday: bool) -> State:
    intervals = day.intervals
    if any(opens <= moment < closes for opens, closes in intervals):
        return "open"
    if len(intervals) == 2 and intervals[0][1] <= moment < intervals[1][0]:
        return "break"
    if not intervals and trades_that_weekday:
        return "holiday"
    return "closed"


def _unknown(mic: str, why: Unknown) -> ExchangeStatus:
    return ExchangeStatus(
        mic=mic, state="unknown", closes_early=False, next_change=None, unknown=why
    )


def _read_calendar(name: str, start: date) -> _Calendar:
    """Read the calendar ``name`` from the library, from ``start`` to as far as it goes.

    Raises whatever the library raises. Its warnings stay inside: it warns about its
    own use of pandas on almost every calendar, and that is nothing the caller can act on.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # Imported here and nowhere else: it brings pandas with it, and takes a while.
        import exchange_calendars

        calendar = exchange_calendars.get_calendar(name, start=start.isoformat())
        schedule = calendar.schedule
        # The close of each day by the exchange's own clock, which is what stays the same
        # from winter to summer.
        local_closes = {
            session.date(): closes.tz_convert(calendar.tz).time()
            for session, closes in zip(schedule.index, schedule["close"], strict=True)
        }
        early = _early_days({session.date() for session in calendar.early_closes}, local_closes)
        rows = zip(
            schedule.index,
            schedule["open"],
            schedule["break_start"],
            schedule["break_end"],
            schedule["close"],
            schedule["break_start"].notna() & schedule["break_end"].notna(),
            strict=True,
        )
        sessions: dict[date, _Day] = {}
        for session, opens, break_start, break_end, closes, has_break in rows:
            intervals: tuple[_Interval, ...]
            if has_break:
                intervals = ((_utc(opens), _utc(break_start)), (_utc(break_end), _utc(closes)))
            else:
                intervals = ((_utc(opens), _utc(closes)),)
            day = session.date()
            sessions[day] = _Day(intervals=intervals, early=day in early)
        weekmask = str(calendar.weekmask)
        return _Calendar(
            first=start,
            last=calendar.last_session.date(),
            weekdays=frozenset(index for index, traded in enumerate(weekmask) if traded == "1"),
            sessions=sessions,
        )


def _early_days(shortened: Set[date], closes: Mapping[date, time]) -> frozenset[date]:
    """The days of ``shortened`` that end before the usual close of their day of the week.

    ``shortened`` is the days the library has as closing early, and ``closes`` is the
    close of every day by the exchange's own clock. The library measures every day
    against one close, so an exchange whose week has a short day of its own (Tel Aviv
    on a Friday, at 13:50 and not 17:15) has every such day as an early one. Here a day
    is early only if it also ends before the close that its day of the week usually has.
    No day the library does not have as shortened is ever early: hours that change with
    the season (Santiago) are no early close.
    """
    usual = _usual_closes(closes)
    return frozenset(day for day in shortened if closes[day] < usual[day.weekday()])


def _usual_closes(closes: Mapping[date, time]) -> dict[int, time]:
    """The close each day of the week has most often, Monday being 0: of two as often, the later."""
    counts: dict[int, Counter[time]] = {}
    for day, closes_at in closes.items():
        counts.setdefault(day.weekday(), Counter())[closes_at] += 1
    return {
        weekday: max(times, key=lambda at: (times[at], at)) for weekday, times in counts.items()
    }


def _utc(timestamp: Any) -> datetime:
    """A pandas timestamp as an ordinary ``datetime`` in UTC."""
    moment: datetime = timestamp.to_pydatetime()
    return moment.astimezone(UTC)


# --- the user's own days -----------------------------------------------------------------


def _read_overrides(data_dir: Path | None, exchanges: ExchangeTable) -> dict[str, _Override]:
    """The user's own days by MIC. A file that cannot be used is reported and left out whole."""
    if data_dir is None:
        return {}
    path = data_dir / OVERRIDE_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as error:
        _report_ignored(path, f"it cannot be read ({type(error).__name__})")
        return {}
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        _report_ignored(path, f"not valid TOML: {error}")
        return {}
    overrides: dict[str, _Override] = {}
    unknown: list[str] = []
    try:
        for mic, entry in document.items():
            if exchanges.get(mic) is None:
                unknown.append(mic)
            else:
                overrides[mic] = _override(mic, entry)
    except _OverrideError as error:
        _report_ignored(path, str(error))
        return {}
    for mic in unknown:
        logger.warning(
            "The calendar file %s has days for [%s], which is not an exchange stocker knows: "
            "they are ignored",
            path,
            mic,
        )
    return overrides


def _report_ignored(path: Path, reason: str) -> None:
    logger.error(
        "The calendar file %s is ignored, and only the built-in opening hours are used: %s",
        path,
        reason,
    )


def _override(mic: str, entry: Any) -> _Override:
    where = f"[{mic}]"
    if not isinstance(entry, dict):
        raise _OverrideError(f"{where} must be a table")
    not_known = sorted(set(entry) - _OVERRIDE_KEYS)
    if not_known:
        raise _OverrideError(f"{where} has a key that is not known: {not_known[0]!r}")
    closed = entry.get("closed", [])
    if not isinstance(closed, list):
        raise _OverrideError(f"{where} needs 'closed' as a list of dates")
    hours = entry.get("hours", {})
    if not isinstance(hours, dict):
        raise _OverrideError(f"{where} needs 'hours' as a table of dates and their hours")
    return _Override(
        closed=frozenset(_a_date(day, f"{where} closed") for day in closed),
        hours={
            _a_date(day, f"[{mic}.hours]"): _some_hours(value, f"[{mic}.hours] {day!r}")
            for day, value in hours.items()
        },
    )


def _a_date(value: Any, where: str) -> date:
    # TOML has dates of its own, and a date in quotation marks does as well.
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise _OverrideError(f"{where}: {value!r} is not a date (write it as 2026-12-24)")


def _some_hours(value: Any, where: str) -> tuple[time, time]:
    match = _HOURS.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise _OverrideError(f"{where}: {value!r} is not a day's hours (write them as 08:00-12:30)")
    try:
        opens, closes = time.fromisoformat(match[1]), time.fromisoformat(match[2])
    except ValueError as error:
        raise _OverrideError(f"{where}: {value!r} holds a time that is not one") from error
    if closes <= opens:
        raise _OverrideError(f"{where}: {value!r} must end after it starts")
    return opens, closes
