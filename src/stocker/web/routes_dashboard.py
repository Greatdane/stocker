"""The dashboard, at ``/``: what the holdings come to, the pinned stocks, the alerts
closest to firing and those fired lately, the day's biggest moves on the watchlists,
and each portfolio.

Each section can be hidden in the settings, and one that is hidden is neither shown nor
worked out: no price is asked for it. The holdings are worked out once, and the totals
at the top and the "All portfolios" row at the foot are the same figures
(web/dashboard_view.py). The pinned stocks load themselves into the place kept for them.

While a market a stock shown trades on is open, the page asks for itself again every
``Settings.page_refresh_seconds``, and what comes back is the page's own part alone. The
place of the pinned stocks is kept as it is then, as they load themselves. Whether a
source is asked for a price again is still the quote service's to decide.
"""

import asyncio
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.i18n import format_number
from stocker.services import user_settings
from stocker.services.user_settings import DashboardSection
from stocker.services.watchlists import items_of, list_watchlists
from stocker.web.dashboard_view import (
    AlertNear,
    DashboardHoldings,
    FiredLine,
    MoverRow,
    alerts_near,
    credits_of,
    dashboard_holdings,
    fired_recently,
    movers,
)
from stocker.web.pages import data_of, is_htmx, locale_of, render, watchlist_url

router = APIRouter()

# The ``id`` of the page's own part, which asks for itself again.
PAGE_ID = "dashboard"
# The states of an exchange in which a price of it can still change today, or may.
_MAY_CHANGE = frozenset({"open", "break", "unknown"})


@dataclass(frozen=True)
class ListLink:
    """A watchlist, as the dashboard links to it: "Tech (12)"."""

    name: str
    url: str
    count: str


@dataclass(frozen=True)
class _Asked:
    """What the database says before anything is worked out."""

    display: str
    hidden: frozenset[DashboardSection]
    hide_sold: bool
    lists: tuple[ListLink, ...]


def _read(request: Request) -> _Asked:
    """For a worker thread: it reads the database."""
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        return _Asked(
            display=user_settings.display_currency(session),
            hidden=user_settings.hidden_sections(session),
            hide_sold=user_settings.hide_sold_line(session),
            lists=tuple(
                ListLink(
                    row.name,
                    watchlist_url(row.id),
                    format_number(Decimal(len(items_of(session, row.id))), locale),
                )
                for row in list_watchlists(session)
            ),
        )


def _fired(request: Request) -> list[FiredLine]:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return fired_recently(session, locale=locale_of(request))


def _may_change(data: DataLayer, instrument_ids: Collection[int]) -> bool:
    """Whether a price of any of ``instrument_ids`` can still change today: its exchange
    is open, or its hours are not known, or it is a coin, which trades at every hour.

    For a worker thread: it reads the database, and the first reading of a calendar
    takes seconds.
    """
    if not instrument_ids:
        return False
    with data.session_factory() as session:
        shown = list(session.scalars(select(Instrument).where(Instrument.id.in_(instrument_ids))))
    asked: set[str] = set()
    for instrument in shown:
        if instrument.kind == "crypto" or instrument.mic is None:
            return True
        if instrument.mic in asked:
            continue
        asked.add(instrument.mic)
        if data.calendars.status(instrument.mic).state in _MAY_CHANGE:
            return True
    return False


@router.get("/")
async def dashboard(request: Request) -> HTMLResponse:
    """The dashboard: each section the settings do not hide, in the design's order."""
    asked = await asyncio.to_thread(_read, request)
    data = data_of(request)
    locale = locale_of(request)
    hidden = asked.hidden
    holdings: DashboardHoldings | None = None
    if "totals" not in hidden or "portfolios" not in hidden:
        holdings = await dashboard_holdings(
            data,
            asked.display,
            show_sold=not asked.hide_sold,
            with_rows="portfolios" not in hidden,
            locale=locale,
        )
    near: list[AlertNear] = []
    alert_count = 0
    alerts_waiting = 0
    fired: list[FiredLine] = []
    if "alerts" not in hidden:
        near, alert_count, alerts_waiting = await alerts_near(
            data, held=None if holdings is None else holdings.held, locale=locale
        )
        fired = await asyncio.to_thread(_fired, request)
    moved: list[MoverRow] = []
    if "watchlists" not in hidden:
        moved = await movers(data, asked.display, locale=locale)

    shown_ids: set[int] = {row.instrument_id for row in near} | {row.instrument_id for row in moved}
    if holdings is not None:
        shown_ids |= holdings.held
    refresh: int | None = None
    if await asyncio.to_thread(_may_change, data, shown_ids):
        refresh = request.app.state.settings.page_refresh_seconds

    page: dict[str, Any] = {
        "section": "dashboard",
        "page_id": PAGE_ID,
        "hidden": hidden,
        "refresh": refresh,
        "totals": None if holdings is None else holdings.totals,
        "anything_held": holdings is not None and bool(holdings.summary.holdings),
        "rows": () if holdings is None else holdings.rows,
        "near": near,
        "alert_count": alert_count,
        "alerts_waiting": alerts_waiting,
        "alert_credits": credits_of(row.credit for row in near),
        "fired": fired,
        "movers": moved,
        "mover_credits": credits_of(getattr(row.price, "credit", None) for row in moved),
        "lists": asked.lists,
    }
    if is_htmx(request) and request.headers.get("HX-Target") == PAGE_ID:
        # The page asked for itself again: its own part alone.
        return render(request, "_dashboard.html", **page)
    return render(request, "dashboard.html", **page)
