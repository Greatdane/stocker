"""Cost, gain, splits and dividends, on numbers worked out by hand.

Every expected figure here was worked on paper from the rules in the docstrings
of ``stocker.domain.lots``, ``gains`` and ``dividend_maths``, before any of the
three was written. A test that fails is a mistake in the code, not in the number.

The prices and rates are invented. The split dates and ratios of ``TESLA`` are
public facts.

Nothing at module level works a figure out: the cases are plain data, and each
test builds its own position.
"""

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest
from fixed_rates import FixedRates

from stocker.domain.dividend_maths import (
    GainParts,
    close_as_traded,
    dividend_in,
    shares_on,
    unit_check,
    with_dividends,
)
from stocker.domain.exact import maths
from stocker.domain.gains import (
    Amount,
    Gain,
    NoRate,
    Realised,
    amount_in,
    amount_in_quote,
    cost_in_quote,
    cost_price,
    day_change,
    display_parts,
    open_gain,
    open_value,
    rates_needed,
    real_rate,
    realised_gain,
)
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
NO_RATES = FixedRates()

# Five for one, then three for one: a share bought before both is fifteen now.
TESLA = [
    Split(ex_date=date(2020, 8, 31), ratio_from=1, ratio_to=5, source="test"),
    Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source="test"),
]


def _trade(
    side: Side,
    id: int,
    day: date,
    quantity: str,
    price: str,
    q: str,
    *,
    fees: str = "0",
    fee_currency: str | None = None,
    paid_currency: str | None = None,
    paid_total: str | None = None,
    fx_rate: str | None = None,
) -> Trade:
    return Trade(
        id=id,
        side=side,
        trade_date=day,
        quantity=D(quantity),
        price=D(price),
        fee_currency=fee_currency or q,
        paid_currency=paid_currency or q,
        fees=D(fees),
        paid_total=None if paid_total is None else D(paid_total),
        fx_rate=None if fx_rate is None else D(fx_rate),
    )


def buy(id: int, day: date, quantity: str, price: str, q: str = "USD", **more: str) -> Trade:
    return _trade("buy", id, day, quantity, price, q, **more)


def sell(id: int, day: date, quantity: str, price: str, q: str = "USD", **more: str) -> Trade:
    return _trade("sell", id, day, quantity, price, q, **more)


def received(id: int, day: date, quantity: str, price: str, q: str = "USD", **more: str) -> Trade:
    return _trade("received", id, day, quantity, price, q, **more)


# The trades of each case.
A1 = buy(1, date(2016, 3, 1), "20", "200")
A4 = [A1, sell(2, date(2019, 1, 1), "5", "400")]
A5 = [
    buy(1, date(2024, 1, 10), "10", "10"),
    buy(2, date(2024, 2, 10), "10", "20"),
    sell(3, date(2024, 3, 10), "5", "30"),
    sell(4, date(2024, 4, 10), "10", "40", fees="10"),
]
A9 = [
    received(1, date(2024, 5, 1), "0.5", "0"),
    buy(2, date(2024, 5, 2), "1.000000000000000001", "1000.000000000000000001"),
]
B1 = buy(1, date(2024, 1, 10), "20", "50", q="EUR", paid_currency="GBP", paid_total="860.00")
B4 = buy(
    1,
    date(2024, 2, 1),
    "10",
    "100",
    fees="5",
    fee_currency="GBP",
    paid_currency="GBP",
    paid_total="805.00",
)
B4B = replace(B4, paid_total=None, fx_rate=D("0.8"))
B4C = replace(B4, paid_total=None)
B5 = buy(
    1,
    date(2024, 3, 1),
    "100",
    "2000",
    q="JPY",
    fees="500",
    paid_currency="GBP",
    paid_total="1105.00",
)
B7 = [
    buy(1, date(2024, 1, 10), "10", "100", paid_currency="GBP", paid_total="800"),
    sell(2, date(2024, 6, 10), "4", "150", paid_currency="GBP", paid_total="500"),
]
B10 = received(1, date(2024, 5, 1), "2", "0")

RateKey = tuple[str, str, date | None]


@dataclass(frozen=True)
class Case:
    """One position shown in one display currency, at one price, with the rates there are."""

    trades: tuple[Trade, ...]
    q: str
    display: str
    price: str
    splits: tuple[Split, ...] = ()
    method: CostMethod = "fifo"
    historical: dict[tuple[str, str, date], str] = field(default_factory=dict)
    live: dict[tuple[str, str], str] = field(default_factory=dict)

    def given(self) -> frozenset[RateKey]:
        """Every rate the case has, named as ``rates_needed`` names one."""
        return frozenset(self.historical) | {(base, quote, None) for base, quote in self.live}

    def rates(
        self, only: frozenset[RateKey] | None = None, provisional: frozenset[date] = frozenset()
    ) -> FixedRates:
        """A new set of the case's rates: all of them, or ``only`` the ones named."""
        keep = self.given() if only is None else only
        return FixedRates(
            historical={key: rate for key, rate in self.historical.items() if key in keep},
            live={pair: rate for pair, rate in self.live.items() if (*pair, None) in keep},
            provisional=provisional,
        )


def position_of(case: Case) -> Position:
    return build_position(case.trades, case.splits, case.method)


def gain_of(case: Case, rates: FixedRates | None = None) -> Gain:
    """The gain on what the case still holds."""
    if rates is None:
        rates = case.rates()
    return open_gain(position_of(case).open, case.q, case.display, D(case.price), rates)


def realised_of(case: Case) -> Realised:
    """The gain on everything the case sold."""
    return realised_gain(position_of(case).disposals, case.q, case.display, case.rates())


_B1_RATES = {
    "historical": {("EUR", "USD", date(2024, 1, 10)): "1.10"},
    "live": {("EUR", "GBP"): "0.90", ("EUR", "USD"): "1.25"},
}
B1_GBP = Case((B1,), "EUR", "GBP", "60", **_B1_RATES)
B2_EUR = replace(B1_GBP, display="EUR")
B3_USD = replace(B1_GBP, display="USD")

B4_GBP = Case((B4,), "USD", "GBP", "120", live={("USD", "GBP"): "0.75"})
B4_USD = replace(B4_GBP, display="USD")
B4B_GBP = replace(B4_GBP, trades=(B4B,))
_B4C_DAY = {
    ("GBP", "USD", date(2024, 2, 1)): "1.25",
    ("USD", "GBP", date(2024, 2, 1)): "0.79",
}
B4C_GBP = replace(B4_GBP, trades=(B4C,), historical=_B4C_DAY)

B5_USD = Case(
    (B5,),
    "JPY",
    "USD",
    "2500",
    historical={("JPY", "USD", date(2024, 3, 1)): "0.0070"},
    live={("JPY", "USD"): "0.0065", ("JPY", "GBP"): "0.0052"},
)
B5_IN = {
    "USD": B5_USD,
    "GBP": replace(B5_USD, display="GBP"),
    "JPY": replace(B5_USD, display="JPY"),
}

B6_FIFO = Case(tuple(A5), "USD", "USD", "50")
B6_AVERAGE = replace(B6_FIFO, method="average")

# B7 is about what was sold. The price and the current rates are here only so that the
# six shares still held can be valued when the rates a case needs are counted.
B7_GBP = Case(
    tuple(B7),
    "USD",
    "GBP",
    "150",
    historical={
        ("USD", "EUR", date(2024, 1, 10)): "0.90",
        ("USD", "EUR", date(2024, 6, 10)): "0.95",
    },
    live={("USD", "GBP"): "0.75", ("USD", "EUR"): "0.92"},
)
B7_USD = replace(B7_GBP, display="USD")
B7_EUR = replace(B7_GBP, display="EUR")

B8_HELD = Case((A1,), "USD", "USD", "20", splits=tuple(TESLA))
B8_PART_SOLD = replace(B8_HELD, trades=tuple(A4))

B9_USD = Case(tuple(A9), "USD", "USD", "2000")
# No rate at all for 2024-05-01, the day of the "Received".
B9_EUR = replace(
    B9_USD,
    display="EUR",
    historical={("USD", "EUR", date(2024, 5, 2)): "0.5"},
    live={("USD", "EUR"): "0.5"},
)

B10_GBP = Case((B10,), "USD", "GBP", "10", live={("USD", "GBP"): "0.8"})

_OPEN_CASES = {
    "b1 in GBP": B1_GBP,
    "b2 in EUR": B2_EUR,
    "b3 in USD": B3_USD,
    "b4 in GBP": B4_GBP,
    "b4 in USD": B4_USD,
    "b4b in GBP": B4B_GBP,
    "b4c in GBP": B4C_GBP,
    "b5 in USD": B5_IN["USD"],
    "b5 in GBP": B5_IN["GBP"],
    "b5 in JPY": B5_IN["JPY"],
    "b6 first in first out": B6_FIFO,
    "b6 average cost": B6_AVERAGE,
    "b8 held": B8_HELD,
    "b8 part sold": B8_PART_SOLD,
    "b9 in USD": B9_USD,
    "b9 in EUR": B9_EUR,
    "b10 in GBP": B10_GBP,
}
_SOLD_ACROSS_CURRENCIES = {"b7 in GBP": B7_GBP, "b7 in USD": B7_USD, "b7 in EUR": B7_EUR}
ALL_OPEN_CASES = [pytest.param(case, id=name) for name, case in _OPEN_CASES.items()]
ALL_CASES_WITH_TRADES = [
    *ALL_OPEN_CASES,
    *(pytest.param(case, id=name) for name, case in _SOLD_ACROSS_CURRENCIES.items()),
]


def b1() -> Gain:
    return gain_of(B1_GBP)


def b3(rates: FixedRates | None = None) -> Gain:
    return gain_of(B3_USD, rates)


def b5(display: str) -> Gain:
    return gain_of(B5_IN[display])


# Group A: splits and lots. Everything in USD.


def test_a1_a_buy_before_two_splits_is_three_hundred_shares() -> None:
    position = build_position([A1], TESLA, "fifo")
    assert [(s.share, s.quantity) for s in position.open] == [(Fraction(1), D("300"))]
    assert position.quantity == D("300")
    assert split_factor(TESLA, date(2016, 3, 1)) == 15


def test_a2_a_buy_on_an_ex_date_is_already_in_new_shares() -> None:
    trades = [
        A1,
        buy(2, date(2022, 8, 25), "30", "250"),
        buy(3, date(2020, 8, 31), "10", "90"),
    ]
    position = build_position(trades, TESLA, "fifo")
    # Oldest first: the buy on the first ex-date is scaled by the second split alone.
    assert [(s.trade.id, s.quantity) for s in position.open] == [
        (1, D("300")),
        (3, D("30")),
        (2, D("30")),
    ]
    assert split_factor(TESLA, date(2020, 8, 31)) == 3
    assert split_factor(TESLA, date(2022, 8, 25)) == 1


def test_a3_a_reverse_split_divides() -> None:
    one_for_ten = [Split(ex_date=date(2025, 1, 15), ratio_from=10, ratio_to=1, source="test")]
    position = build_position([buy(1, date(2024, 6, 1), "1000", "0.50")], one_for_ten, "fifo")
    assert [(s.share, s.quantity) for s in position.open] == [(Fraction(1), D("100"))]


@pytest.mark.parametrize("method", ["fifo", "average"])
def test_a4_a_sell_before_a_split_is_scaled_like_the_buy(method: CostMethod) -> None:
    position = build_position(A4, TESLA, method)
    (disposal,) = position.disposals
    assert disposal.trade.id == 2
    assert disposal.quantity == D("75")
    assert [(m.trade.id, m.share, m.quantity) for m in disposal.matched] == [
        (1, Fraction(1, 4), D("75"))
    ]
    assert [(s.trade.id, s.share, s.quantity) for s in position.open] == [
        (1, Fraction(3, 4), D("225"))
    ]


def test_a5_first_in_first_out_takes_the_oldest_lot_first() -> None:
    position = build_position(A5, [], "fifo")
    assert [[(m.trade.id, m.share, m.quantity) for m in d.matched] for d in position.disposals] == [
        [(1, Fraction(1, 2), D("5"))],
        [(1, Fraction(1, 2), D("5")), (2, Fraction(1, 2), D("5"))],
    ]
    assert [d.trade.id for d in position.disposals] == [3, 4]
    assert [(s.trade.id, s.share, s.quantity) for s in position.open] == [
        (2, Fraction(1, 2), D("5"))
    ]


def test_a5_average_cost_takes_the_same_share_of_every_lot() -> None:
    position = build_position(A5, [], "average")
    assert [[(m.trade.id, m.share, m.quantity) for m in d.matched] for d in position.disposals] == [
        [(1, Fraction(1, 4), D("2.5")), (2, Fraction(1, 4), D("2.5"))],
        [(1, Fraction(1, 2), D("5")), (2, Fraction(1, 2), D("5"))],
    ]
    assert [d.quantity for d in position.disposals] == [D("5"), D("10")]
    assert [(s.trade.id, s.share, s.quantity) for s in position.open] == [
        (1, Fraction(1, 4), D("2.5")),
        (2, Fraction(1, 4), D("2.5")),
    ]


@pytest.mark.parametrize("method", ["fifo", "average"])
def test_a6_on_one_day_a_buy_comes_before_a_sell_whatever_their_ids(method: CostMethod) -> None:
    trades = [sell(1, date(2024, 1, 10), "10", "30"), buy(2, date(2024, 1, 10), "10", "10")]
    position = build_position(trades, [], method)
    assert position.open == ()
    assert [(d.trade.id, d.quantity) for d in position.disposals] == [(1, D("10"))]


@pytest.mark.parametrize("method", ["fifo", "average"])
def test_a7_a_sell_for_more_than_is_held_is_refused(method: CostMethod) -> None:
    with pytest.raises(Oversold) as refused:
        build_position(
            [buy(1, date(2024, 1, 10), "10", "10"), sell(2, date(2024, 2, 10), "11", "30")],
            [],
            method,
        )
    assert (refused.value.trade_id, refused.value.short_by) == (2, D("1"))
    # After the splits the twenty bought are three hundred, and no more.
    with pytest.raises(Oversold) as refused:
        build_position([A1, sell(2, date(2023, 1, 5), "301", "30")], TESLA, method)
    assert (refused.value.trade_id, refused.value.short_by) == (2, D("1"))


def test_a8_selling_everything_leaves_nothing_even_in_thirds() -> None:
    trades = [
        buy(1, date(2024, 1, 10), "1", "10"),
        buy(2, date(2024, 2, 10), "2", "20"),
        sell(3, date(2024, 3, 10), "1", "30"),
        sell(4, date(2024, 4, 10), "2", "40"),
    ]
    position = build_position(trades, [], "average")
    # The first sell leaves two thirds of each lot, which no decimal holds.
    assert [[m.share for m in d.matched] for d in position.disposals] == [
        [Fraction(1, 3), Fraction(1, 3)],
        [Fraction(2, 3), Fraction(2, 3)],
    ]
    assert position.open == ()
    assert position.quantity == 0


@pytest.mark.parametrize("method", ["fifo", "average"])
def test_a9_eighteen_places_are_kept(method: CostMethod) -> None:
    position = build_position(A9, [], method)
    assert [s.quantity for s in position.open] == [D("0.5"), D("1.000000000000000001")]
    assert position.quantity == D("1.500000000000000001")


@pytest.mark.parametrize("method", ["fifo", "average"])
def test_trades_given_in_any_order_give_the_same_position(method: CostMethod) -> None:
    assert build_position(A5[::-1], [], method) == build_position(A5, [], method)


# Group B: gains in a display currency.


def test_b1_in_the_currency_paid_the_cost_is_what_was_paid() -> None:
    gain = b1()
    assert gain == Gain("GBP", value=D("1080"), cost=D("860"), cost_at_live=D("900"))
    assert (gain.total, gain.price, gain.fx) == (D("220"), D("180"), D("40"))
    assert gain.estimated is False


def test_b1_matches_the_designs_formulas_as_written() -> None:
    gain = b1()
    assert gain.price == (D("60") - D("50")) * 20 * D("0.90")
    assert gain.fx == D("1000") * (D("0.90") - D("860") / D("1000"))
    percent = gain.percent
    assert percent is not None
    assert percent.quantize(D("0.0001")) == D("0.2558")


def test_your_real_rate_is_what_the_trade_itself_implies() -> None:
    assert (real_rate(B1), real_rate(B4), real_rate(B4B)) == (D("0.86"), D("0.8"), D("0.8"))
    # Fees in the quote currency are paid for at the same rate as the shares.
    with_fees_in_yen = real_rate(B5)
    assert with_fees_in_yen is not None
    assert with_fees_in_yen.quantize(D("0.000001")) == D("0.005511")
    assert real_rate(buy(1, date(2024, 1, 10), "20", "50", q="EUR")) is None


def test_b2_in_the_quote_currency_nothing_comes_from_exchange_rates() -> None:
    gain = gain_of(B2_EUR, NO_RATES)
    assert gain == Gain("EUR", value=D("1200"), cost=D("1000"), cost_at_live=D("1000"))
    assert (gain.total, gain.price, gain.fx) == (D("200"), D("200"), D("0"))
    assert gain.estimated is False


def test_b3_in_any_other_currency_the_cost_is_estimated_at_the_trade_dates_rate() -> None:
    gain = b3()
    assert gain == Gain(
        "USD", value=D("1500"), cost=D("1100"), cost_at_live=D("1250"), estimated=True
    )
    assert (gain.total, gain.price, gain.fx) == (D("400"), D("250"), D("150"))


def test_b4_fees_in_the_paid_currency_join_the_cost_at_the_trades_own_rate() -> None:
    assert amount_in_quote(B4, "USD", NO_RATES) == Amount(D("1006.25"), "USD")

    in_pounds = gain_of(B4_GBP)
    assert in_pounds == Gain("GBP", value=D("900"), cost=D("805"), cost_at_live=D("754.6875"))
    assert (in_pounds.total, in_pounds.price, in_pounds.fx) == (
        D("95"),
        D("145.3125"),
        D("-50.3125"),
    )

    in_dollars = gain_of(B4_USD, NO_RATES)
    assert in_dollars == Gain("USD", value=D("1200"), cost=D("1006.25"), cost_at_live=D("1006.25"))
    assert (in_dollars.total, in_dollars.price, in_dollars.fx) == (
        D("193.75"),
        D("193.75"),
        D("0"),
    )


def test_b4b_fees_use_the_rate_the_user_typed() -> None:
    assert amount_in_quote(B4B, "USD", NO_RATES) == Amount(D("1006.25"), "USD")
    assert amount_in(B4B, "USD", "GBP", NO_RATES) == Amount(D("805"), "GBP")


def test_b4c_fees_use_the_trade_dates_rate_when_nothing_else_says() -> None:
    rates = B4C_GBP.rates()
    assert amount_in_quote(B4C, "USD", rates) == Amount(D("1006.25"), "USD", estimated=True)
    assert amount_in(B4C, "USD", "GBP", rates) == Amount(D("794.9375"), "GBP", estimated=True)


def test_b5_three_currencies() -> None:
    in_dollars = b5("USD")
    assert in_dollars == Gain(
        "USD", value=D("1625"), cost=D("1403.5"), cost_at_live=D("1303.25"), estimated=True
    )
    assert (in_dollars.total, in_dollars.price, in_dollars.fx) == (
        D("221.5"),
        D("321.75"),
        D("-100.25"),
    )

    in_pounds = b5("GBP")
    assert in_pounds == Gain("GBP", value=D("1300"), cost=D("1105"), cost_at_live=D("1042.6"))
    assert (in_pounds.total, in_pounds.price, in_pounds.fx) == (D("195"), D("257.4"), D("-62.4"))

    in_yen = b5("JPY")
    assert in_yen == Gain("JPY", value=D("250000"), cost=D("200500"), cost_at_live=D("200500"))
    assert (in_yen.total, in_yen.price, in_yen.fx) == (D("49500"), D("49500"), D("0"))


def test_b6_shares_sold_first_in_first_out() -> None:
    position = position_of(B6_FIFO)
    first, second = position.disposals
    assert realised_gain([first], "USD", "USD", NO_RATES) == Realised("USD", D("150"), D("50"))
    assert realised_gain([second], "USD", "USD", NO_RATES) == Realised("USD", D("390"), D("150"))

    realised = realised_gain(position.disposals, "USD", "USD", NO_RATES)
    assert realised == Realised("USD", proceeds=D("540"), cost=D("200"))
    assert realised.gain == D("340")

    assert cost_in_quote(position.open, "USD", NO_RATES) == Amount(D("100"), "USD")
    assert cost_price(position.open, "USD", NO_RATES) == D("20")
    assert open_gain(position.open, "USD", "USD", D("50"), NO_RATES).total == D("150")


def test_b6_shares_sold_at_average_cost() -> None:
    position = position_of(B6_AVERAGE)
    first, second = position.disposals
    assert realised_gain([first], "USD", "USD", NO_RATES) == Realised("USD", D("150"), D("75"))
    assert realised_gain([second], "USD", "USD", NO_RATES) == Realised("USD", D("390"), D("150"))

    realised = realised_gain(position.disposals, "USD", "USD", NO_RATES)
    assert realised == Realised("USD", proceeds=D("540"), cost=D("225"))
    assert realised.gain == D("315")

    assert cost_in_quote(position.open, "USD", NO_RATES) == Amount(D("75"), "USD")
    assert cost_price(position.open, "USD", NO_RATES) == D("15")
    assert open_gain(position.open, "USD", "USD", D("50"), NO_RATES).total == D("175")


def test_b7_shares_sold_across_currencies() -> None:
    in_pounds = realised_of(B7_GBP)
    assert in_pounds == Realised("GBP", proceeds=D("500"), cost=D("320"))
    assert in_pounds.gain == D("180")

    in_dollars = realised_of(B7_USD)
    assert in_dollars == Realised("USD", proceeds=D("600"), cost=D("400"))
    assert in_dollars.gain == D("200")

    in_euros = realised_of(B7_EUR)
    assert in_euros == Realised("EUR", proceeds=D("570"), cost=D("360"), estimated=True)
    assert in_euros.gain == D("210")


def test_b8_a_split_changes_the_share_count_and_not_the_cost() -> None:
    position = position_of(B8_HELD)
    assert position.quantity == D("300")
    assert cost_in_quote(position.open, "USD", NO_RATES) == Amount(D("4000"), "USD")
    per_share = cost_price(position.open, "USD", NO_RATES)
    assert per_share is not None
    assert per_share.quantize(D("0.01")) == D("13.33")
    gain = open_gain(position.open, "USD", "USD", D("20"), NO_RATES)
    assert (gain.value, gain.total) == (D("6000"), D("2000"))

    part_sold = position_of(B8_PART_SOLD)
    realised = realised_gain(part_sold.disposals, "USD", "USD", NO_RATES)
    assert realised == Realised("USD", proceeds=D("2000"), cost=D("1000"))
    assert realised.gain == D("1000")
    assert cost_in_quote(part_sold.open, "USD", NO_RATES) == Amount(D("3000"), "USD")


def test_b9_eighteen_places_and_a_received_at_zero() -> None:
    # Forty digits, more than the default context holds: kept whole all the same.
    assert amount_in_quote(A9[1], "USD", NO_RATES).value == D(
        "1000.000000000000001001000000000000000001"
    )

    in_dollars = gain_of(B9_USD, NO_RATES)
    assert in_dollars == Gain(
        "USD",
        value=D("3000.000000000000002"),
        cost=D("1000.000000000000001001"),
        cost_at_live=D("1000.000000000000001001"),
    )
    assert (in_dollars.total, in_dollars.price, in_dollars.fx) == (
        D("2000.000000000000000999"),
        D("2000.000000000000000999"),
        D("0"),
    )

    # The "Received" lot costs nothing, so the rate of its day, which there is not, is not needed.
    rates = B9_EUR.rates()
    in_euros = gain_of(B9_EUR, rates)
    assert in_euros == Gain(
        "EUR",
        value=D("1500.000000000000001"),
        cost=D("500.0000000000000005005"),
        cost_at_live=D("500.0000000000000005005"),
        estimated=True,
    )
    assert (in_euros.total, in_euros.price, in_euros.fx) == (
        D("1000.0000000000000004995"),
        D("1000.0000000000000004995"),
        D("0"),
    )
    assert ("USD", "EUR", date(2024, 5, 1)) not in rates.asked


def test_b10_a_cost_of_zero_has_no_exchange_rate_gain_and_asks_for_no_rate() -> None:
    rates = FixedRates(live={("USD", "GBP"): "0.8"})
    position = position_of(B10_GBP)
    gain = open_gain(position.open, "USD", "GBP", D("10"), rates)
    assert (gain.value, gain.cost, gain.price, gain.fx) == (D("16"), D("0"), D("16"), D("0"))
    assert gain.cost_at_live == D("0")
    assert gain.percent is None
    assert gain.estimated is False
    assert rates.asked == [("USD", "GBP", None)]


def test_b11_rounded_parts_sum_to_the_rounded_total() -> None:
    # Half to even gives 10.00 and 5.00, a cent short: the largest part takes it.
    assert display_parts(D("15.01"), [D("10.005"), D("5.005")], 2) == (
        D("15.01"),
        (D("10.01"), D("5.00")),
    )


@pytest.mark.parametrize("case", ALL_OPEN_CASES)
def test_price_gain_plus_exchange_rate_gain_is_the_total_exactly(case: Case) -> None:
    gain = gain_of(case)
    with maths():
        assert gain.price + gain.fx == gain.total


def test_the_split_is_exact_for_awkward_numbers() -> None:
    # Average cost, lots sold in thirds, a seven-figure rate: nothing here divides evenly.
    trades = [
        buy(1, date(2024, 1, 10), "1", "0.1", q="EUR"),
        buy(2, date(2024, 2, 10), "2", "0.7", q="EUR"),
        sell(3, date(2024, 3, 10), "1", "0.9", q="EUR"),
    ]
    rates = FixedRates(
        historical={
            ("EUR", "USD", date(2024, 1, 10)): "1.0912345",
            ("EUR", "USD", date(2024, 2, 10)): "1.0787878",
        },
        live={("EUR", "USD"): "1.1333333"},
    )
    gain = open_gain(build_position(trades, [], "average").open, "EUR", "USD", D("0.83"), rates)
    with maths():
        assert gain.price + gain.fx == gain.total
    assert gain.estimated
    assert gain.value > 0


def test_figures_do_not_depend_on_the_callers_decimal_context() -> None:
    with localcontext() as ours:
        ours.prec = 5
        assert b5("USD") == Gain("USD", D("1625"), D("1403.5"), D("1303.25"), estimated=True)
        assert gain_of(B9_USD).total == D("2000.000000000000000999")


def test_a_missing_rate_raises_and_names_the_pair() -> None:
    with pytest.raises(NoRate) as missing:
        b3(rates=FixedRates(live={("EUR", "USD"): "1.25"}))
    assert (missing.value.base, missing.value.quote, missing.value.on) == (
        "EUR",
        "USD",
        date(2024, 1, 10),
    )
    # The day's rate without the current one: the day is None.
    with pytest.raises(NoRate) as missing:
        b3(rates=FixedRates(historical={("EUR", "USD", date(2024, 1, 10)): "1.10"}))
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("EUR", "USD", None)


def test_a_rate_for_a_day_not_yet_final_marks_the_figure_provisional() -> None:
    final = b3()
    assert final.provisional is False
    provisional = b3(rates=B3_USD.rates(provisional=frozenset({date(2024, 1, 10)})))
    assert provisional == replace(final, provisional=True)


@pytest.mark.parametrize("case", ALL_CASES_WITH_TRADES)
def test_rates_needed_names_exactly_the_rates_a_calculation_asks_for(case: Case) -> None:
    position = position_of(case)
    held = position.quantity > 0
    needed = rates_needed(case.trades, case.q, case.display, held=held)
    assert needed <= case.given()

    def work_out(rates: FixedRates) -> None:
        if held:
            open_gain(position.open, case.q, case.display, D(case.price), rates)
        realised_gain(position.disposals, case.q, case.display, rates)

    # With those rates and no others, nothing is missing and nothing else is asked for.
    rates = case.rates(only=needed)
    work_out(rates)
    assert set(rates.asked) <= needed

    # Each one is really needed: without it, that is the rate that is missing.
    for taken_away in needed:
        with pytest.raises(NoRate) as missing:
            work_out(case.rates(only=needed - {taken_away}))
        assert (missing.value.base, missing.value.quote, missing.value.on) == taken_away


# Group C: dividends.


def test_c1_shares_are_counted_as_they_were_on_the_ex_date() -> None:
    assert shares_on([A1], TESLA, date(2019, 6, 3)) == D("20")
    assert shares_on([A1], TESLA, date(2021, 1, 15)) == D("100")
    assert shares_on([A1], TESLA, date(2023, 1, 3)) == D("300")
    # Five of the twenty were sold in 2019: fifteen, five for one.
    assert shares_on(A4, TESLA, date(2021, 1, 15)) == D("75")


def test_c2_a_buy_on_the_ex_date_is_too_late_and_a_sell_on_it_is_not() -> None:
    bought = buy(1, date(2024, 3, 1), "10", "10")
    sold = sell(2, date(2024, 3, 4), "10", "12")
    assert shares_on([bought], [], date(2024, 3, 1)) == D("0")
    assert shares_on([bought], [], date(2024, 3, 4)) == D("10")
    assert shares_on([bought, sold], [], date(2024, 3, 4)) == D("10")
    # A split on the ex-date has happened by the time the day begins.
    two_for_one = [Split(ex_date=date(2024, 3, 4), ratio_from=1, ratio_to=2, source="test")]
    assert shares_on([bought, sold], two_for_one, date(2024, 3, 4)) == D("20")
    assert shares_on([bought, sold], two_for_one, date(2024, 3, 1)) == D("0")


def test_c3_a_dividend_in_the_currency_received_is_exact_and_in_another_is_estimated() -> None:
    day = date(2024, 6, 10)
    assert dividend_in(D("21.93"), "GBP", day, "GBP", NO_RATES) == Amount(D("21.93"), "GBP")
    rates = FixedRates(historical={("GBP", "USD", day): "1.30"})
    assert dividend_in(D("21.93"), "GBP", day, "USD", rates) == Amount(
        D("28.509"), "USD", estimated=True
    )


def test_c4_dividends_are_a_third_part_only_when_they_are_counted() -> None:
    gain = b1()
    assert with_dividends(gain, D("21.93"), count=False) == GainParts(
        D("180"), D("40"), D("21.93"), D("220"), False
    )
    assert with_dividends(gain, D("21.93"), count=True) == GainParts(
        D("180"), D("40"), D("21.93"), D("241.93"), True
    )


def test_c5_the_limits_themselves_pass() -> None:
    close = D("2.50")
    # 0.8%, 0.008%, exactly 0.01%, exactly 50%, 50.4%.
    per_share = ("0.02", "0.0002", "0.00025", "1.25", "1.26")
    assert [unit_check(D(amount), close) for amount in per_share] == [
        "ok",
        "too_small",
        "ok",
        "ok",
        "too_large",
    ]
    assert unit_check(D("0.02"), D("0")) is None


def test_c6_a_good_dividend_of_a_split_share_is_not_flagged() -> None:
    then = close_as_traded(D("13.00"), TESLA, date(2019, 6, 3), date(2026, 11, 17))
    assert then == D("195.00")
    assert close_as_traded(D("13.00"), TESLA, date(2019, 6, 3), date(2021, 1, 4)) == D("65.00")
    assert unit_check(D("8.00"), then) == "ok"
    # What reading the stored close as it stands would say.
    assert unit_check(D("8.00"), D("13.00")) == "too_large"


# Group D: what a holding is worth on its own, and what its price did today.


def test_d1_a_value_needs_no_historical_rate() -> None:
    # The current rate alone: 20 x 60 x 1.25.
    rates = B3_USD.rates(only=frozenset({("EUR", "USD", None)}))
    held = position_of(B3_USD).open
    assert open_value(held, "EUR", "USD", D("60"), rates) == Amount(D("1500"), "USD")
    assert rates.asked == [("EUR", "USD", None)]
    with pytest.raises(NoRate):
        gain_of(B3_USD, rates)


@pytest.mark.parametrize("case", ALL_OPEN_CASES)
def test_d1_a_value_is_the_gains_value_to_the_last_place(case: Case) -> None:
    worth = open_value(position_of(case).open, case.q, case.display, D(case.price), case.rates())
    assert (worth.value, worth.currency) == (gain_of(case).value, case.display)
    assert worth.estimated is False


def test_d1_without_the_current_rate_there_is_no_value() -> None:
    with pytest.raises(NoRate) as missing:
        open_value(position_of(B3_USD).open, "EUR", "USD", D("60"), NO_RATES)
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("EUR", "USD", None)
    with pytest.raises(NoRate) as missing:
        day_change(position_of(B3_USD).open, "EUR", "USD", D("60"), D("59.40"), NO_RATES)
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("EUR", "USD", None)


def test_d2_the_days_change_is_the_price_move_at_the_rate_now() -> None:
    # 20 x (60 - 59.40) x 0.90, and 100 x (2500 - 2510) x 0.0052.
    up = day_change(position_of(B1_GBP).open, "EUR", "GBP", D("60"), D("59.40"), B1_GBP.rates())
    assert up == Amount(D("10.80"), "GBP")
    yen = B5_IN["GBP"]
    down = day_change(position_of(yen).open, "JPY", "GBP", D("2500"), D("2510"), yen.rates())
    assert down == Amount(D("-5.20"), "GBP")
    # 10 x (120 - 118) x 0.75: the fees of the buy have no part in it.
    dollars = day_change(position_of(B4_GBP).open, "USD", "GBP", D("120"), D("118"), B4_GBP.rates())
    assert dollars == Amount(D("15.00"), "GBP")


def test_d2_the_days_change_counts_the_shares_held_now() -> None:
    # 300 after the two splits, less the 5 sold before them, which are 75 now: 225 x (20 - 19).
    held = position_of(B8_PART_SOLD).open
    assert day_change(held, "USD", "USD", D("20"), D("19"), NO_RATES) == Amount(D("225"), "USD")


def test_d3_in_the_quote_currency_no_rate_is_asked_for() -> None:
    rates = FixedRates()
    held = position_of(B2_EUR).open
    assert open_value(held, "EUR", "EUR", D("60"), rates) == Amount(D("1200"), "EUR")
    assert day_change(held, "EUR", "EUR", D("60"), D("59.40"), rates) == Amount(D("12.00"), "EUR")
    assert rates.asked == []


def test_d4_nothing_held_is_worth_nothing_and_asks_for_no_rate() -> None:
    rates = FixedRates()
    assert open_value([], "EUR", "USD", D("60"), rates) == Amount(D("0"), "USD")
    assert day_change([], "EUR", "USD", D("60"), D("59.40"), rates) == Amount(D("0"), "USD")
    assert rates.asked == []
