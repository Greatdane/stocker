"""A price as every page shows it: in the stock's own currency first, the display
currency beside it, where it came from and when, and its source's credit.

The price is the quote's, and its time is the quote's own ``as_of``: no delay is
assumed, and "at close" is said only when the quote says the market is closed. A share
its market quotes in a smaller unit is priced in that unit (``74.2p``), with the same
money in the major unit beside it. A price that cannot be had, or that came in another
currency than the stock's, is not shown at all: ``NoPrice`` says why, and nothing is
ever a zero.

``price_view`` works one price out from a quote and a rate already in hand, and asks
nobody. ``price_views`` asks for the quotes and the rates first, each once.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.exact import MAX_PLACES, maths
from stocker.domain.exchanges import Exchange, ExchangeTable
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.i18n import (
    QUOTED_PATTERNS,
    _,
    currency_places,
    format_date,
    format_money_in_full,
    format_time,
    format_when,
    format_zone,
)
from stocker.providers.registry import Credit
from stocker.providers.router import InstrumentRef
from stocker.services.alert_eval import SplitToday, close_to_measure_from
from stocker.services.instruments import instrument_refs
from stocker.services.ratebook import RateBook
from stocker.services.splits import split_today as _split_today
from stocker.web import figures
from stocker.web.figures import Change, price_change

# The zone a time is given in when the stock trades on no exchange.
_NO_EXCHANGE_ZONE = "UTC"
# A converted price below 1 keeps this many digits that say something.
_DIGITS_BELOW_ONE = 4


@dataclass(frozen=True)
class PriceView:
    # As its market quotes it: "€69.36", and "74.2p" for a share quoted in pence.
    own: str
    # In the display currency: "£58.12". For a share quoted in a smaller unit and shown
    # in its own currency, the same money in the major unit: "£0.742". None when the
    # display currency is the stock's and it is quoted in the major unit, and when
    # there is no rate.
    converted: str | None
    # ``converted`` is the same money, not a conversion: no "approximately" goes before it.
    same_money: bool
    # "at the rate of 17 Nov 2026" when the rate is a daily one, and "no exchange rate
    # to GBP just now" when there is none. Beside ``converted``, or where it would be.
    converted_note: str | None
    # The move since the previous close, in the stock's own currency, with its
    # percentage. None without a previous close.
    change: Change | None
    # "at 14:05 GMT, from Yahoo", "at close 17:35 CET, from Yahoo".
    source_line: str
    # What the source asks to have shown beside its prices, if anything.
    credit: Credit | None
    # A later price from outside regular hours: "Before the open: US$412.10 at 13:05".
    extended: str | None


@dataclass(frozen=True)
class NoPrice:
    # Why no price is shown: "No price could be had for it just now."
    sentence: str


def converted_places(value: Decimal, currency: str) -> int:
    """How many decimals a price converted to ``currency`` is rounded to.

    Those the currency is written with. A value below 1 has as many as give it four
    digits that say something, and never more than eighteen.
    """
    places = currency_places(currency)
    if value.is_zero() or abs(value) >= 1:
        return places
    # ``adjusted`` is where the first digit that is not zero stands: -5 in 0.0000123.
    return min(max(places, _DIGITS_BELOW_ONE - 1 - value.adjusted()), MAX_PLACES)


def price_view(
    quote: Quote | None,
    instrument: Instrument,
    display: str,
    rate: Rate | None,
    *,
    data: DataLayer,
    locale: str,
    split_today: SplitToday | None = None,
) -> PriceView | NoPrice:
    """The price of ``instrument`` as ``quote`` has it, beside what it is in ``display``.

    ``rate`` is the current one from the instrument's currency to ``display``: None
    when they are the same currency, and when there is none. Nobody is asked anything
    and no database is read. ``data`` is read only for the source's name and credit,
    the exchange's time zone and what time it is now.

    A holding's price is built here from the quote and the rate it was valued at
    (``Holding.quote``, ``Holding.live_rate``), so that the price beside a value is the
    price that value was worked out from.

    ``split_today`` is the splits that take effect today (``splits.split_today``),
    None when the instrument does not split today. On such a
    day the change is measured across the split, as an alert measures a day's move
    (``alert_eval.close_to_measure_from``): two for one with the value unchanged is no
    change, not a fall of half.
    """
    if quote is None:
        return NoPrice(_("No price could be had for it just now."))
    currency = instrument.quote_currency
    if quote.currency != currency:
        return NoPrice(
            _("Its price came in {got} and not in {expected}, so it is not shown.").format(
                got=quote.currency, expected=currency
            )
        )
    scale = instrument.quote_unit_scale
    converted, same_money, note = converted_price(
        quote.price, currency, scale, display, rate, locale
    )
    exchange = _exchange(instrument, data.exchanges)
    return PriceView(
        own=figures.price(quote.price, currency, unit_scale=scale, locale=locale),
        converted=converted,
        same_money=same_money,
        converted_note=note,
        change=_change(quote, scale, locale, split_today),
        source_line=_source_line(
            quote, exchange, data.quotes.source_name(quote.source), data.clock.now(), locale
        ),
        credit=data.quotes.price_credit(quote.source),
        extended=_extended(quote, scale, exchange, locale),
    )


async def price_views(
    data: DataLayer, instruments: Sequence[Instrument], display: str, *, locale: str
) -> dict[int, PriceView | NoPrice]:
    """The price of each of ``instruments``, by its id, with ``display`` beside it.

    The quotes are asked for in one call, and each current rate once. Never raises for
    a price or a rate that cannot be had: the view says so.
    """
    return (await quotes_and_views(data, instruments, display, locale=locale))[1]


async def quotes_and_views(
    data: DataLayer, instruments: Sequence[Instrument], display: str, *, locale: str
) -> tuple[dict[int, Quote], dict[int, PriceView | NoPrice]]:
    """What ``price_views`` says, and the quotes it was written from, each by its id.

    For a page that also measures something from the prices it shows: the quotes are
    asked for once. An instrument no price could be had for has a view and no quote.
    """
    found = await priced(data, instruments, display, locale=locale)
    return found.quotes, found.views


@dataclass(frozen=True)
class Priced:
    """The prices of some instruments, and what they were written from, each by its id."""

    # As the source gave them. An instrument no price could be had for has none.
    quotes: dict[int, Quote]
    views: dict[int, PriceView | NoPrice]
    # For each instrument a split takes effect on today: see ``splits.split_today``.
    # The change in ``views`` is measured with it, and so is whatever else a page
    # measures from a quote's previous close (``alert_eval.close_to_measure_from``).
    splits_today: dict[int, SplitToday]


async def priced(
    data: DataLayer, instruments: Sequence[Instrument], display: str, *, locale: str
) -> Priced:
    """What ``quotes_and_views`` says, and the splits of today the views were written with."""
    if not instruments:
        return Priced({}, {}, {})
    refs, splits_today = await asyncio.to_thread(
        _refs_and_splits, data, [instrument.id for instrument in instruments]
    )
    quotes = (await data.quotes.get(list(refs.values()))).quotes
    book = RateBook(data.fx)
    needed: set[tuple[str, str, date | None]] = {
        (instrument.quote_currency, display, None)
        for instrument in instruments
        # Only for a price that will be shown.
        if instrument.quote_currency != display
        and instrument.id in quotes
        and quotes[instrument.id].currency == instrument.quote_currency
    }
    await book.load(sorted(needed, key=lambda pair: pair[0]))
    views = {
        instrument.id: price_view(
            quotes.get(instrument.id),
            instrument,
            display,
            None
            if instrument.quote_currency == display
            else book.live(instrument.quote_currency, display),
            data=data,
            locale=locale,
            split_today=splits_today.get(instrument.id),
        )
        for instrument in instruments
    }
    return Priced(dict(quotes), views, splits_today)


async def split_today_of(data: DataLayer, instrument: Instrument) -> SplitToday | None:
    """What a price of ``instrument`` from before today's splits is multiplied by, None
    when it does not split today (``splits.split_today``). Read on a worker thread."""
    _refs_found, splits_today = await asyncio.to_thread(_refs_and_splits, data, [instrument.id])
    return splits_today.get(instrument.id)


async def quote_and_rate(
    data: DataLayer, instrument: Instrument, display: str
) -> tuple[Quote | None, Rate | None]:
    """The price of ``instrument`` and the current rate from its currency to ``display``.

    For a page that shows the price and also measures something from it: both are
    asked for once, and ``price_view`` writes them. The quote is None when none could
    be had. The rate is None when the currencies are the same, when there is none, and
    when the price is not one that will be shown. Never raises for either.
    """
    refs = await asyncio.to_thread(_refs, data.session_factory, [instrument.id])
    quote = (await data.quotes.get(list(refs.values()))).quotes.get(instrument.id)
    return quote, await _rate_for(data, instrument, display, quote)


async def remembered_quote_and_rate(
    data: DataLayer, instrument: Instrument, display: str
) -> tuple[Quote | None, Rate | None]:
    """What ``quote_and_rate`` says, with the price a page asked for last and no new one.

    For a part of a page that is asked for again and again a moment after its page:
    no source is asked for a price, however old the one remembered is. None when none
    is remembered. The rate is the current one as it is kept, which is asked for anew
    only once ``Settings.fx_live_cache_seconds`` have passed.
    """
    quote = data.quotes.remembered(instrument.id)
    return quote, await _rate_for(data, instrument, display, quote)


async def _rate_for(
    data: DataLayer, instrument: Instrument, display: str, quote: Quote | None
) -> Rate | None:
    """The current rate to ``display`` for a price that will be shown, or None."""
    currency = instrument.quote_currency
    if quote is None or quote.currency != currency or currency == display:
        return None
    book = RateBook(data.fx)
    await book.load([(currency, display, None)])
    return book.live(currency, display)


def _refs(
    session_factory: sessionmaker[Session], instrument_ids: Sequence[int]
) -> dict[int, InstrumentRef]:
    """For a worker thread: it reads the database."""
    with session_factory() as session:
        return instrument_refs(session, instrument_ids)


def _refs_and_splits(
    data: DataLayer, instrument_ids: Sequence[int]
) -> tuple[dict[int, InstrumentRef], dict[int, SplitToday]]:
    """For a worker thread: the refs, and for each instrument a split takes effect on
    today, what a price from before it is multiplied by."""
    now = data.clock.now()
    with data.session_factory() as session:
        refs = instrument_refs(session, instrument_ids)
        splits_today = {
            instrument_id: factor
            for instrument_id, ref in refs.items()
            if (factor := _split_today(session, ref, now, data.exchanges, data.calendars))
            is not None
        }
    return refs, splits_today


def _exchange(instrument: Instrument, exchanges: ExchangeTable) -> Exchange | None:
    """The exchange whose time a price is given in. A coin trades on none, whatever it
    was stored with."""
    if instrument.kind == "crypto" or instrument.mic is None:
        return None
    return exchanges.get(instrument.mic)


def converted_price(
    price: Decimal, currency: str, scale: int, display: str, rate: Rate | None, locale: str
) -> tuple[str | None, bool, str | None]:
    """What stands beside a price: the text, whether it is the same money, and its note.

    ``price`` is in the major unit of ``currency``, ``scale`` is the instrument's
    ``quote_unit_scale``, and ``rate`` is the current one from ``currency`` to
    ``display`` (None when they are the same, and when there is none). The chart's
    hover is written with this too, so that it reads as the header does.
    """
    if display == currency:
        if scale == 1 or (currency, scale) not in QUOTED_PATTERNS:
            return None, False, None
        # The same money in pounds beside the pence, cut as the pence are.
        return figures.price(price, currency, locale=locale), True, None
    if rate is None:
        return None, False, _("no exchange rate to {currency} just now").format(currency=display)
    with maths():
        value = price * rate.rate
        rounded = value.quantize(Decimal(1).scaleb(-converted_places(value, display)))
    note = None
    if not rate.live:
        # A daily rate standing in for a current one: which day's, is said.
        note = _("at the rate of {day}").format(day=format_date(rate.rate_date, locale))
    return format_money_in_full(rounded, display, locale), False, note


def _change(quote: Quote, scale: int, locale: str, split_today: SplitToday | None) -> Change | None:
    previous = close_to_measure_from(quote.price, quote.prev_close, split_today, quote.as_of)
    if previous is None:
        return None
    with maths():
        moved = quote.price - previous
    return price_change(moved, quote.currency, scale, of=previous, locale=locale)


def _source_line(
    quote: Quote, exchange: Exchange | None, source: str, now: datetime, locale: str
) -> str:
    """When the price is from, in the exchange's own time, and who gave it."""
    zone = _NO_EXCHANGE_ZONE if exchange is None else exchange.timezone
    its_day = quote.as_of.astimezone(ZoneInfo(zone)).date()
    today = its_day == now.astimezone(ZoneInfo(zone)).date()
    time = format_time(quote.as_of, locale, zone)
    named = format_zone(quote.as_of, locale, zone)
    if named is None and exchange is not None:
        # The locale would write the zone's name out in full: the exchange names it.
        when = _("{time} {exchange} time").format(
            time=time, exchange=exchange.short_name or exchange.name
        )
        if not today:
            when = _("{day}, {time}").format(day=format_date(its_day, locale), time=when)
    elif named is not None and today:
        when = _("{time} {zone}").format(time=time, zone=named)
    else:
        when = format_when(quote.as_of, locale, zone)
    if quote.market_state == "closed":
        return _("at close {when}, from {source}").format(when=when, source=source)
    return _("at {when}, from {source}").format(when=when, source=source)


def _extended(quote: Quote, scale: int, exchange: Exchange | None, locale: str) -> str | None:
    """The later price from before the open or after the close, when the quote has one."""
    if (
        quote.extended_price is None
        or quote.extended_as_of is None
        or quote.extended_session is None
    ):
        return None
    zone = _NO_EXCHANGE_ZONE if exchange is None else exchange.timezone
    said = {
        "price": figures.price(
            quote.extended_price, quote.currency, unit_scale=scale, locale=locale
        ),
        "time": format_time(quote.extended_as_of, locale, zone),
    }
    if quote.extended_session == "pre":
        return _("Before the open: {price} at {time}").format(**said)
    return _("After the close: {price} at {time}").format(**said)
