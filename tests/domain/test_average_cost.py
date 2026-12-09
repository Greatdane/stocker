"""Average cost gone through once, against the plain way it was first written.

``build_position`` no longer writes down every part every sell took of every
acquisition, and ``realised_gain`` goes along the pool instead of over those parts.
The way it was first written is kept here, word for word, as what both are held to:
every fraction must be the same one. Every trade, split and rate is made up.
"""

import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

from stocker.domain.exact import from_fraction, maths
from stocker.domain.gains import (
    NoRate,
    Rate,
    cost_in_quote,
    cost_price,
    open_gain,
    realised_gain,
)
from stocker.domain.lots import (
    CostMethod,
    Disposal,
    Oversold,
    Pooled,
    Position,
    Slice,
    Trade,
    build_position,
    split_factor,
)
from stocker.domain.types import Split

D = Decimal
DAY = date(2024, 3, 4)


@dataclass
class _Lot:
    trade: Trade
    units: Fraction
    share: Fraction = Fraction(1)

    def part(self, share: Fraction) -> Slice:
        return Slice(trade=self.trade, share=share, units=share * self.units)


def _take(lots: list[_Lot], wanted: Fraction, held: Fraction, method: CostMethod) -> list[Slice]:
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


def as_first_written(
    trades: Sequence[Trade], splits: Sequence[Split], method: CostMethod
) -> Position:
    """``build_position`` as it was before: every part of every sell written down."""
    with maths():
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


class MadeUpRates:
    """A rate for every pair and day but the ones left out, and a list of what was asked."""

    def __init__(self, missing: frozenset[date] = frozenset(), *, live: bool = True) -> None:
        self._missing = missing
        self._live = live
        self.asked: list[tuple[str, str, date | None]] = []

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        self.asked.append((base, quote, on))
        if on in self._missing:
            return None
        cents = (on.toordinal() * 7 + len(base) + ord(base[0]) * 3 + ord(quote[0])) % 90
        return Rate(D("0.61") + D(cents) / 100, on, provisional=on.toordinal() % 5 == 0)

    def live(self, base: str, quote: str) -> Rate | None:
        self.asked.append((base, quote, None))
        return Rate(D("0.8125"), DAY) if self._live else None


def outcome(work: Callable[[], object]) -> object:
    """What ``work`` gives, or the rate it stopped for."""
    try:
        return work()
    except NoRate as none:
        return ("no rate", none.base, none.quote, none.on)


def made_up_trade(pick: random.Random, trade_id: int, days: Sequence[date], few: bool) -> Trade:
    side = pick.choice(["buy", "buy", "buy", "sell", "sell", "received"])
    if few:
        # Whole shares and few of them: everything held is often sold, and bought again.
        quantity = pick.choice(["1", "2", "3"] if side == "sell" else ["1", "2"])
    else:
        quantity = pick.choice(["0.5", "1", "2", "3"] if side == "sell" else ["1", "2", "5", "0.5"])
    paid_currency = pick.choice(["USD", "USD", "GBP"])
    fees = D(pick.choice(["0", "0", "1.25", "0.07"]))
    price = D(pick.randrange(100, 9000)) / 100
    paid_total = fx_rate = None
    if paid_currency != "USD":
        told = pick.randrange(3)
        if told == 0:
            paid_total = (D(quantity) * price * D("0.79") + 2).quantize(D("0.01"))
        elif told == 1:
            fx_rate = D(pick.choice(["0.79", "0.8123"]))
    return Trade(
        id=trade_id,
        side=side,  # type: ignore[arg-type]
        trade_date=pick.choice(days),
        quantity=D(quantity),
        price=price,
        fee_currency=pick.choice(["USD", paid_currency]),
        paid_currency=paid_currency,
        fees=fees,
        paid_total=paid_total,
        fx_rate=fx_rate,
    )


def made_up_history(pick: random.Random) -> tuple[list[Trade], list[Split]]:
    days = [DAY + timedelta(days=pick.randrange(12)) for _ in range(pick.randrange(1, 9))]
    ratios = [(1, 2), (2, 3), (10, 1), (3, 1)]
    splits = [
        Split(
            ex_date=DAY + timedelta(days=pick.randrange(-2, 15)),
            ratio_from=ratio_from,
            ratio_to=ratio_to,
            source="made-up",
        )
        for ratio_from, ratio_to in pick.sample(ratios, pick.randrange(4))
    ]
    ids = pick.sample(range(1, 1000), pick.randrange(1, 41))
    few = pick.randrange(2) == 0
    return [made_up_trade(pick, trade_id, days, few) for trade_id in ids], splits


def covered(pick: random.Random, trades: list[Trade], splits: list[Split]) -> list[Trade]:
    """``trades`` without the sells that are short, so that there is a position to compare."""
    while True:
        try:
            as_first_written(trades, splits, "fifo")
        except Oversold as short:
            trades = [trade for trade in trades if trade.id != short.trade_id]
        else:
            return trades


def test_a_position_is_what_the_way_first_written_makes_it() -> None:
    pick = random.Random(221)
    short = held_again = across_a_split = whole = 0
    for round_ in range(600):
        trades, splits = made_up_history(pick)
        method: CostMethod = pick.choice(["average", "average", "fifo"])
        if round_ % 3:
            trades = covered(pick, trades, splits)
        try:
            before = as_first_written(trades, splits, method)
        except Oversold as oversold:
            short += 1
            try:
                build_position(trades, splits, method)
            except Oversold as now:
                assert (now.trade_id, now.short_by) == (oversold.trade_id, oversold.short_by)
            else:
                raise AssertionError((trades, splits, method))
            continue
        after = build_position(trades, splits, method)
        context = (trades, splits, method)
        assert after.open == before.open, context
        assert after.quantity == before.quantity, context
        assert len(after.disposals) == len(before.disposals), context
        for now_sold, sold in zip(after.disposals, before.disposals, strict=True):
            assert now_sold.trade == sold.trade, context
            assert now_sold.units == sold.units, context
            assert now_sold.quantity == sold.quantity, context
            assert len(now_sold.matched) == len(sold.matched), context
            assert tuple(now_sold.matched) == sold.matched, context
            assert now_sold.matched[0] == sold.matched[0], context
            assert now_sold.matched[-1:] == sold.matched[-1:], context
        if method == "average":
            whole += 1
            assert all(isinstance(sold.matched, Pooled) for sold in after.disposals)
            held_again += any(
                isinstance(sold.matched, Pooled)
                and sold.matched.pool.sales[sold.matched.at].since > 0
                for sold in after.disposals
            )
            across_a_split += any(
                split.ex_date > sold.trade.trade_date
                for sold in after.disposals
                for split in splits
            )
    # The made-up histories reach each case there is, many times.
    assert short > 30 and whole > 150 and held_again > 30 and across_a_split > 60


def the_same(
    work: Callable[[Position, MadeUpRates], object],
    before: Position,
    after: Position,
    missing: frozenset[date],
    context: object,
) -> object:
    """What ``work`` gives of the position ``after``, which must be what it gave of the
    one ``before``, having asked for the same rates in the same order."""
    was_asked, is_asked = MadeUpRates(missing), MadeUpRates(missing)
    was = outcome(lambda: work(before, was_asked))
    now = outcome(lambda: work(after, is_asked))
    assert now == was, context
    assert is_asked.asked == was_asked.asked, context
    return now


def realised_of(display: str, which: Sequence[int] | None = None) -> Callable[..., object]:
    """The gain from the sells ``which`` of a position, in that order: None is all of them."""

    def work(position: Position, rates: MadeUpRates) -> object:
        sold = position.disposals
        some = sold if which is None else [sold[at] for at in which]
        return realised_gain(some, "USD", display, rates)

    return work


def held_of(display: str) -> Callable[..., object]:
    def work(position: Position, rates: MadeUpRates) -> object:
        return (
            outcome(lambda: open_gain(position.open, "USD", display, D("41.07"), rates)),
            outcome(lambda: cost_in_quote(position.open, "USD", rates)),
            outcome(lambda: cost_price(position.open, "USD", rates)),
        )

    return work


def test_the_gains_are_what_the_way_first_written_makes_them() -> None:
    pick = random.Random(7221)
    estimated = provisional = without_a_rate = picked_out = 0
    for _ in range(300):
        trades, splits = made_up_history(pick)
        trades = covered(pick, trades, splits)
        before = as_first_written(trades, splits, "average")
        after = build_position(trades, splits, "average")
        days = sorted({trade.trade_date for trade in trades})
        leave_out = bool(days) and pick.randrange(4) == 0
        missing = frozenset(pick.sample(days, 1)) if leave_out else frozenset()
        for display in ("USD", "GBP", "EUR"):
            context = (trades, splits, display, missing)
            gain = the_same(realised_of(display), before, after, missing, context)
            without_a_rate += isinstance(gain, tuple)
            estimated += bool(getattr(gain, "estimated", False))
            provisional += bool(getattr(gain, "provisional", False))
            the_same(held_of(display), before, after, missing, context)
            # Each sell alone, and some of them in any order: the same as over their parts.
            count = len(before.disposals)
            for at in range(count):
                the_same(realised_of(display, [at]), before, after, missing, (context, at))
            if count > 1:
                picked_out += 1
                some = pick.sample(range(count), pick.randrange(1, count + 1))
                the_same(realised_of(display, some), before, after, missing, (context, some))
    assert estimated > 100 and provisional > 100 and without_a_rate > 30 and picked_out > 300


def test_the_sells_of_two_positions_are_summed_each_along_its_own_pool() -> None:
    def buy_and_sell(first_id: int, price: str) -> list[Trade]:
        return [
            Trade(
                id=first_id + at,
                side=side,  # type: ignore[arg-type]
                trade_date=DAY + timedelta(days=at),
                quantity=D(quantity),
                price=D(price) + at,
                fee_currency="USD",
                paid_currency="USD",
            )
            for at, (side, quantity) in enumerate(
                [("buy", "10"), ("buy", "10"), ("sell", "5"), ("buy", "3"), ("sell", "18")]
            )
        ]

    one, other = buy_and_sell(1, "10"), buy_and_sell(11, "77.5")
    rates = MadeUpRates()
    together = [
        *build_position(other, [], "average").disposals,
        *build_position(one, [], "average").disposals,
    ]
    as_it_was = [
        *as_first_written(other, [], "average").disposals,
        *as_first_written(one, [], "average").disposals,
    ]
    assert realised_gain(together, "USD", "USD", rates) == realised_gain(
        as_it_was, "USD", "USD", rates
    )


def long_history(count: int) -> list[Trade]:
    """One trade a day from 1 January 2015: every fourth a sell of 0.7, the rest buys of
    1.5, at a price that is another one each day."""
    return [
        Trade(
            id=at + 1,
            side="sell" if at % 4 == 3 else "buy",
            trade_date=date(2015, 1, 1) + timedelta(days=at),
            quantity=D("0.7") if at % 4 == 3 else D("1.5"),
            price=D("10.25") + D(at * 37 % 1000) / 100,
            fee_currency="USD",
            paid_currency="USD",
            fees=D("1.05"),
        )
        for at in range(count)
    ]


def test_four_thousand_trades_by_average_cost_are_a_position_in_seconds_not_minutes() -> None:
    # Ruling 221's limit, gone: this took 51.8 s when every part of every sell was written down.
    trades = long_history(4000)
    began = time.monotonic()
    position = build_position(trades, [], "average")
    building = time.monotonic() - began
    # 3,000 x 1.5 - 1,000 x 0.7.
    assert position.quantity == D("3800")
    assert len(position.disposals) == 1000 and len(position.open) == 3000

    rates = MadeUpRates()
    began = time.monotonic()
    realised = realised_gain(position.disposals, "USD", "USD", rates)
    gain = open_gain(position.open, "USD", "USD", D("20"), rates)
    figures = time.monotonic() - began
    print(f"4,000 by average cost: built in {building:.2f} s; its gains in {figures:.2f} s")
    assert building < 2
    # Wide of the 0.6 s it takes here: the machines a release is tested on are slower.
    assert figures < 8
    # Nothing is lost: what was paid is the cost of what was sold and of what is held.
    with maths():
        paid = sum((t.quantity * t.price + t.fees for t in trades if t.side == "buy"), D(0))
        fetched = sum((t.quantity * t.price - t.fees for t in trades if t.side == "sell"), D(0))
    assert realised.proceeds == fetched
    assert abs(realised.cost + gain.cost - paid) <= D(1).scaleb(-29)
    assert not rates.asked
