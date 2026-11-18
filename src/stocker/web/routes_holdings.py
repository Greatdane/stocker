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
"""

import asyncio
import re
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument, Portfolio
from stocker.domain.gains import Gain
from stocker.i18n import _
from stocker.services import user_settings
from stocker.services.corporate_actions import exchange_day
from stocker.services.holdings import Summary
from stocker.services.portfolios import PortfolioError, list_portfolios
from stocker.web import holdings_view
from stocker.web.holdings_view import By, Names
from stocker.web.pages import data_of, is_htmx, locale_of, render, see_other, writing
from stocker.web.stock_view import trade_rows

router = APIRouter()

# The ``id`` of the table's part of the page, which asks for itself again.
TABLE_ID = "holdings-table"
# What the allocation is by when the address does not say.
DEFAULT_BY: By = "market"
# The states of an exchange in which a price of it can still change today, or may.
_MAY_CHANGE = frozenset({"open", "break", "unknown"})
# The number of a portfolio, as a form carries the one its page shows.
_NUMBER = re.compile(r"[0-9]{1,9}")
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]


@dataclass(frozen=True)
class _Asked:
    """What the database says before anything is worked out."""

    # Every portfolio's id and name, in the order portfolios are shown.
    portfolios: tuple[tuple[int, str], ...]
    display: str
    show_paid: bool
    hide_sold: bool


def _read(request: Request) -> _Asked:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return _Asked(
            portfolios=tuple((row.id, row.name) for row in list_portfolios(session)),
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
    request: Request, portfolio: int | None = None, by: By = DEFAULT_BY
) -> HTMLResponse:
    """The holdings of one portfolio, or of all. A 404 for a portfolio that is not there."""
    asked = await asyncio.to_thread(_read, request)
    if portfolio is not None and portfolio not in dict(asked.portfolios):
        raise HTTPException(status_code=404)
    data = data_of(request)
    locale = locale_of(request)
    shown: dict[str, Any] = {
        "section": "holdings",
        "portfolios": asked.portfolios,
        "portfolio_id": portfolio,
        "by": by,
        "show_paid": asked.show_paid,
        "address": address,
    }
    if not asked.portfolios:
        return render(request, "holdings.html", **shown, empty=_("Add a portfolio to begin."))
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
        return render(request, "holdings.html", **shown, empty=_("There are no trades yet."))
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
    if is_htmx(request) and request.headers.get("HX-Target") == TABLE_ID:
        # The table asked for itself again: the figures alone, each for its own place.
        return render(request, "_holdings_refreshed.html", **figures)
    return render(request, "holdings.html", **figures)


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


def _trades(request: Request, portfolio_id: int, instrument_id: int) -> HTMLResponse | None:
    """For a worker thread: it reads the database. None unless both are stored."""
    data = data_of(request)
    with request.app.state.session_factory() as session:
        instrument = _stored(session, portfolio_id, instrument_id)
        if instrument is None:
            return None
        return render(
            request,
            "_trades_table.html",
            trades=trade_rows(
                session,
                instrument,
                portfolio_id,
                today=exchange_day(data.clock.now(), instrument.mic, data.exchanges),
                locale=locale_of(request),
            ),
            instrument_id=instrument_id,
            trades_id=f"trades-{portfolio_id}-{instrument_id}",
        )


def _stored(session: Session, portfolio_id: int, instrument_id: int) -> Instrument | None:
    if session.get(Portfolio, portfolio_id) is None:
        return None
    return session.get(Instrument, instrument_id)


@router.get("/holdings/{portfolio_id}/{instrument_id}/trades")
async def holding_trades(request: Request, portfolio_id: int, instrument_id: int) -> HTMLResponse:
    """The trades behind one row: those of one stock in one portfolio, the newest first."""
    found = await asyncio.to_thread(_trades, request, portfolio_id, instrument_id)
    if found is None:
        raise HTTPException(status_code=404)
    return found
