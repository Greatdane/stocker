"""A stock's own page: the header (its name, the exchange's state and its price) and
the chart. The position and the trades are added to the same sheet.

The chart is on the page as a place for it, with the links that change it and one
sentence saying what it shows. What it is first drawn from is in the page itself, so
the chart is worked out once for a page; the JSON route here is for a chart changed
afterwards, with scripts on.
"""

import asyncio
from dataclasses import asdict, dataclass
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from stocker.db.models import Instrument
from stocker.services import user_settings
from stocker.services.holdings import Holding
from stocker.services.portfolios import PortfolioError
from stocker.services.trades import held_instrument_ids
from stocker.web.chart_data import DEFAULT_RANGE, ChartData, Kind, Range, chart_data, chart_view
from stocker.web.pages import data_of, is_htmx, locale_of, render
from stocker.web.stock_view import stock_header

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
    shown are the address's to say, so that each is a link and none is a setting."""
    asked = await _asked(request, instrument_id, compare)
    data = data_of(request)
    holdings: tuple[Holding, ...] | None = None
    if asked.traded:
        # One reading of the holdings: the price in the header is the one the
        # position is valued at, at the same rate, and the chart's cost is its cost.
        holdings = (await data.holdings.summary(asked.display)).holdings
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
    header = await stock_header(
        data,
        asked.instrument,
        asked.display,
        asked.zone,
        locale=locale_of(request),
        holding=held,
    )
    # The chart's numbers go with the page, so it is drawn with no second asking.
    return render(request, "stock.html", stock=header, chart=chart, data=asdict(chart.data))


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
