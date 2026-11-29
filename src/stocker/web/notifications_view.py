"""The one reader of ``notification_log``: behind the bell, the log page and the API.

A firing, and a split's notice, leaves one row written into the app and one more for
each place it is sent (``alert_dispatch.enqueue``). ``recent`` reads the first kind,
as the bell and the API show them. ``log_rows`` reads every row, each with what came
of it, written out for the log page.

Nothing here shows what a webhook is sent or where anything goes. An error was stored
with the address already taken out of it (``alert_dispatch.redact``), and is shown in
words (``error_in_words``): what is stored is not changed by being shown.

The log's times are written in the zone it is given, which is the one of Settings.
``recent`` gives moments, not text: the bell writes them in that zone, the API in UTC.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stocker.db.models import Instrument, NotificationLog
from stocker.i18n import _, format_number, format_price, format_time, format_when, ngettext
from stocker.services.alert_dispatch import IN_APP_CHANNEL
from stocker.services.instruments import display_symbol
from stocker.web.pages import stock_url

# A stored error that begins with the class of what went wrong: the class alone, or
# the class, a colon and what the error said (``outbox._error_text``). Anything else
# stored is a whole sentence already.
_CLASS_FORM = re.compile(r"(?P<name>[A-Za-z_][\w.]*)(?:: ?(?P<said>.*))?", re.DOTALL)
# What a notifier ends its own sentence with when it names the class of what stopped
# it: "The webhook could not be reached (ConnectError)."
_CLASS_AT_END = re.compile(r"\s*\((?P<name>[A-Za-z_][\w.]*)\)(?P<stop>\.?)$")
# The classes of a connection that could not be made.
_NOT_CONNECTED = frozenset({"ConnectError", "ConnectionError", "ConnectionRefusedError"})


@dataclass(frozen=True)
class Entry:
    """One in-app notification, as the bell, the log and the API read it."""

    id: int
    sent_at: datetime
    cause: str
    title: str
    body: str
    # None for a notice that is not about a price.
    price: Decimal | None
    # None for a move within a day and for a notice that is not a firing.
    target: Decimal | None
    # These three are of the stock it is about, and outlive its alert. None when the
    # stock is not known or is deleted.
    currency: str | None
    symbol: str | None
    instrument_id: int | None
    # None for a split's notice, and once the alert is deleted.
    alert_id: int | None
    read: bool


def recent(session: Session, *, since: datetime | None = None, limit: int) -> list[Entry]:
    """The newest ``limit`` notifications written into the app, the newest first.

    With ``since`` (timezone-aware), only those later than it. Of two at one moment
    the one written later comes first. The stock is the one the row itself names
    (``notification_log.instrument_id``), so an entry keeps its symbol and currency
    when its alert is deleted.
    """
    query = (
        select(NotificationLog, Instrument)
        .outerjoin(Instrument, Instrument.id == NotificationLog.instrument_id)
        .where(NotificationLog.channel == IN_APP_CHANNEL)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(limit)
    )
    if since is not None:
        query = query.where(NotificationLog.sent_at > since)
    return [
        Entry(
            id=row.id,
            sent_at=row.sent_at,
            cause=row.cause,
            title=row.title,
            body=row.body,
            price=row.price,
            target=row.target,
            currency=None if instrument is None else instrument.quote_currency,
            symbol=None if instrument is None else display_symbol(instrument),
            instrument_id=None if instrument is None else instrument.id,
            alert_id=row.alert_id,
            read=row.read_at is not None,
        )
        for row, instrument in session.execute(query)
    ]


def unread_count(session: Session) -> int:
    """How many notifications written into the app have not been marked as read."""
    return (
        session.scalar(
            select(func.count())
            .select_from(NotificationLog)
            .where(NotificationLog.channel == IN_APP_CHANNEL, NotificationLog.read_at.is_(None))
        )
        or 0
    )


@dataclass(frozen=True)
class LogRow:
    """One row of the log as its page shows it: everything already written out."""

    id: int
    # When the notification was made, naming its zone.
    when: str
    # Why, in words.
    cause: str
    # The price at the time. None for a notice that is not about a price, and for one
    # whose stock is not known any more: what the price was in is then not known.
    price: str | None
    # Where it went: "In the app", or the name of the place as it was saved.
    channel: str
    # What came of it, a whole sentence.
    outcome: str
    # The page of the stock it is about. None when there is none.
    url: str | None
    # What the notification said first.
    title: str
    # It has not arrived, and a try at sending it has failed or been given up.
    failed: bool


def cause_in_words(cause: str) -> str:
    """Why a notification was made, as a column of a page says it."""
    if cause == "target_reached":
        return _("Target reached")
    if cause == "opened_past":
        return _("Opened past the target")
    if cause == "moved_in_a_day":
        return _("Moved in a day")
    if cause == "split_applied":
        return _("Split applied")
    return _("Notification")


def _by_class(name: str) -> str | None:
    """What an error of the class ``name`` is, in words, where its class says it."""
    last = name.rpartition(".")[2]
    if last.endswith(("TimeoutError", "Timeout")):
        return _("It did not answer in time.")
    if last in _NOT_CONNECTED:
        return _("It could not be reached.")
    if last == "SecretError":
        return _("Its saved address could not be read. Check STOCKER_SECRET_KEY.")
    return None


def error_in_words(stored: str | None) -> str | None:
    """Why a send failed, as a sentence: never the class of an error. None for None.

    ``outbox`` stores three forms. A whole sentence (the place is gone, or switched
    off) is shown as it is. The class of an error alone, and the class with what the
    error said after a colon, are told by their shape: a name with no space in it.
    Of those, a class that says what happened has its sentence here; of any other,
    what the error said is shown without its class, or that it could not be sent when
    it said nothing. Where what it said ends with a class in brackets, or is the
    Apprise notifier's sentence naming one, that class is read the same way and is
    not shown.
    """
    if stored is None:
        return None
    found = _CLASS_FORM.fullmatch(stored)
    if found is None:
        return stored
    known = _by_class(found["name"])
    if known is not None:
        return known
    said = (found["said"] or "").strip()
    inner = _CLASS_AT_END.search(said)
    if inner is not None:
        known = _by_class(inner["name"])
        if known is not None:
            return known
        said = said[: inner.start()].rstrip() + inner["stop"]
    named = _apprise_class(said)
    if named is not None:
        # The sentence is all about the class, which is not shown: of a class that
        # says nothing here, what is left to say is that the message did not go.
        return _by_class(named) or _("Apprise could not deliver the message.")
    return said or _("It could not be sent.")


def _apprise_class(said: str) -> str | None:
    """The class ``said`` names when it is the Apprise notifier's sentence about what
    stopped it ("Apprise failed with ConnectError."). None for any other text.

    The sentence is told by its words around the class, as this locale writes them:
    it was stored translated (``apprise_notifier``).
    """
    before, _marker, after = _("Apprise failed with {error}.").partition("{error}")
    found = re.fullmatch(re.escape(before) + r"(?P<name>[A-Za-z_][\w.]*)" + re.escape(after), said)
    return None if found is None else found["name"]


def _retry_time(at: datetime, now: datetime, locale: str, zone: str) -> str:
    """When a send is tried again: the time of day, and the day too when it is not
    today's in ``zone``, written as the row's own time is."""
    there = ZoneInfo(zone)
    if at.astimezone(there).date() == now.astimezone(there).date():
        return format_time(at, locale, zone)
    return format_when(at, locale, zone)


def _outcome(row: NotificationLog, locale: str, now: datetime, zone: str) -> tuple[str, bool]:
    """What came of ``row`` as it stands at ``now``, and whether that is a failure."""
    error = error_in_words(row.error)
    if row.channel == IN_APP_CHANNEL:
        return _("Shown"), False
    if row.delivered:
        return _("Delivered"), False
    if row.next_attempt_at is not None:
        if row.attempts == 0 or error is None:
            # Not tried yet, or being tried now with nothing known against it.
            return _("Waiting to be sent"), False
        return (
            _("Failed, trying again at {time}: {error}").format(
                time=_retry_time(row.next_attempt_at, now, locale, zone), error=error
            ),
            True,
        )
    count = format_number(Decimal(row.attempts), locale)
    if error is None:
        return (
            ngettext(
                "Not delivered after {count} try.",
                "Not delivered after {count} tries.",
                row.attempts,
            ).format(count=count),
            True,
        )
    return (
        ngettext(
            "Not delivered after {count} try: {error}",
            "Not delivered after {count} tries: {error}",
            row.attempts,
        ).format(count=count, error=error),
        True,
    )


def log_rows(
    session: Session, *, limit: int = 200, locale: str, now: datetime, zone: str
) -> list[LogRow]:
    """The newest ``limit`` rows of the log, of every channel, the newest first.

    Every time is written in ``zone``, a time zone's name, and names it. ``now``
    (timezone-aware) is the moment the page is read at: a new try on another day than
    this one, as ``zone`` has its days, is written with its day.
    """
    query = (
        select(NotificationLog, Instrument)
        .outerjoin(Instrument, Instrument.id == NotificationLog.instrument_id)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(limit)
    )
    rows: list[LogRow] = []
    for row, instrument in session.execute(query):
        outcome, failed = _outcome(row, locale, now, zone)
        price = None
        if row.price is not None and instrument is not None:
            price = format_price(
                row.price,
                instrument.quote_currency,
                locale,
                unit_scale=instrument.quote_unit_scale,
            )
        rows.append(
            LogRow(
                id=row.id,
                when=format_when(row.sent_at, locale, zone),
                cause=cause_in_words(row.cause),
                price=price,
                channel=_("In the app") if row.channel == IN_APP_CHANNEL else row.channel,
                outcome=outcome,
                url=None if instrument is None else stock_url(instrument.id),
                title=row.title,
                failed=failed,
            )
        )
    return rows


def log_size(session: Session) -> int:
    """How many rows the log has, of every channel."""
    return session.scalar(select(func.count()).select_from(NotificationLog)) or 0
