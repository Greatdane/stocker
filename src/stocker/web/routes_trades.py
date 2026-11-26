"""Trades, kept from the pages: one is added, edited and deleted.

The form opens in place, under the trades of a stock on its own page or of a row of the
Holdings page, and without scripts on a page of its own. It is sent and answered:
nothing on a page changes before the server has said what it did. What was done is
answered with the page the form was opened on, read again from the database, never
with the form's own values; what is refused, with 422 and the form as it was typed,
the sentence saying why beside its field.

The price is typed in the major unit of the stock's currency, as a trade stores it:
pounds, also for a share quoted in pence. Two things help with it. Choosing a day asks
for that day's close, which the page puts in the field unless something was typed
there. It is the stored close as the share traded that day (``close_on``): only what
is stored is read, and no source is asked, so the form never waits for one. And a
price of a share quoted in a smaller unit that is far above what it is set beside is
asked about before anything is stored, since a price typed in pence would make a
holding cost a hundred times too much.

Saving a new trade does what ``stocker trade add`` does, in its order: the splits of a
share or a fund are fetched first, since a sell of shares that a split made is covered
only once the split is stored; then the trade is written, in one transaction on a
worker thread; then the dividend estimates follow.
"""

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Annotated, cast, get_args

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from stocker.after_trade import alerts_follow, dividends_follow, splits_synced
from stocker.datalayer import DataLayer
from stocker.db.models import CorporateAction, Instrument, Portfolio, PriceSeries, Transaction
from stocker.domain.dividend_maths import close_as_traded
from stocker.domain.exact import MAX_PLACES, from_fraction, maths, places
from stocker.domain.lots import Side, split_factor
from stocker.i18n import (
    AmountError,
    DayError,
    _,
    format_date,
    format_money_in_full,
    format_number,
    format_quoted,
    format_typed,
    parse_amount,
    parse_day,
)
from stocker.providers.registry import Credit
from stocker.services.corporate_actions import applying_splits, exchange_day
from stocker.services.instruments import display_symbol
from stocker.services.portfolios import list_portfolios
from stocker.services.splits import SPLITTABLE
from stocker.services.trades import (
    HOLDABLE,
    NewTrade,
    TradeError,
    add_trade,
    delete_trade,
    edit_trade,
)
from stocker.web import routes_holdings, routes_stock
from stocker.web.holdings_view import By
from stocker.web.pages import data_of, is_htmx, locale_of, render, see_other, stock_url, writing

router = APIRouter()

# The longest note a trade can carry.
MAX_NOTE_LENGTH = 200
# As many decimals as a close is shown and offered with. A stored close times a
# split's ratio can have no last digit.
CLOSE_PLACES = 6
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]
# The number of a portfolio or a stock, as a form carries it.
_NUMBER = re.compile(r"[0-9]{1,9}")
# The ``id`` of the part of a page a form was opened under: your trades on a stock's
# page, or those of one row of the Holdings page.
_SLOT = re.compile(r"trades(-[0-9]{1,9}-[0-9]{1,9})?")
_SIDES: tuple[str, ...] = get_args(Side)
# The fields of the form a refused trade can name, as ``TradeError.field`` names them.
_FIELDS = frozenset(
    {
        "portfolio_id",
        "side",
        "trade_date",
        "quantity",
        "price",
        "fees",
        "fee_currency",
        "paid_currency",
        "paid_total",
        "fx_rate",
        "note",
    }
)


# --- the close of a day ---------------------------------------------------------------------


@dataclass(frozen=True)
class _Close:
    """The close of one day as the share traded that day, and whose bars it is from."""

    price: Decimal
    provider: str


def _read_close(data: DataLayer, instrument: Instrument, day: date) -> _Close | None:
    """For a worker thread: it reads the database, and asks no source."""
    at = datetime(day.year, day.month, day.day, tzinfo=UTC)
    bars = data.history.stored_bars(instrument.id, "1d", at, at)
    if not bars:
        return None
    with data.session_factory() as session:
        series = session.get(PriceSeries, (instrument.id, "1d"))
        if series is None:
            return None
        through = series.adjusted_through
        unsure = session.scalar(
            select(CorporateAction.id).where(
                CorporateAction.instrument_id == instrument.id,
                CorporateAction.type == "split",
                CorporateAction.ex_date > day,
                CorporateAction.ex_date <= through,
                CorporateAction.status != "applied",
            )
        )
        if unsure is not None:
            # The stored prices are adjusted for what their source knows, and not for
            # a split that was typed, changed or ignored here: nothing says what
            # basis this close is on, as for the check of a dividend's unit.
            return None
        today = exchange_day(data.clock.now(), instrument.mic, data.exchanges)
        splits = applying_splits(session, instrument.id, today)
        return _Close(close_as_traded(bars[0].close, splits, day, through), series.provider)


async def close_on(data: DataLayer, instrument: Instrument, day: date) -> Decimal | None:
    """The stored daily close of ``day`` as the share traded that day, in the major unit.

    A stored close has the splits up to the day its series is adjusted through worked
    in. It is multiplied back by those after ``day``, so that a day before a split
    gets the price the share really traded at, which is what a trade stores.

    None when no bar is stored for the day: a weekend, a holiday, today before the
    close, no history. Never the close of the nearest other day. None too when a split
    after the day is one the source's prices may not have (typed by hand, corrected or
    ignored): the close is then on a basis nothing states.

    Only what is stored is read. No source is asked, however old what is stored is: a
    form must not wait for one. The stock's page and the dividend estimates of what is
    held have both brought the daily bars up to date before a trade is typed.
    """
    found = await asyncio.to_thread(_read_close, data, instrument, day)
    return None if found is None else found.price


def _shown_close(price: Decimal) -> Decimal:
    """A close as it is shown and offered: with ``CLOSE_PLACES`` decimals at most."""
    if places(price) <= CLOSE_PLACES:
        return price
    with maths():
        return price.quantize(Decimal(1).scaleb(-CLOSE_PLACES))


@dataclass(frozen=True)
class CloseView:
    """The close of the chosen day, for the place under the price."""

    # As it is typed into the price: in the major unit, in the page's number format.
    typed: str
    sentence: str
    # What the source of the bars asks to be shown beside a price of its own.
    credit: Credit | None


def _close_view(
    found: _Close, instrument: Instrument, day: date, data: DataLayer, locale: str
) -> CloseView:
    price = _shown_close(found.price)
    currency = instrument.quote_currency
    major = format_money_in_full(price, currency, locale)
    quoted = format_quoted(price, currency, instrument.quote_unit_scale, locale)
    source = data.quotes.source_name(found.provider)
    if instrument.quote_unit_scale > 1 and quoted != major:
        sentence = _("The close on {date} was {price} ({quoted}), from {source}.").format(
            date=format_date(day, locale), price=major, quoted=quoted, source=source
        )
    else:
        sentence = _("The close on {date} was {price}, from {source}.").format(
            date=format_date(day, locale), price=major, source=source
        )
    return CloseView(
        typed=format_typed(price, locale),
        sentence=sentence,
        credit=data.quotes.price_credit(found.provider),
    )


def _instrument(request: Request, instrument_id: int) -> Instrument | None:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        found: Instrument | None = session.get(Instrument, instrument_id)
        return found


@router.get("/trades/close")
async def day_close(
    request: Request,
    instrument: int,
    day: Annotated[str, Query(alias="date")] = "",
    trade_date: str = "",
) -> HTMLResponse:
    """The close of one day, for the place under the form's price: what the page puts
    in the field unless something was typed there, and the sentence saying where it is
    from. The day is the form's own field (``trade_date``) or ``date``.

    With no close stored for the day, and for what is no day, the place comes back
    empty: nothing is filled in and nothing is said.
    """
    stored = await asyncio.to_thread(_instrument, request, instrument)
    if stored is None:
        raise HTTPException(status_code=404)
    data = data_of(request)
    try:
        chosen = parse_day(day or trade_date)
    except DayError:
        return render(request, "_trade_close.html", close=None)
    found = await asyncio.to_thread(_read_close, data, stored, chosen)
    close = None if found is None else _close_view(found, stored, chosen, data, locale_of(request))
    return render(request, "_trade_close.html", close=close)


# --- the form -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Where:
    """The page a form was opened on, as the form carries it: what is answered once a
    trade is saved is that page, read again."""

    # "stock" for a stock's own page, "holdings" for a row of the Holdings page, and
    # nothing for the form's own page.
    origin: str = ""
    # The ``id`` of the part of the page the form was opened under.
    slot: str = ""
    # The portfolio that page shows. None for all of them.
    shown: int | None = None
    by: By = routes_holdings.DEFAULT_BY


def _where(origin: str, slot: str, shown: str, by: str) -> Where:
    """What a request says of the page it came from. Anything it should not say is
    taken as not said."""
    if origin not in ("stock", "holdings") or _SLOT.fullmatch(slot) is None:
        return Where()
    return Where(
        origin=origin,
        slot=slot,
        shown=int(shown) if _NUMBER.fullmatch(shown.strip()) else None,
        by="currency" if by == "currency" else routes_holdings.DEFAULT_BY,
    )


@dataclass(frozen=True)
class TradeTyped:
    """A trade as it was typed into the form, or as the stored one is written into it."""

    portfolio_id: str = ""
    side: str = "buy"
    trade_date: str = ""
    quantity: str = ""
    price: str = ""
    fees: str = ""
    fee_currency: str = ""
    paid_currency: str = ""
    paid_total: str = ""
    fx_rate: str = ""
    note: str = ""
    # The sentence beside each field that was refused, by the field's name.
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Question:
    """What is asked before a price that looks typed in the smaller unit is stored."""

    sentence: str
    # The price that is asked about, as it was typed.
    asked: str
    # The smaller price, as it would be typed, and what the two buttons say.
    meant: str
    use: str
    keep: str


@dataclass(frozen=True)
class TradeForm:
    """The form that adds a trade or edits one, as a page shows it."""

    # Where it is sent.
    action: str
    editing: bool
    instrument_id: int
    name: str
    ticker: str
    # The currency the price is typed in: the stock's own, in its major unit.
    currency: str
    # Every portfolio's id and name, to choose from. Empty for a trade that is edited:
    # it stays in its own, which ``portfolio`` names.
    portfolios: tuple[tuple[int, str], ...]
    portfolio: str
    typed: TradeTyped
    where: Where
    # Where to go to leave the form.
    back: str
    # What the ids of its fields begin with: several forms can be on one page.
    prefix: str
    # For a share quoted in a smaller unit: its latest price both ways.
    unit_hint: str | None = None
    question: Question | None = None
    # What is said above the form: that the splits could not be fetched.
    said: tuple[str, ...] = ()
    # What no field is at fault for.
    error: str | None = None

    @property
    def side(self) -> str:
        """The kind of trade that is chosen: one of the three, whatever was sent."""
        return self.typed.side if self.typed.side in _SIDES else "buy"

    @property
    def touched(self) -> bool:
        """Whether the price is the user's own: a close never takes its place."""
        return bool(self.typed.price)


@dataclass(frozen=True)
class NoForm:
    """What stands in the form's place when there is no trade to type: one sentence."""

    sentence: str
    # Whether the sentence sends the reader to the portfolios, to add one.
    to_portfolios: bool = False


@dataclass(frozen=True)
class _Setting:
    """What the database says of the stock a trade is in, before the form is shown."""

    instrument: Instrument
    portfolios: tuple[tuple[int, str], ...]


def _setting(request: Request, instrument_id: int) -> _Setting | None:
    """For a worker thread: it reads the database. None for a stock that is not stored."""
    with request.app.state.session_factory() as session:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            return None
        return _Setting(
            instrument=instrument,
            portfolios=tuple((row.id, row.name) for row in list_portfolios(session)),
        )


@dataclass(frozen=True)
class _StoredTrade:
    """A stored trade, with the stock and the portfolio it is in."""

    setting: _Setting
    portfolio_id: int
    portfolio: str
    typed: TradeTyped


def _stored_trade(request: Request, trade_id: int) -> _StoredTrade | None:
    """For a worker thread: it reads the database. None for a trade that is not there."""
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        row = session.get(Transaction, trade_id)
        if row is None:
            return None
        # The table keeps both there as long as the trade is.
        instrument = session.get_one(Instrument, row.instrument_id)
        portfolio = session.get_one(Portfolio, row.portfolio_id)
        quote = instrument.quote_currency

        def number(value: Decimal | None) -> str:
            return "" if value is None else format_typed(value, locale)

        return _StoredTrade(
            setting=_Setting(instrument=instrument, portfolios=()),
            portfolio_id=portfolio.id,
            portfolio=portfolio.name,
            typed=TradeTyped(
                portfolio_id=str(portfolio.id),
                side=row.side,
                trade_date=row.trade_date.isoformat(),
                quantity=number(row.quantity),
                price=number(row.price),
                fees=number(row.fees),
                # Each is said only when it is another than the stock's own.
                fee_currency="" if row.fee_currency == quote else row.fee_currency,
                paid_currency="" if row.paid_currency == quote else row.paid_currency,
                paid_total=number(row.paid_total),
                fx_rate=number(row.fx_rate),
                note=row.note,
            ),
        )


def _back(instrument_id: int, where: Where) -> str:
    """Where leaving the form goes, and a trade saved without scripts: the page the
    form was opened on, or else the stock's own, at its trades."""
    if where.origin == "holdings":
        return routes_holdings.address(where.shown, where.by)
    query = "" if where.shown is None else f"?portfolio={where.shown}"
    return f"{stock_url(instrument_id)}{query}#{routes_stock.TRADES_ID}"


def _unit_hint(request: Request, instrument: Instrument) -> str | None:
    """For a share quoted in a smaller unit, its latest price both ways, so that the
    unit the price is typed in is plain. None when no price of it is remembered: no
    source is asked for one for this."""
    if instrument.quote_unit_scale <= 1:
        return None
    quote = data_of(request).quotes.remembered(instrument.id)
    if quote is None or quote.currency != instrument.quote_currency:
        return None
    locale = locale_of(request)
    major = format_money_in_full(quote.price, quote.currency, locale)
    quoted = format_quoted(quote.price, quote.currency, instrument.quote_unit_scale, locale)
    if quoted == major:
        return None
    return _("This share is quoted in a smaller unit: {quoted} is {major}.").format(
        quoted=quoted, major=major
    )


def _form(
    request: Request,
    setting: _Setting,
    typed: TradeTyped,
    where: Where,
    *,
    trade_id: int | None = None,
    portfolio: str = "",
    question: Question | None = None,
    said: tuple[str, ...] = (),
) -> TradeForm | NoForm:
    """The form for a trade in the stock, or the sentence that stands in its place."""
    instrument = setting.instrument
    if instrument.kind not in HOLDABLE:
        return NoForm(
            _(
                "{ticker} cannot be traded here: an index or a currency pair can be "
                "watched, not held."
            ).format(ticker=instrument.ticker)
        )
    if trade_id is None and not setting.portfolios:
        return NoForm(_("Add a portfolio to begin."), to_portfolios=True)
    return TradeForm(
        action="/trades" if trade_id is None else f"/trades/{trade_id}",
        editing=trade_id is not None,
        instrument_id=instrument.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        currency=instrument.quote_currency,
        portfolios=setting.portfolios,
        portfolio=portfolio,
        typed=typed,
        where=where,
        back=_back(instrument.id, where),
        prefix=f"{where.slot or 'trade'}-f",
        unit_hint=_unit_hint(request, instrument),
        question=question,
        said=said,
        error=next(
            (said for name, said in typed.errors.items() if name not in _FIELDS),
            None,
        ),
    )


def _gone() -> NoForm:
    return NoForm(_("That trade is no longer there."))


def _answer(
    request: Request, form: TradeForm | NoForm, status_code: int = 200, *, editing: bool = False
) -> HTMLResponse:
    """The form, or what stands in its place: alone for HTMX, which puts it where the
    form is, and otherwise on a page of its own."""
    template = "_trade_form.html" if is_htmx(request) else "trade.html"
    return render(request, template, status_code, form=form, editing=editing, search=None)


@router.get("/trades/new")
async def new_trade(
    request: Request,
    instrument: int | None = None,
    portfolio: int | None = None,
    origin: str = "",
    slot: str = "",
    shown: str = "",
    by: str = "",
) -> HTMLResponse:
    """The form that adds a trade in ``instrument``, ``portfolio`` chosen first.

    With no stock named, the page looks for one: the search, whose every result opens
    this form for it. A 404 for a stock that is not stored.
    """
    if instrument is None:
        then = "trade" if portfolio is None else f"trade:{portfolio}"
        return render(request, "trade.html", form=None, editing=False, search=then)
    setting = await asyncio.to_thread(_setting, request, instrument)
    if setting is None:
        raise HTTPException(status_code=404)
    first = "" if portfolio is None else str(portfolio)
    if not first and len(setting.portfolios) == 1:
        first = str(setting.portfolios[0][0])
    return _answer(
        request,
        _form(request, setting, TradeTyped(portfolio_id=first), _where(origin, slot, shown, by)),
    )


@router.get("/trades/{trade_id}/edit")
async def edit_form(
    request: Request,
    trade_id: int,
    origin: str = "",
    slot: str = "",
    shown: str = "",
    by: str = "",
) -> HTMLResponse:
    """The form that edits a stored trade, with the trade written into it.

    For a trade that is no longer there, the sentence saying so in the form's place:
    to HTMX with 200, so that it is shown, and otherwise on a page with 404.
    """
    where = _where(origin, slot, shown, by)
    stored = await asyncio.to_thread(_stored_trade, request, trade_id)
    if stored is None:
        return _answer(request, _gone(), 200 if is_htmx(request) else 404, editing=True)
    form = _form(
        request,
        stored.setting,
        stored.typed,
        where,
        trade_id=trade_id,
        portfolio=stored.portfolio,
    )
    return _answer(request, form, editing=True)


# --- reading what was typed -----------------------------------------------------------------


def _amount(
    typed: str,
    name: str,
    errors: dict[str, str],
    locale: str,
    *,
    optional: bool = False,
    allow_zero: bool = True,
) -> Decimal | None:
    """An amount as it was typed into the field ``name``, in the page's number format.

    None for one that cannot be read, which is then noted in ``errors`` under its
    field, and for an ``optional`` one left empty.
    """
    if optional and not typed.strip():
        return None
    try:
        return parse_amount(typed, locale, allow_zero=allow_zero)
    except AmountError as error:
        errors[name] = error.message
        return None


def _currency(typed: str) -> str | None:
    """A currency as it was typed: its letters in capitals. None when left empty."""
    return typed.strip().upper() or None


def _read(typed: TradeTyped, instrument_id: int, locale: str) -> NewTrade | dict[str, str]:
    """The trade the form says, or what is wrong with each field that cannot be read.

    Whether the trade can be right is the service's to say: here each field is only
    read. An amount is read in the page's number format, and never rounded.
    """
    errors: dict[str, str] = {}
    if _NUMBER.fullmatch(typed.portfolio_id) is None:
        errors["portfolio_id"] = _("Choose a portfolio.")
    if typed.side not in _SIDES:
        errors["side"] = _("Choose bought, sold or received.")
    day: date | None = None
    try:
        day = parse_day(typed.trade_date)
    except DayError as error:
        errors["trade_date"] = error.message
    quantity = _amount(typed.quantity, "quantity", errors, locale, allow_zero=False)
    price = _amount(typed.price, "price", errors, locale)
    fees = _amount(typed.fees, "fees", errors, locale, optional=True)
    total = _amount(typed.paid_total, "paid_total", errors, locale, optional=True)
    rate = _amount(typed.fx_rate, "fx_rate", errors, locale, optional=True)
    if len(typed.note) > MAX_NOTE_LENGTH:
        errors["note"] = _("Keep the note to {limit} characters or fewer.").format(
            limit=format_number(Decimal(MAX_NOTE_LENGTH), locale)
        )
    if errors or day is None or quantity is None or price is None:
        return errors
    return NewTrade(
        portfolio_id=int(typed.portfolio_id),
        instrument_id=instrument_id,
        side=cast(Side, typed.side),
        trade_date=day,
        quantity=quantity,
        price=price,
        fees=Decimal(0) if fees is None else fees,
        fee_currency=_currency(typed.fee_currency),
        paid_currency=_currency(typed.paid_currency),
        paid_total=total,
        fx_rate=rate,
        note=typed.note,
    )


# --- a price in the wrong unit --------------------------------------------------------------


def _splits_factor(data: DataLayer, instrument: Instrument, day: date) -> Fraction:
    """For a worker thread: it reads the database. What a count of shares made on
    ``day`` is multiplied by to be as shares are counted today."""
    today = exchange_day(data.clock.now(), instrument.mic, data.exchanges)
    with data.session_factory() as session:
        return split_factor(applying_splits(session, instrument.id, today), day)


async def _question(request: Request, instrument: Instrument, new: NewTrade) -> Question | None:
    """What to ask before ``new`` is stored, when its price looks typed in the smaller
    unit its share is quoted in: pence for pounds. None when there is nothing to ask.

    The price is set beside the close of the trade's day, as the share traded then,
    or, with no close stored for that day, beside the latest price that is remembered,
    as shares were counted on that day. It is asked about when it is at least half as
    many times that as the smaller unit goes into the larger: fifty times, for pence.
    With neither a close nor a price there is nothing to set it beside.
    """
    scale = instrument.quote_unit_scale
    if scale <= 1:
        return None
    data = data_of(request)
    locale = locale_of(request)
    currency = instrument.quote_currency
    beside = await close_on(data, instrument, new.trade_date)
    closed = beside is not None
    # The latest price as it is, when that is not what the trade is set beside: a
    # split came since the trade's day.
    latest: Decimal | None = None
    if beside is None:
        quote = data.quotes.remembered(instrument.id)
        if quote is None or quote.currency != currency:
            return None
        factor = await asyncio.to_thread(_splits_factor, data, instrument, new.trade_date)
        with maths():
            beside = from_fraction(Fraction(quote.price) * factor)
        if factor != 1:
            latest = quote.price
    with maths():
        if not beside > 0 or new.price * 2 < beside * scale:
            return None
        smaller = new.price / scale
    if places(smaller) > MAX_PLACES:
        # Nothing smaller could be stored as it is.
        return None
    typed = format_money_in_full(new.price, currency, locale)
    meant = format_money_in_full(smaller, currency, locale)
    shown = format_money_in_full(_shown_close(beside), currency, locale)
    if closed:
        sentence = _(
            "{typed} a share is far above the {close} it closed at that day. "
            "Did you mean {smaller}?"
        ).format(typed=typed, close=shown, smaller=meant)
    elif latest is None:
        sentence = _(
            "{typed} a share is far above its latest price of {price}. Did you mean {smaller}?"
        ).format(typed=typed, price=shown, smaller=meant)
    else:
        sentence = _(
            "{typed} a share is far above its latest price, {price}, which is {then} a "
            "share as shares were counted on {day}. Did you mean {smaller}?"
        ).format(
            typed=typed,
            price=format_money_in_full(latest, currency, locale),
            then=shown,
            day=format_date(new.trade_date, locale),
            smaller=meant,
        )
    return Question(
        sentence=sentence,
        asked="",
        meant=format_typed(smaller, locale),
        use=_("Use {price}").format(price=meant),
        keep=_("Keep {price}").format(price=typed),
    )


# --- saving ---------------------------------------------------------------------------------


def _store(request: Request, trade_id: int | None, new: NewTrade) -> None:
    """For a worker thread: the one write that adds a trade, or changes the stored one."""
    data = data_of(request)
    locale = locale_of(request)
    with writing(request) as session:
        if trade_id is None:
            add_trade(session, new, now=data.clock.now(), locale=locale)
        else:
            edit_trade(session, trade_id, new, now=data.clock.now(), locale=locale)


async def _saved(
    request: Request, instrument_id: int, where: Where, said: tuple[str, ...] = ()
) -> Response:
    """Answer a change to a trade that was made with the page it was made on, read
    back after it. Without scripts, by sending the browser to that page."""
    if where.origin == "holdings":
        return await routes_holdings.trades_changed(request, where.shown, where.by, said)
    if not is_htmx(request):
        return see_other(_back(instrument_id, where))
    if where.origin == "stock":
        return await routes_stock.trades_changed(request, instrument_id, where.shown, said)
    # The form's own page, with scripts on: on to the stock's.
    return Response(status_code=200, headers={"HX-Redirect": _back(instrument_id, where)})


async def _save(
    request: Request,
    setting: _Setting,
    typed: TradeTyped,
    where: Where,
    *,
    trade_id: int | None = None,
    portfolio: str = "",
    confirmed: bool,
    asked: str,
    price_meant: str,
) -> Response:
    """Store the trade the form says, or change the stored one into it, and answer.

    ``confirmed`` says the price is meant as it is typed, and ``price_meant`` is the
    smaller one to store in its place. Each answers the question about the price
    ``asked``: once another price is in the field, it answers nothing.
    """
    instrument = setting.instrument
    locale = locale_of(request)
    data = data_of(request)
    editing = trade_id is not None
    same_price = not asked.strip() or asked.strip() == typed.price.strip()
    if price_meant.strip() and asked.strip() and same_price:
        typed = replace(typed, price=price_meant.strip())
        confirmed = False

    def form(
        errors: Mapping[str, str],
        question: Question | None = None,
        said: tuple[str, ...] = (),
    ) -> TradeForm | NoForm:
        return _form(
            request,
            setting,
            replace(typed, errors=errors),
            where,
            trade_id=trade_id,
            portfolio=portfolio,
            question=question,
            said=said,
        )

    if instrument.kind not in HOLDABLE:
        return _answer(request, form({}), 422, editing=editing)
    new = _read(typed, instrument.id, locale)
    if isinstance(new, dict):
        return _answer(request, form(new), 422, editing=editing)
    if not editing and new.portfolio_id not in dict(setting.portfolios):
        # Before the splits are fetched: a trade that goes nowhere stores nothing.
        gone = {"portfolio_id": _("That portfolio is no longer there.")}
        return _answer(request, form(gone), 422, editing=editing)
    if not (confirmed and same_price):
        question = await _question(request, instrument, new)
        if question is not None:
            # Asked, and nothing stored: neither is anybody asked for the splits yet.
            asking = replace(question, asked=typed.price.strip())
            return _answer(request, form({}, asking), editing=editing)
    said: tuple[str, ...] = ()
    # Before the trade is checked: a sell of shares a split made is covered only once
    # the split is stored. A stored trade that is changed is checked against the
    # splits stored already, as when one is deleted.
    if (
        not editing
        and instrument.kind in SPLITTABLE
        and not await splits_synced(data, instrument.id)
    ):
        said = (
            _(
                "The splits and dividends of {id} could not be fetched just now. "
                "They will be at the next sync."
            ).format(id=display_symbol(instrument)),
        )
    try:
        await asyncio.to_thread(_store, request, trade_id, new)
    except TradeError as error:
        if error.field == "id":
            return _answer(request, _gone(), 422, editing=True)
        # A sell may be refused only for want of a split that could not be fetched.
        return _answer(request, form({error.field: error.message}, said=said), 422, editing=editing)
    # Of every portfolio after a new trade: the sync above may have stored a dividend
    # or a split that another portfolio's estimates must follow too.
    await dividends_follow(data, new.portfolio_id if editing else None, instrument.id)
    # The cost of what is held has changed, and with it what an alert on it follows.
    await alerts_follow(data, instrument.id)
    return await _saved(request, instrument.id, where, said)


@router.post("/trades")
async def add(
    request: Request,
    instrument_id: _Typed = "",
    portfolio_id: _Typed = "",
    side: _Typed = "",
    trade_date: _Typed = "",
    quantity: _Typed = "",
    price: _Typed = "",
    fees: _Typed = "",
    fee_currency: _Typed = "",
    paid_currency: _Typed = "",
    paid_total: _Typed = "",
    fx_rate: _Typed = "",
    note: _Typed = "",
    confirmed: _Typed = "",
    asked: _Typed = "",
    price_meant: _Typed = "",
    origin: _Typed = "",
    slot: _Typed = "",
    shown: _Typed = "",
    by: _Typed = "",
) -> Response:
    """Add a trade. A 404 for a stock that is not stored."""
    setting = None
    if _NUMBER.fullmatch(instrument_id.strip()) is not None:
        setting = await asyncio.to_thread(_setting, request, int(instrument_id))
    if setting is None:
        raise HTTPException(status_code=404)
    typed = TradeTyped(
        portfolio_id=portfolio_id.strip(),
        side=side.strip(),
        trade_date=trade_date.strip(),
        quantity=quantity.strip(),
        price=price.strip(),
        fees=fees.strip(),
        fee_currency=fee_currency.strip().upper(),
        paid_currency=paid_currency.strip().upper(),
        paid_total=paid_total.strip(),
        fx_rate=fx_rate.strip(),
        note=note.strip(),
    )
    return await _save(
        request,
        setting,
        typed,
        _where(origin, slot, shown, by),
        confirmed=confirmed == "1",
        asked=asked,
        price_meant=price_meant,
    )


@router.post("/trades/{trade_id}")
async def edit(
    request: Request,
    trade_id: int,
    side: _Typed = "",
    trade_date: _Typed = "",
    quantity: _Typed = "",
    price: _Typed = "",
    fees: _Typed = "",
    fee_currency: _Typed = "",
    paid_currency: _Typed = "",
    paid_total: _Typed = "",
    fx_rate: _Typed = "",
    note: _Typed = "",
    confirmed: _Typed = "",
    asked: _Typed = "",
    price_meant: _Typed = "",
    origin: _Typed = "",
    slot: _Typed = "",
    shown: _Typed = "",
    by: _Typed = "",
) -> Response:
    """Change a stored trade into what the form says. It stays in its portfolio and its
    stock, whatever is sent. For a trade that is no longer there, 422 and the sentence
    saying so in the form's place."""
    where = _where(origin, slot, shown, by)
    stored = await asyncio.to_thread(_stored_trade, request, trade_id)
    if stored is None:
        return _answer(request, _gone(), 422, editing=True)
    typed = TradeTyped(
        portfolio_id=str(stored.portfolio_id),
        side=side.strip(),
        trade_date=trade_date.strip(),
        quantity=quantity.strip(),
        price=price.strip(),
        fees=fees.strip(),
        fee_currency=fee_currency.strip().upper(),
        paid_currency=paid_currency.strip().upper(),
        paid_total=paid_total.strip(),
        fx_rate=fx_rate.strip(),
        note=note.strip(),
    )
    return await _save(
        request,
        stored.setting,
        typed,
        where,
        trade_id=trade_id,
        portfolio=stored.portfolio,
        confirmed=confirmed == "1",
        asked=asked,
        price_meant=price_meant,
    )


# --- deleting -------------------------------------------------------------------------------


def _delete(request: Request, trade_id: int) -> tuple[int, int, str | None]:
    """For a worker thread: the one write that deletes a trade. The portfolio and the
    stock it was in, and why it was not deleted when it was not: a sell needs it.
    A 404 for a trade that is not there."""
    with writing(request) as session:
        row = session.get(Transaction, trade_id)
        if row is None:
            raise HTTPException(status_code=404)
        portfolio_id, instrument_id = row.portfolio_id, row.instrument_id
        try:
            delete_trade(session, trade_id, locale=locale_of(request))
        except TradeError as error:
            # Refused before anything was deleted.
            return portfolio_id, instrument_id, error.message
    return portfolio_id, instrument_id, None


@router.delete("/trades/{trade_id}")
async def delete(
    request: Request,
    trade_id: int,
    origin: str = "",
    slot: str = "",
    shown: str = "",
    by: str = "",
) -> Response:
    """Delete a trade, and bring its portfolio's dividend estimates into line.

    A 404 for one that is not there, so that a delete sent twice brings nothing back.
    One that a sell needs is not deleted: 422, and the trades as they are, with the
    sentence saying why.
    """
    where = _where(origin, slot, shown, by)
    portfolio_id, instrument_id, refusal = await asyncio.to_thread(_delete, request, trade_id)
    if refusal is not None:
        if where.origin == "holdings":
            return await routes_holdings.trades_unchanged(
                request, portfolio_id, instrument_id, where.shown, where.by, refusal
            )
        return await routes_stock.trades_unchanged(request, instrument_id, where.shown, refusal)
    await dividends_follow(data_of(request), portfolio_id, instrument_id)
    await alerts_follow(data_of(request), instrument_id)
    if where.origin == "holdings":
        return await routes_holdings.trades_changed(request, where.shown, where.by)
    return await routes_stock.trades_changed(request, instrument_id, where.shown)
