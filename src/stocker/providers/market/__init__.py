"""Market data providers, and the rule they share for what day it is at an exchange."""

from datetime import date, datetime, timedelta, timezone, tzinfo

# A time further ahead of our clock than this is not believed: clocks differ by
# seconds, not by more, and a time in the future would pass for a fresh price for ever.
MAX_AHEAD_OF_CLOCK = timedelta(minutes=5)

# The zone in which a calendar day begins last of all.
_LAST_ZONE = timezone(timedelta(hours=-12))


def today_at(zone: tzinfo, now: datetime) -> date:
    """The latest calendar day that can have begun at an exchange in ``zone``."""
    return (now + MAX_AHEAD_OF_CLOCK).astimezone(zone).date()


def earliest_today(now: datetime) -> date:
    """Today's date where it is earliest: the day that has begun at every exchange."""
    return now.astimezone(_LAST_ZONE).date()
