"""What a stock's own page shows: its name, whether its exchange is open and its price,
then your position in it, its key figures, its alerts and your trades, and under those
its split history and the dividends you received.

No figure of a holding is worked out here: each is ``HoldingsService.summary``'s. A
position over several portfolios is the sum of the holdings the service worked out one
by one, added as the service adds them for its own totals, and a holding it could not
work out is named and left out, as it is in a total. The exchange's state is the
calendar service's, the price is ``web/prices.py``'s, and every amount is rounded and
written by ``web/figures.py``.
"""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import (
    Alert,
    DividendEntry,
    Instrument,
    Portfolio,
    Transaction,
)
from stocker.domain.dividend_maths import dividend_in
from stocker.domain.exact import divide, exact, from_fraction, maths
from stocker.domain.exchanges import Exchange, ExchangeTable
from stocker.domain.gains import Amount, Gain, NoRate, Rate, Realised, amount_in_quote, real_rate
from stocker.domain.lots import Side, Trade, split_factor
from stocker.domain.types import Fundamentals, Quote
from stocker.i18n import (
    _,
    format_compact,
    format_compact_money,
    format_date,
    format_money_in_full,
    format_number,
    format_percent,
    format_time,
    format_typed,
    format_weekday,
    format_weekday_and_day,
    ngettext,
)
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.alert_eval import SplitToday
from stocker.services.alerts import StatusAction
from stocker.services.calendars import CalendarService, ExchangeStatus
from stocker.services.corporate_actions import applying_splits, day_zone
from stocker.services.dividends import LeftOut, entries, is_suspect
from stocker.services.holdings import Holding, cost_and_shares, day_change_of
from stocker.services.instruments import display_symbol, instrument_refs
from stocker.services.key_figures import KeyFigures
from stocker.services.portfolios import PortfolioError, list_portfolios, method_name
from stocker.services.ratebook import RateBook
from stocker.services.splits import MANUAL, StoredSplit, plural_of, split_today, stored_splits
from stocker.services.trades import as_trade, trades_of
from stocker.services.user_settings import DEFAULT_TIME_ZONE
from stocker.web import figures
from stocker.web.alert_view import (
    Track,
    next_action,
    progress,
    quote_day,
    status_text,
    track,
)
from stocker.web.figures import Change, GainView, Marks, Money, SoldView

# Where a stock's page is: kept in ``pages``, and still to be had from here.
from stocker.web.pages import stock_url as stock_url
from stocker.web.prices import NoPrice, PriceView, price_views


@dataclass(frozen=True)
class StockHeader:
    instrument_id: int
    name: str
    ticker: str
    # "Frankfurt (Xetra), closed. Opens 09:00 there, 08:00 for you." None for a coin
    # and for an instrument with no exchange.
    state_line: str | None
    price: PriceView | NoPrice


async def stock_header(
    data: DataLayer,
    instrument: Instrument,
    display: str,
    zone: str,
    *,
    locale: str,
    price: PriceView | NoPrice | None = None,
) -> StockHeader:
    """The top of a stock's page, with times in ``zone`` beside the exchange's own.

    ``price`` is the price already put together, by a page that has the quote: the one
    a holding was valued at, at the rate it was valued at, when the stock is held.
    Without it the quote and the rate are asked for here.

    The exchange's state is asked for on a worker thread: a calendar's first reading
    takes seconds.
    """
    now = data.clock.now()
    status = await asyncio.to_thread(data.calendars.status_of, instrument.kind, instrument.mic, now)
    exchange = None if instrument.mic is None else data.exchanges.get(instrument.mic)
    if price is None:
        price = (await price_views(data, [instrument], display, locale=locale))[instrument.id]
    return StockHeader(
        instrument_id=instrument.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        state_line=state_line(status, exchange, zone, now, locale=locale),
        price=price,
    )


def state_line(
    status: ExchangeStatus | None,
    exchange: Exchange | None,
    zone: str,
    now: datetime,
    *,
    locale: str,
) -> str | None:
    """Whether the exchange is open, and when that next changes: there, and in ``zone``.

    None for what trades on no exchange (``status`` is None). ``zone`` is the reader's
    time zone setting. Until one is set it is UTC, and the second time is then named
    as UTC and not as the reader's own. When both zones give the same time it is said
    once. When the change is on another day than today, in either zone, each time
    carries the day it falls on in its own zone.
    """
    if status is None:
        return None
    if exchange is None or status.state == "unknown":
        name = status.mic if exchange is None else _name(exchange)
        return _("{exchange}: opening hours unknown.").format(exchange=name)
    state = _state(status).format(exchange=_name(exchange))
    change = status.next_change
    if change is None:
        return state
    there_zone = exchange.timezone
    with_day = _another_day(change, now, there_zone) or _another_day(change, now, zone)
    said = {
        "there": _clock(change, there_zone, with_day, locale),
        "here": _clock(change, zone, with_day, locale),
    }
    if _wall(change, there_zone) == _wall(change, zone):
        pattern = _change_there(status)
    elif zone == DEFAULT_TIME_ZONE:
        # No zone of the reader's own to go by: the time is named as what it is.
        pattern = _change_in_utc(status)
    else:
        pattern = _change_for_you(status)
    # Two sentences, each whole: the state, then when it changes.
    return _("{state} {change}").format(state=state, change=pattern.format(**said))


def _name(exchange: Exchange) -> str:
    """As the row of markets calls it: usually its city."""
    return exchange.short_name or exchange.name


def _wall(moment: datetime, zone: str) -> datetime:
    """What a clock on the wall in ``zone`` shows at ``moment``."""
    return moment.astimezone(ZoneInfo(zone)).replace(tzinfo=None)


def _another_day(moment: datetime, now: datetime, zone: str) -> bool:
    return _wall(moment, zone).date() != _wall(now, zone).date()


def _clock(moment: datetime, zone: str, with_day: bool, locale: str) -> str:
    time = format_time(moment, locale, zone)
    if not with_day:
        return time
    return _("{weekday} {time}").format(weekday=format_weekday(moment, locale, zone), time=time)


def _state(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("{exchange}, open.")
    if status.state == "break":
        return _("{exchange}, on its break.")
    if status.state == "holiday":
        return _("{exchange}, closed for a holiday.")
    return _("{exchange}, closed.")


def _change_for_you(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there, {here} for you.")
    if status.state == "break":
        return _("Reopens {there} there, {here} for you.")
    return _("Opens {there} there, {here} for you.")


def _change_in_utc(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there, {here} UTC.")
    if status.state == "break":
        return _("Reopens {there} there, {here} UTC.")
    return _("Opens {there} there, {here} UTC.")


def _change_there(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there.")
    if status.state == "break":
        return _("Reopens {there} there.")
    return _("Opens {there} there.")


# --- your position -------------------------------------------------------------------------


@dataclass(frozen=True)
class PositionView:
    """What you hold of one stock, in one portfolio or in all of them."""

    instrument_id: int
    # None: all portfolios.
    portfolio_id: int | None
    # The switch: "All portfolios", then each portfolio with a trade in the stock. ()
    # when fewer than two have one.
    options: tuple[tuple[int | None, str], ...]
    # "20 shares, €1,200.00": how many, and what they are worth in the stock's own
    # currency. "20 shares" when a price is missing. None when none is held.
    headline: str | None
    # "£1,080.00": the same worth in the display currency. None when that is the
    # stock's own currency, and when it cannot be worked out.
    converted: str | None
    # Since you bought. None when no holding shown has a gain.
    gain: GainView | None
    # What today's price move did to the holdings that are in ``gain``.
    today: Change | None
    # "Cost £860.00 (€1,000.00, €50.00 each, worked out by: First in, first out)".
    cost_line: str | None
    # What ``cost_line`` is marked with.
    cost_marks: Marks
    # None when nothing was sold, and when the line is hidden in the settings.
    sold: SoldView | None
    # "Dividends received", when they are in neither gain.
    dividends: Money | None
    dividends_marks: Marks
    # One for each holding a figure of which is left out: which, and every reason why.
    problems: tuple[str, ...]
    # "You hold none of this." when none is held.
    empty: str | None
    # Said on the day of a split, of a position that is valued, while the price it
    # is valued at is from before the split (``price_before_split``).
    notice: str | None = None


@dataclass(frozen=True)
class _Known:
    """What the database says that a position needs beside its holdings."""

    # Every portfolio's name by its id, in the order portfolios are shown.
    portfolios: dict[int, str]
    # Whether dividends are counted in gains.
    counted: bool
    hide_sold: bool


def _known(session_factory: sessionmaker[Session]) -> _Known:
    """For a worker thread: it reads the database."""
    with session_factory() as session:
        return _Known(
            portfolios={row.id: row.name for row in list_portfolios(session)},
            counted=user_settings.count_dividends_in_gains(session),
            hide_sold=user_settings.hide_sold_line(session),
        )


async def position_view(
    data: DataLayer,
    instrument: Instrument,
    display: str,
    portfolio_id: int | None,
    *,
    locale: str,
    holdings: Sequence[Holding] | None = None,
) -> PositionView:
    """Your position in ``instrument``, in the portfolio or in all of them.

    ``holdings`` is what one ``HoldingsService.summary`` in ``display`` came to, of all
    portfolios, when the page has asked for it already: the position is then valued at
    the price and the rate the page's header shows. Without it, it is asked for here,
    of this instrument alone.

    Raises ``PortfolioError`` for a portfolio that is not there.
    """
    if holdings is None:
        holdings = (await data.holdings.summary(display, instrument_id=instrument.id)).holdings
    known = await asyncio.to_thread(_known, data.session_factory)
    if portfolio_id is not None and portfolio_id not in known.portfolios:
        raise PortfolioError(_("That portfolio is no longer there."))
    return _position(holdings, instrument, display, portfolio_id, known, locale)


def _position(
    holdings: Sequence[Holding],
    instrument: Instrument,
    display: str,
    portfolio_id: int | None,
    known: _Known,
    locale: str,
) -> PositionView:
    """The position, put together from holdings the service has worked out."""
    q = instrument.quote_currency
    mine = [holding for holding in holdings if holding.instrument_id == instrument.id]
    traded_in = [
        (number, name)
        for number, name in known.portfolios.items()
        if any(holding.portfolio_id == number for holding in mine)
    ]
    options: tuple[tuple[int | None, str], ...] = ()
    if len(traded_in) > 1:
        options = ((None, _("All portfolios")), *traded_in)
    shown = [
        holding for holding in mine if portfolio_id is None or holding.portfolio_id == portfolio_id
    ]
    held = [holding for holding in shown if holding.quantity > 0]
    with_gain = [holding for holding in held if holding.gain is not None]

    # Dividends that are counted are in the gain of what is held, or of what is all
    # sold, as the service's totals have them. A holding with a problem keeps its own
    # beside it, and so does one whose sold line is not shown.
    in_gain = [h for h in held if known.counted and not h.problems]
    in_sold = [
        h
        for h in shown
        if known.counted
        and not known.hide_sold
        and not h.quantity > 0
        and not h.problems
        and h.realised is not None
    ]
    beside = [h for h in shown if h not in in_gain and h not in in_sold]

    gain: GainView | None = None
    if with_gain:
        with maths():
            total = sum((h.gain for h in with_gain if h.gain is not None), Gain.zero(display))
        gain = figures.gain_view(
            total,
            in_parts=q != display,
            dividends=counted_dividends(in_gain, display),
            locale=locale,
        )
    day = day_change_of(with_gain, display)

    sold: SoldView | None = None
    realised = [h.realised for h in shown if h.realised is not None]
    if realised and not known.hide_sold:
        with maths():
            sold = figures.sold_view(
                sum(realised, Realised.zero(display)),
                counted_dividends(in_sold, display),
                locale=locale,
            )

    received = counted_dividends(beside, display)
    whole = bool(held) and len(with_gain) == len(held)
    cost_line, cost_marks = _cost(held, gain if whole else None, instrument, display, locale)
    return PositionView(
        instrument_id=instrument.id,
        portfolio_id=portfolio_id,
        options=options,
        headline=_headline(held, instrument, locale),
        converted=_converted(held, q, display, locale),
        gain=gain,
        today=None if day is None else figures.day_view(day, locale=locale),
        cost_line=cost_line,
        cost_marks=cost_marks,
        sold=sold,
        dividends=(
            None
            if received is None
            else figures.money(received.value, received.currency, locale=locale)
        ),
        dividends_marks=figures.marks(
            estimated=received is not None and received.estimated,
            provisional=received is not None and received.provisional,
        ),
        problems=tuple(
            figures.left_out(
                holding,
                instrument.name,
                known.portfolios.get(holding.portfolio_id, ""),
                locale=locale,
            )
            for holding in shown
            if holding.problems
        ),
        # Of a holding nothing can be known about, not that either.
        empty=(
            None
            if held or any("oversold" in holding.problems for holding in shown)
            else _("You hold none of this.")
        ),
    )


def counted_dividends(holdings: Sequence[Holding], display: str) -> Amount | None:
    """What ``holdings`` received together, as the service counted it. None for nothing."""
    with maths():
        value = sum((holding.dividends for holding in holdings), Decimal(0))
    if value.is_zero():
        return None
    return Amount(
        value,
        display,
        estimated=any(holding.dividends_estimated for holding in holdings),
        provisional=any(holding.dividends_provisional for holding in holdings),
    )


def _headline(held: Sequence[Holding], instrument: Instrument, locale: str) -> str | None:
    """How many are held and what they are worth in the stock's own currency.

    How many alone when the worth of any holding is missing: a part of it would be a
    wrong figure. None when none is held.
    """
    if not held:
        return None
    with maths():
        count = sum((holding.quantity for holding in held), Decimal(0))
    quantity = figures.quantity(count, locale=locale)
    form = plural_of(count)
    coin = instrument.kind == "crypto"
    if any(holding.value_in_quote is None for holding in held):
        if coin:
            # Translators: how much of a coin is held, as in "0.25 held".
            return ngettext("{quantity} held", "{quantity} held", form).format(quantity=quantity)
        return ngettext("{quantity} share", "{quantity} shares", form).format(quantity=quantity)
    with maths():
        worth = sum((h.value_in_quote for h in held if h.value_in_quote is not None), Decimal(0))
    value = figures.money(worth, instrument.quote_currency, locale=locale).text
    if coin:
        # Translators: how much of a coin is held and what it is worth: "0.25 held, US$12,500.00".
        pattern = ngettext("{quantity} held, {value}", "{quantity} held, {value}", form)
    else:
        pattern = ngettext("{quantity} share, {value}", "{quantity} shares, {value}", form)
    return pattern.format(quantity=quantity, value=value)


def _converted(held: Sequence[Holding], q: str, display: str, locale: str) -> str | None:
    """What is held is worth in the display currency, when that is another than its own."""
    if not held or display == q or any(holding.value is None for holding in held):
        return None
    with maths():
        worth = sum((h.value.value for h in held if h.value is not None), Decimal(0))
    return figures.money(worth, display, locale=locale).text


def _cost(
    held: Sequence[Holding],
    gain: GainView | None,
    instrument: Instrument,
    display: str,
    locale: str,
) -> tuple[str | None, Marks]:
    """What is held cost, in one sentence, and what that is marked with.

    ``gain`` is the gain when it covers everything held, and None otherwise. With it
    the cost comes first in the display currency, as the gain has it, so that the
    value less the cost is the gain as printed; the cost in the stock's own currency
    and the cost of one share follow. Without it the cost is in the stock's own
    currency alone. The way of working out cost is named when every holding shown
    uses the same one.
    """
    q = instrument.quote_currency
    unmarked = figures.marks(estimated=False, provisional=False)
    if not held:
        return None, unmarked
    totals = cost_and_shares(held)
    if totals is None:
        if gain is None:
            return None, unmarked
        return _("Cost {cost}").format(cost=gain.cost.text), gain.cost_marks
    own = figures.money(totals[0], q, locale=locale).text
    each = figures.per_share(
        divide(*totals), q, unit_scale=instrument.quote_unit_scale, locale=locale
    )[0]
    costs = [holding.cost_in_quote for holding in held if holding.cost_in_quote is not None]
    own_marks = figures.marks(
        estimated=any(cost.estimated for cost in costs),
        provisional=any(cost.provisional for cost in costs),
    )
    methods = {holding.method for holding in held}
    method = method_name(next(iter(methods))) if len(methods) == 1 else None
    if gain is None or display == q:
        # One currency: the cost is said once, with what either way of it is marked with.
        cost = own if gain is None else gain.cost.text
        marks = own_marks
        if gain is not None:
            marks = figures.marks(
                estimated=own_marks.estimated or gain.cost_marks.estimated,
                provisional=own_marks.provisional or gain.cost_marks.provisional,
            )
        if method is None:
            line = _("Cost {cost}, {each} each").format(cost=cost, each=each)
        else:
            line = _("Cost {cost}, {each} each, worked out by: {method}").format(
                cost=cost, each=each, method=method
            )
        return line, marks
    # Two currencies: the line is marked as the cost in the currency of the gain is, and
    # the cost in the stock's own currency carries its own marks beside it, as on the
    # Holdings page.
    beside = figures.marked(own, own_marks)
    if method is None:
        line = _("Cost {cost} ({own}, {each} each)").format(
            cost=gain.cost.text, own=beside, each=each
        )
    else:
        line = _("Cost {cost} ({own}, {each} each, worked out by: {method})").format(
            cost=gain.cost.text, own=beside, each=each, method=method
        )
    return line, gain.cost_marks


# --- the key figures -----------------------------------------------------------------------

# How many times a page asks again for figures that are being fetched, before it stops.
KEY_FIGURES_TRIES = 5
_PE_PLACES = 2


@dataclass(frozen=True)
class KeyFiguresView:
    """The key figures of a stock, written out: only those there are."""

    instrument_id: int
    # ("Open", "€59.50"), in the order they are read. A figure nobody has is no row.
    rows: tuple[tuple[str, str], ...]
    # "Market value and price to earnings as of 17 Nov 2026, from Yahoo." None when
    # neither is shown.
    note: str | None
    # What the source of those two asks to have shown beside them, if anything.
    credit: Credit | None
    # Where the dividend yield comes from. None when no yield is shown.
    yield_note: str | None
    # What to say when there is no row at all.
    empty: str | None
    # Where to ask for these again in a moment: set only while the market value and
    # the price to earnings are being fetched, and only so many times.
    poll: str | None


def key_figures_view(
    figures: KeyFigures,
    fundamentals: Fundamentals | None,
    instrument: Instrument,
    display: str,
    rate: Rate | None,
    *,
    source_name: str,
    credit: Credit | None,
    pending: bool,
    tries: int,
    zone: str,
    locale: str,
) -> KeyFiguresView:
    """The key figures as the page shows them.

    ``rate`` is the current one from the instrument's currency to ``display``, the one
    the page's price is converted at. ``source_name`` and ``credit`` are those of the
    source ``fundamentals`` came from. ``pending`` is whether a fetch of them is under
    way, and ``tries`` how many times this page has asked again already.
    """
    rows = key_figure_rows(figures, fundamentals, instrument, display, rate, locale=locale)
    noted = fundamentals_note(fundamentals, source_name, credit, locale=locale, zone=zone)
    again = pending and 0 <= tries < KEY_FIGURES_TRIES
    return KeyFiguresView(
        instrument_id=instrument.id,
        rows=tuple(rows),
        note=None if noted is None else noted[0],
        credit=None if noted is None else noted[1],
        yield_note=(
            None
            if figures.dividend_yield is None
            else _(
                "The dividend yield is worked out from the dividends stored here: those"
                " of the last 365 days, over the price."
            )
        ),
        empty=None if rows else _("There are no key figures for this just now."),
        poll=f"{stock_url(instrument.id)}/key-figures?try={tries + 1}" if again else None,
    )


def key_figure_rows(
    figures: KeyFigures,
    fundamentals: Fundamentals | None,
    instrument: Instrument,
    display: str,
    rate: Rate | None,
    *,
    locale: str,
) -> list[tuple[str, str]]:
    """Each key figure there is, as its name and its value. One that is missing has no row.

    A price per share is written as the stock's market quotes it, in pence for a pence
    share, and is not cut to the currency's decimals. The market value is in the
    currency its source named, always the major unit, with ``display`` beside it at
    ``rate`` when that rate is of the same currency: ``rate`` is the current one from
    the instrument's currency to ``display``, None when there is none.
    """
    q = instrument.quote_currency
    scale = instrument.quote_unit_scale

    def price(value: Decimal) -> str:
        return _per_share(value, q, scale, locale)

    def between(low: Decimal | None, high: Decimal | None) -> str | None:
        if low is None or high is None:
            return None
        return _("{low} to {high}").format(low=price(low), high=price(high))

    found: list[tuple[str, str | None]] = [
        (_open(figures, locale), None if figures.open is None else price(figures.open)),
        (
            _("Previous close"),
            None if figures.previous_close is None else price(figures.previous_close),
        ),
        (_day_range(figures, locale), between(figures.day_low, figures.day_high)),
        (_("52-week range"), between(figures.year_low, figures.year_high)),
        (_("Volume"), None if figures.volume is None else format_compact(figures.volume, locale)),
        (_("Market value"), _market_value(fundamentals, q, display, rate, locale)),
        (
            _("Price to earnings"),
            None
            if fundamentals is None or fundamentals.trailing_pe is None
            else format_number(fundamentals.trailing_pe, locale, _PE_PLACES),
        ),
        (
            _("Dividend yield"),
            None
            if figures.dividend_yield is None
            else format_percent(_as_percent(figures.dividend_yield), locale),
        ),
    ]
    return [(label, value) for label, value in found if label and value is not None]


def _open(figures: KeyFigures, locale: str) -> str:
    """What the open is called: by its day when that is not today, as the range is."""
    if figures.day_is_today or figures.day is None:
        return _("Open")
    return _("Open on {day}").format(day=format_weekday_and_day(figures.day, locale))


def _day_range(figures: KeyFigures, locale: str) -> str:
    """What the day's range is called: today's only when its day is today where the
    stock trades, and otherwise by its day, as on a Saturday or before the open."""
    if figures.day_is_today:
        return _("Today's range")
    if figures.day is None:
        # Never met: a range has a bar it is of. Nothing is shown under a name that
        # would say more than is known.
        return ""
    return _("Range on {day}").format(day=format_weekday_and_day(figures.day, locale))


def _per_share(value: Decimal, currency: str, scale: int, locale: str) -> str:
    """A price per share, as its market quotes it and cut for reading.

    Here because ``key_figure_rows`` has figures of its own by the module's name.
    """
    return figures.per_share(value, currency, unit_scale=scale, locale=locale)[0]


def _as_percent(fraction: Decimal) -> Decimal:
    with maths():
        return fraction * 100


def _market_value(
    fundamentals: Fundamentals | None, q: str, display: str, rate: Rate | None, locale: str
) -> str | None:
    """What the company is worth, shortened: "€38.19B ≈ £34.37B". None when nobody said.

    The display currency stands beside it only when the value is in the stock's own
    currency, which is the one ``rate`` is from, and that is not the display currency.
    """
    if fundamentals is None:
        return None
    worth, currency = fundamentals.market_cap, fundamentals.market_cap_currency
    if worth is None or currency is None:
        return None
    own = format_compact_money(worth, currency, locale)
    if currency != q or currency == display or rate is None:
        return own
    with maths():
        converted = worth * rate.rate
    return _("{own} ≈ {converted}").format(
        own=own, converted=format_compact_money(converted, display, locale)
    )


def fundamentals_note(
    fundamentals: Fundamentals | None,
    source_name: str,
    credit: Credit | None,
    *,
    locale: str,
    zone: str = DEFAULT_TIME_ZONE,
) -> tuple[str, Credit | None] | None:
    """What stands under the market value and the price to earnings: the day they were
    true on and who said so, with the credit that source asks for.

    None when neither figure is shown. The day is the one it was in ``zone``, the
    reader's time zone, when the source answered.
    """
    if fundamentals is None:
        return None
    no_value = fundamentals.market_cap is None or fundamentals.market_cap_currency is None
    if no_value and fundamentals.trailing_pe is None:
        return None
    day = fundamentals.as_of.astimezone(ZoneInfo(zone)).date()
    sentence = _("Market value and price to earnings as of {date}, from {source}.").format(
        date=format_date(day, locale), source=source_name
    )
    return sentence, credit


# --- your trades ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradeRow:
    """One trade, as it was traded."""

    id: int
    portfolio: str
    date: str
    # "Bought", "Sold", "Received".
    what: str
    quantity: str
    # As typed and as its market quotes it: "US$200.00", "76.64p".
    price: str
    # "now 300 at US$13.3333, after splits". None when no split came since.
    now: str | None
    # What was paid for it, or what it brought in: "£805.00 incl. £5.00 fees".
    paid: str
    # "your real rate: 1 EUR = 0.86 GBP". None when paid in the stock's currency.
    rate: str | None


@dataclass(frozen=True)
class TradesAt:
    """Where a table of trades stands, for the forms it opens to say when they are
    sent: what is answered is the page they were opened on, read again."""

    # "stock" for a stock's own page, "holdings" for a row of the Holdings page.
    origin: str
    # The ``id`` of the table's part of the page. A form opens in the place under it.
    slot: str
    # The portfolio the page shows. None for all of them.
    shown: int | None = None
    # The portfolio a new trade is offered for first. None for no one in particular.
    portfolio: int | None = None
    # What the Holdings page's allocation is by, when that is not what it is by itself.
    by: str = ""

    @property
    def query(self) -> str:
        """What every address the table asks for carries, to say where it stands."""
        asked = {"origin": self.origin, "slot": self.slot}
        if self.shown is not None:
            asked["shown"] = str(self.shown)
        if self.by:
            asked["by"] = self.by
        return urlencode(asked)

    @property
    def new(self) -> str:
        """What the address of a new trade's form carries after the stock."""
        return "" if self.portfolio is None else f"&portfolio={self.portfolio}"


class _NoRates:
    """No exchange rate at all: a trade is shown from what was typed, and no more."""

    def live(self, base: str, quote: str) -> Rate | None:
        return None

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        return None


def trade_rows(
    session: Session,
    instrument: Instrument,
    portfolio_id: int | None,
    *,
    today: date,
    locale: str,
) -> list[TradeRow]:
    """The trades in ``instrument``, of the portfolio or of all, the newest first.

    Each as it was traded, with what it is now beside it when a split came since.
    ``today`` is the day at the instrument's exchange: a split that has not begun
    changes nothing. Reads the database on the calling thread.
    """
    q = instrument.quote_currency
    scale = instrument.quote_unit_scale
    splits = applying_splits(session, instrument.id, today)
    names = {row.id: row.name for row in session.scalars(select(Portfolio))}
    rows = []
    for row in reversed(trades_of(session, portfolio_id, instrument.id)):
        trade = as_trade(row)
        rate = real_rate(trade)
        rows.append(
            TradeRow(
                id=row.id,
                portfolio=names.get(row.portfolio_id, ""),
                date=format_date(row.trade_date, locale),
                what=_what(row.side),
                quantity=figures.quantity(row.quantity, locale=locale),
                # In full: it was typed, and is not cut.
                price=figures.per_share(row.price, q, unit_scale=scale, locale=locale)[1],
                now=_now(row, split_factor(splits, row.trade_date), q, scale, locale),
                paid=_paid(trade, q, locale),
                rate=(
                    None
                    if rate is None
                    else _("your real rate: 1 {quote} = {rate} {paid}").format(
                        quote=q, rate=format_number(rate, locale), paid=row.paid_currency
                    )
                ),
            )
        )
    return rows


def _what(side: Side) -> str:
    if side == "buy":
        return _("Bought")
    if side == "sell":
        return _("Sold")
    return _("Received")


def _now(row: Transaction, factor: Fraction, q: str, scale: int, locale: str) -> str | None:
    """What a trade is as shares are counted today. None when no split came since it."""
    if factor == 1:
        return None
    with maths():
        quantity = exact(from_fraction(Fraction(row.quantity) * factor))
        price = exact(from_fraction(Fraction(row.price) / factor))
    return _("now {quantity} at {price}, after splits").format(
        quantity=figures.quantity(quantity, locale=locale),
        price=figures.per_share(price, q, unit_scale=scale, locale=locale)[0],
    )


def _paid(trade: Trade, q: str, locale: str) -> str:
    """What a trade came to: the total that was typed, or else the one that follows
    from what was, with its fees named when it had any. When its fees are in another
    currency and no rate was typed, what the shares came to and the fees, each in its
    own currency."""
    fees = format_money_in_full(trade.fees, trade.fee_currency, locale)
    if trade.paid_total is not None:
        total = format_money_in_full(trade.paid_total, trade.paid_currency, locale)
    else:
        try:
            came_to = amount_in_quote(trade, q, _NoRates())
        except NoRate:
            # Its fees are in another currency and nothing says at what rate: there is
            # no one total, so what the shares came to and the fees stand side by side.
            shares = amount_in_quote(replace(trade, fees=Decimal(0)), q, _NoRates())
            gross = figures.money(shares.value, q, locale=locale).text
            if trade.side == "sell":
                return _("{gross} less {fees} fees").format(gross=gross, fees=fees)
            return _("{gross} plus {fees} fees").format(gross=gross, fees=fees)
        total = figures.money(came_to.value, q, locale=locale).text
    if trade.fees.is_zero():
        return total
    if trade.side == "sell":
        return _("{total} after {fees} fees").format(total=total, fees=fees)
    return _("{total} incl. {fees} fees").format(total=total, fees=fees)


# --- the alerts ----------------------------------------------------------------------------


@dataclass(frozen=True)
class StockAlert:
    """One alert on the stock, as its row on the stock's page shows it."""

    id: int
    # What it is for and what it waits for, as one sentence: "Sell when it rises to
    # €76.00", "Moves 5% in a day", "Sell when it rises to €72.00, 20% above your cost".
    said: str
    # How near it is: "€6.64 away (9.57%)", "Target reached", "moved 1.8% of 5%
    # today", or why nothing can be said: "No price just now".
    progress: str
    # "Active", "Paused", "Fired 2 Jan 2026, 15:00 UTC", and what one that keeps
    # alerting waits for.
    status: str
    # What it can be told to do next, as the address says it.
    action: StatusAction


@dataclass(frozen=True)
class AlertsView:
    """The alerts of one stock: the track its targets are drawn along, then a row each."""

    instrument_id: int
    # None with no target that is a price, and with no price to put among them.
    track: Track | None
    # In the order they were made.
    rows: tuple[StockAlert, ...]
    # Said on the day of a split while the price is still of an earlier day.
    notice: str | None


def alerts_view(
    session: Session,
    instrument: Instrument,
    quote: Quote | None,
    holdings: Sequence[Holding],
    *,
    now: datetime,
    exchanges: ExchangeTable | None,
    locale: str,
    calendars: CalendarService | None = None,
) -> AlertsView:
    """The alerts of ``instrument``, for its own page.

    ``quote`` is the price the page shows, which everything here is measured from.
    ``holdings`` are those of every portfolio, as one ``HoldingsService.summary``
    came to: whether any of the stock is held says what an alert is for, and the cost
    of a share is marked on the track. They need no price. Reads the database on the
    calling thread.
    """
    mine = [holding for holding in holdings if holding.instrument_id == instrument.id]
    held = any(holding.quantity > 0 for holding in mine)
    totals = cost_and_shares(mine)
    alerts = _alerts_of(session, instrument)
    split = _split_today(session, instrument, now, exchanges, calendars)
    return AlertsView(
        instrument_id=instrument.id,
        track=track(
            alerts,
            quote,
            None if totals is None else divide(*totals),
            held,
            instrument.quote_currency,
            instrument.quote_unit_scale,
            locale=locale,
        ),
        rows=tuple(
            _alert_rows(
                session,
                alerts,
                instrument,
                quote,
                held,
                split,
                now=now,
                exchanges=exchanges,
                locale=locale,
            )
        ),
        notice=_price_before_split(instrument, quote, split, now, exchanges),
    )


def alert_lines(
    session: Session,
    instrument: Instrument,
    quote: Quote | None,
    held: bool,
    *,
    now: datetime,
    exchanges: ExchangeTable | None,
    locale: str,
    calendars: CalendarService | None = None,
) -> list[StockAlert]:
    """Every alert on ``instrument``, in the order they were made.

    ``quote`` is the price the page shows, which each alert's distance is measured
    from, as every page measures it (``alert_view.progress``): with the splits of the
    day and the day the price is from, so that a move on a split day is read as the
    check reads it. A row can still say "Target reached" of an alert that waits to be
    armed again or whose price is from outside the session: its status and the time of
    the price say so. ``held`` is whether any of the stock is held, which says what an
    alert is for. Reads the database on the calling thread.
    """
    return _alert_rows(
        session,
        _alerts_of(session, instrument),
        instrument,
        quote,
        held,
        _split_today(session, instrument, now, exchanges, calendars),
        now=now,
        exchanges=exchanges,
        locale=locale,
    )


def _alerts_of(session: Session, instrument: Instrument) -> list[Alert]:
    return list(
        session.scalars(
            select(Alert).where(Alert.instrument_id == instrument.id).order_by(Alert.id)
        )
    )


def _split_today(
    session: Session,
    instrument: Instrument,
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None,
) -> SplitToday | None:
    """The splits that take effect today (``splits.split_today``). None with none today."""
    ref = instrument_refs(session, [instrument.id]).get(instrument.id)
    return None if ref is None else split_today(session, ref, now, exchanges, calendars)


def _alert_rows(
    session: Session,
    alerts: Sequence[Alert],
    instrument: Instrument,
    quote: Quote | None,
    held: bool,
    split: SplitToday | None,
    *,
    now: datetime,
    exchanges: ExchangeTable | None,
    locale: str,
) -> list[StockAlert]:
    zone = user_settings.time_zone(session)
    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    made = None
    if quote is not None:
        made = quote_day(quote.as_of, day_zone(instrument.kind, instrument.mic, exchanges), now)
    return [
        StockAlert(
            id=alert.id,
            said=_alert_said(alert, held, currency, scale, locale),
            progress=progress(
                alert, quote, currency, scale, locale=locale, split_today=split, quote_day=made
            ).text,
            status=status_text(alert, zone, currency, scale, locale=locale),
            action=next_action(alert.status),
        )
        for alert in alerts
    ]


def _alert_said(alert: Alert, held: bool, currency: str, scale: int, locale: str) -> str:
    """What ``alert`` is for and what it waits for, as one sentence.

    Each is a whole message of its own, by its kind, its direction and whether the
    stock is held (pre-flight ruling 119): nothing written for another place is put
    into it. A price is never rounded to the currency's decimals: a target a split
    made has more.
    """
    if alert.kind == "pct_day":
        return _("Moves {percent} in a day").format(percent=format_percent(alert.threshold, locale))
    rises = alert.direction == "rises_to"
    price = figures.price(alert.threshold, currency, unit_scale=scale, locale=locale)
    if alert.kind != "pct_cost" or alert.follow_pct is None:
        if rises:
            pattern = (
                _("Sell when it rises to {price}") if held else _("Watch when it rises to {price}")
            )
        else:
            pattern = (
                _("Warn me when it falls to {price}") if held else _("Buy when it falls to {price}")
            )
        return pattern.format(price=price)
    percent = format_percent(alert.follow_pct, locale)
    if not alert.target_known:
        # The price stored is from before: there is no cost to follow just now.
        if rises:
            pattern = (
                _("Sell when it rises {percent} above your cost")
                if held
                else _("Watch when it rises {percent} above your cost")
            )
        else:
            pattern = (
                _("Warn me when it falls {percent} below your cost")
                if held
                else _("Buy when it falls {percent} below your cost")
            )
        return pattern.format(percent=percent)
    if rises:
        pattern = (
            _("Sell when it rises to {price}, {percent} above your cost")
            if held
            else _("Watch when it rises to {price}, {percent} above your cost")
        )
    else:
        pattern = (
            _("Warn me when it falls to {price}, {percent} below your cost")
            if held
            else _("Buy when it falls to {price}, {percent} below your cost")
        )
    return pattern.format(price=price, percent=percent)


# --- before the open on the day of a split -------------------------------------------------


def price_before_split(
    session: Session,
    instrument: Instrument,
    quote: Quote | None,
    *,
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None = None,
) -> str | None:
    """The sentence saying that ``quote`` is from before a split of today. None otherwise.

    A split begins at midnight where the stock trades, and counts the shares from
    then; until a price of that day arrives, at the open or some minutes after it, the
    latest price is still the one of the day before, as shares were counted then. The
    sentence goes by the day the price is from, and so is true for as long as it is
    shown. Reads the database on the calling thread.
    """
    if quote is None:
        return None
    split = _split_today(session, instrument, now, exchanges, calendars)
    return _price_before_split(instrument, quote, split, now, exchanges)


def _price_before_split(
    instrument: Instrument,
    quote: Quote | None,
    split: SplitToday | None,
    now: datetime,
    exchanges: ExchangeTable | None,
) -> str | None:
    if quote is None or split is None:
        return None
    zone = day_zone(instrument.kind, instrument.mic, exchanges)
    made = quote_day(quote.as_of, zone, now)
    if made is None or made > now.astimezone(zone).date():
        return None
    return _(
        "{name} split today. Until a price from today arrives, the price shown is from before "
        "the split."
    ).format(name=instrument.name)


# --- the split history ---------------------------------------------------------------------


@dataclass(frozen=True)
class SplitRow:
    """One stored split, whatever its status."""

    # For the address of what changes it, and as it is shown.
    ex_date: date
    date: str
    # "3 for 1": new shares for old.
    ratio: str
    # "Applied, from Yahoo", "Entered by you", "Changed by you (from Yahoo)",
    # "Ignored (from Yahoo)".
    status: str
    # False only for one that is ignored: that one can be restored, the others
    # corrected or ignored.
    applies: bool
    # The two numbers as the form to correct it opens with.
    new: str
    old: str


@dataclass(frozen=True)
class SplitTyped:
    """What was typed into a form for a split, as it was typed."""

    ex_date: str = ""
    new: str = ""
    old: str = ""


@dataclass(frozen=True)
class SplitAsk:
    """A request that was refused for a twin, to be made again saying they are two splits."""

    # Where it was sent.
    action: str
    # What it carried, by name.
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class SplitsView:
    """The split history of a stock, and what the last change to it came to."""

    instrument_id: int
    # The portfolio the page shows, which every form carries along. None: all.
    portfolio_id: int | None
    # The newest first.
    rows: tuple[SplitRow, ...]
    # What the change just made did, each a sentence.
    said: tuple[str, ...] = ()
    # Why the change just asked for was refused.
    error: str | None = None
    # Set when it was refused only for a twin: the same request, to be made again.
    ask: SplitAsk | None = None
    # Which form is open with ``typed`` in it: "add", or the ex-date of the split
    # being corrected as the address has it. None: none.
    open: str | None = None
    typed: SplitTyped = SplitTyped()


def split_rows(
    session: Session,
    instrument: Instrument,
    names: Callable[[str], str],
    *,
    today: date,
    locale: str,
) -> list[SplitRow]:
    """Every stored split of ``instrument``, the newest first, with how it stands.

    ``names`` gives the name a source is shown by, from its id. ``today`` is the day at
    the instrument's exchange: a split whose day has not come applies to nothing yet,
    and is not said to be applied. Reads the database on the calling thread.
    """
    return [
        SplitRow(
            ex_date=split.ex_date,
            date=format_date(split.ex_date, locale),
            ratio=_("{new} for {old}").format(
                new=format_number(Decimal(split.ratio_to), locale, 0),
                old=format_number(Decimal(split.ratio_from), locale, 0),
            ),
            status=_split_status(split, names, today),
            applies=split.applies,
            new=str(split.ratio_to),
            old=str(split.ratio_from),
        )
        for split in stored_splits(session, instrument.id)
    ]


def _split_status(split: StoredSplit, names: Callable[[str], str], today: date) -> str:
    typed = split.source == MANUAL
    if split.shown == "ignored":
        if typed:
            return _("Ignored (entered by you)")
        return _("Ignored (from {source})").format(source=names(split.source))
    if split.shown == "entered":
        return _("Entered by you")
    if split.ex_date > today:
        # A source may name a split before its day: until then it scales nothing.
        return _("Not applied yet: its day has not come (from {source})").format(
            source=names(split.source)
        )
    if split.shown == "applied":
        return _("Applied, from {source}").format(source=names(split.source))
    return _("Changed by you (from {source})").format(source=names(split.source))


def split_said(moved: int, holdings: Sequence[Holding] | None, *, locale: str) -> tuple[str, ...]:
    """What a change to the splits did: how many alert targets it moved and, when the
    stock is held, how many are held now.

    ``moved`` is what the splits service answered, and ``holdings`` what a summary
    worked out after the change, of every portfolio. None when nobody has traded the
    stock. A holding that could not be counted (more sold than held, as the splits now
    stand) leaves the count unsaid: the position names it.
    """
    said = []
    if moved:
        said.append(
            ngettext(
                "{count} alert target was moved.", "{count} alert targets were moved.", moved
            ).format(count=format_number(Decimal(moved), locale, 0))
        )
    held = [holding for holding in holdings or () if holding.quantity > 0]
    if held and not any("oversold" in holding.problems for holding in holdings or ()):
        with maths():
            count = sum((holding.quantity for holding in held), Decimal(0))
        said.append(
            _("You now hold {quantity}.").format(quantity=figures.quantity(count, locale=locale))
        )
    return tuple(said)


# --- the dividends received ----------------------------------------------------------------


@dataclass(frozen=True)
class DividendTyped:
    """The form that confirms a dividend: what is in its fields, and what is wrong with it."""

    received_total: str = ""
    received_currency: str = ""
    tax_withheld: str = ""
    pay_date: str = ""
    # The message by the name of its field.
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class NewDividend:
    """The form for a dividend no source reported: what is in its fields, and what is
    wrong with it."""

    portfolio_id: str = ""
    ex_date: str = ""
    per_share: str = ""
    currency: str = ""
    received_total: str = ""
    received_currency: str = ""
    tax_withheld: str = ""
    pay_date: str = ""
    # The message by the name of its field.
    errors: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DividendRow:
    """One dividend entry: what a portfolio received, or is taken to have received."""

    id: int
    portfolio: str
    ex_date: str
    # The day it was paid, when one was given.
    paid: str | None
    # As paid and as counted on the ex-date: never changed by a later split. Written
    # as the share's market quotes a price when it is in the share's own currency
    # ("2.345p"), and never cut.
    per_share: str
    shares: str
    # "£21.93", in the currency it was received in.
    received: str
    # The same in the display currency, when that is another and the entry counts.
    in_display: Money | None
    # What ``in_display`` is marked with.
    marks: Marks
    # "tax withheld £3.87". None when none was.
    tax: str | None
    # "Estimated", "Confirmed", "Ignored".
    status: str
    # "Check this amount: it is unusually large for the share price." None unless
    # it is flagged and nobody has looked.
    check: str | None
    # One that is ignored can only be restored; another confirmed or ignored.
    ignored: bool
    # What the form to confirm it holds: the entry as it stands, or what was typed.
    form: DividendTyped
    # Whether that form is open: it was sent, and refused.
    open: bool


@dataclass(frozen=True)
class DividendsView:
    """The dividends received from a stock, in one portfolio or in all."""

    instrument_id: int
    # None: all portfolios.
    portfolio_id: int | None
    # The newest first.
    rows: tuple[DividendRow, ...]
    # What the entries that count come to in the display currency. None when none counts.
    total: Money | None
    total_marks: Marks
    # Which entries are not in ``total``, a sentence for each reason.
    left_out: tuple[str, ...]
    # Every portfolio, for the form that adds a dividend.
    portfolios: tuple[tuple[int, str], ...]
    adding: NewDividend
    # Whether the form that adds one is open: it was sent, and refused.
    adding_open: bool
    # What the change just made came to, when there is something to say of it.
    said: tuple[str, ...] = ()
    # Why the change just asked for was refused, when no field is at fault.
    error: str | None = None


@dataclass(frozen=True)
class _StoredDividends:
    """What the database says of the dividends of a stock."""

    # The oldest first.
    entries: list[DividendEntry]
    # Every portfolio's name by its id, in the order portfolios are shown.
    portfolios: dict[int, str]


def _stored_dividends(
    session_factory: sessionmaker[Session], instrument_id: int, portfolio_id: int | None
) -> _StoredDividends:
    """For a worker thread: it reads the database."""
    with session_factory() as session:
        return _StoredDividends(
            entries=entries(session, portfolio_id, instrument_id),
            portfolios={row.id: row.name for row in list_portfolios(session)},
        )


async def dividend_rows(
    data: DataLayer,
    instrument: Instrument,
    display: str,
    portfolio_id: int | None,
    *,
    locale: str,
) -> list[DividendRow]:
    """The dividend entries of ``instrument``, of the portfolio or of all, newest first.

    See ``dividends_view``, which this is the rows of.
    """
    view = await dividends_view(data, instrument, display, portfolio_id, locale=locale)
    return list(view.rows)


async def dividends_view(
    data: DataLayer,
    instrument: Instrument,
    display: str,
    portfolio_id: int | None,
    *,
    locale: str,
    confirming: tuple[int, DividendTyped] | None = None,
    adding: NewDividend | None = None,
    said: tuple[str, ...] = (),
    error: str | None = None,
) -> DividendsView:
    """The dividends received from ``instrument``, in the portfolio or in all of them.

    The total, its marks and which entries are left out of it are
    ``DividendService.received``'s. Each entry that counts and was received in another
    currency than ``display`` has that beside it, at the rate of the day it was paid
    or else of its ex-date, as the total has it. One that is left out has nothing
    beside it and is named with why, and no total is shown that nothing went into.

    ``confirming`` is the entry whose form was sent and refused, with what was typed,
    and ``adding`` the same of the form for a new one. ``said`` and ``error`` are what
    the change just asked for came to.

    Raises ``PortfolioError`` for a portfolio that is not there.
    """
    stored = await asyncio.to_thread(
        _stored_dividends, data.session_factory, instrument.id, portfolio_id
    )
    if portfolio_id is not None and portfolio_id not in stored.portfolios:
        raise PortfolioError(_("That portfolio is no longer there."))
    total = await data.dividends.received(display, portfolio_id, instrument.id)
    why = dict(total.left_out)
    counted = [
        entry for entry in stored.entries if entry.status != "ignored" and entry.id not in why
    ]
    # Only what the total was made of is asked for again, each rate once.
    book = RateBook(data.fx)
    await book.load(
        sorted(
            {
                (entry.received_currency, display, entry.pay_date or entry.ex_date)
                for entry in counted
                if entry.received_currency != display and not entry.received_total.is_zero()
            }
        )
    )
    counts = {entry.id for entry in counted}
    rows = []
    for entry in reversed(stored.entries):
        converted: Amount | None = None
        if entry.id in counts and entry.received_currency != display:
            try:
                converted = dividend_in(
                    entry.received_total,
                    entry.received_currency,
                    entry.pay_date or entry.ex_date,
                    display,
                    book,
                )
            except NoRate:
                # Had a moment ago, for the total, and not now: nothing is put beside it.
                converted = None
        typed = confirming[1] if confirming is not None and confirming[0] == entry.id else None
        rows.append(
            _dividend_row(entry, instrument, stored.portfolios, converted, typed, locale=locale)
        )
    several = len({entry.portfolio_id for entry in stored.entries}) > 1
    return DividendsView(
        instrument_id=instrument.id,
        portfolio_id=portfolio_id,
        rows=tuple(rows),
        total=figures.money(total.amount, display, locale=locale) if counted else None,
        total_marks=figures.marks(
            estimated=bool(counted) and total.estimated,
            provisional=bool(counted) and total.provisional,
        ),
        left_out=_dividends_left_out(
            stored.entries, why, stored.portfolios, display, several, locale
        ),
        portfolios=tuple(stored.portfolios.items()),
        adding=adding
        or NewDividend(
            portfolio_id="" if portfolio_id is None else str(portfolio_id),
            currency=instrument.quote_currency,
        ),
        adding_open=adding is not None,
        said=said,
        error=error,
    )


def _dividend_row(
    entry: DividendEntry,
    instrument: Instrument,
    portfolios: Mapping[int, str],
    converted: Amount | None,
    typed: DividendTyped | None,
    *,
    locale: str,
) -> DividendRow:
    # A price in pence is the share's own market's way of writing one: a dividend in
    # another currency than the share's is written as that currency is.
    own = entry.currency == instrument.quote_currency
    each = figures.per_share(
        entry.per_share,
        entry.currency,
        unit_scale=instrument.quote_unit_scale if own else 1,
        locale=locale,
    )[1]
    if entry.status == "ignored":
        status = _("Ignored")
    elif entry.status == "estimated":
        status = _("Estimated")
    else:
        status = _("Confirmed")
    check: str | None = None
    if is_suspect(entry):
        if entry.unit_check == "too_small":
            check = _("Check this amount: it is unusually small for the share price.")
        else:
            check = _("Check this amount: it is unusually large for the share price.")
    return DividendRow(
        id=entry.id,
        portfolio=portfolios.get(entry.portfolio_id, ""),
        ex_date=format_date(entry.ex_date, locale),
        paid=None if entry.pay_date is None else format_date(entry.pay_date, locale),
        per_share=each,
        shares=figures.quantity(entry.shares_held, locale=locale),
        received=figures.money(entry.received_total, entry.received_currency, locale=locale).text,
        in_display=(
            None
            if converted is None
            else figures.money(converted.value, converted.currency, locale=locale)
        ),
        marks=figures.marks(
            estimated=converted is not None and converted.estimated,
            provisional=converted is not None and converted.provisional,
        ),
        tax=(
            None
            if entry.tax_withheld.is_zero()
            else _("tax withheld {amount}").format(
                amount=figures.money(entry.tax_withheld, entry.currency, locale=locale).text
            )
        ),
        status=status,
        check=check,
        ignored=entry.status == "ignored",
        form=typed
        or DividendTyped(
            received_total=format_typed(entry.received_total, locale),
            received_currency=entry.received_currency,
            tax_withheld=(
                "" if entry.tax_withheld.is_zero() else format_typed(entry.tax_withheld, locale)
            ),
            pay_date="" if entry.pay_date is None else entry.pay_date.isoformat(),
        ),
        open=typed is not None,
    )


def _dividends_left_out(
    stored: Sequence[DividendEntry],
    why: Mapping[int, LeftOut],
    portfolios: Mapping[int, str],
    display: str,
    several: bool,
    locale: str,
) -> tuple[str, ...]:
    """Which entries the dividends received do not cover, a sentence for each reason.

    The sentences are the command line's (``cli_portfolio._dividends_left_out``),
    without the command it names. An entry is named by its ex-date, and by its
    portfolio too when those of ``several`` are shown.
    """
    by_reason: dict[LeftOut, list[str]] = {}
    for entry in stored:
        reason = why.get(entry.id)
        if reason is None:
            continue
        day = format_date(entry.ex_date, locale)
        if several:
            day = _("{date} in {portfolio}").format(
                date=day, portfolio=portfolios.get(entry.portfolio_id, "")
            )
        by_reason.setdefault(reason, []).append(day)
    sentences: dict[LeftOut, str] = {
        "suspect": _(
            "Dividend entries left out of the dividends received, because their amount "
            "needs checking: {which}."
        ),
        "no_rate": _(
            "Dividend entries left out of the dividends received, because no source had "
            "an exchange rate into {currency} for their day when asked: {which}."
        ),
        "rate_later": _(
            "Dividend entries left out of the dividends received, because an exchange "
            "rate into {currency} could not be asked for just now: {which}. Try again later."
        ),
    }
    return tuple(
        sentence.format(which=", ".join(by_reason[reason]), currency=display)
        for reason, sentence in sentences.items()
        if reason in by_reason
    )
