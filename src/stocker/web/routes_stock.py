"""A stock's own page: the header (its name, the exchange's state and its price), the
chart, your position in it, its alerts and your trades.

The holdings are worked out once for a page, of this stock alone, and the header, the
chart and the position all read that one answer: the price beside the position is the
price it was valued at.

The chart is on the page as a place for it, with the links that change it and one
sentence saying what it shows. What it is first drawn from is in the page itself, so
the chart is worked out once for a page; the JSON route here is for a chart changed
afterwards, with scripts on.
"""

import asyncio
from dataclasses import asdict, dataclass
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from stocker.db.models import Instrument
from stocker.domain.types import Quote
from stocker.services import user_settings
from stocker.services.corporate_actions import exchange_day
from stocker.services.holdings import Holding
from stocker.services.portfolios import PortfolioError
from stocker.services.trades import held_instrument_ids
from stocker.web import stock_view
from stocker.web.chart_data import DEFAULT_RANGE, ChartData, Kind, Range, chart_data, chart_view
from stocker.web.pages import data_of, is_htmx, locale_of, render
from stocker.web.prices import price_view, quote_and_rate
from stocker.web.stock_view import AlertLine, PositionView, TradeRow, position_view, stock_header

router = APIRouter()

# The ``id`` of the chart's part of the page: a link in it asks for that part alone.
CHART_ID = "chart"

_RangeAsked = Annotated[Range, Query(alias="range")]


@dataclass(frozen=True)
class _Asked:
    """What the database says before anybody else is asked."""

    instrument: Instrument
    display: str
    zone: str
    # Whether any portfolio has a trade in it.
    traded: bool
    # Whether what was asked to be compared with is stored. True when nothing was.
    comparable: bool


def _read(request: Request, instrument_id: int, compare_id: int | None = None) -> _Asked | None:
    """For a worker thread: it reads the database. None for an instrument not stored."""
    with request.app.state.session_factory() as session:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            return None
        return _Asked(
            instrument=instrument,
            display=user_settings.display_currency(session),
            zone=user_settings.time_zone(session),
            traded=instrument_id in held_instrument_ids(session),
            comparable=compare_id is None or session.get(Instrument, compare_id) is not None,
        )


async def _asked(request: Request, instrument_id: int, compare_id: int | None) -> _Asked:
    """What is stored of the instrument. A 404 unless it, and what to compare with, are."""
    asked = await asyncio.to_thread(_read, request, instrument_id, compare_id)
    if asked is None or not asked.comparable:
        raise HTTPException(status_code=404)
    return asked


async def _chart(
    request: Request,
    asked: _Asked,
    range_: Range,
    compare_id: int | None,
    portfolio_id: int | None,
    holdings: tuple[Holding, ...] | None = None,
) -> ChartData:
    """The chart, or a 404 for a portfolio that is not there."""
    try:
        return await chart_data(
            data_of(request),
            asked.instrument,
            range_,
            asked.display,
            portfolio_id=portfolio_id,
            compare_id=compare_id,
            locale=locale_of(request),
            holdings=holdings,
        )
    except PortfolioError:
        raise HTTPException(status_code=404) from None


async def _position(
    request: Request,
    asked: _Asked,
    portfolio_id: int | None,
    holdings: tuple[Holding, ...] | None,
) -> PositionView:
    """Your position, or a 404 for a portfolio that is not there.

    ``holdings`` is what the page has worked out already, None for a part of a page
    that has not. Nothing is worked out for a stock nobody has traded.
    """
    try:
        return await position_view(
            data_of(request),
            asked.instrument,
            asked.display,
            portfolio_id,
            locale=locale_of(request),
            holdings=holdings if asked.traded else (),
        )
    except PortfolioError:
        raise HTTPException(status_code=404) from None


def _ledger(
    request: Request, instrument: Instrument, quote: Quote | None, held: bool, today: date
) -> tuple[list[AlertLine], list[TradeRow]]:
    """For a worker thread: it reads the database. The stock's alerts and your trades.

    The trades are those of every portfolio, whichever the position shows: each row
    names its own.
    """
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        return (
            stock_view.alert_lines(session, instrument, quote, held, locale=locale),
            stock_view.trade_rows(session, instrument, None, today=today, locale=locale),
        )


@router.get("/stocks/{instrument_id}")
async def stock_page(
    request: Request,
    instrument_id: int,
    range_: _RangeAsked = DEFAULT_RANGE,
    kind: Kind = "line",
    volume: bool = False,
    compare: int | None = None,
    portfolio: int | None = None,
) -> HTMLResponse:
    """The stock's page. Which range, whether candles and whether the volume pane is
    shown are the address's to say, so that each is a link and none is a setting, and
    so is the portfolio the position and the chart's marks are of."""
    asked = await _asked(request, instrument_id, compare)
    data = data_of(request)
    locale = locale_of(request)
    holdings: tuple[Holding, ...] | None = None
    if asked.traded:
        # One reading of the holdings, of this stock alone: the price in the header is
        # the one the position is valued at, at the same rate, and the chart's cost is
        # its cost.
        holdings = (
            await data.holdings.summary(asked.display, instrument_id=instrument_id)
        ).holdings
    chart = chart_view(
        await _chart(request, asked, range_, compare, portfolio, holdings),
        asked.instrument,
        kind=kind,
        volume=volume,
        compare_id=compare,
        portfolio_id=portfolio,
    )
    if is_htmx(request) and request.headers.get("HX-Target") == CHART_ID:
        # A link in the chart was followed with scripts on: only the chart is new.
        return render(request, "_chart.html", chart=chart)
    held = next(
        (
            holding
            for holding in holdings or ()
            if holding.instrument_id == instrument_id and holding.quantity > 0
        ),
        None,
    )
    if held is None:
        # Nothing held, so no holding was valued: the price is asked for here, once.
        quote, rate = await quote_and_rate(data, asked.instrument, asked.display)
    else:
        quote, rate = held.quote, held.live_rate
    header = await stock_header(
        data,
        asked.instrument,
        asked.display,
        asked.zone,
        locale=locale,
        price=price_view(quote, asked.instrument, asked.display, rate, data=data, locale=locale),
    )
    position = await _position(request, asked, portfolio, holdings)
    today = exchange_day(data.clock.now(), asked.instrument.mic, data.exchanges)
    alerts, trades = await asyncio.to_thread(
        _ledger, request, asked.instrument, quote, held is not None, today
    )
    # The chart's numbers go with the page, so it is drawn with no second asking.
    return render(
        request,
        "stock.html",
        stock=header,
        chart=chart,
        data=asdict(chart.data),
        position=position,
        alerts=alerts,
        trades=trades,
    )


@router.get("/stocks/{instrument_id}/position")
async def stock_position(
    request: Request, instrument_id: int, portfolio: int | None = None
) -> HTMLResponse:
    """Your position alone, for the switch between portfolios: the part of the page it
    is put in the place of."""
    asked = await _asked(request, instrument_id, None)
    position = await _position(request, asked, portfolio, None)
    return render(request, "_position.html", position=position)


@router.get("/stocks/{instrument_id}/chart.json")
async def stock_chart(
    request: Request,
    instrument_id: int,
    range_: _RangeAsked = DEFAULT_RANGE,
    compare: int | None = None,
    portfolio: int | None = None,
) -> JSONResponse:
    """What the chart is drawn from. Every price is a decimal string: only the
    browser, to draw, makes a number of one."""
    asked = await _asked(request, instrument_id, compare)
    return JSONResponse(asdict(await _chart(request, asked, range_, compare, portfolio)))
