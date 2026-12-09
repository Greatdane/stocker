"""A stock's key figures: the day's open, range and volume, the range of the last year,
and what a year of dividends comes to beside the price.

Nothing here is asked of a source. The previous close is the quote's own. The rest is
read from the daily bars that are stored, as the chart or the daily job left them: a
stock with none stored has no ranges, and a figure that cannot be known is None, never
a zero.

A stored daily bar is brought up to date once a day, so the bar of a day that is not
over is the day as it was when it was fetched. Its low and high are then widened by
the price the page shows, and its volume, which nothing can bring up to date, is left
out. A bar is taken as the whole day's only when the quote says the market is closed
and a source answered for the bars after that quote was made.

The dividend yield is worked out here from the dividends that are stored, and is no
source's own figure: every dividend with an ex-date in the last 365 days, today
included, each as one share of today received it (a dividend paid before a split is
divided by that split), added up and set over the price. Each dividend is first set
beside the close of its own ex-date, as the dividend service does: one stored in the
wrong unit, a hundred times out, would make the yield a hundred times out, so with any
dividend that is not believable there is no yield.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.dividend_maths import close_as_traded, unit_check
from stocker.domain.exact import from_fraction, maths
from stocker.domain.lots import split_factor
from stocker.domain.types import Bar, Dividend, Quote, Split
from stocker.services.alert_eval import SplitToday, close_to_measure_from
from stocker.services.corporate_actions import exchange_day
from stocker.services.history import as_counted_today
from stocker.services.splits import split_today_of

# "The last year" is 365 days with today among them, for the range and for the
# dividends alike: it begins this many days before today.
_YEAR_BEGINS = timedelta(days=364)


@dataclass(frozen=True)
class KeyFigures:
    """What is known of a stock beside its price. Every field is None when it cannot be known.

    Every price is in the major unit of the stock's currency, as shares are counted today.
    """

    # Of the daily bar of the quote's own day, like the day's range and the volume.
    open: Decimal | None
    # The quote's. On the day of a split, as shares are counted today, whether or not
    # the source has scaled it yet (``alert_eval.close_to_measure_from``).
    previous_close: Decimal | None
    # Of that bar, widened by the quote's price unless the bar is known to be of the
    # whole day.
    day_low: Decimal | None
    day_high: Decimal | None
    # Over the stored daily bars of the last 365 days, today's included.
    year_low: Decimal | None
    year_high: Decimal | None
    # How many changed hands on the quote's own day. None unless the bar is known to
    # be of the whole day, and for none at all: a source with no count to give says
    # nought.
    volume: int | None
    # A fraction, 0.02 for 2%: the stored dividends with an ex-date in the last 365
    # days, per share as shares are counted today, over the price. None when any of
    # them is not believable beside the close of its day.
    dividend_yield: Decimal | None
    # The day the open, the day's range and the volume are of. None with none of them.
    day: date | None = None
    # Whether that is today where the stock trades.
    day_is_today: bool = False


@dataclass(frozen=True)
class _Stored:
    """What the database has of one instrument."""

    # The daily bars of the last year, oldest first, as stored.
    bars: list[Bar]
    # When a source last answered for them. None when that is not known.
    answered_at: datetime | None
    # The day up to which splits are worked into them. None with none stored.
    adjusted_through: date | None
    # The splits and the dividends that apply, oldest first.
    splits: list[Split]
    dividends: list[Dividend]
    # The splits that take effect today (``splits.split_today``). None when none does.
    split_today: SplitToday | None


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
    stored = await asyncio.to_thread(_read, data, instrument, today)
    if quote is not None and quote.currency != instrument.quote_currency:
        quote = None

    behind = Fraction(1)
    if stored.adjusted_through is not None:
        # The splits that apply and are not worked into the stored bars yet.
        behind = split_factor(stored.splits, stored.adjusted_through)
    bars = [as_counted_today(bar, behind) for bar in stored.bars]

    of_the_day: Bar | None = None
    whole_day = False
    if quote is not None:
        quoted_on = exchange_day(quote.as_of, mic, data.exchanges)
        # A daily bar is dated its own day at the exchange, at midnight UTC.
        of_the_day = next((bar for bar in bars if bar.ts.date() == quoted_on), None)
        # The bar is the whole day's when the day was over at the quote, and a source
        # answered for the bars after it.
        whole_day = (
            quote.market_state == "closed"
            and stored.answered_at is not None
            and stored.answered_at > quote.as_of
        )

    day_low = day_high = None
    volume = None
    if of_the_day is not None and quote is not None:
        if whole_day:
            day_low, day_high = of_the_day.low, of_the_day.high
            volume = of_the_day.volume or None
        else:
            # The day as it stood when the bar was fetched: the price since is in it too.
            day_low = min(of_the_day.low, quote.price)
            day_high = max(of_the_day.high, quote.price)

    previous_close = None
    if quote is not None:
        # On the day of a split, the close today's change is measured from: the page
        # shows that change beside it.
        previous_close = close_to_measure_from(
            quote.price, quote.prev_close, stored.split_today, quote.as_of
        )

    return KeyFigures(
        open=None if of_the_day is None else of_the_day.open,
        previous_close=previous_close,
        day_low=day_low,
        day_high=day_high,
        year_low=min((bar.low for bar in bars), default=None),
        year_high=max((bar.high for bar in bars), default=None),
        volume=volume,
        dividend_yield=(
            None
            if quote is None or instrument.kind == "crypto"
            else trailing_yield(
                stored.dividends,
                stored.splits,
                quote.price,
                instrument.quote_currency,
                today,
                closes={bar.ts.date(): bar.close for bar in stored.bars},
                adjusted_through=stored.adjusted_through,
            )
        ),
        day=None if of_the_day is None else of_the_day.ts.date(),
        day_is_today=of_the_day is not None and of_the_day.ts.date() == today,
    )


def trailing_yield(
    dividends: list[Dividend],
    splits: list[Split],
    price: Decimal,
    currency: str,
    today: date,
    *,
    closes: dict[date, Decimal] | None = None,
    adjusted_through: date | None = None,
) -> Decimal | None:
    """What the dividends of the last 365 days come to beside ``price``, as a fraction.

    The 365 days are today and the 364 before it. Each dividend is per share as shares
    were counted on its ex-date: it is divided by the splits since, so that the sum is
    for one share of today, as ``price`` is. ``splits`` are the ones that apply.
    ``today`` is the day at the stock's exchange.

    ``closes`` are the stored closes by their day, with the splits up to
    ``adjusted_through`` worked in. Each dividend is checked for its unit
    (``dividend_maths.unit_check``) against the close of its ex-date as the share
    traded that day, or, with no close for that day, as a share of today against
    ``price``.

    None when there is no dividend in the year, when one of them is in another
    currency than ``currency`` (no sum can be made of the two), when one of them is
    not believable for its unit, and when the price is not above zero.
    """
    counted = [d for d in dividends if today - _YEAR_BEGINS <= d.ex_date <= today]
    if not counted or price <= 0 or any(d.currency != currency for d in counted):
        return None
    with maths():
        per_share = Fraction(0)
        for dividend in counted:
            as_of_today = Fraction(dividend.amount) / split_factor(splits, dividend.ex_date)
            close = None if closes is None else closes.get(dividend.ex_date)
            if close is None or adjusted_through is None:
                believable = unit_check(from_fraction(as_of_today), price)
            else:
                traded_at = close_as_traded(close, splits, dividend.ex_date, adjusted_through)
                believable = unit_check(dividend.amount, traded_at)
            if believable != "ok":
                return None
            per_share += as_of_today
        return from_fraction(per_share / Fraction(price))


def _read(data: DataLayer, instrument: Instrument, today: date) -> _Stored:
    """For a worker thread: it reads the database."""
    instrument_id = instrument.id
    first = today - _YEAR_BEGINS
    with data.session_factory() as session:
        split = split_today_of(
            session,
            instrument_id,
            instrument.kind,
            instrument.mic,
            data.clock.now(),
            data.exchanges,
            data.calendars,
        )
    # Before the bars: a fetch that ends in between then makes the bars newer than it
    # says, never older.
    answered_at = data.history.answered_at(instrument_id, "1d")
    return _Stored(
        bars=data.history.stored_bars(instrument_id, "1d", _midnight(first), _midnight(today)),
        answered_at=answered_at,
        adjusted_through=data.history.adjusted_through(instrument_id, "1d"),
        splits=data.actions.splits(instrument_id),
        dividends=data.actions.dividends(instrument_id),
        split_today=split,
    )


def _midnight(day: date) -> datetime:
    """When a daily bar of ``day`` is dated."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)
