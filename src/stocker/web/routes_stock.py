"""A stock's own page: the header (its name, the exchange's state and its price), the
chart, your position in it, its key figures, its alerts and your trades.

The holdings are worked out once for a page, of this stock alone, and the header, the
chart and the position all read that one answer: the price beside the position is the
price it was valued at.

The market value and the price to earnings are never waited for. The page shows what
is stored of them and has a fetch started when one is due; while that is under way,
the key figures ask for themselves again a few times, and show the answer when it is
there.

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
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.providers.router import InstrumentRef
from stocker.services import user_settings
from stocker.services.corporate_actions import exchange_day
from stocker.services.holdings import Holding
from stocker.services.instruments import instrument_refs
from stocker.services.key_figures import key_figures
from stocker.services.portfolios import PortfolioError
from stocker.services.trades import held_instrument_ids
from stocker.web import stock_view
from stocker.web.chart_data import DEFAULT_RANGE, ChartData, Kind, Range, chart_data, chart_view
from stocker.web.pages import data_of, is_htmx, locale_of, render
from stocker.web.prices import price_view, quote_and_rate, remembered_quote_and_rate
from stocker.web.stock_view import (
    AlertLine,
    KeyFiguresView,
    PositionView,
    TradeRow,
    key_figures_view,
    position_view,
    stock_header,
)

router = APIRouter()

# The ``id`` of the chart's part of the page: a link in it asks for that part alone.
CHART_ID = "chart"

_RangeAsked = Annotated[Range, Query(alias="range")]
# How many times the key figures have asked for themselves again already.
_Tries = Annotated[int, Query(alias="try", ge=0)]


@dataclass(frozen=True)
class _Asked:
    """What the database says before anybody else is asked."""

    instrument: Instrument
    # What its sources call it. None when none has a name for it.
    ref: InstrumentRef | None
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
            ref=instrument_refs(session, [instrument_id]).get(instrument_id),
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


async def _key_figures(
    request: Request,
    asked: _Asked,
    quote: Quote | None,
    rate: Rate | None,
    *,
    tries: int,
    start: bool,
) -> KeyFiguresView:
    """The key figures, with the market value and the price to earnings as they are stored.

    ``quote`` and ``rate`` are the price the page shows and the rate it is converted
    at. No source is waited for. With ``start``, a fetch of the two is started when one
    is due; without it, nothing is started, as for the part of a page that only looks
    whether one has finished. ``tries`` is how many times that part has been asked for.

    The daily bars are read as they are stored: on a page this comes after the chart,
    which has brought them up to date.
    """
    data = data_of(request)
    instrument = asked.instrument
    # Looked at before the table is read: a fetch that ends in between has then been
    # seen as under way, and is asked about once more, not missed.
    under_way = data.fundamentals.pending(instrument.id)
    worth = await asyncio.to_thread(data.fundamentals.stored, instrument.id)
    if start and asked.ref is not None and data.fundamentals.refresh_soon(asked.ref, worth):
        under_way = True
    return key_figures_view(
        await key_figures(data, instrument, quote),
        worth,
        instrument,
        asked.display,
        rate,
        source_name="" if worth is None else data.quotes.source_name(worth.source),
        credit=None if worth is None else data.quotes.price_credit(worth.source),
        pending=under_way,
        tries=tries,
        zone=asked.zone,
        locale=locale_of(request),
    )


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
    # After the chart: the daily bars it brought up to date are read, and not asked for.
    figures = await _key_figures(request, asked, quote, rate, tries=0, start=True)
    # The chart's numbers go with the page, so it is drawn with no second asking.
    return render(
        request,
        "stock.html",
        stock=header,
        chart=chart,
        data=asdict(chart.data),
        position=position,
        key_figures=figures,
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


@router.get("/stocks/{instrument_id}/key-figures")
async def stock_key_figures(request: Request, instrument_id: int, try_: _Tries = 0) -> HTMLResponse:
    """The key figures alone: the part of the page that asks for itself again while the
    market value and the price to earnings are being fetched.

    It starts no fetch and waits for none. What it answers asks once more only while
    one is under way, and not after ``KEY_FIGURES_TRIES`` times. The price is the one
    the page asked for, as it is remembered: asking for this part asks no source for
    a price.
    """
    asked = await _asked(request, instrument_id, None)
    quote, rate = await remembered_quote_and_rate(data_of(request), asked.instrument, asked.display)
    figures = await _key_figures(request, asked, quote, rate, tries=try_, start=False)
    return render(request, "_key_figures.html", key_figures=figures)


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
