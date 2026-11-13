"""The JSON API. For now: the in-app notifications, for a script or another app to read."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy import and_, select

from stocker.db.models import Alert, Instrument, InstrumentSymbol, NotificationLog
from stocker.services.alert_dispatch import IN_APP_CHANNEL

router = APIRouter(prefix="/api/v1")

MAX_ENTRIES = 100


@router.get("/notifications")
def notifications(request: Request, since: datetime | None = None) -> list[dict[str, Any]]:
    """The in-app entries sent after ``since``, newest first, at most a hundred.

    ``currency`` and ``symbol`` are null when the alert an entry belonged to
    has been deleted.
    """
    state = request.app.state
    query = (
        select(NotificationLog, Instrument.quote_currency, InstrumentSymbol.symbol)
        .outerjoin(Alert, Alert.id == NotificationLog.alert_id)
        .outerjoin(Instrument, Instrument.id == Alert.instrument_id)
        .outerjoin(
            InstrumentSymbol,
            and_(
                InstrumentSymbol.instrument_id == Instrument.id,
                InstrumentSymbol.provider == state.provider.id,
            ),
        )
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
                # A string, so that no client reads the price into a float.
                "price": format(entry.price, "f"),
                "currency": currency,
                "symbol": symbol,
                "read": entry.read_at is not None,
            }
            for entry, currency, symbol in session.execute(query)
        ]
