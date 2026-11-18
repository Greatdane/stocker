"""The JSON API. For now: the in-app notifications, for a script or another app to read."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import select

from stocker.db.models import Alert, Instrument, NotificationLog
from stocker.services.alert_dispatch import IN_APP_CHANNEL
from stocker.services.instruments import display_symbol

router = APIRouter(prefix="/api/v1")

MAX_ENTRIES = 100


@router.get("/notifications")
def notifications(request: Request, since: datetime | None = None) -> list[dict[str, Any]]:
    """The in-app entries sent after ``since``, newest first, at most a hundred.

    ``symbol`` is the instrument's ticker, as the pages show it. It and
    ``currency`` are null when the alert an entry belonged to has been deleted, or it
    never belonged to one. ``price`` is null for an entry that is not about a price.
    """
    state = request.app.state
    query = (
        select(NotificationLog, Instrument)
        .outerjoin(Alert, Alert.id == NotificationLog.alert_id)
        .outerjoin(Instrument, Instrument.id == Alert.instrument_id)
        .where(NotificationLog.channel == IN_APP_CHANNEL)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(MAX_ENTRIES)
    )
    if since is not None:
        # A time given without a zone is read as UTC.
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        query = query.where(NotificationLog.sent_at > since)
    with state.session_factory() as session:
        return [
            {
                "id": entry.id,
                "sent_at": entry.sent_at.isoformat(),
                "cause": entry.cause,
                "title": entry.title,
                "body": entry.body,
                # A string, so that no client reads the price into a float. Null for an
                # entry that is not about a price.
                "price": None if entry.price is None else format(entry.price, "f"),
                "currency": None if instrument is None else instrument.quote_currency,
                "symbol": None if instrument is None else display_symbol(instrument),
                "read": entry.read_at is not None,
            }
            for entry, instrument in session.execute(query)
        ]
