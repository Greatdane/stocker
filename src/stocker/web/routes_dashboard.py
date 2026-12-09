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

The pinned stocks are a part of their own (``/dashboard/pins``), which asks for itself
again while one of their markets is open. A stock is pinned from the search
(``then=pin``) or from its own page, and moved or removed here, as each section is
shown or hidden: each a form answered from what was read back after one write, made
under the write lock on a worker thread. Removing a pin removes nothing else.
"""

import asyncio
import re
from collections.abc import Collection
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.i18n import _, format_number
from stocker.services import user_settings
from stocker.services.pins import (
    MAX_PINS,
    PinError,
    add_pin,
    move_pin,
    pinned_instrument_ids,
    remove_pin,
)
from stocker.services.user_settings import DashboardSection
from stocker.services.watchlists import items_of, list_watchlists
from stocker.web.dashboard_view import (
    SPARK_HEIGHT,
    SPARK_WIDTH,
    ClosestAlert,
    DashboardHoldings,
    FiredLine,
    MoverRow,
    alerts_near,
    credits_of,
    dashboard_holdings,
    fired_recently,
    movers,
    pin_cards,
)
from stocker.web.pages import (
    PathNumber,
    data_of,
    is_htmx,
    locale_of,
    render,
    see_other,
    stock_url,
    watchlist_url,
    writing,
)
from stocker.web.routes_search import Results

router = APIRouter()

# Where the first steps of a new stocker are (web/routes_setup.py).
SETUP_PATH = "/setup"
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
    # The pinned instruments, when their section is shown: their prices can move too.
    pinned: frozenset[int]


def _read(request: Request) -> _Asked:
    """For a worker thread: it reads the database."""
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        hidden = user_settings.hidden_sections(session)
        return _Asked(
            display=user_settings.display_currency(session),
            hidden=hidden,
            hide_sold=user_settings.hide_sold_line(session),
            lists=tuple(
                ListLink(
                    row.name,
                    watchlist_url(row.id),
                    format_number(Decimal(len(items_of(session, row.id))), locale),
                )
                for row in list_watchlists(session)
            ),
            pinned=frozenset() if "pins" in hidden else frozenset(pinned_instrument_ids(session)),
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


def _setup_wanted(request: Request) -> bool:
    """Whether this stocker is new. For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        # Asked by its name, where a test of another page can answer for it.
        return user_settings.setup_wanted(session)


@router.get("/")
async def dashboard(request: Request) -> Response:
    """The dashboard: each section the settings do not hide, in the design's order.

    A new stocker, with nothing in it that a person made or set, is sent to its first
    steps instead. Only from here: no other page sends anyone there.
    """
    if is_htmx(request) and request.headers.get("HX-Target") == PAGE_ID:
        # The page asked for itself again: its own part alone.
        return await _dashboard(request, part=True)
    if await asyncio.to_thread(_setup_wanted, request):
        return see_other(SETUP_PATH)
    return await _dashboard(request)


async def _dashboard(request: Request, *, part: bool = False) -> HTMLResponse:
    """The dashboard as it is stored now: the whole page, or its own part alone."""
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
    near: list[ClosestAlert] = []
    alert_count = 0
    alerts_waiting = 0
    alerts_resting = 0
    fired: list[FiredLine] = []
    if "alerts" not in hidden:
        near, alert_count, alerts_waiting, alerts_resting = await alerts_near(
            data, held=None if holdings is None else holdings.held, locale=locale
        )
        fired = await asyncio.to_thread(_fired, request)
    moved: list[MoverRow] = []
    if "watchlists" not in hidden:
        moved = await movers(data, asked.display, locale=locale)

    shown_ids: set[int] = {row.instrument_id for row in near} | {row.instrument_id for row in moved}
    shown_ids |= asked.pinned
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
        "alerts_resting": alerts_resting,
        "alert_credits": credits_of(row.credit for row in near),
        "fired": fired,
        "movers": moved,
        "mover_credits": credits_of(getattr(row.price, "credit", None) for row in moved),
        "lists": asked.lists,
        "sections": section_choices(),
    }
    return render(request, "_dashboard.html" if part else "dashboard.html", **page)


# --- what the dashboard shows: its sections, and the pinned stocks -------------------------

# The ``id`` of the pinned stocks' own part, and of the stock page's button that pins one.
PINS_ID = "pin-cards"
PIN_BUTTON_ID = "pin-button"
# The number of an instrument, as a form carries it.
_NUMBER = re.compile(r"[0-9]{1,18}", re.ASCII)
_Typed = Annotated[str, Form()]


@dataclass(frozen=True)
class SectionChoice:
    """One section of the dashboard, as "Edit dashboard" lists it."""

    name: DashboardSection
    label: str


def section_choices() -> tuple[SectionChoice, ...]:
    """The five sections in the dashboard's order, which cannot be changed."""
    return (
        SectionChoice("totals", _("What your holdings come to")),
        SectionChoice("pins", _("Pinned stocks")),
        SectionChoice("alerts", _("Alerts closest to firing")),
        SectionChoice("watchlists", _("Watchlists, biggest moves today")),
        SectionChoice("portfolios", _("Your portfolios")),
    )


def _display(request: Request) -> str:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return user_settings.display_currency(session)


async def _pins(request: Request, status_code: int = 200, problem: str | None = None) -> Response:
    """The pinned stocks' own part, read again: each card, and a card that pins another
    while there is room. ``problem`` is why a change was not made."""
    data = data_of(request)
    display = await asyncio.to_thread(_display, request)
    cards = await pin_cards(data, display, locale=locale_of(request))
    return render(
        request,
        "_pins.html",
        status_code,
        pins_id=PINS_ID,
        cards=cards,
        room=len(cards) < MAX_PINS,
        problem=problem,
        credits=credits_of(getattr(card.price, "credit", None) for card in cards),
        refresh=request.app.state.settings.page_refresh_seconds
        if any(card.moving for card in cards)
        else None,
        spark_width=SPARK_WIDTH,
        spark_height=SPARK_HEIGHT,
    )


@router.get("/dashboard/pins")
async def pins_part(request: Request) -> Response:
    """The pinned stocks: a part of the dashboard, which loads it, and which it asks
    for again while one of their markets is open."""
    return await _pins(request)


def _pin_button(
    request: Request,
    instrument_id: int,
    pinned: bool,
    problem: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return render(
        request,
        "_pin_button.html",
        status_code,
        instrument_id=instrument_id,
        pinned=pinned,
        pin_problem=problem,
    )


async def _changed(request: Request, instrument_id: int, *, pinned: bool) -> Response:
    """Answer a change to the pins that was made, read back after it: to the stock
    page's button, the button; to the dashboard, the pins' part; to a form sent with
    no scripts, by sending the browser back to where it was."""
    if is_htmx(request) and request.headers.get("HX-Target") == PIN_BUTTON_ID:
        return _pin_button(request, instrument_id, pinned)
    if is_htmx(request):
        return await _pins(request)
    return see_other("/")


def _add(request: Request, instrument_id: int) -> str | None:
    """For a worker thread: the one write that pins an instrument. Why it was not
    pinned, or None. A 404 for an instrument that is not stored."""
    with writing(request) as session:
        if session.get(Instrument, instrument_id) is None:
            raise HTTPException(status_code=404)
        try:
            add_pin(session, instrument_id)
        except PinError as error:
            return error.message
    return None


@router.post("/dashboard/pins")
async def pin_stock(request: Request, instrument_id: _Typed = "", back: _Typed = "") -> Response:
    """Pin a stored instrument to the dashboard, after those pinned already.

    One pinned already stays where it is. One more than ``MAX_PINS`` is refused with
    422 and the sentence saying why. ``back`` "stock" is sent from the stock's own
    page, which a form with no scripts goes back to.
    """
    if not _NUMBER.fullmatch(instrument_id):
        raise HTTPException(status_code=422)
    number = int(instrument_id)
    refused = await asyncio.to_thread(_add, request, number)
    to_button = is_htmx(request) and request.headers.get("HX-Target") == PIN_BUTTON_ID
    if refused is not None:
        if to_button:
            return _pin_button(request, number, False, refused, 422)
        if is_htmx(request):
            return await _pins(request, 422, refused)
        return render(request, "search.html", 422, results=Results(then="pin", message=refused))
    if back == "stock" and not is_htmx(request):
        return see_other(stock_url(number))
    return await _changed(request, number, pinned=True)


def _remove(request: Request, instrument_id: int) -> None:
    """For a worker thread: the one write that takes a pin away. A 404 for one that
    is not there."""
    with writing(request) as session:
        try:
            remove_pin(session, instrument_id)
        except PinError:
            raise HTTPException(status_code=404) from None


@router.delete("/dashboard/pins/{instrument_id}")
async def unpin_stock(request: Request, instrument_id: PathNumber) -> Response:
    """Take the pin away. The stock stays stored, with its trades, on its lists."""
    await asyncio.to_thread(_remove, request, instrument_id)
    return await _changed(request, instrument_id, pinned=False)


def _move(request: Request, instrument_id: int, by: Literal[-1, 1]) -> None:
    """For a worker thread: the one write that moves a pin one place. A 404 for one
    that is not there."""
    with writing(request) as session:
        try:
            move_pin(session, instrument_id, by)
        except PinError:
            raise HTTPException(status_code=404) from None


@router.post("/dashboard/pins/{instrument_id}/move")
async def move_stock(request: Request, instrument_id: PathNumber, by: _Typed = "") -> Response:
    """Move a pinned stock one place: earlier with ``by`` -1, later with 1."""
    if by not in ("-1", "1"):
        raise HTTPException(status_code=422)
    await asyncio.to_thread(_move, request, instrument_id, -1 if by == "-1" else 1)
    return await _changed(request, instrument_id, pinned=True)


def _show(request: Request, section: DashboardSection, shown: bool) -> None:
    """For a worker thread: the one write that shows or hides a section."""
    with writing(request) as session:
        user_settings.set_section_shown(session, section, shown)


@router.post("/dashboard/sections")
async def show_section(request: Request, section: _Typed = "", shown: _Typed = "") -> Response:
    """Show one section of the dashboard, or hide it: a ``shown`` that is sent shows it.

    Answered with the dashboard's own part, read again, or for a form sent with no
    scripts by sending the browser back to it. A section the dashboard does not have
    is a 422.
    """
    chosen = next((known for known in get_args(DashboardSection) if known == section), None)
    if chosen is None:
        raise HTTPException(status_code=422)
    await asyncio.to_thread(_show, request, chosen, bool(shown))
    if not is_htmx(request):
        return see_other("/")
    return await _dashboard(request, part=True)
