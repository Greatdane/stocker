from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from stocker.domain.lots import (
    CostMethod,
    Oversold,
    Position,
    Side,
    Trade,
    build_position,
    split_factor,
)
from stocker.domain.types import Split

D = Decimal

# Five for one, then three for one.
TESLA = [
    Split(ex_date=date(2020, 8, 31), ratio_from=1, ratio_to=5, source="test"),
    Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source="test"),
]
ONE_FOR_THREE = [Split(ex_date=date(2024, 6, 3), ratio_from=3, ratio_to=1, source="test")]

# Two buys, then two sells: the trades of the golden case A5.
TWO_LOTS_TWO_SELLS = [
    ("buy", 1, date(2024, 1, 10), "10"),
    ("buy", 2, date(2024, 2, 10), "10"),
    ("sell", 3, date(2024, 3, 10), "5"),
    ("sell", 4, date(2024, 4, 10), "10"),
]

BOTH_METHODS = pytest.mark.parametrize("method", ["fifo", "average"])


def trade(side: Side, id: int, day: date, quantity: str) -> Trade:
    return Trade(
        id=id,
        side=side,
        trade_date=day,
        quantity=D(quantity),
        price=D("10"),
        fee_currency="USD",
        paid_currency="USD",
    )


def split(day: date, ratio_from: int, ratio_to: int) -> Split:
    return Split(ex_date=day, ratio_from=ratio_from, ratio_to=ratio_to, source="test")


def a5() -> list[Trade]:
    return [trade(*row) for row in TWO_LOTS_TWO_SELLS]  # type: ignore[arg-type]


def test_split_factor_stops_at_through() -> None:
    assert split_factor(TESLA, date(2016, 3, 1), through=date(2021, 1, 15)) == 5
    assert split_factor(TESLA, date(2020, 8, 31), through=date(2020, 8, 31)) == 1


def test_a_split_on_the_day_of_through_counts() -> None:
    assert split_factor(TESLA, date(2016, 3, 1), through=date(2020, 8, 31)) == 5
    assert split_factor(TESLA, date(2016, 3, 1), through=date(2022, 8, 25)) == 15


def test_no_splits_is_a_factor_of_one() -> None:
    assert split_factor([], date(2016, 3, 1)) == 1
    assert split_factor(TESLA, date(2022, 8, 25)) == 1


def test_a_factor_is_a_fraction_and_the_splits_may_come_in_any_order() -> None:
    splits = [split(date(2024, 6, 3), 3, 2), split(date(2023, 6, 1), 7, 1)]
    factor = split_factor(splits, date(2023, 1, 1))
    assert isinstance(factor, Fraction)
    assert factor == Fraction(2, 21)


def test_two_splits_on_one_day_both_count() -> None:
    splits = [split(date(2024, 6, 3), 1, 2), split(date(2024, 6, 3), 1, 3)]
    assert split_factor(splits, date(2024, 6, 2)) == 6
    assert split_factor(splits, date(2024, 6, 3)) == 1
    position = build_position([trade("buy", 1, date(2024, 6, 2), "5")], splits, "fifo")
    assert position.quantity == D("30")


@pytest.mark.parametrize(("ratio_from", "ratio_to"), [(1, 0), (0, 1), (-1, 2), (2, -1)])
def test_a_split_that_is_no_ratio_is_refused(ratio_from: int, ratio_to: int) -> None:
    # Even one that would not apply: its ex-date is before the day asked about.
    splits = [split(date(2020, 1, 1), ratio_from, ratio_to)]
    with pytest.raises(ValueError, match="ratio"):
        split_factor(splits, date(2024, 1, 1))
    with pytest.raises(ValueError, match="ratio"):
        build_position([trade("buy", 1, date(2024, 1, 1), "5")], splits, "fifo")


def test_no_trades_is_an_empty_position() -> None:
    assert build_position([], [], "fifo") == Position(open=(), disposals=())
    assert build_position([], TESLA, "average") == Position(open=(), disposals=())


def test_a_received_is_a_lot_like_a_buy() -> None:
    trades = [
        trade("buy", 1, date(2024, 2, 10), "10"),
        trade("received", 2, date(2024, 1, 10), "4"),
        trade("sell", 3, date(2024, 3, 10), "6"),
    ]
    position = build_position(trades, [], "fifo")
    (disposal,) = position.disposals
    # The "Received" is the oldest, so it goes first and all of it.
    assert [(m.trade.id, m.share, m.quantity) for m in disposal.matched] == [
        (2, Fraction(1), D("4")),
        (1, Fraction(1, 5), D("2")),
    ]
    assert [(s.trade.id, s.share, s.quantity) for s in position.open] == [
        (1, Fraction(4, 5), D("8"))
    ]


def test_on_one_day_a_received_comes_before_a_sell_and_the_lower_id_first() -> None:
    day = date(2024, 1, 10)
    trades = [
        trade("sell", 1, day, "3"),
        trade("buy", 4, day, "2"),
        trade("received", 3, day, "2"),
        trade("sell", 2, day, "1"),
    ]
    position = build_position(trades, [], "fifo")
    assert [d.trade.id for d in position.disposals] == [1, 2]
    assert [[m.trade.id for m in d.matched] for d in position.disposals] == [[3, 4], [4]]
    assert position.open == ()


@BOTH_METHODS
def test_a_sell_with_nothing_held_is_refused(method: CostMethod) -> None:
    with pytest.raises(Oversold) as refused:
        build_position([trade("sell", 7, date(2024, 1, 10), "2.5")], [], method)
    assert (refused.value.trade_id, refused.value.short_by) == (7, D("2.5"))


@BOTH_METHODS
def test_a_sell_before_the_buy_it_needs_is_refused(method: CostMethod) -> None:
    trades = [trade("buy", 1, date(2024, 1, 11), "10"), trade("sell", 2, date(2024, 1, 10), "1")]
    with pytest.raises(Oversold) as refused:
        build_position(trades, [], method)
    assert (refused.value.trade_id, refused.value.short_by) == (2, D("1"))


def test_both_methods_refuse_the_same_sell() -> None:
    # The second sell is short by the smallest amount there is; the third would be short too.
    trades = [
        trade("buy", 1, date(2024, 1, 10), "1"),
        trade("buy", 2, date(2024, 1, 11), "2"),
        trade("sell", 3, date(2024, 2, 10), "1"),
        trade("sell", 4, date(2024, 3, 10), "2.000000000000000001"),
        trade("sell", 5, date(2024, 4, 10), "50"),
    ]
    refusals = []
    for method in ("fifo", "average"):
        with pytest.raises(Oversold) as refused:
            build_position(trades, [], method)  # type: ignore[arg-type]
        refusals.append((refused.value.trade_id, refused.value.short_by))
    assert refusals == [(4, D("0.000000000000000001"))] * 2


@BOTH_METHODS
def test_what_a_sell_is_short_by_is_on_todays_share_basis(method: CostMethod) -> None:
    # 90 bought and 91 sold before a 1 for 3 split: a third of a share short today.
    trades = [trade("buy", 1, date(2024, 1, 10), "90"), trade("sell", 2, date(2024, 2, 10), "91")]
    with pytest.raises(Oversold) as refused:
        build_position(trades, ONE_FOR_THREE, method)
    assert (refused.value.trade_id, refused.value.short_by) == (2, D("0." + "3" * 30))


@BOTH_METHODS
def test_a_sell_met_exactly_after_a_reverse_split_in_thirds(method: CostMethod) -> None:
    # 90 bought and 30 sold, then 1 for 3: thirty shares today, ten of them sold.
    buy = trade("buy", 1, date(2024, 1, 10), "90")
    first = trade("sell", 2, date(2024, 2, 10), "30")
    position = build_position([buy, first], ONE_FOR_THREE, method)
    assert [(s.share, s.quantity) for s in position.open] == [(Fraction(2, 3), D("20"))]
    assert [(m.share, m.quantity) for m in position.disposals[0].matched] == [
        (Fraction(1, 3), D("10"))
    ]
    assert position.quantity == D("20")
    # A second sell of the other 60, the same day, leaves nothing: no dust.
    second = trade("sell", 3, date(2024, 2, 10), "60")
    position = build_position([buy, first, second], ONE_FOR_THREE, method)
    assert position.open == ()
    assert position.quantity == 0
    assert [(m.share, m.quantity) for m in position.disposals[1].matched] == [
        (Fraction(2, 3), D("20"))
    ]


@BOTH_METHODS
def test_a_lot_that_is_thirds_of_a_share_is_sold_whole(method: CostMethod) -> None:
    # 100 bought, then 1 for 3: 33 1/3 shares, which no decimal holds.
    buy = trade("buy", 1, date(2024, 1, 10), "100")
    position = build_position([buy], ONE_FOR_THREE, method)
    assert [(s.share, s.units) for s in position.open] == [(Fraction(1), Fraction(100, 3))]
    assert position.quantity == D("33." + "3" * 30)
    sold = build_position([buy, trade("sell", 2, date(2024, 2, 10), "100")], ONE_FOR_THREE, method)
    assert sold.open == ()


@BOTH_METHODS
def test_the_shares_of_one_lot_always_sum_to_one(method: CostMethod) -> None:
    position = build_position(a5(), [], method)
    for lot in (1, 2):
        parts = [s.share for s in position.open if s.trade.id == lot]
        parts += [m.share for d in position.disposals for m in d.matched if m.trade.id == lot]
        assert sum(parts, Fraction(0)) == 1
        assert all(part > 0 for part in parts)


@BOTH_METHODS
def test_units_of_what_is_open_and_what_was_sold_sum_to_what_was_bought(
    method: CostMethod,
) -> None:
    trades = [
        trade("buy", 1, date(2016, 3, 1), "20"),
        trade("sell", 2, date(2019, 1, 1), "7"),
        trade("received", 3, date(2021, 1, 15), "0.000000000000000001"),
        trade("sell", 4, date(2021, 6, 1), "11"),
        trade("buy", 5, date(2023, 1, 5), "4"),
        trade("sell", 6, date(2023, 2, 1), "100.5"),
    ]
    position = build_position(trades, TESLA, method)
    bought = 20 * 15 + Fraction(3, 10**18) + 4
    assert [d.units for d in position.disposals] == [7 * 15, 11 * 3, Fraction(201, 2)]
    held = sum((s.units for s in position.open), Fraction(0))
    assert held + sum((d.units for d in position.disposals), Fraction(0)) == bought
    for slice_ in [*position.open, *(m for d in position.disposals for m in d.matched)]:
        whole = Fraction(slice_.trade.quantity) * split_factor(TESLA, slice_.trade.trade_date)
        assert slice_.units == slice_.share * whole


def test_average_cost_matches_every_open_lot_in_every_sell() -> None:
    position = build_position(a5(), [], "average")
    assert [[m.trade.id for m in d.matched] for d in position.disposals] == [[1, 2], [1, 2]]


def test_a_lot_sold_out_is_dropped_from_what_is_open() -> None:
    position = build_position([*a5()[:3], trade("sell", 4, date(2024, 4, 10), "5")], [], "fifo")
    assert [(s.trade.id, s.share) for s in position.open] == [(2, Fraction(1))]


@BOTH_METHODS
def test_a_position_does_not_depend_on_the_callers_decimal_context(method: CostMethod) -> None:
    trades = [
        trade("buy", 1, date(2024, 1, 10), "123456789012.123456789012345678"),
        trade("buy", 2, date(2024, 1, 11), "0.000000000000000001"),
        trade("sell", 3, date(2024, 1, 12), "0.000000000000000002"),
    ]
    expected = D("123456789012.123456789012345677")
    with localcontext() as context:
        context.prec = 5
        position = build_position(trades, [], method)
        assert position.quantity == expected
        with pytest.raises(Oversold) as refused:
            build_position(
                [*trades, trade("sell", 4, date(2024, 1, 13), "123456789012.123456789012345678")],
                [],
                method,
            )
        assert refused.value.short_by == D("0.000000000000000001")


@pytest.mark.parametrize("quantity", ["0", "-1"])
@pytest.mark.parametrize("side", ["buy", "sell", "received"])
def test_a_trade_of_nothing_or_less_is_refused(side: Side, quantity: str) -> None:
    held = trade("buy", 1, date(2024, 1, 10), "10")
    with pytest.raises(ValueError, match="quantity"):
        build_position([held, trade(side, 2, date(2024, 1, 11), quantity)], [], "fifo")
