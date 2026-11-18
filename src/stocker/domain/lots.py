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
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Literal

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
class Disposal:
    """One sell, and the parts of acquisitions it took."""

    # The sell.
    trade: Trade
    # What it took, oldest acquisition first.
    matched: tuple[Slice, ...]

    @property
    def units(self) -> Fraction:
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


@dataclass
class _Lot:
    """One acquisition while the trades are being applied."""

    trade: Trade
    # All of it, on today's share basis.
    units: Fraction
    # The part of it still held.
    share: Fraction = Fraction(1)

    def part(self, share: Fraction) -> Slice:
        return Slice(trade=self.trade, share=share, units=share * self.units)


def _take(lots: list[_Lot], wanted: Fraction, held: Fraction, method: CostMethod) -> list[Slice]:
    """Take ``wanted`` units, no more than the ``held``, out of ``lots``: what was taken."""
    matched: list[Slice] = []
    if method == "average":
        # The same part of what is left of every acquisition.
        part = wanted / held
        for lot in lots:
            taken = lot.share * part
            matched.append(lot.part(taken))
            lot.share -= taken
        return matched
    for lot in lots:
        if not wanted:
            break
        units = min(lot.share * lot.units, wanted)
        taken = units / lot.units
        matched.append(lot.part(taken))
        lot.share -= taken
        wanted -= units
    return matched


def build_position(
    trades: Sequence[Trade], splits: Sequence[Split], method: CostMethod
) -> Position:
    """What ``trades`` leave held and what each sell took, by ``method``.

    The trades may come in any order. Raises ``Oversold`` for the first sell
    that asks for more than is held when it is applied, and ``ValueError`` for
    a split with a ratio below 1 or a trade whose quantity is not above zero.
    """
    with maths():
        # Every split is looked at, the ones no trade comes before as well.
        split_factor(splits, date.min)
        for trade in trades:
            if not trade.quantity > 0:
                raise ValueError(
                    f"the quantity of trade {trade.id} is not above zero: {trade.quantity}"
                )
        lots: list[_Lot] = []
        disposals: list[Disposal] = []
        in_order = sorted(trades, key=lambda t: (t.trade_date, t.side == "sell", t.id))
        for trade in in_order:
            units = Fraction(trade.quantity) * split_factor(splits, trade.trade_date)
            if trade.side != "sell":
                lots.append(_Lot(trade=trade, units=units))
                continue
            held = sum((lot.share * lot.units for lot in lots), Fraction(0))
            if units > held:
                raise Oversold(trade_id=trade.id, short_by=from_fraction(units - held))
            disposals.append(Disposal(trade=trade, matched=tuple(_take(lots, units, held, method))))
            lots = [lot for lot in lots if lot.share]
        return Position(open=tuple(lot.part(lot.share) for lot in lots), disposals=tuple(disposals))
