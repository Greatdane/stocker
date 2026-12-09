"""A stock's own page: the header (its name, the exchange's state and its price), the
chart, your position in it, its key figures, its alerts and your trades, and under
those its split history and the dividends you received, with what changes them.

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

A split or a dividend is changed by a form that is sent here and answered from what
was read back after the write: with scripts on by the part of the page it stands in,
and every other part that counts the same shares or the same money, and without them
by sending the browser back to the page. What is refused is answered with 422 and the
sentence saying why, and has changed nothing.
"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.after_trade import alerts_follow, dividends_follow
from stocker.db.models import DividendEntry, Instrument, Portfolio
from stocker.domain.dividend_maths import shares_on
from stocker.domain.exact import MAX_PLACES, maths
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.i18n import AmountError, DayError, _, parse_amount, parse_day
from stocker.providers.router import InstrumentRef
from stocker.services import dividends as dividend_entries
from stocker.services import user_settings
from stocker.services.corporate_actions import applying_splits, exchange_day, exchange_day_of
from stocker.services.dividends import DividendError
from stocker.services.holdings import Holding
from stocker.services.instruments import instrument_refs
from stocker.services.key_figures import key_figures
from stocker.services.pins import pinned_instrument_ids
from stocker.services.portfolios import PortfolioError
from stocker.services.splits import SPLITTABLE, NearbySplit, SplitError
from stocker.services.trades import as_trade, held_instrument_ids, trades_of
from stocker.web import stock_view
from stocker.web.alert_form import STOCK_ALERTS_ID, STOCK_ALERTS_LIST_ID
from stocker.web.chart_data import DEFAULT_RANGE, ChartData, Kind, Range, chart_data, chart_view
from stocker.web.pages import (
    PathNumber,
    QueryNumber,
    data_of,
    is_htmx,
    locale_of,
    render,
    see_other,
    stock_url,
    writing,
)
from stocker.web.prices import (
    price_view,
    quote_and_rate,
    remembered_quote_and_rate,
    split_today_of,
)
from stocker.web.stock_view import (
    AlertsView,
    DividendsView,
    DividendTyped,
    KeyFiguresView,
    NewDividend,
    PositionView,
    SplitAsk,
    SplitsView,
    SplitTyped,
    TradeRow,
    TradesAt,
    dividends_view,
    key_figures_view,
    position_view,
    split_said,
    stock_header,
)

router = APIRouter()

# The ``id`` of the chart's part of the page: a link in it asks for that part alone.
CHART_ID = "chart"
# The ``id`` of your trades' part of the page.
TRADES_ID = "trades"
# What an answer that changed the alerts of a stock, or what the chart draws with
# them (a trade, a split), tells the page: the chart asks for itself again (_chart.html).
ALERTS_CHANGED = "alerts-changed"

_RangeAsked = Annotated[Range, Query(alias="range")]
# How many times the key figures have asked for themselves again already.
_Tries = Annotated[QueryNumber, Query(alias="try", ge=0)]
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]
# The number of a portfolio, as a form carries the one its page shows.
_NUMBER = re.compile(r"[0-9]{1,9}")
# Each side of a split, as it is typed: no longer than any that is one.
_WHOLE = re.compile(r"[0-9]{1,9}")
# As far as a typed value goes: shares a split made may have no last digit.
_SMALLEST_PLACE = Decimal(1).scaleb(-MAX_PLACES)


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
    # Whether it is pinned to the dashboard.
    pinned: bool = False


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
            pinned=instrument_id in pinned_instrument_ids(session),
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
    data = data_of(request)
    instrument = asked.instrument
    try:
        position = await position_view(
            data,
            instrument,
            asked.display,
            portfolio_id,
            locale=locale_of(request),
            holdings=holdings if asked.traded else (),
        )
    except PortfolioError:
        raise HTTPException(status_code=404) from None
    if position.headline is None:
        # Nothing is held, so nothing here is valued at a price.
        return position
    # The price the holding was just valued at, as it is remembered.
    quote = data.quotes.remembered(instrument.id)
    notice = await asyncio.to_thread(_price_before_split, request, instrument, quote)
    return replace(position, notice=notice)


def _price_before_split(
    request: Request, instrument: Instrument, quote: Quote | None
) -> str | None:
    """For a worker thread: it reads the database. What is said of a price before the
    open on the day of a split."""
    data = data_of(request)
    with request.app.state.session_factory() as session:
        return stock_view.price_before_split(
            session,
            instrument,
            quote,
            now=data.clock.now(),
            exchanges=data.exchanges,
            calendars=data.calendars,
        )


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


def _alerts(
    request: Request,
    session: Session,
    instrument: Instrument,
    quote: Quote | None,
    holdings: Sequence[Holding],
) -> AlertsView:
    """The stock's alerts, measured from ``quote``. ``holdings`` are those of every
    portfolio: they say what an alert is for, and what a share cost."""
    data = data_of(request)
    return stock_view.alerts_view(
        session,
        instrument,
        quote,
        holdings,
        now=data.clock.now(),
        exchanges=data.exchanges,
        calendars=data.calendars,
        locale=locale_of(request),
    )


def _ledger(
    request: Request,
    instrument: Instrument,
    quote: Quote | None,
    holdings: Sequence[Holding],
    today: date,
    portfolio_id: int | None,
) -> tuple[AlertsView, list[TradeRow], SplitsView | None]:
    """For a worker thread: it reads the database. The stock's alerts, your trades and
    its split history.

    The trades are those of every portfolio, whichever the position shows: each row
    names its own. ``portfolio_id`` is only what the forms of the split history carry
    along. What cannot split has no split history.
    """
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        return (
            _alerts(request, session, instrument, quote, holdings),
            stock_view.trade_rows(session, instrument, None, today=today, locale=locale),
            _splits(request, session, instrument, portfolio_id, today),
        )


def _splits(
    request: Request,
    session: Session,
    instrument: Instrument,
    portfolio_id: int | None,
    today: date,
) -> SplitsView | None:
    """The split history as it is stored. None for what cannot split. Reads the
    database on the calling thread."""
    if instrument.kind not in SPLITTABLE:
        return None
    rows = stock_view.split_rows(
        session,
        instrument,
        data_of(request).quotes.source_name,
        today=today,
        locale=locale_of(request),
    )
    return SplitsView(instrument_id=instrument.id, portfolio_id=portfolio_id, rows=tuple(rows))


def _today(request: Request, instrument: Instrument) -> date:
    """The day it is where the instrument trades."""
    data = data_of(request)
    return exchange_day(data.clock.now(), instrument.mic, data.exchanges)


async def _dividends(
    request: Request,
    asked: _Asked,
    portfolio_id: int | None,
    *,
    confirming: tuple[int, DividendTyped] | None = None,
    adding: NewDividend | None = None,
    said: tuple[str, ...] = (),
    error: str | None = None,
) -> DividendsView | None:
    """The dividends received from the stock, or a 404 for a portfolio that is not
    there. None for what pays none."""
    if asked.instrument.kind not in SPLITTABLE:
        return None
    try:
        return await dividends_view(
            data_of(request),
            asked.instrument,
            asked.display,
            portfolio_id,
            locale=locale_of(request),
            confirming=confirming,
            adding=adding,
            said=said,
            error=error,
        )
    except PortfolioError:
        raise HTTPException(status_code=404) from None


async def _page(
    request: Request,
    asked: _Asked,
    *,
    range_: Range = DEFAULT_RANGE,
    kind: Kind = "line",
    volume: bool = False,
    compare: int | None = None,
    portfolio: int | None = None,
    status_code: int = 200,
    splits: SplitsView | None = None,
    dividends: DividendsView | None = None,
) -> HTMLResponse:
    """The stock's whole page.

    ``splits`` and ``dividends`` are those parts as a form that was refused left them,
    with what was typed and the sentence saying why: the page then carries them as
    they are, with ``status_code``. Without them each is read here.
    """
    instrument_id = asked.instrument.id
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
        split = await split_today_of(data, asked.instrument)
    else:
        quote, rate, split = held.quote, held.live_rate, held.split_today
    header = await stock_header(
        data,
        asked.instrument,
        asked.display,
        asked.zone,
        locale=locale,
        price=price_view(
            quote,
            asked.instrument,
            asked.display,
            rate,
            data=data,
            locale=locale,
            split_today=split,
        ),
    )
    position = await _position(request, asked, portfolio, holdings)
    alerts, trades, stored_splits = await asyncio.to_thread(
        _ledger,
        request,
        asked.instrument,
        quote,
        holdings or (),
        _today(request, asked.instrument),
        portfolio,
    )
    if dividends is None:
        dividends = await _dividends(request, asked, portfolio)
    # After the chart: the daily bars it brought up to date are read, and not asked for.
    figures = await _key_figures(request, asked, quote, rate, tries=0, start=True)
    # The chart's numbers go with the page, so it is drawn with no second asking.
    return render(
        request,
        "stock.html",
        status_code,
        stock=header,
        pinned=asked.pinned,
        chart=chart,
        data=asdict(chart.data),
        position=position,
        key_figures=figures,
        alerts=alerts,
        trades=trades,
        trades_at=TradesAt("stock", TRADES_ID, portfolio, portfolio),
        splits=splits or stored_splits,
        dividends=dividends,
    )


@router.get("/stocks/{instrument_id}")
async def stock_page(
    request: Request,
    instrument_id: PathNumber,
    range_: _RangeAsked = DEFAULT_RANGE,
    kind: Kind = "line",
    volume: bool = False,
    compare: QueryNumber | None = None,
    portfolio: QueryNumber | None = None,
) -> HTMLResponse:
    """The stock's page. Which range, whether candles and whether the volume pane is
    shown are the address's to say, so that each is a link and none is a setting, and
    so is the portfolio the position, the dividends and the chart's marks are of."""
    asked = await _asked(request, instrument_id, compare)
    return await _page(
        request,
        asked,
        range_=range_,
        kind=kind,
        volume=volume,
        compare=compare,
        portfolio=portfolio,
    )


@router.get("/stocks/{instrument_id}/position")
async def stock_position(
    request: Request, instrument_id: PathNumber, portfolio: QueryNumber | None = None
) -> HTMLResponse:
    """Your position alone, for the switch between portfolios: the part of the page it
    is put in the place of. The dividends of that portfolio come with it, to their own
    place: they are those of the portfolio the page shows. So does the split history,
    whose forms carry that portfolio along."""
    asked = await _asked(request, instrument_id, None)
    position = await _position(request, asked, portfolio, None)
    dividends = await _dividends(request, asked, portfolio)
    splits, _trades, _alerts = await asyncio.to_thread(
        _read_splits, request, asked.instrument, portfolio
    )
    return render(
        request,
        "_position_switched.html",
        position=position,
        dividends=dividends,
        splits=splits,
    )


@router.get("/stocks/{instrument_id}/key-figures")
async def stock_key_figures(
    request: Request, instrument_id: PathNumber, try_: _Tries = 0
) -> HTMLResponse:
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
    instrument_id: PathNumber,
    range_: _RangeAsked = DEFAULT_RANGE,
    compare: QueryNumber | None = None,
    portfolio: QueryNumber | None = None,
) -> JSONResponse:
    """What the chart is drawn from. Every price is a decimal string: only the
    browser, to draw, makes a number of one."""
    asked = await _asked(request, instrument_id, compare)
    return JSONResponse(asdict(await _chart(request, asked, range_, compare, portfolio)))


# --- changing a split or a dividend --------------------------------------------------------


async def _pays(request: Request, instrument_id: int) -> _Asked:
    """What is stored of an instrument that can split and pay a dividend. A 404 for one
    that is not stored, and for a coin, an index or a pair: those have neither."""
    asked = await _asked(request, instrument_id, None)
    if asked.instrument.kind not in SPLITTABLE:
        raise HTTPException(status_code=404)
    return asked


def _shown(portfolio: str) -> int | None:
    """The portfolio a form says its page shows. None for all, and for what is no number."""
    return int(portfolio) if _NUMBER.fullmatch(portfolio.strip()) else None


def _back(instrument_id: int, portfolio_id: int | None, part: str) -> str:
    """Where a form sends the browser back to without scripts: the page it was on, at
    the part it changed."""
    query = "" if portfolio_id is None else f"?portfolio={portfolio_id}"
    return f"{stock_url(instrument_id)}{query}#{part}"


def _read_splits(
    request: Request,
    instrument: Instrument,
    portfolio_id: int | None,
    quote: Quote | None = None,
    holdings: Sequence[Holding] = (),
) -> tuple[SplitsView | None, list[TradeRow], AlertsView]:
    """For a worker thread: it reads the database. The split history, your trades and
    the stock's alerts, whose targets a split moves.

    ``quote`` is the price each target's distance is measured from, and ``holdings``
    those of every portfolio, as for the page's own alerts.
    """
    today = _today(request, instrument)
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        return (
            _splits(request, session, instrument, portfolio_id, today),
            stock_view.trade_rows(session, instrument, None, today=today, locale=locale),
            _alerts(request, session, instrument, quote, holdings),
        )


async def _split_refused(
    request: Request,
    asked: _Asked,
    portfolio_id: int | None,
    error: str,
    *,
    ask: SplitAsk | None = None,
    opened: str | None = None,
    typed: SplitTyped | None = None,
) -> Response:
    """Answer a change to the splits that was refused: 422, the sentence saying why,
    and the form as it was sent. Nothing was changed, so nothing else is new."""
    stored, _trades, _alerts = await asyncio.to_thread(
        _read_splits, request, asked.instrument, portfolio_id
    )
    if stored is None:
        raise HTTPException(status_code=404)
    splits = replace(stored, error=error, ask=ask, open=opened, typed=typed or SplitTyped())
    if is_htmx(request):
        return render(request, "_splits.html", 422, splits=splits)
    return await _page(request, asked, portfolio=portfolio_id, status_code=422, splits=splits)


async def _change_splits(
    request: Request,
    asked: _Asked,
    portfolio: str,
    change: Callable[[], Awaitable[int]],
    *,
    again: SplitAsk | None = None,
    opened: str | None = None,
    typed: SplitTyped | None = None,
) -> Response:
    """Make one change to the stored splits and answer with what it did.

    ``change`` asks the splits service for it, and answers how many alert targets it
    moved. ``again`` is the same request, offered once more when it is refused only
    for a twin. ``opened`` and ``typed`` are the form it came from, to show again
    when it is refused.

    Once it is made, the dividend estimates of every portfolio are worked out again,
    as the command line does after a split command: the shares held on every later
    ex-date have changed. Then everything is read back: nothing is shown that the
    server did not find there.
    """
    data = data_of(request)
    locale = locale_of(request)
    instrument = asked.instrument
    shown = _shown(portfolio)
    try:
        moved = await change()
    except NearbySplit as error:
        return await _split_refused(
            request, asked, shown, error.message, ask=again, opened=opened, typed=typed
        )
    except SplitError as error:
        # Its sentence alone: the hint names a command, which a page has none of.
        return await _split_refused(
            request, asked, shown, error.message, opened=opened, typed=typed
        )
    await dividends_follow(data, None, instrument.id)
    # The shares held are counted anew, and so is what one of them cost.
    await alerts_follow(data, instrument.id)
    if not is_htmx(request):
        return see_other(_back(instrument.id, shown, "splits"))
    counted = await _counted_again(request, asked, shown)
    if counted.splits is None:
        raise HTTPException(status_code=404)
    page = render(
        request,
        "_after_split.html",
        splits=replace(counted.splits, said=split_said(moved, counted.holdings, locale=locale)),
        position=counted.position,
        trades=counted.trades,
        trades_at=TradesAt("stock", TRADES_ID, shown, shown),
        alerts=counted.alerts,
        instrument_id=instrument.id,
        dividends=await _dividends(request, asked, shown),
    )
    # A split moves the targets the chart draws, and what a share cost: the chart is
    # not sent with this answer, and asks for itself again when it hears this.
    page.headers["HX-Trigger"] = ALERTS_CHANGED
    return page


@dataclass(frozen=True)
class _Counted:
    """Every part of the page that counts shares or holds a target a split moves, read
    back after a change to the trades or the splits."""

    # None for a stock nobody has traded.
    holdings: tuple[Holding, ...] | None
    position: PositionView
    # None for what cannot split.
    splits: SplitsView | None
    trades: list[TradeRow]
    alerts: AlertsView


async def _counted_again(request: Request, asked: _Asked, shown: int | None) -> _Counted:
    """Read back what a change to the trades or the splits of a stock changed.
    ``asked`` is what was stored of it after the change. A 404 for a portfolio that is
    not there."""
    data = data_of(request)
    instrument = asked.instrument
    holdings: tuple[Holding, ...] | None = None
    if asked.traded:
        holdings = (
            await data.holdings.summary(asked.display, instrument_id=instrument.id)
        ).holdings
    position = await _position(request, asked, shown, holdings)
    held = next(
        (
            holding
            for holding in holdings or ()
            if holding.instrument_id == instrument.id and holding.quantity > 0
        ),
        None,
    )
    # The price the summary just valued the holding at, or else the one the page asked
    # for, as it is remembered: no source is asked for a price for this alone.
    quote = data.quotes.remembered(instrument.id) if held is None else held.quote
    stored, trades, alerts = await asyncio.to_thread(
        _read_splits, request, instrument, shown, quote, holdings or ()
    )
    return _Counted(holdings, position, stored, trades, alerts)


async def trades_changed(
    request: Request, instrument_id: int, portfolio_id: int | None, said: tuple[str, ...] = ()
) -> HTMLResponse:
    """What a change to the trades of a stock is answered with on its own page, with
    scripts on: your trades, for the place of the old ones, and with them every other
    part that counts the same shares, each for its own place. All of it is read here,
    after the change was written.

    ``portfolio_id`` is the portfolio the page shows; one that is no longer there is
    answered as all of them. ``said`` is what the change has to say for itself.
    """
    asked = await _asked(request, instrument_id, None)
    try:
        counted = await _counted_again(request, asked, portfolio_id)
    except HTTPException:
        if portfolio_id is None:
            raise
        portfolio_id = None
        counted = await _counted_again(request, asked, None)
    page = render(
        request,
        "_after_trade.html",
        trades=counted.trades,
        trades_at=TradesAt("stock", TRADES_ID, portfolio_id, portfolio_id),
        trades_said=said,
        position=counted.position,
        alerts=counted.alerts,
        splits=counted.splits,
        dividends=await _dividends(request, asked, portfolio_id),
        instrument_id=instrument_id,
    )
    # The form asked for its own place, for what is refused. This is all the trades.
    page.headers["HX-Retarget"] = f"#{TRADES_ID}"
    page.headers["HX-Reswap"] = "outerHTML"
    # The chart marks each trade, draws what a share cost and the targets that follow
    # it: it is not sent with this answer, and asks for itself again when it hears this.
    page.headers["HX-Trigger"] = ALERTS_CHANGED
    return page


def _only_alerts(
    request: Request, instrument: Instrument, quote: Quote | None, holdings: Sequence[Holding]
) -> AlertsView:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return _alerts(request, session, instrument, quote, holdings)


async def alerts_changed(
    request: Request,
    instrument_id: int,
    *,
    row: int | None = None,
    edited: int | None = None,
    deleted: bool = False,
) -> HTMLResponse:
    """What a change to the alerts of a stock is answered with on its own page, with
    scripts on: read after the change was written. A 404 for a stock that is not stored.

    An alert that was added is answered with all the alerts of the stock, for the
    place of the old ones. What changes an alert that is there is answered with no
    more than changed (_stock_alerts_changed.html), so that a form open to add an
    alert, or to edit another, is left as it is, with what was typed:

    - ``row``, an alert paused, resumed or switched back on: its row, for the place
      of the old one, which is what its button asked for;
    - ``edited``, an alert whose form was saved: the place of the form, empty again,
      which is what the form asked for, and the row sent to its own place;
    - ``deleted``: nothing, so that the row that asked is taken out.

    With each goes the track, for its own place. When the alert is not among the rows
    any more, and when the last one was deleted, the answer is the track and the rows
    alone, for their place: it says there is none, and still holds nothing of what
    adds an alert.

    Each target's distance is measured from the price the page asked for last, as it
    is remembered: no source is asked for a price for this. The answer names what
    happened (``ALERTS_CHANGED``), for whatever else on the page shows a target: the
    chart hears it, and asks for itself again (_chart.html).
    """
    asked = await _asked(request, instrument_id, None)
    data = data_of(request)
    holdings: tuple[Holding, ...] = ()
    if asked.traded:
        # Whether any is held, and what a share cost: neither needs a price.
        holdings = (
            await data.holdings.summary(asked.display, instrument_id=instrument_id, priced=False)
        ).holdings
    alerts = await asyncio.to_thread(
        _only_alerts, request, asked.instrument, data.quotes.remembered(instrument_id), holdings
    )
    one = row if row is not None else edited
    changed = next((alert for alert in alerts.rows if alert.id == one), None)
    if one is None and not deleted:
        page = render(request, "_stock_alerts.html", alerts=alerts)
        # The form asked for its own place, for what is refused. This is all the alerts.
        page.headers["HX-Retarget"] = f"#{STOCK_ALERTS_ID}"
        page.headers["HX-Reswap"] = "outerHTML"
    elif (changed is None and not deleted) or not alerts.rows:
        page = render(request, "_stock_alerts_list.html", alerts=alerts)
        page.headers["HX-Retarget"] = f"#{STOCK_ALERTS_LIST_ID}"
        page.headers["HX-Reswap"] = "outerHTML"
    else:
        page = render(
            request,
            "_stock_alerts_changed.html",
            alerts=alerts,
            alert=changed,
            closes=edited is not None,
        )
    page.headers["HX-Trigger"] = ALERTS_CHANGED
    return page


def _only_trades(
    request: Request, instrument_id: int, portfolio_id: int | None, error: str
) -> HTMLResponse | None:
    """For a worker thread: it reads the database. None for a stock that is not stored."""
    with request.app.state.session_factory() as session:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            return None
        return render(
            request,
            "_trades_table.html",
            422,
            trades=stock_view.trade_rows(
                session,
                instrument,
                None,
                today=_today(request, instrument),
                locale=locale_of(request),
            ),
            trades_at=TradesAt("stock", TRADES_ID, portfolio_id, portfolio_id),
            trades_error=error,
            instrument_id=instrument_id,
        )


async def trades_unchanged(
    request: Request, instrument_id: int, portfolio_id: int | None, error: str
) -> HTMLResponse:
    """What a change to the trades of a stock that was refused is answered with on its
    own page: 422 and your trades as they are, with the sentence saying why. Nothing
    was changed, so nothing else is new."""
    found = await asyncio.to_thread(_only_trades, request, instrument_id, portfolio_id, error)
    if found is None:
        raise HTTPException(status_code=404)
    return found


def _ratio(new: str, old: str) -> tuple[int, int] | None:
    """The two sides of a split as they were typed: ``(ratio_from, ratio_to)``. None
    unless each is a whole number. Whether they make a split is the service's to say."""
    if _WHOLE.fullmatch(new.strip()) is None or _WHOLE.fullmatch(old.strip()) is None:
        return None
    return int(old), int(new)


def _no_ratio() -> str:
    return _("Write each side of a split as a whole number, like 3 and 1.")


@router.post("/stocks/{instrument_id}/splits")
async def add_split(
    request: Request,
    instrument_id: PathNumber,
    ex_date: _Typed = "",
    new: _Typed = "",
    old: _Typed = "",
    portfolio: _Typed = "",
) -> Response:
    """Store a split no source reported: ``new`` shares for every ``old`` ones.

    One that would stand beside its twin is refused with the sentence alone: here two
    splits of one ratio that close together are never offered as two.
    """
    asked = await _pays(request, instrument_id)
    typed = SplitTyped(ex_date=ex_date.strip(), new=new.strip(), old=old.strip())
    ratio = _ratio(new, old)
    try:
        day = parse_day(ex_date)
    except DayError as error:
        return await _split_refused(
            request, asked, _shown(portfolio), error.message, opened="add", typed=typed
        )
    if ratio is None:
        return await _split_refused(
            request, asked, _shown(portfolio), _no_ratio(), opened="add", typed=typed
        )
    splits = data_of(request).splits
    return await _change_splits(
        request,
        asked,
        portfolio,
        lambda: splits.add_manual(instrument_id, day, *ratio),
        opened="add",
        typed=typed,
    )


@router.post("/stocks/{instrument_id}/splits/{ex_date}/correct")
async def correct_split(
    request: Request,
    instrument_id: PathNumber,
    ex_date: date,
    new: _Typed = "",
    old: _Typed = "",
    two_splits: _Typed = "",
    portfolio: _Typed = "",
) -> Response:
    """Change the ratio of the stored split on ``ex_date``. With ``two_splits`` it goes
    through beside another of the same ratio close by."""
    asked = await _pays(request, instrument_id)
    typed = SplitTyped(new=new.strip(), old=old.strip())
    opened = ex_date.isoformat()
    ratio = _ratio(new, old)
    if ratio is None:
        return await _split_refused(
            request, asked, _shown(portfolio), _no_ratio(), opened=opened, typed=typed
        )
    splits = data_of(request).splits
    return await _change_splits(
        request,
        asked,
        portfolio,
        lambda: splits.correct(instrument_id, ex_date, *ratio, two_splits=two_splits == "1"),
        again=SplitAsk(
            action=f"{stock_url(instrument_id)}/splits/{opened}/correct",
            fields=(("new", typed.new), ("old", typed.old)),
        ),
        opened=opened,
        typed=typed,
    )


@router.post("/stocks/{instrument_id}/splits/{ex_date}/ignore")
async def ignore_split(
    request: Request, instrument_id: PathNumber, ex_date: date, portfolio: _Typed = ""
) -> Response:
    """Stop the stored split on ``ex_date`` from applying to anything."""
    asked = await _pays(request, instrument_id)
    splits = data_of(request).splits
    return await _change_splits(
        request, asked, portfolio, lambda: splits.ignore(instrument_id, ex_date)
    )


@router.post("/stocks/{instrument_id}/splits/{ex_date}/restore")
async def restore_split(
    request: Request,
    instrument_id: PathNumber,
    ex_date: date,
    two_splits: _Typed = "",
    portfolio: _Typed = "",
) -> Response:
    """Make an ignored split apply again. With ``two_splits`` it goes through beside
    another of the same ratio close by."""
    asked = await _pays(request, instrument_id)
    splits = data_of(request).splits
    return await _change_splits(
        request,
        asked,
        portfolio,
        lambda: splits.restore(instrument_id, ex_date, two_splits=two_splits == "1"),
        again=SplitAsk(
            action=f"{stock_url(instrument_id)}/splits/{ex_date.isoformat()}/restore", fields=()
        ),
    )


# --- the dividends -------------------------------------------------------------------------


def _instrument_of(request: Request, entry_id: int) -> int | None:
    """For a worker thread: it reads the database. The instrument a dividend entry is
    of. None for an entry that is not there."""
    with request.app.state.session_factory() as session:
        entry = session.get(DividendEntry, entry_id)
        return None if entry is None else int(entry.instrument_id)


async def _entry_asked(request: Request, entry_id: int) -> _Asked:
    """What is stored of the instrument a dividend entry is of. A 404 for no such entry."""
    instrument_id = await asyncio.to_thread(_instrument_of, request, entry_id)
    if instrument_id is None:
        raise HTTPException(status_code=404)
    return await _pays(request, instrument_id)


async def _dividend_refused(
    request: Request,
    asked: _Asked,
    portfolio_id: int | None,
    *,
    confirming: tuple[int, DividendTyped] | None = None,
    adding: NewDividend | None = None,
    error: str | None = None,
) -> Response:
    """Answer a change to a dividend that was refused: 422, the form as it was sent
    with its field marked, or the sentence saying why. Nothing was changed."""
    dividends = await _dividends(
        request, asked, portfolio_id, confirming=confirming, adding=adding, error=error
    )
    if is_htmx(request):
        return render(request, "_dividends.html", 422, dividends=dividends)
    return await _page(request, asked, portfolio=portfolio_id, status_code=422, dividends=dividends)


async def _dividend_changed(
    request: Request, asked: _Asked, portfolio_id: int | None, said: tuple[str, ...] = ()
) -> Response:
    """Answer a change to a dividend that was made, from what was read back after it:
    the dividends, and your position, which counts them too."""
    if not is_htmx(request):
        return see_other(_back(asked.instrument.id, portfolio_id, "dividends"))
    return render(
        request,
        "_after_dividend.html",
        dividends=await _dividends(request, asked, portfolio_id, said=said),
        position=await _position(request, asked, portfolio_id, None),
    )


def _amount(
    typed: str, name: str, errors: dict[str, str], request: Request, *, optional: bool = False
) -> Decimal | None:
    """An amount as it was typed into the field ``name``, in the page's number format.

    None for one that cannot be read, which is then noted in ``errors`` under its
    field, and for an ``optional`` one left empty.
    """
    if optional and not typed.strip():
        return None
    try:
        return parse_amount(typed, locale_of(request))
    except AmountError as error:
        errors[name] = error.message
        return None


def _day(typed: str, name: str, errors: dict[str, str], *, optional: bool = False) -> date | None:
    """A day as it was typed into the field ``name``. None for one that cannot be read,
    which is then noted in ``errors`` under its field, and for an ``optional`` one left
    empty."""
    if optional and not typed.strip():
        return None
    try:
        return parse_day(typed)
    except DayError as error:
        errors[name] = error.message
        return None


def _currency_typed(typed: str) -> str | None:
    """A currency as it was typed: its letters in capitals. None when left empty."""
    return typed.strip().upper() or None


def _confirm(
    request: Request,
    entry_id: int,
    received_total: Decimal,
    received_currency: str | None,
    tax_withheld: Decimal | None,
    pay_date: date | None,
) -> None:
    """For a worker thread: the one write of a confirmation."""
    with writing(request) as session:
        dividend_entries.confirm(
            session,
            entry_id,
            received_total=received_total,
            received_currency=received_currency,
            tax_withheld=tax_withheld,
            pay_date=pay_date,
            now=data_of(request).clock.now(),
        )


@router.post("/dividends/{entry_id}/confirm")
async def confirm_dividend(
    request: Request,
    entry_id: PathNumber,
    received_total: _Typed = "",
    received_currency: _Typed = "",
    tax_withheld: _Typed = "",
    pay_date: _Typed = "",
    portfolio: _Typed = "",
) -> Response:
    """Say what was really received for a dividend entry, which makes it confirmed.

    Saved as it stands, an estimate is confirmed; with another amount it is corrected.
    The currency, the tax withheld and the pay date stay as they are when left empty.
    """
    asked = await _entry_asked(request, entry_id)
    shown = _shown(portfolio)
    typed = DividendTyped(
        received_total=received_total.strip(),
        received_currency=received_currency.strip().upper(),
        tax_withheld=tax_withheld.strip(),
        pay_date=pay_date.strip(),
    )
    errors: dict[str, str] = {}
    total = _amount(received_total, "received_total", errors, request)
    tax = _amount(tax_withheld, "tax_withheld", errors, request, optional=True)
    paid = _day(pay_date, "pay_date", errors, optional=True)
    if total is not None and not errors:
        try:
            await asyncio.to_thread(
                _confirm, request, entry_id, total, _currency_typed(received_currency), tax, paid
            )
        except DividendError as error:
            errors[error.field] = error.message
    if errors:
        return await _dividend_refused(
            request,
            asked,
            shown,
            confirming=(entry_id, replace(typed, errors=errors)),
            # What no field is at fault for is said above the list.
            error=errors.get("id"),
        )
    return await _dividend_changed(request, asked, shown)


def _ignore(request: Request, entry_id: int) -> None:
    """For a worker thread: the one write that leaves a dividend out."""
    with writing(request) as session:
        dividend_entries.ignore(session, entry_id, now=data_of(request).clock.now())


@router.post("/dividends/{entry_id}/ignore")
async def ignore_dividend(
    request: Request, entry_id: PathNumber, portfolio: _Typed = ""
) -> Response:
    """Leave a dividend entry out of every total, without deleting it."""
    asked = await _entry_asked(request, entry_id)
    try:
        await asyncio.to_thread(_ignore, request, entry_id)
    except DividendError as error:
        return await _dividend_refused(request, asked, _shown(portfolio), error=error.message)
    return await _dividend_changed(request, asked, _shown(portfolio))


def _restore(request: Request, entry_id: int) -> tuple[int, bool]:
    """For a worker thread: the one write that makes a dividend count again. Answers the
    portfolio it is of, and whether it is an estimate again."""
    with writing(request) as session:
        entry = dividend_entries.restore(session, entry_id, now=data_of(request).clock.now())
        return entry.portfolio_id, entry.status == "estimated"


@router.post("/dividends/{entry_id}/restore")
async def restore_dividend(
    request: Request, entry_id: PathNumber, portfolio: _Typed = ""
) -> Response:
    """Make an ignored dividend entry count again.

    One worked out from a source's dividend is an estimate again, and is worked out
    afresh at once, as the command line does. By the trades and the dividends stored
    now there may be nothing to estimate: then it is gone, and that is said.
    """
    asked = await _entry_asked(request, entry_id)
    try:
        portfolio_id, estimate = await asyncio.to_thread(_restore, request, entry_id)
    except DividendError as error:
        return await _dividend_refused(request, asked, _shown(portfolio), error=error.message)
    said: tuple[str, ...] = ()
    if estimate and asked.ref is not None:
        await dividends_follow(data_of(request), portfolio_id, asked.instrument.id)
        await alerts_follow(data_of(request), asked.instrument.id)
        if await asyncio.to_thread(_instrument_of, request, entry_id) is None:
            said = (
                _(
                    "That dividend was restored, and then removed: by the trades and the "
                    "dividends stored now, there is nothing to estimate."
                ),
            )
    return await _dividend_changed(request, asked, _shown(portfolio), said)


@dataclass(frozen=True)
class _Dividend:
    """A dividend no source reported, as its form was read."""

    portfolio_id: int
    ex_date: date
    per_share: Decimal
    # None: the instrument's own.
    currency: str | None
    received_total: Decimal
    # None: the dividend's own.
    received_currency: str | None
    tax_withheld: Decimal
    pay_date: date | None


def _add(request: Request, instrument_id: int, new: _Dividend) -> None:
    """For a worker thread: the one write that stores a dividend typed by hand.

    The shares it was paid on are not asked for: they are those the portfolio held
    when the ex-date began, by its trades and the splits that apply, as an estimate
    counts them. A portfolio that held none then received no dividend, and is refused.
    """
    data = data_of(request)
    now = data.clock.now()
    with writing(request) as session:
        if session.get(Portfolio, new.portfolio_id) is None:
            raise DividendError("portfolio_id", _("That portfolio is no longer there."))
        instrument = session.get_one(Instrument, instrument_id)
        today = exchange_day_of(session, instrument_id, now, data.exchanges)
        trades = [as_trade(row) for row in trades_of(session, new.portfolio_id, instrument_id)]
        held = shares_on(trades, applying_splits(session, instrument_id, today), new.ex_date)
        with maths():
            # No further than a typed value goes, and none of the zeros a division left.
            held = held.quantize(_SMALLEST_PLACE)
            held = Decimal(0) if held.is_zero() else held.normalize()
        if not held > 0:
            raise DividendError(
                "ex_date",
                _(
                    "That portfolio held none of this when that day began, so it "
                    "received no dividend for it. A buy on the ex-date itself came too late."
                ),
            )
        taken = session.scalar(
            select(DividendEntry.id).where(
                DividendEntry.portfolio_id == new.portfolio_id,
                DividendEntry.instrument_id == instrument_id,
                DividendEntry.ex_date == new.ex_date,
            )
        )
        if taken is not None:
            # Said here: the service's sentence for it names a command to type.
            raise DividendError(
                "ex_date",
                _(
                    "That portfolio already has a dividend of this on that day. Confirm "
                    "that one with what you received, or restore it if it is ignored."
                ),
            )
        dividend_entries.add_manual(
            session,
            portfolio_id=new.portfolio_id,
            instrument_id=instrument_id,
            ex_date=new.ex_date,
            currency=new.currency or instrument.quote_currency,
            per_share=new.per_share,
            shares_held=held,
            received_total=new.received_total,
            received_currency=new.received_currency,
            tax_withheld=new.tax_withheld,
            pay_date=new.pay_date,
            now=now,
        )


@router.post("/stocks/{instrument_id}/dividends")
async def add_dividend(
    request: Request,
    instrument_id: PathNumber,
    portfolio_id: _Typed = "",
    ex_date: _Typed = "",
    per_share: _Typed = "",
    currency: _Typed = "",
    received_total: _Typed = "",
    received_currency: _Typed = "",
    tax_withheld: _Typed = "",
    pay_date: _Typed = "",
    portfolio: _Typed = "",
) -> Response:
    """Store a dividend no source reported, as the user says it was. It is confirmed.

    The amount per share is in the major unit of its currency, as a dividend is
    stored: pounds, also for a share quoted in pence.
    """
    asked = await _pays(request, instrument_id)
    shown = _shown(portfolio)
    typed = NewDividend(
        portfolio_id=portfolio_id.strip(),
        ex_date=ex_date.strip(),
        per_share=per_share.strip(),
        currency=currency.strip().upper(),
        received_total=received_total.strip(),
        received_currency=received_currency.strip().upper(),
        tax_withheld=tax_withheld.strip(),
        pay_date=pay_date.strip(),
    )
    errors: dict[str, str] = {}
    if _NUMBER.fullmatch(typed.portfolio_id) is None:
        errors["portfolio_id"] = _("Choose a portfolio.")
    day = _day(ex_date, "ex_date", errors)
    each = _amount(per_share, "per_share", errors, request)
    total = _amount(received_total, "received_total", errors, request)
    tax = _amount(tax_withheld, "tax_withheld", errors, request, optional=True)
    paid = _day(pay_date, "pay_date", errors, optional=True)
    if not errors and day is not None and each is not None and total is not None:
        new = _Dividend(
            portfolio_id=int(typed.portfolio_id),
            ex_date=day,
            per_share=each,
            currency=_currency_typed(currency),
            received_total=total,
            received_currency=_currency_typed(received_currency),
            tax_withheld=Decimal(0) if tax is None else tax,
            pay_date=paid,
        )
        try:
            await asyncio.to_thread(_add, request, instrument_id, new)
        except DividendError as error:
            errors[error.field] = error.message
    if errors:
        return await _dividend_refused(
            request,
            asked,
            shown,
            adding=replace(typed, errors=errors),
            # What no field of the form is at fault for is said above the list.
            error=next(
                (errors[name] for name in ("id", "instrument_id", "shares_held") if name in errors),
                None,
            ),
        )
    return await _dividend_changed(request, asked, shown)
