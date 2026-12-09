"""What is held and what was sold, worked out from the trades and the splits.

Trades are stored as they were traded and no split ever rewrites one. A split
is applied here, when a figure is worked out: a trade's quantity is multiplied
by ``ratio_to / ratio_from`` of every split whose ex-date is after its trade
date. A buy on the ex-date is already in new shares. So every count here is on
today's share basis, and is kept as a fraction: a third of a lot is a third,
exactly.

Trades are applied in the order of their trade dates. On one day the buys and
the "Received" come before the sells, then the lower id first: no time of day
is stored, and a sell is never refused for shares bought the same day.

There are two ways of working out which shares a sell took:

- "fifo", first in, first out: from the oldest acquisition still held, then
  the next, until the sell is met.
- "average", average cost: the same part, sold over held, of every acquisition
  still held.

A sell for more than is held is refused with ``Oversold``, by either way alike:
what is held at that point does not depend on the way.

The order and the bringing up to date are said once, here, for everything that
goes through trades: ``place`` and ``in_order`` are the order, ``Factors`` is
``split_factor`` with each day's worked out once, and ``applied`` is both.

By average cost every sell takes a part of every acquisition held, so writing
down each part of each sell is as much work as sells times acquisitions. The
parts are therefore not written down when the position is built: a sell keeps
the one number that says them all, sold over held, and ``Pooled`` works its
parts out only for a reader that asks for them. The gains never ask
(``gains.realised_gain``): they go along the pool once. Every figure is the
same fraction either way.
"""

from collections import deque
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Literal, overload

from stocker.domain.exact import from_fraction, maths
from stocker.domain.types import Split

# A "received" is an acquisition like a buy: shares that arrived some other way.
Side = Literal["buy", "sell", "received"]
# The way of working out cost: first in, first out, or average cost.
CostMethod = Literal["fifo", "average"]


@dataclass(frozen=True, kw_only=True)
class Trade:
    id: int
    side: Side
    trade_date: date
    # As traded, above zero: no split has been applied to it.
    quantity: Decimal
    # Per unit as traded, in the major unit of the quote currency.
    price: Decimal
    # The quote currency or ``paid_currency``.
    fee_currency: str
    # What was paid in; for a sell, what was received in.
    paid_currency: str
    # In ``fee_currency``.
    fees: Decimal = Decimal(0)
    # All of it, in ``paid_currency``: fees included for a buy, after fees for a sell.
    paid_total: Decimal | None = None
    # The user's own rate: one of the quote currency bought this much of the paid currency.
    fx_rate: Decimal | None = None


@dataclass(frozen=True)
class Slice:
    """Part of one acquisition (a buy or a "Received")."""

    trade: Trade
    # Of the acquisition: above zero, and 1 when it is all of it.
    share: Fraction
    # How many, on today's share basis, exactly.
    units: Fraction

    @property
    def quantity(self) -> Decimal:
        return from_fraction(self.units)


@dataclass(frozen=True)
class _Sale:
    """One sell by average cost, as the pool keeps it."""

    # On today's share basis.
    units: Fraction
    # The part it took of what was left of every acquisition held: sold over held.
    # Above zero, and 1 when it sold everything.
    part: Fraction
    # The acquisitions held when it was applied: ``lots[first:end]`` of the pool.
    first: int
    end: int
    # The first sell since nothing was held: ``sales[since]`` of the pool. The sells
    # from that one to this are all that ever took from the acquisitions held here.
    since: int


@dataclass(eq=False)
class Pool:
    """The acquisitions and the sells of one position by average cost, in the order applied."""

    # Every acquisition, with all of it on today's share basis.
    lots: list[tuple[Trade, Fraction]] = field(default_factory=list)
    sales: list[_Sale] = field(default_factory=list)


class Pooled(Sequence[Slice]):
    """What one sell by average cost took: the same part of every acquisition held then.

    It reads as the row of slices it stands for, oldest acquisition first, and is equal
    to that row. The row is worked out when it is first read, from the sells before
    this one: a reader that only wants a sum over it goes along ``pool`` instead.
    """

    def __init__(self, pool: Pool, at: int) -> None:
        self.pool = pool
        # This sell is ``pool.sales[at]``.
        self.at = at
        self._row: tuple[Slice, ...] | None = None

    @property
    def units(self) -> Fraction:
        """How many it took in all, on today's share basis: what the sell sold."""
        return self.pool.sales[self.at].units

    def _slices(self) -> tuple[Slice, ...]:
        if self._row is None:
            sale = self.pool.sales[self.at]
            # What is left of each acquisition held, before this sell.
            left: list[Fraction] = []
            for earlier in self.pool.sales[sale.since : self.at]:
                left += [Fraction(1)] * (earlier.end - sale.first - len(left))
                left = [share - share * earlier.part for share in left]
            left += [Fraction(1)] * (sale.end - sale.first - len(left))
            lots = self.pool.lots[sale.first : sale.end]
            row = []
            for (trade, units), share in zip(lots, left, strict=True):
                taken = share * sale.part
                row.append(Slice(trade=trade, share=taken, units=taken * units))
            self._row = tuple(row)
        return self._row

    def __len__(self) -> int:
        sale = self.pool.sales[self.at]
        return sale.end - sale.first

    def __iter__(self) -> Iterator[Slice]:
        return iter(self._slices())

    @overload
    def __getitem__(self, which: int) -> Slice: ...

    @overload
    def __getitem__(self, which: slice) -> tuple[Slice, ...]: ...

    def __getitem__(self, which: int | slice) -> Slice | tuple[Slice, ...]:
        return self._slices()[which]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Pooled):
            return self._slices() == other._slices()
        if isinstance(other, tuple):
            return self._slices() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._slices())

    def __repr__(self) -> str:
        return f"Pooled({self._slices()!r})"


@dataclass(frozen=True)
class Disposal:
    """One sell, and the parts of acquisitions it took."""

    # The sell.
    trade: Trade
    # What it took, oldest acquisition first. By average cost a ``Pooled``, and reading
    # it works this sell's parts out again from the sells before it: the work grows
    # with the history, and reading every sell's grows faster than the trades do. A
    # sum over a sell's parts belongs along the pool, as ``gains.realised_gain`` does
    # it; a reader that needs every row of every sell should be given a method that
    # goes through the pool once, not a loop over this.
    matched: Sequence[Slice]

    @property
    def units(self) -> Fraction:
        if isinstance(self.matched, Pooled):
            return self.matched.units
        return sum((taken.units for taken in self.matched), Fraction(0))

    @property
    def quantity(self) -> Decimal:
        return from_fraction(self.units)


@dataclass(frozen=True)
class Position:
    """One instrument in one portfolio: what is still held, and every sell there has been."""

    # Still held, oldest acquisition first; empty when nothing is.
    open: tuple[Slice, ...]
    # In the order the sells were applied.
    disposals: tuple[Disposal, ...]

    @property
    def quantity(self) -> Decimal:
        if not self.open:
            return Decimal(0)
        return from_fraction(sum((held.units for held in self.open), Fraction(0)))


class Oversold(ValueError):
    """A sell asked for more than was held when it was applied."""

    def __init__(self, *, trade_id: int, short_by: Decimal) -> None:
        super().__init__(f"trade {trade_id} sells {short_by} more than is held")
        # The sell that could not be met.
        self.trade_id = trade_id
        # On today's share basis.
        self.short_by = short_by


def split_factor(splits: Sequence[Split], after: date, through: date | None = None) -> Fraction:
    """What a count of shares made on ``after`` is multiplied by to bring it up to date.

    The product of ``ratio_to / ratio_from`` over the splits with an ex-date
    later than ``after``, and no later than ``through`` when that is given.
    1 when there are none. Two splits on one ex-date both count.

    ``splits`` are the ones that apply: the caller leaves out any that is
    ignored. Raises ``ValueError`` for a split with a ratio below 1, whether
    or not its ex-date is one that counts.
    """
    with maths():
        factor = Fraction(1)
        for split in splits:
            if split.ratio_from < 1 or split.ratio_to < 1:
                raise ValueError(
                    f"the split of {split.ex_date} has no ratio: "
                    f"{split.ratio_to} for {split.ratio_from}"
                )
            if split.ex_date > after and (through is None or split.ex_date <= through):
                factor *= Fraction(split.ratio_to, split.ratio_from)
        return factor


def place(trade_date: date, side: Side) -> tuple[date, bool]:
    """Where a trade comes among the trades of other days and sides: by day, a day's sells last.

    The one place that says it. Trades of one day and one place are then taken in
    the order of their ids, or of whatever stands for an id where there is none yet.
    """
    return (trade_date, side == "sell")


def in_order(trades: Iterable[Trade]) -> list[Trade]:
    """``trades`` in the order they are applied in: by ``place``, then the lower id first."""
    return sorted(trades, key=lambda trade: (*place(trade.trade_date, trade.side), trade.id))


class Factors:
    """``split_factor`` up to today for the days of one instrument's trades, each worked out once.

    ``splits`` are the ones that apply. Raises ``ValueError`` when it is made for a
    split with a ratio below 1: every split is looked at, the ones no trade comes
    before as well.
    """

    def __init__(self, splits: Sequence[Split]) -> None:
        split_factor(splits, date.min)
        self._splits = splits
        self._after: dict[date, Fraction] = {}

    def after(self, day: date) -> Fraction:
        """What a count of shares made on ``day`` is multiplied by to bring it up to date."""
        if day not in self._after:
            self._after[day] = split_factor(self._splits, day)
        return self._after[day]

    def units(self, quantity: Decimal, day: date) -> Fraction:
        """``quantity`` as traded on ``day``, on today's share basis."""
        with maths():
            return Fraction(quantity) * self.after(day)


def applied(
    trades: Sequence[Trade], splits: Sequence[Split]
) -> list[tuple[Trade, Fraction, Fraction]]:
    """``trades`` in the order they are applied in, each with its units on today's share
    basis and the factor of its day that made them so.

    Raises ``ValueError`` for a split with a ratio below 1 or a trade whose quantity
    is not above zero.
    """
    with maths():
        factors = Factors(splits)
        for trade in trades:
            if not trade.quantity > 0:
                raise ValueError(
                    f"the quantity of trade {trade.id} is not above zero: {trade.quantity}"
                )
        return [
            (
                trade,
                factors.units(trade.quantity, trade.trade_date),
                factors.after(trade.trade_date),
            )
            for trade in in_order(trades)
        ]


@dataclass
class _Lot:
    """One acquisition while the trades are being applied, first in, first out."""

    trade: Trade
    # All of it, on today's share basis.
    units: Fraction
    # The part of it still held.
    share: Fraction = Fraction(1)

    def part(self, share: Fraction) -> Slice:
        return Slice(trade=self.trade, share=share, units=share * self.units)


def _take_the_oldest(lots: deque[_Lot], wanted: Fraction) -> tuple[Slice, ...]:
    """Take ``wanted`` units, no more than are held, from the front of ``lots``: what was taken."""
    matched: list[Slice] = []
    while wanted:
        lot = lots[0]
        units = min(lot.share * lot.units, wanted)
        taken = units / lot.units
        matched.append(lot.part(taken))
        lot.share -= taken
        wanted -= units
        if not lot.share:
            lots.popleft()
    return tuple(matched)


def _open_of_the_pool(pool: Pool, first: int, since: int) -> tuple[Slice, ...]:
    """What is left of ``pool.lots[first:]``, which the sells ``pool.sales[since:]`` took from.

    From the newest back: what is left of an acquisition is what every sell after it
    left, one after another, so the newest are done first and each sell is multiplied
    in once.
    """
    left = Fraction(1)
    newest_first: list[Slice] = []
    end = len(pool.lots)
    for sale in reversed(pool.sales[since:]):
        for trade, units in reversed(pool.lots[sale.end : end]):
            newest_first.append(Slice(trade=trade, share=left, units=left * units))
        end = sale.end
        left -= left * sale.part
    for trade, units in reversed(pool.lots[first:end]):
        newest_first.append(Slice(trade=trade, share=left, units=left * units))
    return tuple(reversed(newest_first))


def build_position(
    trades: Sequence[Trade], splits: Sequence[Split], method: CostMethod
) -> Position:
    """What ``trades`` leave held and what each sell took, by ``method``.

    The trades may come in any order. Raises ``Oversold`` for the first sell
    that asks for more than is held when it is applied, and ``ValueError`` for
    a split with a ratio below 1 or a trade whose quantity is not above zero.

    Each trade is gone through once. By average cost what a sell took is a
    ``Pooled``, whose parts are worked out only when they are read.
    """
    with maths():
        lots: deque[_Lot] = deque()
        pool = Pool()
        # Of the pool: the first acquisition and the first sell since nothing was held.
        first = since = 0
        disposals: list[Disposal] = []
        held = Fraction(0)
        for trade, units, _factor in applied(trades, splits):
            if trade.side != "sell":
                held += units
                if method == "average":
                    pool.lots.append((trade, units))
                else:
                    lots.append(_Lot(trade=trade, units=units))
                continue
            if units > held:
                raise Oversold(trade_id=trade.id, short_by=from_fraction(units - held))
            if method == "average":
                pool.sales.append(
                    _Sale(
                        units=units,
                        part=units / held,
                        first=first,
                        end=len(pool.lots),
                        since=since,
                    )
                )
                disposals.append(Disposal(trade=trade, matched=Pooled(pool, len(pool.sales) - 1)))
                if units == held:
                    first, since = len(pool.lots), len(pool.sales)
            else:
                disposals.append(Disposal(trade=trade, matched=_take_the_oldest(lots, units)))
            held -= units
        if method == "average":
            still = _open_of_the_pool(pool, first, since)
        else:
            still = tuple(lot.part(lot.share) for lot in lots)
        return Position(open=still, disposals=tuple(disposals))
