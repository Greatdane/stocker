"""The Holdings page: which portfolio, what its holdings come to, a row for each, and how
what is held is spread over markets or currencies.

The holdings are worked out once for a page, and the totals, the rows and the allocation
all read that one answer: a row's price is the price its value was worked out from.

While a market one of the stocks trades on is open, the table asks for itself again
every ``Settings.page_refresh_seconds``. What comes back is the table, and with it the
totals and the allocation, each for its own place, since they are of the same prices.
Whether a source is asked for a price again is still the quote service's to decide.

Which portfolio is shown and what the allocation is by are the address's to say, so
that each is a link. Whether the gain in the currency paid has a column is a setting:
a form changes it here, and the page is then read again from what was stored.

The portfolios are kept here too: one is added, renamed, given a note or another way of
working out cost, and deleted. Each is a form that is sent and answered, and nothing on
the page changes before the server has said what it did. What was done is answered with
the page, read again from the database: to a form HTMX sent, the page's own part, for
the place of the old one (the form asked for its own line, and the answer says where it
goes instead); to any other, by sending the browser back to the page. What is refused
is answered with 422 and the line or the form it came from, the sentence saying why
beside the field. Each write is one transaction on a worker thread, made before any
figure is asked for.
"""

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from stocker.after_trade import all_alerts_follow
from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Portfolio
from stocker.domain.gains import Gain
from stocker.i18n import _, format_number
from stocker.services import user_settings
from stocker.services.corporate_actions import exchange_day
from stocker.services.holdings import Summary
from stocker.services.portfolios import (
    PortfolioError,
    create_portfolio,
    delete_portfolio,
    known_method,
    list_portfolios,
    method_name,
    rename_portfolio,
    set_cost_method,
)
from stocker.web import holdings_view
from stocker.web.holdings_view import By, HoldingRow, Names
from stocker.web.pages import (
    PathNumber,
    QueryNumber,
    data_of,
    is_htmx,
    locale_of,
    render,
    see_other,
    writing,
)
from stocker.web.stock_view import TradesAt, trade_rows

router = APIRouter()

# The ``id`` of the table's part of the page, which asks for itself again.
TABLE_ID = "holdings-table"
# What HTMX takes to mean that a part that asks for itself again is to stop.
_STOP_ASKING = 286
# The ``id`` of all of the page that depends on the portfolios: what a change to one
# is answered with.
PAGE_ID = "holdings-page"
# The longest note a portfolio can carry.
MAX_NOTE_LENGTH = 200
# What the allocation is by when the address does not say.
DEFAULT_BY: By = "market"
# The states of an exchange in which a price of it can still change today, or may.
_MAY_CHANGE = frozenset({"open", "break", "unknown"})
# The number of a portfolio, as a form carries the one its page shows.
_NUMBER = re.compile(r"[0-9]{1,9}")
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]


@dataclass(frozen=True)
class PortfolioForm:
    """The form that adds a portfolio: what was typed, and what was wrong with it."""

    name: str = ""
    cost_method: str = "fifo"
    note: str = ""
    # The sentence beside each field that was refused, by the field's name.
    errors: Mapping[str, str] = field(default_factory=dict)
    unfolded: bool = False


@dataclass(frozen=True)
class PortfolioLine:
    """One portfolio as its line shows it, and what its forms were last answered with."""

    id: int
    name: str
    note: str
    cost_method: str
    # What its way of working out cost is called.
    method: str
    # What the form that renames it shows: what is stored, or what was typed and refused.
    typed_name: str
    typed_note: str
    # The sentence beside each field that was refused, by the field's name.
    errors: Mapping[str, str] = field(default_factory=dict)
    # The question asked before its way of working out cost is changed to ``ask_method``.
    ask: str = ""
    ask_method: str = ""
    # Why it was not deleted: it has trades or dividend entries, and how many.
    refusal: str = ""


def _line(portfolio: Portfolio) -> PortfolioLine:
    return PortfolioLine(
        id=portfolio.id,
        name=portfolio.name,
        note=portfolio.note,
        cost_method=portfolio.cost_method,
        method=method_name(portfolio.cost_method),
        typed_name=portfolio.name,
        typed_note=portfolio.note,
    )


@dataclass(frozen=True)
class _Asked:
    """What the database says before anything is worked out."""

    # Every portfolio, in the order portfolios are shown.
    lines: tuple[PortfolioLine, ...]
    display: str
    show_paid: bool
    hide_sold: bool

    @property
    def portfolios(self) -> tuple[tuple[int, str], ...]:
        """Every portfolio's id and name."""
        return tuple((line.id, line.name) for line in self.lines)


def _read(request: Request) -> _Asked:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return _Asked(
            lines=tuple(_line(row) for row in list_portfolios(session)),
            display=user_settings.display_currency(session),
            show_paid=user_settings.show_paid_gain(session),
            hide_sold=user_settings.hide_sold_line(session),
        )


def _names(request: Request, summary: Summary) -> Names:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return holdings_view.load_names(session, summary)


def _may_change(data: DataLayer, summary: Summary, names: Names) -> bool:
    """Whether a price of something held can still change today: its exchange is open,
    or its hours are not known, or it is a coin, which trades at every hour.

    For a worker thread: the first reading of a calendar takes seconds.
    """
    asked: set[str] = set()
    for holding in summary.holdings:
        if not holding.quantity > 0:
            continue
        instrument = names.instruments[holding.instrument_id]
        if instrument.kind == "crypto" or instrument.mic is None:
            return True
        if instrument.mic in asked:
            continue
        asked.add(instrument.mic)
        if data.calendars.status(instrument.mic).state in _MAY_CHANGE:
            return True
    return False


def address(portfolio: int | None, by: By) -> str:
    """Where the page of ``portfolio`` (None: all of them) is, with its allocation ``by``."""
    asked: dict[str, str] = {}
    if portfolio is not None:
        asked["portfolio"] = str(portfolio)
    if by != DEFAULT_BY:
        asked["by"] = by
    return f"/holdings?{urlencode(asked)}" if asked else "/holdings"


@router.get("/holdings")
async def holdings_page(
    request: Request, portfolio: QueryNumber | None = None, by: By = DEFAULT_BY
) -> HTMLResponse:
    """The holdings of one portfolio, or of all. A 404 for a portfolio that is not there."""
    return await _page(request, portfolio, by, strict=True)


async def _page(
    request: Request,
    portfolio: int | None,
    by: By,
    *,
    strict: bool = False,
    part: bool = False,
    status_code: int = 200,
    form: PortfolioForm | None = None,
    line: PortfolioLine | None = None,
    missing: str | None = None,
    folded: bool = False,
    said: tuple[str, ...] = (),
) -> HTMLResponse:
    """The page of ``portfolio`` (None: all of them), read from the database now.

    A portfolio that is not there is a 404 when ``strict``, and otherwise the page of
    all of them: a page that was on a portfolio since deleted has nothing else to
    show. ``part`` is the page's own part alone, for HTMX to put in the place of the
    old one.

    ``form`` is the form that adds a portfolio as it was refused, ``line`` one
    portfolio's line as its form was answered, and ``missing`` the sentence for a
    portfolio that was no longer there to change. With any of them, and on the part a
    change is answered with, the portfolios are shown unfolded, unless ``folded``:
    a change to a trade is none to them. ``said`` is what such a change has to say
    for itself, above the holdings.
    """
    asked = await asyncio.to_thread(_read, request)
    if portfolio is not None and portfolio not in dict(asked.portfolios):
        if strict:
            raise HTTPException(status_code=404)
        portfolio = None
    data = data_of(request)
    locale = locale_of(request)
    template = "_holdings_page.html" if part else "holdings.html"
    shown: dict[str, Any] = {
        "section": "holdings",
        "portfolios": asked.portfolios,
        "portfolio_id": portfolio,
        "by": by,
        "show_paid": asked.show_paid,
        "address": address,
        "lines": tuple(
            line if line is not None and line.id == stored.id else stored for stored in asked.lines
        ),
        # With no portfolio yet, the form that adds one is the page's whole point.
        "form": form or PortfolioForm(unfolded=not asked.lines),
        "missing": missing,
        "said": said,
        "managing": (part and not folded)
        or not asked.lines
        or form is not None
        or line is not None
        or missing is not None,
    }
    if not asked.portfolios:
        return render(request, template, status_code, **shown, empty=_("Add a portfolio to begin."))
    paid: dict[tuple[int, int], Gain | str] = {}
    try:
        summary = await data.holdings.summary(asked.display, portfolio)
        if asked.show_paid:
            paid = await holdings_view.paid_gains(data, summary, portfolio)
    except PortfolioError:
        # Deleted since the list of them was read.
        raise HTTPException(status_code=404) from None
    received = summary.dividends
    if not summary.holdings and received.amount.is_zero() and not received.left_out:
        return render(request, template, status_code, **shown, empty=_("There are no trades yet."))
    names = await asyncio.to_thread(_names, request, summary)
    rows = holdings_view.rows(
        summary,
        names,
        holdings_view.price_views_of(summary, names, data=data, locale=locale),
        paid,
        show_sold=not asked.hide_sold,
        locale=locale,
    )
    refresh: int | None = None
    if await asyncio.to_thread(_may_change, data, summary, names):
        refresh = request.app.state.settings.page_refresh_seconds
    figures: dict[str, Any] = {
        **shown,
        "totals": holdings_view.totals(
            summary,
            names,
            show_sold=not asked.hide_sold,
            credit_of=data.quotes.price_credit,
            locale=locale,
        ),
        "held": [row for row in rows if row.held],
        "gone": [row for row in rows if not row.held],
        "segments": holdings_view.allocation(summary, names, by, data.exchanges, locale=locale),
        "refresh": refresh,
    }
    figures["layout"] = _layout(figures["held"], figures["gone"], asked.show_paid)
    # In the address, not in hx-vals, which every request from inside the table (a
    # trade form among them) would carry too.
    page = address(portfolio, by)
    figures["refresh_address"] = (
        f"{page}{'&' if '?' in page else '?'}{urlencode({'rows': figures['layout']})}"
    )
    if strict and is_htmx(request) and request.headers.get("HX-Target") == TABLE_ID:
        # The table asked for itself again: the figures alone, each for its own place,
        # and row by row when the page has the same rows, so that nothing open under a
        # row is lost. With nothing left that can move, 286 tells it to stop asking.
        same = request.query_params.get("rows") == figures["layout"]
        return render(
            request,
            "_holdings_refreshed.html",
            200 if refresh else _STOP_ASKING,
            **figures,
            same_rows=same,
        )
    return render(request, template, status_code, **figures)


def _layout(held: list[HoldingRow], gone: list[HoldingRow], show_paid: bool) -> str:
    """Which rows a table has, in order, and of how many columns: "p:1-2,1-3|2-4".

    A table that asks for itself again sends it back, and is answered row by row only
    when it is still so.
    """

    def keys(rows: list[HoldingRow]) -> str:
        return ",".join(f"{row.portfolio_id}-{row.instrument_id}" for row in rows)

    return f"{'p' if show_paid else ''}:{keys(held)}|{keys(gone)}"


@router.post("/holdings/paid-gain")
def set_paid_gain(
    request: Request, on: _Typed = "", portfolio: _Typed = "", by: _Typed = ""
) -> Response:
    """Show each holding's gain in the currency paid from now on, or stop, and go back
    to the page. ``portfolio`` and ``by`` are what the page showed."""
    # A plain function, so FastAPI runs it on a worker thread: the write may wait there.
    with writing(request) as session:
        user_settings.set_show_paid_gain(session, on == "1")
    return see_other(
        address(
            int(portfolio) if _NUMBER.fullmatch(portfolio) else None,
            "currency" if by == "currency" else DEFAULT_BY,
        )
    )


def trades_part(portfolio_id: int, instrument_id: int) -> str:
    """The ``id`` of the part of the page that holds one row's trades."""
    return f"trades-{portfolio_id}-{instrument_id}"


def _trades(
    request: Request,
    portfolio_id: int,
    instrument_id: int,
    shown: int | None,
    by: By,
    status_code: int = 200,
    error: str | None = None,
) -> HTMLResponse | None:
    """For a worker thread: it reads the database. None unless both are stored.

    ``shown`` and ``by`` are what the page the row is on shows: the forms the trades
    open carry them, for the page to be answered with as it was."""
    data = data_of(request)
    with request.app.state.session_factory() as session:
        instrument = _stored(session, portfolio_id, instrument_id)
        if instrument is None:
            return None
        return render(
            request,
            "_trades_table.html",
            status_code,
            trades=trade_rows(
                session,
                instrument,
                portfolio_id,
                today=exchange_day(data.clock.now(), instrument.mic, data.exchanges),
                locale=locale_of(request),
            ),
            instrument_id=instrument_id,
            trades_at=TradesAt(
                "holdings",
                trades_part(portfolio_id, instrument_id),
                shown,
                portfolio_id,
                "" if by == DEFAULT_BY else by,
            ),
            trades_error=error,
        )


def _stored(session: Session, portfolio_id: int, instrument_id: int) -> Instrument | None:
    if session.get(Portfolio, portfolio_id) is None:
        return None
    return session.get(Instrument, instrument_id)


@router.get("/holdings/{portfolio_id}/{instrument_id}/trades")
async def holding_trades(
    request: Request,
    portfolio_id: PathNumber,
    instrument_id: PathNumber,
    shown: QueryNumber | None = None,
    by: By = DEFAULT_BY,
) -> HTMLResponse:
    """The trades behind one row: those of one stock in one portfolio, the newest first.
    ``shown`` and ``by`` are what the page the row is on shows."""
    found = await asyncio.to_thread(_trades, request, portfolio_id, instrument_id, shown, by)
    if found is None:
        raise HTTPException(status_code=404)
    return found


async def trades_changed(
    request: Request, shown: int | None, by: By, said: tuple[str, ...] = ()
) -> Response:
    """What a change to a trade is answered with on the Holdings page, with scripts on:
    the page's own part, read again after the change was written, the portfolios left
    folded. ``shown`` and ``by`` are what the page showed, and ``said`` is what the
    change has to say for itself."""
    return await _changed(request, shown, by, folded=True, said=said)


async def trades_unchanged(
    request: Request,
    portfolio_id: int,
    instrument_id: int,
    shown: int | None,
    by: By,
    error: str,
) -> HTMLResponse:
    """What a change to a row's trades that was refused is answered with: 422 and that
    row's trades as they are, with the sentence saying why."""
    found = await asyncio.to_thread(
        _trades, request, portfolio_id, instrument_id, shown, by, 422, error
    )
    if found is None:
        raise HTTPException(status_code=404)
    return found


# --- the portfolios themselves -------------------------------------------------------------


@dataclass(frozen=True)
class _Refused:
    """A change to a portfolio that was not made, or not yet."""

    # Its line as the answer shows it. None: the portfolio is no longer there.
    line: PortfolioLine | None
    # 200 for a question that is asked before the change is made.
    status_code: int = 422


def _shown(portfolio: str, by: str) -> tuple[int | None, By]:
    """What the page a form came from was showing, as the form carries it."""
    return (
        int(portfolio) if _NUMBER.fullmatch(portfolio) else None,
        "currency" if by == "currency" else DEFAULT_BY,
    )


def _note_error(note: str, request: Request) -> str | None:
    if len(note) <= MAX_NOTE_LENGTH:
        return None
    return _("Keep the note to {limit} characters or fewer.").format(
        limit=format_number(Decimal(MAX_NOTE_LENGTH), locale_of(request))
    )


def _still_there(request: Request, portfolio: int | None) -> int | None:
    """For a worker thread: ``portfolio`` if it is stored, and None, for all of them,
    if it is not."""
    if portfolio is None:
        return None
    with request.app.state.session_factory() as session:
        return None if session.get(Portfolio, portfolio) is None else portfolio


async def _changed(
    request: Request,
    portfolio: int | None,
    by: By,
    *,
    folded: bool = False,
    said: tuple[str, ...] = (),
) -> Response:
    """Answer a change that was made with the page, read back after it.

    ``portfolio`` and ``by`` are what the page showed. A portfolio that is no longer
    there is not shown again, nor left in the address: the page is then of all of them.
    """
    portfolio = await asyncio.to_thread(_still_there, request, portfolio)
    where = address(portfolio, by)
    if not is_htmx(request):
        return see_other(where)
    page = await _page(request, portfolio, by, part=True, folded=folded, said=said)
    # The form asked for its own line, for what is refused. This is the whole part.
    page.headers["HX-Retarget"] = f"#{PAGE_ID}"
    page.headers["HX-Reswap"] = "outerHTML"
    page.headers["HX-Push-Url"] = where
    return page


async def _refused(
    request: Request, refused: _Refused, portfolio: int | None, by: By
) -> HTMLResponse:
    """Answer a change to a portfolio that was not made: its line, saying why, or the
    sentence for one that is no longer there. Without HTMX, the page with that in it."""
    missing = _("That portfolio is no longer there.") if refused.line is None else None
    if not is_htmx(request):
        return await _page(
            request,
            portfolio,
            by,
            status_code=refused.status_code,
            line=refused.line,
            missing=missing,
        )
    return render(
        request,
        "_portfolio_row.html",
        refused.status_code,
        row=refused.line,
        missing=missing,
        portfolio_id=portfolio,
        by=by,
        address=address,
    )


def _create(request: Request, typed: PortfolioForm) -> PortfolioForm | None:
    """For a worker thread: the one write that adds a portfolio. None once it is added,
    and otherwise the form as it was typed, with what was wrong with it."""
    errors: dict[str, str] = {}
    note = typed.note.strip()
    said = _note_error(note, request)
    if said is not None:
        errors["note"] = said
    try:
        method = known_method(typed.cost_method)
    except PortfolioError as error:
        errors["cost_method"] = error.message
    if not errors:
        try:
            with writing(request) as session:
                create_portfolio(
                    session, typed.name, method, note, now=data_of(request).clock.now()
                )
        except PortfolioError as error:
            # Only its name is left to refuse.
            errors["name"] = error.message
    return replace(typed, errors=errors) if errors else None


@router.post("/portfolios")
async def add_portfolio(
    request: Request,
    name: _Typed = "",
    cost_method: _Typed = "fifo",
    note: _Typed = "",
    portfolio: _Typed = "",
    by: _Typed = "",
) -> Response:
    """Add a portfolio. ``portfolio`` and ``by`` are what the page showed."""
    shown, spread = _shown(portfolio, by)
    typed = PortfolioForm(name=name, cost_method=cost_method, note=note, unfolded=True)
    refused = await asyncio.to_thread(_create, request, typed)
    if refused is None:
        return await _changed(request, shown, spread)
    if not is_htmx(request):
        return await _page(request, shown, spread, status_code=422, form=refused)
    return render(request, "_portfolio_form.html", 422, form=refused, portfolio_id=shown, by=spread)


def _rename(request: Request, portfolio_id: int, name: str, note: str) -> _Refused | None:
    """For a worker thread: the one write that renames a portfolio and sets its note."""
    note = note.strip()
    with writing(request) as session:
        stored = session.get(Portfolio, portfolio_id)
        if stored is None:
            return _Refused(None)
        errors: dict[str, str] = {}
        said = _note_error(note, request)
        if said is not None:
            errors["note"] = said
        else:
            try:
                rename_portfolio(session, portfolio_id, name)
            except PortfolioError as error:
                # Refused before anything was written.
                errors["name"] = error.message
            else:
                stored.note = note
        if errors:
            return _Refused(replace(_line(stored), typed_name=name, typed_note=note, errors=errors))
    return None


@router.post("/portfolios/{portfolio_id}")
async def rename(
    request: Request,
    portfolio_id: PathNumber,
    name: _Typed = "",
    note: _Typed = "",
    portfolio: _Typed = "",
    by: _Typed = "",
) -> Response:
    """Give a portfolio another name and note. Both are sent: an empty note is no note."""
    shown, spread = _shown(portfolio, by)
    refused = await asyncio.to_thread(_rename, request, portfolio_id, name, note)
    if refused is None:
        return await _changed(request, shown, spread)
    return await _refused(request, refused, shown, spread)


def _change_method(
    request: Request, portfolio_id: int, cost_method: str, confirmed: bool
) -> _Refused | None:
    """For a worker thread: the one write that changes how a portfolio works out cost.

    Nothing is written until it is ``confirmed``: the answer is then the question.
    """
    with writing(request) as session:
        stored = session.get(Portfolio, portfolio_id)
        if stored is None:
            return _Refused(None)
        line = _line(stored)
        try:
            method = known_method(cost_method)
        except PortfolioError as error:
            return _Refused(replace(line, errors={"cost_method": error.message}))
        if method == stored.cost_method:
            # It works cost out that way already: nothing to ask, and nothing to change.
            return None
        if not confirmed:
            ask = _(
                "Changing how cost is worked out changes the gains already shown for "
                "shares you sold in {name}, and the cost of what you still hold. No "
                "trade is changed, and changing back gives the old figures again."
            ).format(name=stored.name)
            return _Refused(replace(line, ask=ask, ask_method=method), status_code=200)
        set_cost_method(session, portfolio_id, method)
    return None


@router.post("/portfolios/{portfolio_id}/method")
async def change_method(
    request: Request,
    portfolio_id: PathNumber,
    cost_method: _Typed = "",
    confirmed: _Typed = "",
    portfolio: _Typed = "",
    by: _Typed = "",
) -> Response:
    """Change how a portfolio works out cost, once that is confirmed.

    Without ``confirmed`` nothing is changed: the answer says what the change would
    do to the figures already shown, and offers it again.
    """
    shown, spread = _shown(portfolio, by)
    refused = await asyncio.to_thread(
        _change_method, request, portfolio_id, cost_method, confirmed == "1"
    )
    if refused is None:
        # Of every instrument: the cost of all that the portfolio holds may have changed.
        await all_alerts_follow(data_of(request))
        return await _changed(request, shown, spread)
    return await _refused(request, refused, shown, spread)


def _delete(request: Request, portfolio_id: int, with_trades: bool) -> _Refused | None:
    """For a worker thread: the one write that deletes a portfolio, and with
    ``with_trades`` its trades and dividend entries. A 404 for one that is not there."""
    with writing(request) as session:
        stored = session.get(Portfolio, portfolio_id)
        if stored is None:
            raise HTTPException(status_code=404)
        line = _line(stored)
        try:
            delete_portfolio(
                session, portfolio_id, locale=locale_of(request), with_trades=with_trades
            )
        except PortfolioError as error:
            # Refused before anything was deleted: the sentence has the counts.
            return _Refused(replace(line, refusal=error.message))
    return None


@router.delete("/portfolios/{portfolio_id}")
async def delete(
    request: Request,
    portfolio_id: PathNumber,
    with_trades: str = "",
    portfolio: str = "",
    by: str = "",
) -> Response:
    """Delete a portfolio. One with trades or dividend entries is deleted only
    ``with_trades``, and they with it: without, the answer says how many there are."""
    shown, spread = _shown(portfolio, by)
    refused = await asyncio.to_thread(_delete, request, portfolio_id, with_trades == "1")
    if refused is None:
        # Its own alerts went with it. Those for all portfolios follow what is left.
        await all_alerts_follow(data_of(request))
        return await _changed(request, shown, spread)
    return await _refused(request, refused, shown, spread)
