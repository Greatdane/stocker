"""The JSON API. For now: the in-app notifications, for a script or another app to read."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Request

from stocker.services.alert_dispatch import stock_link
from stocker.web import notifications_view


def api_access(request: Request) -> None:
    """Whether ``request`` may read the API. Today every request may.

    This is the one place that decides it: every route under ``/api/v1`` goes through
    it, by being on the router below. Plan 6 makes it ask for an access token when a
    password is set, and refuse (401) a request that carries none that is known.
    """


router = APIRouter(prefix="/api/v1", dependencies=[Depends(api_access)])

MAX_ENTRIES = 100


def _plain(value: Decimal | None) -> str | None:
    """``value`` as a string of digits, as stored, so that no client reads a price
    into a float. None stays None."""
    return None if value is None else format(value, "f")


@router.get("/notifications")
def notifications(request: Request, since: datetime | None = None) -> list[dict[str, Any]]:
    """The notifications written into the app after ``since``, the newest first, at
    most a hundred: the entries the bell lists, read by the same reader.

    ``since`` given without a zone is read as UTC. ``price`` and ``target`` are
    strings, in the major unit of ``currency`` as stored ("0.69" for 69p). ``price``
    is null for an entry that is not about a price. ``target`` is a price and nothing
    else: null for a move within a day, whose threshold is a percentage, and for a
    split's notice. ``symbol`` is the stock's ticker, as the pages show it; it,
    ``currency``, ``instrument_id`` and ``link`` are of the stock the entry is about
    and stay when its alert is deleted, and are null when it is about no stock that
    is known. ``alert_id`` is null for a split's notice and once the alert is
    deleted. ``link`` is the stock's page: a whole address when
    ``STOCKER_PUBLIC_URL`` is set, a path otherwise.

    Nothing here says where a notification was sent beside the app, or what was sent.
    """
    state = request.app.state
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    with state.session_factory() as session:
        entries = notifications_view.recent(session, since=since, limit=MAX_ENTRIES)
    public_url: str | None = state.settings.public_url
    return [
        {
            "id": entry.id,
            "sent_at": entry.sent_at.isoformat(),
            "cause": entry.cause,
            "title": entry.title,
            "body": entry.body,
            "price": _plain(entry.price),
            "target": _plain(entry.target),
            "currency": entry.currency,
            "symbol": entry.symbol,
            "instrument_id": entry.instrument_id,
            "alert_id": entry.alert_id,
            "link": stock_link(entry.instrument_id, public_url),
            "read": entry.read,
        }
        for entry in entries
    ]
