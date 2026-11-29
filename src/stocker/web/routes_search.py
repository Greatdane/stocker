"""Finding a stock by its name or ticker, and opening one that is not stored yet.

While somebody types, only the stored instruments are looked through: no source is
asked. A source is asked when the form is sent, once. What it finds that is not stored
is stored when it is opened, since a stock's history can only be kept for a stored one.

A search can be made for somewhere a pick is to go (``then``). For a watchlist or the
dashboard's pins, a pick changes what is stored: so a stored match is then a form and
not a link, and a hit is stored and put on the list, or pinned, in one transaction.
What is picked for a watchlist can carry a note, kept beside it on that list.
"""

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Instrument
from stocker.domain.errors import ProviderError, SymbolNotSupported
from stocker.domain.types import SearchHit, SymbolInfo
from stocker.i18n import _
from stocker.services.instruments import display_symbol, ensure_instrument, instrument_for_symbol
from stocker.services.pins import PinError, add_pin
from stocker.services.watchlists import WatchlistError, add_item
from stocker.web.chart_data import compare_url
from stocker.web.pages import (
    data_of,
    is_htmx,
    items_url,
    locale_of,
    render,
    see_other,
    watchlist_url,
    writing,
)
from stocker.web.routes_watchlists import MAX_NOTE_LENGTH, note_refusal
from stocker.web.stock_view import stock_url

router = APIRouter()

# A shorter text than this asks nobody, not even the database.
MIN_LENGTH = 2
# How many stored instruments are shown, and how many a source is asked for.
STORED_LIMIT = 8
SOURCE_LIMIT = 10
# Where a stored instrument is sent to be pinned to the dashboard.
PINS_URL = "/dashboard/pins"
# Longer than any source's symbol.
MAX_SYMBOL_LENGTH = 64
# Where to go once a hit is opened, when not to its page: the dashboard's pins
# (Task 17), a watchlist (Task 15), a comparison on another stock's chart (Task 10),
# the form that adds a trade in it, with a portfolio chosen first or none (Task 14b).
_THEN = re.compile(r"pin|watchlist:[0-9]{1,18}|compare:[0-9]{1,18}|trade(:[0-9]{1,9})?", re.ASCII)


@dataclass(frozen=True)
class Stored:
    """A match that is stored: a link to its page."""

    instrument_id: int
    url: str
    name: str
    ticker: str
    # Where picking it is sent, as a form with its ``instrument_id``, when picking it
    # changes something: a link must change nothing. None: ``url`` is followed.
    add_to: str | None = None


@dataclass(frozen=True)
class Hit:
    """What a source found that is not stored: a form that stores it and opens it."""

    provider: str
    symbol: str
    name: str
    exchange: str | None


@dataclass(frozen=True)
class Results:
    # What was searched for, and where a hit goes once it is opened ("" is its page).
    q: str = ""
    then: str = ""
    stored: tuple[Stored, ...] = ()
    hits: tuple[Hit, ...] = ()
    # Why there is less here than was hoped for.
    message: str | None = None
    # Only the stored instruments were looked through.
    local: bool = False
    # The longest note a pick for a watchlist can carry.
    max_note: int = MAX_NOTE_LENGTH

    @property
    def noted(self) -> bool:
        """Whether a pick is put on a watchlist, where a note can be kept beside it."""
        return _watchlist(self.then) is not None


def known_then(then: str) -> str:
    """``then`` if it names somewhere a hit can go once opened, else nothing."""
    return then if _THEN.fullmatch(then) else ""


def _compared_on(then: str) -> int | None:
    """The instrument whose chart a pick is to be laid over, when ``then`` names one."""
    kind, _colon, instrument_id = then.partition(":")
    return int(instrument_id) if kind == "compare" else None


def _watchlist(then: str) -> int | None:
    """The watchlist a pick is to be put on, when ``then`` names one."""
    kind, _colon, watchlist_id = then.partition(":")
    return int(watchlist_id) if kind == "watchlist" else None


def _after(then: str, instrument_id: int) -> str:
    """Where the browser goes for a stored instrument that was picked: the chart it was
    picked to be compared on, with it laid over, the form that adds a trade in it when
    it was picked for one, the watchlist it was put on, the dashboard when it was
    pinned, and otherwise its own page."""
    if then == "pin":
        return "/"
    on = _compared_on(then)
    if on is not None and on != instrument_id:
        return compare_url(on, instrument_id)
    kind, _colon, portfolio = then.partition(":")
    if kind == "trade":
        chosen = f"&portfolio={portfolio}" if portfolio else ""
        return f"/trades/new?instrument={instrument_id}{chosen}"
    watchlist_id = _watchlist(then)
    if watchlist_id is not None:
        return watchlist_url(watchlist_id)
    return stock_url(instrument_id)


def _stored(instrument: Instrument, then: str = "") -> Stored:
    watchlist_id = _watchlist(then)
    add_to = None if watchlist_id is None else items_url(watchlist_id)
    if then == "pin":
        add_to = PINS_URL
    return Stored(
        instrument_id=instrument.id,
        url=_after(then, instrument.id),
        name=instrument.name,
        ticker=display_symbol(instrument),
        add_to=add_to,
    )


def _stored_matches(
    session_factory: sessionmaker[Session], q: str, then: str = ""
) -> tuple[Stored, ...]:
    """The stored instruments whose name or ticker contains ``q``, whatever the case.

    A ``%`` or ``_`` in ``q`` stands for itself. In the order of their names.
    """
    with session_factory() as session:
        found = session.scalars(
            select(Instrument)
            .where(
                or_(
                    Instrument.name.icontains(q, autoescape=True),
                    Instrument.ticker.icontains(q, autoescape=True),
                )
            )
            .order_by(Instrument.name, Instrument.id)
            .limit(STORED_LIMIT)
        )
        return tuple(_stored(instrument, then) for instrument in found)


def _sorted_out(
    session_factory: sessionmaker[Session],
    stored: Sequence[Stored],
    found: Sequence[SearchHit],
    then: str = "",
) -> tuple[tuple[Stored, ...], tuple[Hit, ...]]:
    """``found`` set beside ``stored``: what a source found that is stored joins the
    stored matches, each once, and the rest are hits to open."""
    links = {match.instrument_id: match for match in stored}
    hits: list[Hit] = []
    with session_factory() as session:
        for hit in found:
            instrument = instrument_for_symbol(session, hit.source, hit.symbol)
            if instrument is None:
                hits.append(Hit(hit.source, hit.symbol, hit.name, hit.exchange_name))
            else:
                links.setdefault(instrument.id, _stored(instrument, then))
    return tuple(links.values()), tuple(hits)


def _page(request: Request, results: Results, status_code: int = 200) -> HTMLResponse:
    template = "_search_results.html" if is_htmx(request) else "search.html"
    return render(request, template, status_code, results=results)


@router.get("/search")
async def search(request: Request, q: str = "", then: str = "", local: str = "") -> HTMLResponse:
    """The stored instruments that match and, unless ``local``, what a source finds."""
    q = q.strip()
    then = known_then(then)
    if len(q) < MIN_LENGTH:
        return _page(request, Results(q=q, then=then))
    session_factory = request.app.state.session_factory
    stored = await asyncio.to_thread(_stored_matches, session_factory, q, then)
    if local:
        return _page(request, Results(q=q, then=then, stored=stored, local=True))
    try:
        found = await data_of(request).router.search(q, limit=SOURCE_LIMIT)
    except ProviderError:
        message = _("The search could not be made just now. Try again in a minute.")
        return _page(request, Results(q=q, then=then, stored=stored, message=message))
    stored, hits = await asyncio.to_thread(_sorted_out, session_factory, stored, found, then)
    nothing = None
    if not stored and not hits:
        nothing = _('Nothing found for "{q}". Try the ticker, or part of the name.').format(q=q)
    return _page(request, Results(q=q, then=then, stored=stored, hits=hits, message=nothing))


def _stored_id(session_factory: sessionmaker[Session], provider_id: str, symbol: str) -> int | None:
    with session_factory() as session:
        instrument = instrument_for_symbol(session, provider_id, symbol)
        return None if instrument is None else instrument.id


def _store(
    request: Request,
    info: SymbolInfo,
    provider_id: str,
    watchlist_id: int | None,
    *,
    pin: bool = False,
    note: str = "",
) -> int:
    """Store what was described, or find it stored, and put it on the watchlist when
    one is named, with ``note`` beside it, or pin it when ``pin``: in one transaction.
    For a worker thread.

    Raises ``WatchlistError`` for a watchlist that is not there, and ``PinError`` when
    no more can be pinned: nothing is then stored.
    """
    data = data_of(request)
    with writing(request) as session:
        # The one stored under another of the provider's symbols, or a new one.
        instrument = ensure_instrument(
            session, info, info.source or provider_id, data.exchanges, data.clock.now()
        )
        if watchlist_id is not None:
            add_item(session, watchlist_id, instrument.id, note, now=data.clock.now())
        if pin:
            add_pin(session, instrument.id)
        return instrument.id


def _pin(request: Request, instrument_id: int) -> None:
    """Pin a stored instrument: one pinned already stays where it is. For a worker
    thread. Raises ``PinError`` when no more can be pinned."""
    with writing(request) as session:
        add_pin(session, instrument_id)


def _watch(request: Request, watchlist_id: int, instrument_id: int, note: str) -> None:
    """Put a stored instrument on the watchlist, with ``note`` beside it: one already
    on it stays as it is, its note as well. For a worker thread. Raises
    ``WatchlistError`` for a watchlist that is not there."""
    with writing(request) as session:
        add_item(session, watchlist_id, instrument_id, note, now=data_of(request).clock.now())


@router.post("/stocks/open")
async def open_stock(
    request: Request,
    provider: Annotated[str, Form()] = "",
    symbol: Annotated[str, Form()] = "",
    then: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    """Store the instrument a source calls ``symbol``, if it is not stored, and go to it.

    Picked for a watchlist, it is put on that list too, with ``note`` beside it, and
    the list is where to go; a note that is too long is refused with 422 before
    anything is asked or stored. Picked for anything else, a note is not looked at.
    Picked to be pinned, it is pinned, and the dashboard is where to go; with no room
    for another pin it is refused with 422 and the sentence saying why.
    """
    data = data_of(request)
    symbol = symbol.strip()
    if (
        not symbol
        or len(symbol) > MAX_SYMBOL_LENGTH
        or not symbol.isprintable()
        or data.router.provider(provider) is None
    ):
        raise HTTPException(status_code=422)
    then = known_then(then)
    watchlist_id = _watchlist(then)
    if watchlist_id is None:
        note = ""
    too_long = note_refusal(note, locale_of(request))
    if too_long is not None:
        return _page(request, Results(q=symbol, then=then, message=too_long), 422)
    instrument_id = await asyncio.to_thread(
        _stored_id, request.app.state.session_factory, provider, symbol
    )
    if instrument_id is not None and watchlist_id is not None:
        try:
            await asyncio.to_thread(_watch, request, watchlist_id, instrument_id, note)
        except WatchlistError as error:
            return _page(request, Results(q=symbol, message=error.message), 404)
    if instrument_id is not None and then == "pin":
        try:
            await asyncio.to_thread(_pin, request, instrument_id)
        except PinError as error:
            return _page(request, Results(q=symbol, then=then, message=error.message), 422)
    if instrument_id is None:
        # Asked first, then written in one go: nothing is awaited while the lock is held.
        try:
            info = await data.router.describe(symbol, provider_id=provider)
        except SymbolNotSupported:
            unknown = _("{source} does not know the symbol {symbol}.").format(
                source=data.router.display_name(provider), symbol=symbol
            )
            return _page(request, Results(q=symbol, then=then, message=unknown), 404)
        except ProviderError:
            later = _("It could not be opened just now. Try again in a minute.")
            return _page(request, Results(q=symbol, then=then, message=later), 503)
        try:
            instrument_id = await asyncio.to_thread(
                _store, request, info, provider, watchlist_id, pin=then == "pin", note=note
            )
        except WatchlistError as error:
            # The list is gone: nothing was stored, and nothing is left to pick for.
            return _page(request, Results(q=symbol, message=error.message), 404)
        except PinError as error:
            # No room for another pin: nothing was stored.
            return _page(request, Results(q=symbol, then=then, message=error.message), 422)
    return see_other(_after(then, instrument_id))
