"""The JSON API. For now: the in-app notifications, for a script or another app to read.

With a password set it is read with an access token, made on the Settings page, or by
a browser that is signed in. With none it answers anyone who can reach stocker."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from stocker.i18n import _
from stocker.services.alert_dispatch import stock_link
from stocker.web import notifications_view
from stocker.web.access import OPEN, SESSION, TOKEN, how


def api_access(request: Request) -> None:
    """Refuse (401) a request that the gate did not let through.

    Who may read the API is the gate's to decide (``stocker.web.access``): with a
    password set, whoever shows an access token or is signed in; with none, anyone.
    It marks what it lets through, and this asks for the mark. So a request that
    reached a route here without passing the gate, by whatever mistake in how the
    application is put together, is refused, not served.

    Every route under ``/api/v1`` goes through this, by being on the router below.
    An application mounted under that address does not: the gate alone guards it.
    """
    if how(request) not in (OPEN, SESSION, TOKEN):
        raise HTTPException(
            status_code=401,
            detail=_(
                "This needs an access token. Send one in the Authorization header, "
                "after the word Bearer."
            ),
            headers={"WWW-Authenticate": "Bearer"},
        )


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
