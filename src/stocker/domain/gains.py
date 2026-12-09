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
otherwise what was paid for the shares alone over gross. With fees in the paid
currency that is (paid_total - fees) ÷ gross for a buy and (paid_total + fees)
÷ gross for a sell. Fees in the quote currency were paid for at the same rate
as the shares, so it is paid_total ÷ (gross + fees) for a buy and paid_total ÷
(gross - fees) for a sell. It includes the broker's spread, which is intended.

What is still held (``open_gain``), at a current price p and the current rate L
from Q to D (1 when D is Q):

- value = the units held x p x L;
- cost = each acquisition's amount in D x the share of it still held;
- cost_at_live = each acquisition's amount in Q x that share x L.

The total gain is value - cost. The part from the share price is value -
cost_at_live, and the part from exchange rates is cost_at_live - cost, so the
two parts are the total exactly, and a cost of zero divides nothing.

What is held is worth the same on its own (``open_value``): the units held x p
x L, which is the value above to the last place. It needs the current rate and
no historical one, so it is there when the cost is not.

What the price did today (``day_change``), from the previous close c: the units
held x (p - c) x L. Both prices are at the rate now, so a move in the exchange
rate since yesterday is no part of it. Neither figure is ever estimated.

What was sold (``realised_gain``): for each part of an acquisition a sell took,
the proceeds are the sell's amount in D x that part's units ÷ the sell's units,
and the cost is the acquisition's amount in D x the share of it taken.

By average cost a sell takes the same part, sold over held, of what is left of
every acquisition held. So its parts' proceeds come to the sell's amount in D,
and their cost to that part of what everything held had cost. The sum is done
that way: what the acquisitions held cost is kept as one running figure, each
sell takes its part of it, and no sell's parts are gone through one by one.
It is the same fraction as the sum over the parts.

A figure is estimated when a historical rate went into it, not only what was
really paid, and provisional when a rate that went into it is for a day that
is not final yet.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Protocol

from stocker.domain.exact import divide, from_fraction, maths
from stocker.domain.lots import Disposal, Pool, Pooled, Slice, Trade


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


def _historical(rates: Rates, base: str, quote: str, on: date) -> Rate:
    rate = rates.historical(base, quote, on)
    if rate is None:
        raise NoRate(base=base, quote=quote, on=on)
    return rate


def _gross(trade: Trade) -> Decimal:
    return trade.quantity * trade.price


def _fees_without_a_rate(trade: Trade, quote_currency: str) -> Decimal | None:
    """The fees of ``trade`` in the quote currency by rules 1 to 4, or None when rule 5 applies.

    Raises ``ValueError`` for fees in a currency that is neither the quote
    currency nor the one the trade was paid in.
    """
    if trade.fee_currency not in (quote_currency, trade.paid_currency):
        raise ValueError(
            f"the fees of trade {trade.id} are in {trade.fee_currency}, which is neither "
            f"{quote_currency} nor {trade.paid_currency}"
        )
    if trade.fees.is_zero():
        return Decimal(0)
    if trade.fee_currency == quote_currency:
        return trade.fees
    if trade.paid_total is not None:
        gross = _gross(trade)
        # What was paid for the shares alone, in the paid currency.
        if trade.side == "sell":
            for_shares = trade.paid_total + trade.fees
        else:
            for_shares = trade.paid_total - trade.fees
        if gross > 0 and for_shares > 0:
            return divide(trade.fees * gross, for_shares)
        return None
    if trade.fx_rate is not None:
        return divide(trade.fees, trade.fx_rate)
    return None


def _paid_exactly(trade: Trade, quote_currency: str, display: str) -> bool:
    """Whether the amount of ``trade`` in ``display`` is what was paid: rule 2 or 3."""
    return (
        display != quote_currency
        and display == trade.paid_currency
        and (trade.paid_total is not None or trade.fx_rate is not None)
    )


def _in_display(
    trade: Trade, quote_currency: str, display: str, rates: Rates, in_quote: Callable[[], Amount]
) -> Amount:
    """``amount_in``, with the amount in the quote currency asked of ``in_quote`` when needed."""
    if display == quote_currency:
        return in_quote()
    if display == trade.paid_currency:
        if trade.paid_total is not None:
            return Amount(trade.paid_total, display)
        if trade.fx_rate is not None:
            if trade.fee_currency == trade.paid_currency:
                shares = _gross(trade) * trade.fx_rate
                if trade.side == "sell":
                    return Amount(shares - trade.fees, display)
                return Amount(shares + trade.fees, display)
            return Amount(in_quote().value * trade.fx_rate, display)
    known = in_quote()
    if known.value.is_zero():
        return Amount(Decimal(0), display, estimated=known.estimated, provisional=known.provisional)
    rate = _historical(rates, quote_currency, display, trade.trade_date)
    return Amount(
        known.value * rate.rate,
        display,
        estimated=True,
        provisional=known.provisional or rate.provisional,
    )


class _Amounts:
    """The amounts of trades in the quote and the display currency, each worked out once."""

    def __init__(self, quote_currency: str, display: str, rates: Rates) -> None:
        self._quote_currency = quote_currency
        self._display = display
        self._rates = rates
        self._in_quote: dict[Trade, Amount] = {}
        self._in_display: dict[Trade, Amount] = {}

    def in_quote(self, trade: Trade) -> Amount:
        if trade not in self._in_quote:
            self._in_quote[trade] = amount_in_quote(trade, self._quote_currency, self._rates)
        return self._in_quote[trade]

    def in_display(self, trade: Trade) -> Amount:
        if trade not in self._in_display:
            self._in_display[trade] = _in_display(
                trade,
                self._quote_currency,
                self._display,
                self._rates,
                lambda: self.in_quote(trade),
            )
        return self._in_display[trade]


def amount_in_quote(trade: Trade, quote_currency: str, rates: Rates) -> Amount:
    """What ``trade`` came to in the quote currency, fees and all, kept whole.

    Estimated only when its fees had to be brought into the quote currency at
    the trade date's rate. Raises ``NoRate`` when that rate is needed and
    missing, and ``ValueError`` for fees in a currency that is neither the
    quote currency nor the one the trade was paid in.
    """
    with maths():
        fees = _fees_without_a_rate(trade, quote_currency)
        estimated = provisional = False
        if fees is None:
            rate = _historical(rates, trade.fee_currency, quote_currency, trade.trade_date)
            fees = trade.fees * rate.rate
            estimated, provisional = True, rate.provisional
        gross = _gross(trade)
        value = gross - fees if trade.side == "sell" else gross + fees
        return Amount(value, quote_currency, estimated=estimated, provisional=provisional)


def amount_in(trade: Trade, quote_currency: str, display: str, rates: Rates) -> Amount:
    """What ``trade`` came to in ``display``: what was really paid, where that is known.

    Raises ``NoRate`` when a rate is needed and missing.
    """
    with maths():
        return _in_display(
            trade,
            quote_currency,
            display,
            rates,
            lambda: amount_in_quote(trade, quote_currency, rates),
        )


def real_rate(trade: Trade) -> Decimal | None:
    """The rate from the quote currency to the paid currency, as this trade itself had it.

    None when the user gave neither a rate nor a total, when the trade was paid
    in the quote currency, or when its gross is zero: whenever what was paid
    for the shares, or the shares themselves, do not come to more than nothing.
    """
    with maths():
        if trade.fx_rate is not None:
            return trade.fx_rate
        if trade.paid_total is None:
            return None
        paid, shares = trade.paid_total, _gross(trade)
        # A sell brought in its total after the fees; a buy's total has them in it.
        fees = -trade.fees if trade.side == "sell" else trade.fees
        if trade.fee_currency == trade.paid_currency:
            paid -= fees
        else:
            shares += fees
        if not (paid > 0 and shares > 0):
            return None
        return divide(paid, shares)


def _cost_in_quote(slices: Sequence[Slice], amounts: _Amounts, quote_currency: str) -> Amount:
    total = Fraction(0)
    estimated = provisional = False
    for held in slices:
        amount = amounts.in_quote(held.trade)
        total += Fraction(amount.value) * held.share
        estimated = estimated or amount.estimated
        provisional = provisional or amount.provisional
    return Amount(
        from_fraction(total), quote_currency, estimated=estimated, provisional=provisional
    )


def cost_in_quote(slices: Sequence[Slice], quote_currency: str, rates: Rates) -> Amount:
    """What ``slices`` cost in the quote currency: each acquisition's amount x the share held."""
    with maths():
        return _cost_in_quote(
            slices, _Amounts(quote_currency, quote_currency, rates), quote_currency
        )


def cost_price(slices: Sequence[Slice], quote_currency: str, rates: Rates) -> Decimal | None:
    """The cost of one unit of ``slices`` in the quote currency, on today's share basis.

    None when ``slices`` hold nothing.
    """
    with maths():
        units = sum((held.units for held in slices), Fraction(0))
        if not units:
            return None
        cost = cost_in_quote(slices, quote_currency, rates)
        return divide(cost.value, from_fraction(units))


def open_gain(
    slices: Sequence[Slice], quote_currency: str, display: str, price: Decimal, rates: Rates
) -> Gain:
    """The gain on what is still held, at ``price`` in the quote currency, shown in ``display``.

    The current rate is asked for once. Raises ``NoRate`` when a rate is needed
    and missing.
    """
    with maths():
        if not slices:
            return Gain.zero(display)
        live = Fraction(1)
        estimated = provisional = False
        if display != quote_currency:
            now = rates.live(quote_currency, display)
            if now is None:
                raise NoRate(base=quote_currency, quote=display, on=None)
            live = Fraction(now.rate)
            provisional = now.provisional
        amounts = _Amounts(quote_currency, display, rates)
        units = cost = cost_in_q = Fraction(0)
        for held in slices:
            in_quote = amounts.in_quote(held.trade)
            in_display = amounts.in_display(held.trade)
            units += held.units
            cost += Fraction(in_display.value) * held.share
            cost_in_q += Fraction(in_quote.value) * held.share
            estimated = estimated or in_quote.estimated or in_display.estimated
            provisional = provisional or in_quote.provisional or in_display.provisional
        return Gain(
            display,
            value=from_fraction(units * Fraction(price) * live),
            cost=from_fraction(cost),
            cost_at_live=from_fraction(cost_in_q * live),
            estimated=estimated,
            provisional=provisional,
        )


def _at_the_rate_now(
    slices: Sequence[Slice], quote_currency: str, display: str, each: Decimal, rates: Rates
) -> Amount:
    """The units held x ``each`` x the current rate from the quote currency to ``display``."""
    if not slices:
        return Amount(Decimal(0), display)
    live = Fraction(1)
    provisional = False
    if display != quote_currency:
        now = rates.live(quote_currency, display)
        if now is None:
            raise NoRate(base=quote_currency, quote=display, on=None)
        live = Fraction(now.rate)
        provisional = now.provisional
    units = sum((held.units for held in slices), Fraction(0))
    return Amount(from_fraction(units * Fraction(each) * live), display, provisional=provisional)


def open_value(
    slices: Sequence[Slice], quote_currency: str, display: str, price: Decimal, rates: Rates
) -> Amount:
    """What is still held is worth, at ``price`` in the quote currency, shown in ``display``.

    The same number as the value of ``open_gain``. Only the current rate is asked
    for, once, and no historical one. Raises ``NoRate`` when it is needed and
    missing.
    """
    with maths():
        return _at_the_rate_now(slices, quote_currency, display, price, rates)


def day_change(
    slices: Sequence[Slice],
    quote_currency: str,
    display: str,
    price: Decimal,
    prev_close: Decimal,
    rates: Rates,
) -> Amount:
    """What the move from ``prev_close`` to ``price`` did to what is still held, in ``display``.

    Both prices are in the quote currency, and both are taken at the current
    rate, which is asked for once. Raises ``NoRate`` when it is needed and
    missing.
    """
    with maths():
        return _at_the_rate_now(slices, quote_currency, display, price - prev_close, rates)


@dataclass
class _Held:
    """What the acquisitions of a pool cost while they are held, from nothing held on."""

    # The next sell and the next acquisition of the pool to be taken in.
    next_sale: int
    next_lot: int
    # What is left of what they cost, in the display currency.
    cost: Fraction = Fraction(0)
    estimated: bool = False
    provisional: bool = False


class _PoolCosts:
    """What each sell by average cost took had cost, worked out along its pool once.

    A sell's cost is asked for with ``of``. The amounts of the acquisitions it took
    from are asked of ``amounts`` then, oldest first and each once, and of no other
    acquisition: the same ones a sum over its parts would ask for.
    """

    def __init__(self, amounts: _Amounts) -> None:
        self._amounts = amounts
        # Pools are kept by who they are, and kept alive here so that stays theirs.
        self._pools: dict[int, Pool] = {}
        # By pool and the first sell since nothing was held.
        self._held: dict[tuple[int, int], _Held] = {}
        # By pool and sell: its cost, and whether that is estimated or provisional.
        self._cost: dict[tuple[int, int], tuple[Fraction, bool, bool]] = {}

    def of(self, taken: Pooled) -> tuple[Fraction, bool, bool]:
        pool, index = taken.pool, taken.at
        self._pools[id(pool)] = pool
        if (id(pool), index) not in self._cost:
            sale = pool.sales[index]
            held = self._held.setdefault(
                (id(pool), sale.since), _Held(next_sale=sale.since, next_lot=sale.first)
            )
            while held.next_sale <= index:
                at = pool.sales[held.next_sale]
                for trade, _units in pool.lots[held.next_lot : at.end]:
                    paid = self._amounts.in_display(trade)
                    held.cost += Fraction(paid.value)
                    held.estimated = held.estimated or paid.estimated
                    held.provisional = held.provisional or paid.provisional
                held.next_lot = at.end
                self._cost[(id(pool), held.next_sale)] = (
                    held.cost * at.part,
                    held.estimated,
                    held.provisional,
                )
                # What the sell left: the cost x (1 - part), which is the cost less its part.
                held.cost *= 1 - at.part
                held.next_sale += 1
        return self._cost[(id(pool), index)]


def realised_gain(
    disposals: Sequence[Disposal], quote_currency: str, display: str, rates: Rates
) -> Realised:
    """The proceeds and the cost of everything ``disposals`` sold, in ``display``.

    Raises ``NoRate`` when a rate is needed and missing.
    """
    with maths():
        amounts = _Amounts(quote_currency, display, rates)
        pools = _PoolCosts(amounts)
        proceeds = cost = Fraction(0)
        estimated = provisional = False
        for disposal in disposals:
            sold = disposal.units
            if not sold:
                continue
            fetched = amounts.in_display(disposal.trade)
            if isinstance(disposal.matched, Pooled):
                took, took_estimated, took_provisional = pools.of(disposal.matched)
                proceeds += Fraction(fetched.value)
                cost += took
                estimated = estimated or fetched.estimated or took_estimated
                provisional = provisional or fetched.provisional or took_provisional
                continue
            flagged = [fetched]
            for taken in disposal.matched:
                paid = amounts.in_display(taken.trade)
                proceeds += Fraction(fetched.value) * taken.units / sold
                cost += Fraction(paid.value) * taken.share
                flagged.append(paid)
            estimated = estimated or any(amount.estimated for amount in flagged)
            provisional = provisional or any(amount.provisional for amount in flagged)
        return Realised(
            display,
            proceeds=from_fraction(proceeds),
            cost=from_fraction(cost),
            estimated=estimated,
            provisional=provisional,
        )


def rates_needed(
    trades: Sequence[Trade], quote_currency: str, display: str, *, held: bool
) -> frozenset[tuple[str, str, date | None]]:
    """Every rate the gains of ``trades`` in ``display`` ask for: (base, quote, day).

    A day of None is the current rate, which is needed only when something is
    still ``held``. Nothing is listed that would not be asked for.

    Raises ``ValueError`` for a trade whose fees are in a currency that is
    neither the quote currency nor the one it was paid in.
    """
    with maths():
        needed: set[tuple[str, str, date | None]] = set()
        if held and display != quote_currency:
            needed.add((quote_currency, display, None))
        for trade in trades:
            fees = _fees_without_a_rate(trade, quote_currency)
            if _paid_exactly(trade, quote_currency, display):
                # What was paid is the cost, and a sell's amount in the quote currency is
                # never looked at. A lot still held is also costed at the current rate.
                if fees is None and held and trade.side != "sell":
                    needed.add((trade.fee_currency, quote_currency, trade.trade_date))
                continue
            if fees is None:
                needed.add((trade.fee_currency, quote_currency, trade.trade_date))
            if display == quote_currency:
                continue
            gross = _gross(trade)
            # With fees at a rate not known here, the amount is taken not to be zero.
            if (
                fees is None
                or not (gross - fees if trade.side == "sell" else gross + fees).is_zero()
            ):
                needed.add((quote_currency, display, trade.trade_date))
        return frozenset(needed)


def display_parts(
    total: Decimal, parts: Sequence[Decimal], places: int
) -> tuple[Decimal, tuple[Decimal, ...]]:
    """``total`` and its ``parts`` rounded to ``places``, so that the parts still sum to the total.

    Each is rounded half to even, and whatever the rounded parts then miss the
    rounded total by goes to the largest part.
    """
    with maths():
        unit = Decimal(1).scaleb(-places)
        rounded_total = total.quantize(unit)
        rounded = [part.quantize(unit) for part in parts]
        if not rounded:
            return rounded_total, ()
        missing = rounded_total - sum(rounded, Decimal(0))
        # The first of the parts that are largest in size.
        largest = max(range(len(parts)), key=lambda at: abs(parts[at]))
        rounded[largest] = (rounded[largest] + missing).quantize(unit)
        return rounded_total, tuple(rounded)
