"""A stock's key figures: the day's open, range and volume, the range of the last year,
and what a year of dividends comes to beside the price.

Nothing here is asked of a source. The previous close is the quote's own. The rest is
read from the daily bars that are stored, as the chart or the daily job left them: a
stock with none stored has no ranges, and a figure that cannot be known is None, never
a zero.

The dividend yield is worked out here from the dividends that are stored, and is no
source's own figure: every dividend with an ex-date in the last 365 days, each as one
share of today received it (a dividend paid before a split is divided by that split),
added up and set over the price.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.exact import from_fraction, maths
from stocker.domain.lots import split_factor
from stocker.domain.types import Bar, Dividend, Quote, Split
from stocker.services.corporate_actions import exchange_day
from stocker.services.history import as_counted_today

# How far back "the last year" goes, for the range and for the dividends alike.
_A_YEAR = timedelta(days=365)


@dataclass(frozen=True)
class KeyFigures:
    """What is known of a stock beside its price. Every field is None when it cannot be known.

    Every price is in the major unit of the stock's currency, as shares are counted today.
    """

    # Of the daily bar of the quote's own day, like the day's range and the volume.
    open: Decimal | None
    # The quote's.
    previous_close: Decimal | None
    day_low: Decimal | None
    day_high: Decimal | None
    # Over the stored daily bars of the last 365 days, today's included.
    year_low: Decimal | None
    year_high: Decimal | None
    # How many changed hands on the quote's own day. None for none at all: a source
    # with no count to give says nought.
    volume: int | None
    # A fraction, 0.02 for 2%: the stored dividends with an ex-date in the last 365
    # days, per share as shares are counted today, over the price.
    dividend_yield: Decimal | None


@dataclass(frozen=True)
class _Stored:
    """What the database has of one instrument."""

    # The daily bars of the last year, oldest first, as stored.
    bars: list[Bar]
    # The day up to which splits are worked into them. None with none stored.
    adjusted_through: date | None
    # The splits and the dividends that apply, oldest first.
    splits: list[Split]
    dividends: list[Dividend]


async def key_figures(data: DataLayer, instrument: Instrument, quote: Quote | None) -> KeyFigures:
    """The key figures of ``instrument``, ``quote`` being the price its page shows.

    ``quote`` is None when no price could be had. One in another currency than the
    instrument's is no price of it, and is passed over as if there were none.

    No source is asked anything: the bars are read as they are stored. Call it after
    whatever brings them up to date (the page's chart does), not before.
    """
    # A coin trades on no exchange, whatever it was stored with: its day is UTC's.
    mic = None if instrument.kind == "crypto" else instrument.mic
    today = exchange_day(data.clock.now(), mic, data.exchanges)
    stored = await asyncio.to_thread(_read, data, instrument.id, today)
    if quote is not None and quote.currency != instrument.quote_currency:
        quote = None

    behind = Fraction(1)
    if stored.adjusted_through is not None:
        # The splits that apply and are not worked into the stored bars yet.
        behind = split_factor(stored.splits, stored.adjusted_through)
    bars = [as_counted_today(bar, behind) for bar in stored.bars]

    of_the_day: Bar | None = None
    if quote is not None:
        quoted_on = exchange_day(quote.as_of, mic, data.exchanges)
        # A daily bar is dated its own day at the exchange, at midnight UTC.
        of_the_day = next((bar for bar in bars if bar.ts.date() == quoted_on), None)

    return KeyFigures(
        open=None if of_the_day is None else of_the_day.open,
        previous_close=None if quote is None else quote.prev_close,
        day_low=None if of_the_day is None else of_the_day.low,
        day_high=None if of_the_day is None else of_the_day.high,
        year_low=min((bar.low for bar in bars), default=None),
        year_high=max((bar.high for bar in bars), default=None),
        volume=None if of_the_day is None else of_the_day.volume or None,
        dividend_yield=(
            None
            if quote is None or instrument.kind == "crypto"
            else trailing_yield(
                stored.dividends, stored.splits, quote.price, instrument.quote_currency, today
            )
        ),
    )


def trailing_yield(
    dividends: list[Dividend], splits: list[Split], price: Decimal, currency: str, today: date
) -> Decimal | None:
    """What the dividends of the last 365 days come to beside ``price``, as a fraction.

    Each dividend is per share as shares were counted on its ex-date: it is divided by
    the splits since, so that the sum is for one share of today, as ``price`` is.
    ``splits`` are the ones that apply. ``today`` is the day at the stock's exchange.

    None when there is no dividend in the year, when one of them is in another
    currency than ``currency`` (no sum can be made of the two), and when the price is
    not above zero.
    """
    counted = [d for d in dividends if today - _A_YEAR <= d.ex_date <= today]
    if not counted or price <= 0 or any(d.currency != currency for d in counted):
        return None
    with maths():
        per_share = sum(
            (Fraction(d.amount) / split_factor(splits, d.ex_date) for d in counted), Fraction(0)
        )
        return from_fraction(per_share / Fraction(price))


def _read(data: DataLayer, instrument_id: int, today: date) -> _Stored:
    """For a worker thread: it reads the database."""
    first = today - _A_YEAR
    return _Stored(
        bars=data.history.stored_bars(instrument_id, "1d", _midnight(first), _midnight(today)),
        adjusted_through=data.history.adjusted_through(instrument_id, "1d"),
        splits=data.actions.splits(instrument_id),
        dividends=data.actions.dividends(instrument_id),
    )


def _midnight(day: date) -> datetime:
    """When a daily bar of ``day`` is dated."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)
