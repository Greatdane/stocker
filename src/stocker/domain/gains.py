"""What a holding cost, what it is worth, and the gain, in any display currency.

Three currencies can be in play: the quote currency Q the instrument is priced
in, the currency a trade was paid in, and the display currency D the figures
are shown in. A rate is asked for as the pair that is needed and is never
inverted or built from two others. When there is none, ``NoRate`` is raised
and names the pair.

A trade in the quote currency (``amount_in_quote``). With gross = quantity x
price, a buy or a "Received" is gross plus its fees in Q, and a sell is gross
less its fees in Q. The fees in Q are, by the first rule that fits:

1. no fees: zero;
2. the fee currency is Q: the fees;
3. ``paid_total`` is given: fees x gross ÷ (paid_total - fees) for a buy and
   fees x gross ÷ (paid_total + fees) for a sell, the rate the trade itself
   implies; unless that divisor or gross is not above zero, when rule 5 applies;
4. ``fx_rate`` is given: fees ÷ fx_rate;
5. otherwise fees x the rate from the fee currency to Q on the trade date, and
   the amount is estimated.

A trade in the display currency (``amount_in``), by the first rule that fits:

1. D is Q: the amount in Q;
2. D is the paid currency and ``paid_total`` is given: ``paid_total``, exact;
3. D is the paid currency and ``fx_rate`` is given: gross x fx_rate, plus (a
   buy) or less (a sell) the fees if they are in the paid currency, and
   otherwise the amount in Q x fx_rate; exact;
4. the amount in Q is zero: zero, exact, and no rate is asked for;
5. otherwise the amount in Q x the rate from Q to D on the trade date, estimated.

"Your real rate" (``real_rate``) is the rate the trade itself had, from the
quote currency to the paid currency: ``fx_rate`` when the user typed one, and
otherwise what was paid for the shares alone over gross. It includes the
broker's spread, which is intended.

What is still held (``open_gain``), at a current price p and the current rate L
from Q to D (1 when D is Q):

- value = the units held x p x L;
- cost = each acquisition's amount in D x the share of it still held;
- cost_at_live = each acquisition's amount in Q x that share x L.

The total gain is value - cost. The part from the share price is value -
cost_at_live, and the part from exchange rates is cost_at_live - cost, so the
two parts are the total exactly, and a cost of zero divides nothing.

What was sold (``realised_gain``): for each part of an acquisition a sell took,
the proceeds are the sell's amount in D x that part's units ÷ the sell's units,
and the cost is the acquisition's amount in D x the share of it taken.

A figure is estimated when a historical rate went into it, not only what was
really paid, and provisional when a rate that went into it is for a day that
is not final yet.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol

from stocker.domain.exact import divide, maths
from stocker.domain.lots import Disposal, Slice, Trade


@dataclass(frozen=True)
class Rate:
    # One of the base currency buys this much of the quote currency.
    rate: Decimal
    # The day the rate is really from.
    rate_date: date
    # Its day is not final yet.
    provisional: bool = False
    # False: a daily rate standing in for a current one.
    live: bool = True


class Rates(Protocol):
    """Where exchange rates come from. It is never asked for a currency against itself."""

    def historical(self, base: str, quote: str, on: date) -> Rate | None: ...

    def live(self, base: str, quote: str) -> Rate | None: ...


class NoRate(Exception):
    """There is no rate for a pair that a figure needs."""

    def __init__(self, *, base: str, quote: str, on: date | None) -> None:
        when = "now" if on is None else f"on {on.isoformat()}"
        super().__init__(f"no rate from {base} to {quote} {when}")
        self.base = base
        self.quote = quote
        # None: the current rate.
        self.on = on


@dataclass(frozen=True)
class Amount:
    value: Decimal
    currency: str
    # Worked out with a historical rate, not from what was paid.
    estimated: bool = False
    # A rate used is for a day that is not final.
    provisional: bool = False


@dataclass(frozen=True)
class Gain:
    """What is held: three amounts in the display currency, and every gain a difference of them."""

    # The display currency.
    currency: str
    # What it is worth now.
    value: Decimal
    # What it cost.
    cost: Decimal
    # Its cost in the quote currency, at the current rate.
    cost_at_live: Decimal
    estimated: bool = False
    provisional: bool = False

    @property
    def total(self) -> Decimal:
        with maths():
            return self.value - self.cost

    @property
    def price(self) -> Decimal:
        """The part of the gain that came from the share price."""
        with maths():
            return self.value - self.cost_at_live

    @property
    def fx(self) -> Decimal:
        """The part of the gain that came from exchange rates."""
        with maths():
            return self.cost_at_live - self.cost

    @property
    def percent(self) -> Decimal | None:
        """The total gain as a fraction of the cost: 0.25 is 25%. None when the cost is zero."""
        if self.cost.is_zero():
            return None
        return divide(self.total, self.cost)

    def __add__(self, other: "Gain") -> "Gain":
        if other.currency != self.currency:
            raise ValueError(
                f"a gain in {self.currency} cannot be added to one in {other.currency}"
            )
        with maths():
            return Gain(
                self.currency,
                self.value + other.value,
                self.cost + other.cost,
                self.cost_at_live + other.cost_at_live,
                estimated=self.estimated or other.estimated,
                provisional=self.provisional or other.provisional,
            )

    @classmethod
    def zero(cls, currency: str) -> "Gain":
        return cls(currency, Decimal(0), Decimal(0), Decimal(0))


@dataclass(frozen=True)
class Realised:
    """What was sold: what it fetched and what it had cost, in the display currency."""

    currency: str
    proceeds: Decimal
    cost: Decimal
    estimated: bool = False
    provisional: bool = False

    @property
    def gain(self) -> Decimal:
        with maths():
            return self.proceeds - self.cost

    def __add__(self, other: "Realised") -> "Realised":
        if other.currency != self.currency:
            raise ValueError(
                f"a realised gain in {self.currency} cannot be added to one in {other.currency}"
            )
        with maths():
            return Realised(
                self.currency,
                self.proceeds + other.proceeds,
                self.cost + other.cost,
                estimated=self.estimated or other.estimated,
                provisional=self.provisional or other.provisional,
            )

    @classmethod
    def zero(cls, currency: str) -> "Realised":
        return cls(currency, Decimal(0), Decimal(0))


def amount_in_quote(trade: Trade, quote_currency: str, rates: Rates) -> Amount:
    """What ``trade`` came to in the quote currency, fees and all, kept whole.

    Estimated only when its fees had to be brought into the quote currency at
    the trade date's rate. Raises ``NoRate`` when that rate is needed and missing.
    """
    raise NotImplementedError


def amount_in(trade: Trade, quote_currency: str, display: str, rates: Rates) -> Amount:
    """What ``trade`` came to in ``display``: what was really paid, where that is known.

    Raises ``NoRate`` when a rate is needed and missing.
    """
    raise NotImplementedError


def real_rate(trade: Trade) -> Decimal | None:
    """The rate from the quote currency to the paid currency, as this trade itself had it.

    None when the user gave neither a rate nor a total, when the trade was paid
    in the quote currency, or when its gross is zero.
    """
    raise NotImplementedError


def cost_in_quote(slices: Sequence[Slice], quote_currency: str, rates: Rates) -> Amount:
    """What ``slices`` cost in the quote currency: each acquisition's amount x the share held."""
    raise NotImplementedError


def cost_price(slices: Sequence[Slice], quote_currency: str, rates: Rates) -> Decimal | None:
    """The cost of one unit of ``slices`` in the quote currency, on today's share basis.

    None when ``slices`` hold nothing.
    """
    raise NotImplementedError


def open_gain(
    slices: Sequence[Slice], quote_currency: str, display: str, price: Decimal, rates: Rates
) -> Gain:
    """The gain on what is still held, at ``price`` in the quote currency, shown in ``display``.

    The current rate is asked for once. Raises ``NoRate`` when a rate is needed
    and missing.
    """
    raise NotImplementedError


def realised_gain(
    disposals: Sequence[Disposal], quote_currency: str, display: str, rates: Rates
) -> Realised:
    """The proceeds and the cost of everything ``disposals`` sold, in ``display``.

    Raises ``NoRate`` when a rate is needed and missing.
    """
    raise NotImplementedError


def rates_needed(
    trades: Sequence[Trade], quote_currency: str, display: str, *, held: bool
) -> frozenset[tuple[str, str, date | None]]:
    """Every rate the gains of ``trades`` in ``display`` ask for: (base, quote, day).

    A day of None is the current rate, which is needed only when something is
    still ``held``. Nothing is listed that would not be asked for.
    """
    raise NotImplementedError


def display_parts(
    total: Decimal, parts: Sequence[Decimal], places: int
) -> tuple[Decimal, tuple[Decimal, ...]]:
    """``total`` and its ``parts`` rounded to ``places``, so that the parts still sum to the total.

    Each is rounded half to even, and whatever the rounded parts then miss the
    rounded total by goes to the largest part.
    """
    raise NotImplementedError
