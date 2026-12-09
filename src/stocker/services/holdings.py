"""Holdings and gains, for one portfolio and for all of them.

Nothing here is stored. Each time it is asked, the service reads the trades and the
splits that apply, asks for the prices and the exchange rates the figures need, and
hands them to the pure maths in ``stocker.domain``. So changing how a portfolio works
out cost, or storing or ignoring a split, changes the next answer and no row.

Each instrument in each portfolio is worked out on its own, by its portfolio's way of
working out cost. "All portfolios" is the sum of those: the same share in two
portfolios is two holdings, and is never pooled into one.

A figure that cannot be worked out is left out, and named. It is never shown as
zero, and never stops the others: the holding it belongs to carries what the problem
is, and the totals say which holdings they do not cover.

Dividends are never part of what a holding is worth. What was received is shown beside
the gains, and is part of them only when the user has asked for dividends to be
counted. Then the dividends of what is still held join the gain on what is held, and
those of what is all sold join the gain on what was sold: each is counted once. The
dividends of a holding that is left out of its gain stay beside it, in neither.

What a holding is worth is also worked out on its own, from its price and the current
rate alone, so it is there when its cost is not. What its price did today is the move
from the previous close, at the rate now. "Today" for a portfolio is the sum of that
over the holdings that are in its gain, and names those of them it could not cover.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.db.models import Instrument
from stocker.domain import gains
from stocker.domain.dividend_maths import GainParts, with_dividends
from stocker.domain.exact import divide, maths
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.gains import Amount, Gain, NoRate, Rate, Realised
from stocker.domain.lots import CostMethod, Oversold, Position, Trade, build_position
from stocker.domain.minor_units import major_currency_or_none
from stocker.domain.types import Quote, Split
from stocker.i18n import _
from stocker.providers.router import InstrumentRef
from stocker.services import user_settings
from stocker.services.alert_eval import SplitToday, close_to_measure_from
from stocker.services.calendars import CalendarService
from stocker.services.corporate_actions import applying_splits, exchange_day
from stocker.services.dividends import DividendService, DividendTotal
from stocker.services.fx import FxService
from stocker.services.instruments import instrument_refs
from stocker.services.portfolios import PortfolioError, list_portfolios
from stocker.services.quotes import QuoteService
from stocker.services.ratebook import Missing, RateBook
from stocker.services.splits import split_today
from stocker.services.trades import as_trade, trades_of

# Why a figure of a holding is missing:
# - "no_price": no price came for it, and something is held;
# - "currency_mismatch": a price came, in a currency the instrument is not stored in;
# - "no_rate": no source had an exchange rate a figure needs, when asked;
# - "rate_later": such a rate could not be asked for just now;
# - "oversold": a sell is for more than was held when it was applied.
Problem = Literal["no_price", "no_rate", "rate_later", "oversold", "currency_mismatch"]


@dataclass(frozen=True)
class MissingRate:
    """An exchange rate that a figure needed and that could not be had."""

    base: str
    quote: str
    # None: the current rate.
    on: date | None
    why: Missing


@dataclass(frozen=True)
class Holding:
    """One instrument in one portfolio: what is held, what it cost, and the gains."""

    portfolio_id: int
    instrument_id: int
    quote_currency: str
    method: CostMethod
    # Held now, on today's share basis; zero when all is sold.
    quantity: Decimal
    # What is held cost, in the quote currency. None when nothing is held or it cannot
    # be worked out.
    cost_in_quote: Amount | None
    # Per share on today's basis, in the quote currency.
    cost_price: Decimal | None
    # None when nothing is held, so none was asked for, or none came. One in a
    # currency other than ``quote_currency`` is kept, to be named, and not used.
    quote: Quote | None
    # From the quote currency to the display currency. None when they are the same,
    # when nothing is held, or when there is none.
    live_rate: Rate | None
    # None when nothing is held or it cannot be worked out.
    gain: Gain | None
    # None when nothing was sold or it cannot be worked out.
    realised: Realised | None
    # () when every figure above is sound.
    problems: tuple[Problem, ...]
    # Whether anything was sold. False too when that cannot be told: "oversold".
    sold: bool = False
    # The rates behind "no_rate" and "rate_later": the first each figure stopped at.
    missing_rates: tuple[MissingRate, ...] = ()
    # This holding's counted dividends, in the display currency. Never part of ``gain``.
    dividends: Decimal = Decimal(0)
    # Whether some of them were converted at a historical rate, and at one not final.
    dividends_estimated: bool = False
    dividends_provisional: bool = False
    # What is held is worth now, in the display currency: there whenever a price and
    # the current rate are, also when ``gain`` is not. Equal to ``gain.value`` when
    # both are there.
    value: Amount | None = None
    # The same in the quote currency: the shares held x the price. None without a price.
    value_in_quote: Decimal | None = None
    # What the move from the previous close to the price did to ``value``, in the
    # display currency. None without a previous close, a price or the current rate.
    # On the day of a split, from the previous close as shares are counted today.
    day_change: Decimal | None = None
    # The currencies the lots still held were paid for in: sorted, each once.
    paid_currencies: tuple[str, ...] = ()
    # The splits that take effect today (``splits.split_today``). None when none does.
    # ``day_change`` is measured across them, and a page that shows the price's own
    # change beside it measures that so too.
    split_today: SplitToday | None = None


@dataclass(frozen=True)
class DayChange:
    """What today's price moves did to a set of holdings, in the display currency."""

    currency: str
    # The sum of the holdings' day changes.
    amount: Decimal
    # What those holdings were worth at their previous closes, at the rate now.
    before: Decimal
    # Never set as things are: no current rate is ever marked as not final.
    provisional: bool = False

    @property
    def percent(self) -> Decimal | None:
        """``amount`` as a fraction of ``before``: 0.01 is 1%. None when ``before`` is zero."""
        if self.before.is_zero():
            return None
        return divide(self.amount, self.before)


@dataclass(frozen=True)
class Summary:
    """The holdings of one portfolio or of all, and what they add up to."""

    # The currency the gains are in.
    display: str
    # Every (portfolio, instrument) with a trade; by the portfolios' order, then ticker.
    holdings: tuple[Holding, ...]
    # The sum over the holdings with a gain.
    gain: Gain
    # The sum over the holdings with a realised figure.
    realised: Realised
    # The holdings with problems: what the two sums do not cover in full.
    left_out: tuple[Holding, ...]
    # Every dividend received that could be counted, of what is held and of what is
    # not, and the entries that could not be.
    dividends: DividendTotal
    # ``gain`` in its parts, with the dividends of the holdings that are in it: those
    # with something held and no problem. They are in its total only when counted.
    parts: GainParts
    # ``realised.gain``, and with it, when dividends are counted, the dividends of
    # what is no longer held and has no problem, and of what was never traded.
    realised_with_dividends: Decimal
    # What today's price moves did to the holdings in ``gain`` that have a previous
    # close. None when none of them has one: never a zero.
    day_change: DayChange | None = None
    # The holdings that are in ``gain`` and not in ``day_change``.
    day_change_left_out: tuple[Holding, ...] = ()


@dataclass(frozen=True)
class _Stored:
    """One instrument in one portfolio, as the database has it."""

    portfolio_id: int
    method: CostMethod
    instrument_id: int
    quote_currency: str
    trades: tuple[Trade, ...]
    splits: tuple[Split, ...]


class HoldingsService:
    """Works out what is held and what it has gained, from what is stored, on every read."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        quotes: QuoteService,
        fx: FxService,
        dividends: DividendService,
        clock: Clock,
        exchanges: ExchangeTable | None = None,
        calendars: CalendarService | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._quotes = quotes
        self._fx = fx
        self._dividends = dividends
        self._clock = clock
        # Tells which day it is where an instrument trades: a split counts from its
        # ex-date there. Without it the day is that of UTC.
        self._exchanges = exchanges
        # Say which session came before today, on the day of a split. None: the day before.
        self._calendars = calendars

    async def summary(
        self,
        display: str,
        portfolio_id: int | None = None,
        *,
        count_dividends: bool | None = None,
        instrument_id: int | None = None,
        priced: bool = True,
    ) -> Summary:
        """The holdings of the portfolio, or of all of them, with gains in ``display``.

        With ``instrument_id``, only that instrument's: nothing of any other is read,
        asked for or worked out, and every sum is over its holdings alone.

        A price of any age is used, and each holding carries the quote it was valued
        at. Each price is asked for once and each rate once, and nothing is written
        here.

        With ``priced`` False no price is asked for at all: every holding is as one
        whose price could not be had. What is held and what it cost are the same
        either way, and that is all such a summary is for.

        ``count_dividends`` says whether the dividends received are part of the gains:
        None leaves it to the user's setting. Either way ``gain`` and ``realised`` are
        without them.

        Raises ``ValueError`` unless ``display`` is a currency in its major unit, and
        ``PortfolioError`` for a portfolio that is not there. Never raises for a
        price or a rate that cannot be had: the holding says what is missing.
        """
        if major_currency_or_none(display) is None:
            raise ValueError(f"{display!r} is not a currency figures can be shown in")
        stored, refs, setting, splits_today = await asyncio.to_thread(
            self._read, portfolio_id, instrument_id
        )
        counted = setting if count_dividends is None else count_dividends

        # None: a sell is for more than was held, and nothing about it can be known.
        positions: list[Position | None] = []
        for one in stored:
            try:
                positions.append(build_position(one.trades, one.splits, one.method))
            except Oversold:
                positions.append(None)

        held = {
            one.instrument_id: refs[one.instrument_id]
            for one, position in zip(stored, positions, strict=True)
            if position is not None and position.open and one.instrument_id in refs
        }
        prices: dict[int, Quote] = {}
        if held and priced:
            prices = dict((await self._quotes.get(list(held.values()))).quotes)

        book = RateBook(self._fx)
        needed: set[tuple[str, str, date | None]] = set()
        for one, position in zip(stored, positions, strict=True):
            if position is not None:
                needed |= gains.rates_needed(
                    one.trades, one.quote_currency, display, held=bool(position.open)
                )
        await book.load(sorted(needed, key=_rate_order))

        received = await self._dividends.breakdown(display, portfolio_id, instrument_id)
        holdings = tuple(
            _holding(
                one,
                position,
                prices.get(one.instrument_id),
                display,
                book,
                received.by_holding.get((one.portfolio_id, one.instrument_id)),
                splits_today.get(one.instrument_id),
            )
            for one, position in zip(stored, positions, strict=True)
        )
        # What is still held, and what is left out of a gain: the dividends of neither
        # belong with what was sold.
        not_sold = {
            (h.portfolio_id, h.instrument_id) for h in holdings if h.quantity > 0 or h.problems
        }
        with maths():
            gain = sum((h.gain for h in holdings if h.gain is not None), Gain.zero(display))
            realised = sum(
                (h.realised for h in holdings if h.realised is not None), Realised.zero(display)
            )
            # Of the holdings that are in the gain. One with a problem keeps its
            # dividends beside it, in neither sum.
            of_held = sum(
                (h.dividends for h in holdings if h.quantity > 0 and not h.problems), Decimal(0)
            )
            # Of what is no longer held and has its gain worked out, and of what there
            # never was a trade in.
            of_sold = sum(
                (
                    amount.value
                    for pair, amount in received.by_holding.items()
                    if pair not in not_sold
                ),
                Decimal(0),
            )
            realised_with_dividends = realised.gain + of_sold if counted else realised.gain
        return Summary(
            display=display,
            holdings=holdings,
            gain=gain,
            realised=realised,
            left_out=tuple(h for h in holdings if h.problems),
            dividends=received.total,
            parts=with_dividends(gain, of_held, count=counted),
            realised_with_dividends=realised_with_dividends,
            day_change=day_change_of(holdings, display),
            day_change_left_out=tuple(
                h for h in holdings if h.gain is not None and h.day_change is None
            ),
        )

    def _read(
        self, portfolio_id: int | None, only: int | None = None
    ) -> tuple[list[_Stored], dict[int, InstrumentRef], bool, dict[int, SplitToday]]:
        """Every (portfolio, instrument) with a trade, in the order shown, and the refs.

        With ``only``, an instrument's id, those of that instrument alone.

        And whether the user has asked for dividends to be counted in gains; and, for
        each instrument a split takes effect on today, what a price from before it is
        multiplied by (``splits.split_today``).
        """
        with self._session_factory() as session:
            portfolios = list_portfolios(session)
            if portfolio_id is not None:
                portfolios = [row for row in portfolios if row.id == portfolio_id]
                if not portfolios:
                    raise PortfolioError(_("That portfolio is no longer there."))
            instruments: dict[int, Instrument] = {}
            splits: dict[int, tuple[Split, ...]] = {}
            stored: list[_Stored] = []
            for portfolio in portfolios:
                by_instrument: dict[int, list[Trade]] = {}
                for row in trades_of(session, portfolio.id, only):
                    by_instrument.setdefault(row.instrument_id, []).append(as_trade(row))
                for instrument_id in by_instrument:
                    if instrument_id not in instruments:
                        instrument = session.get(Instrument, instrument_id)
                        # The table keeps an instrument there as long as a trade is in it.
                        assert instrument is not None
                        instruments[instrument_id] = instrument
                        today = exchange_day(self._clock.now(), instrument.mic, self._exchanges)
                        splits[instrument_id] = tuple(
                            applying_splits(session, instrument_id, today)
                        )

                def place(instrument_id: int) -> tuple[str, str, int]:
                    ticker = instruments[instrument_id].ticker
                    return ticker.casefold(), ticker, instrument_id

                stored.extend(
                    _Stored(
                        portfolio_id=portfolio.id,
                        method=portfolio.cost_method,
                        instrument_id=instrument_id,
                        quote_currency=instruments[instrument_id].quote_currency,
                        trades=tuple(by_instrument[instrument_id]),
                        splits=splits[instrument_id],
                    )
                    for instrument_id in sorted(by_instrument, key=place)
                )
            refs = instrument_refs(session, list(instruments))
            now = self._clock.now()
            splits_today = {
                instrument_id: factor
                for instrument_id, ref in refs.items()
                if (factor := split_today(session, ref, now, self._exchanges, self._calendars))
                is not None
            }
            return (
                stored,
                refs,
                user_settings.count_dividends_in_gains(session),
                splits_today,
            )


def _rate_order(key: tuple[str, str, date | None]) -> tuple[str, str, bool, date]:
    base, quote, on = key
    return base, quote, on is not None, on or date.min


def day_change_of(holdings: Sequence[Holding], display: str) -> DayChange | None:
    """Today's change over the holdings that are in the gain and have one, None for none.

    ``Summary.day_change`` is this over all of its holdings. A page that shows some of
    them, one portfolio's of a stock, asks for theirs here.
    """
    moved = [
        (h.value, h.day_change)
        for h in holdings
        if h.gain is not None and h.value is not None and h.day_change is not None
    ]
    if not moved:
        return None
    with maths():
        return DayChange(
            currency=display,
            amount=sum((change for _value, change in moved), Decimal(0)),
            before=sum((value.value - change for value, change in moved), Decimal(0)),
            provisional=any(value.provisional for value, _change in moved),
        )


def _holding(
    stored: _Stored,
    position: Position | None,
    quote: Quote | None,
    display: str,
    book: RateBook,
    dividends: Amount | None,
    split_today: SplitToday | None = None,
) -> Holding:
    """Every figure of one holding that can be worked out, and what stopped the rest.

    ``dividends`` is what it received that could be counted, None for none.
    ``split_today`` is the splits that take effect today, None when none does: today's
    change is measured across the split, from ``alert_eval.close_to_measure_from``.
    """
    q = stored.quote_currency
    problems: list[Problem] = []
    missing: list[MissingRate] = []

    def without_a_rate(error: NoRate) -> None:
        """Note the rate a figure stopped at."""
        why = book.why_missing(error.base, error.quote, error.on)
        rate = MissingRate(error.base, error.quote, error.on, why)
        if rate not in missing:
            missing.append(rate)
        problem: Problem = "no_rate" if why == "none" else "rate_later"
        if problem not in problems:
            problems.append(problem)

    def made(
        quantity: Decimal = Decimal(0),
        cost: Amount | None = None,
        cost_price: Decimal | None = None,
        live_rate: Rate | None = None,
        gain: Gain | None = None,
        realised: Realised | None = None,
        sold: bool = False,
        value: Amount | None = None,
        value_in_quote: Decimal | None = None,
        day_change: Decimal | None = None,
        paid_currencies: tuple[str, ...] = (),
    ) -> Holding:
        return Holding(
            portfolio_id=stored.portfolio_id,
            instrument_id=stored.instrument_id,
            quote_currency=q,
            method=stored.method,
            quantity=quantity,
            cost_in_quote=cost,
            cost_price=cost_price,
            quote=quote,
            live_rate=live_rate,
            gain=gain,
            realised=realised,
            problems=tuple(problems),
            sold=sold,
            missing_rates=tuple(missing),
            dividends=Decimal(0) if dividends is None else dividends.value,
            dividends_estimated=dividends is not None and dividends.estimated,
            dividends_provisional=dividends is not None and dividends.provisional,
            value=value,
            value_in_quote=value_in_quote,
            day_change=day_change,
            paid_currencies=paid_currencies,
            split_today=split_today,
        )

    if position is None:
        problems.append("oversold")
        return made()

    cost: Amount | None = None
    cost_price: Decimal | None = None
    live_rate: Rate | None = None
    gain: Gain | None = None
    realised: Realised | None = None
    value: Amount | None = None
    value_in_quote: Decimal | None = None
    day_change: Decimal | None = None
    if position.open:
        try:
            cost = gains.cost_in_quote(position.open, q, book)
            cost_price = gains.cost_price(position.open, q, book)
        except NoRate as error:
            cost = None
            without_a_rate(error)
        if display != q:
            live_rate = book.live(q, display)
        if quote is None:
            problems.append("no_price")
        elif quote.currency != q:
            problems.append("currency_mismatch")
        else:
            value_in_quote = gains.open_value(position.open, q, q, quote.price, book).value
            try:
                gain = gains.open_gain(position.open, q, display, quote.price, book)
            except NoRate as error:
                without_a_rate(error)
            try:
                # Apart from the gain: only the current rate is in these two.
                value = gains.open_value(position.open, q, display, quote.price, book)
                # Across a split of today: what is held is counted in the new shares.
                previous = close_to_measure_from(
                    quote.price, quote.prev_close, split_today, quote.as_of
                )
                if previous is not None and previous > 0:
                    day_change = gains.day_change(
                        position.open, q, display, quote.price, previous, book
                    ).value
            except NoRate:
                # The current rate, which the gain stopped at first and has named.
                pass
    if position.disposals:
        try:
            realised = gains.realised_gain(position.disposals, q, display, book)
        except NoRate as error:
            without_a_rate(error)
    return made(
        quantity=position.quantity,
        cost=cost,
        cost_price=cost_price,
        live_rate=live_rate,
        gain=gain,
        realised=realised,
        sold=bool(position.disposals),
        value=value,
        value_in_quote=value_in_quote,
        day_change=day_change,
        paid_currencies=tuple(sorted({held.trade.paid_currency for held in position.open})),
    )


def cost_and_shares(holdings: Sequence[Holding]) -> tuple[Decimal, Decimal] | None:
    """The cost of what is held, in the quote currency, and how many shares that is.

    Over every holding together, as shares are counted today. None when nothing is
    held, and when the cost of any holding cannot be worked out: a part of the cost
    over all of the shares would be a wrong figure. The holdings are those of one
    instrument: the costs of two would not be in one currency.
    """
    held = [holding for holding in holdings if holding.quantity > 0]
    if not held or any(holding.cost_in_quote is None for holding in held):
        return None
    with maths():
        cost = sum(
            (holding.cost_in_quote.value for holding in held if holding.cost_in_quote is not None),
            Decimal(0),
        )
        shares = sum((holding.quantity for holding in held), Decimal(0))
    return cost, shares


def figures_missing(holding: Holding) -> tuple[bool, bool]:
    """Whether the gain on what is held, and the gain on what was sold, are left out.

    Both are for a holding nothing can be known about.
    """
    if "oversold" in holding.problems:
        return True, True
    return (
        holding.quantity > 0 and holding.gain is None,
        holding.sold and holding.realised is None,
    )
