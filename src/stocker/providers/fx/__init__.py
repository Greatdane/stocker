"""Providers of exchange rates, and what every one of them does the same way.

A provider answers for the pair it is asked about or says it cannot: none of them
turns a rate round or works one out by way of a third currency. A rate is the number
the source sent, read from its text, and carries the day the source says it is for.
"""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from stocker.domain.errors import SymbolNotSupported
from stocker.domain.minor_units import major_currency_or_none

# A source dates a rate by its own calendar, and its day may have begun before ours has
# in UTC. A rate dated further ahead of our clock than this is not believed: a date in
# the future would pass for a fresh rate for ever.
SOURCE_DAYS_AHEAD = timedelta(days=1)

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)


def refuse_unless_currencies(*codes: str) -> None:
    """Raise ``SymbolNotSupported`` unless each of ``codes`` is a currency in its major
    unit, written exactly. Nothing is asked of a source about anything else."""
    for code in codes:
        if major_currency_or_none(code) is None:
            raise SymbolNotSupported(f"{code!r} is not a currency a rate can be asked for")


def usable_rate(value: object) -> Decimal | None:
    """``value`` as an exchange rate, or None if it is not one that can be used.

    A rate is a number above zero and finite, as the shared HTTP client reads numbers:
    a ``Decimal``, or an ``int`` when the source wrote it whole. Anything else is
    refused, a float included: it would not be the number the source sent.
    """
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        return None
    rate = Decimal(value)
    return rate if rate.is_finite() and rate > 0 else None


def day_in(text: object) -> date | None:
    """The day a source wrote as ``YYYY-MM-DD``, or None if ``text`` is not one."""
    if not isinstance(text, str) or not _DAY.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def latest_believable_day(now: datetime, asked: date | None = None) -> date:
    """The latest day a rate fetched at ``now`` can be for.

    A rate for the day ``asked`` is for that day or an earlier one. A current rate is
    for today, give or take the source's own calendar.
    """
    ahead = now.astimezone(UTC).date() + SOURCE_DAYS_AHEAD
    return ahead if asked is None else min(asked, ahead)
