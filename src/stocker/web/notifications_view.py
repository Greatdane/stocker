"""The one reader of ``notification_log``: behind the bell, the log page and the API.

A firing, and a split's notice, leaves one row written into the app and one more for
each place it is sent (``alert_dispatch.enqueue``). ``recent`` reads the first kind,
as the bell and the API show them. ``log_rows`` reads every row, each with what came
of it, written out for the log page.

Nothing here shows what a webhook is sent or where anything goes. An error is shown
as it was stored, which is with the address already taken out of it
(``alert_dispatch.redact``).
"""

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

# The zone every time of the log is written in, and named in, as the bell's are.
LOG_ZONE = "UTC"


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


def _retry_time(at: datetime, now: datetime, locale: str) -> str:
    """When a send is tried again: the time of day, and the day too when it is not
    today's (in the log's zone), written as the row's own time is."""
    zone = ZoneInfo(LOG_ZONE)
    if at.astimezone(zone).date() == now.astimezone(zone).date():
        return format_time(at, locale, LOG_ZONE)
    return format_when(at, locale, LOG_ZONE)


def _outcome(row: NotificationLog, locale: str, now: datetime) -> tuple[str, bool]:
    """What came of ``row`` as it stands at ``now``, and whether that is a failure."""
    if row.channel == IN_APP_CHANNEL:
        return _("Shown"), False
    if row.delivered:
        return _("Delivered"), False
    if row.next_attempt_at is not None:
        if row.attempts == 0 or row.error is None:
            # Not tried yet, or being tried now with nothing known against it.
            return _("Waiting to be sent"), False
        return (
            _("Failed, trying again at {time}: {error}").format(
                time=_retry_time(row.next_attempt_at, now, locale), error=row.error
            ),
            True,
        )
    count = format_number(Decimal(row.attempts), locale)
    if row.error is None:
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
        ).format(count=count, error=row.error),
        True,
    )


def log_rows(session: Session, *, limit: int = 200, locale: str, now: datetime) -> list[LogRow]:
    """The newest ``limit`` rows of the log, of every channel, the newest first.

    ``now`` (timezone-aware) is the moment the page is read at: a new try on another
    day than this one is written with its day.
    """
    query = (
        select(NotificationLog, Instrument)
        .outerjoin(Instrument, Instrument.id == NotificationLog.instrument_id)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(limit)
    )
    rows: list[LogRow] = []
    for row, instrument in session.execute(query):
        outcome, failed = _outcome(row, locale, now)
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
                when=format_when(row.sent_at, locale, LOG_ZONE),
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
