from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

import pytest

from stocker.domain.exact import maths
from stocker.domain.gains import (
    Amount,
    Gain,
    NoRate,
    Rate,
    Realised,
    amount_in,
    amount_in_quote,
    cost_in_quote,
    cost_price,
    display_parts,
    open_gain,
    rates_needed,
    real_rate,
    realised_gain,
)
from stocker.domain.lots import Side, Trade, build_position

D = Decimal

# The day every current rate here is from.
TODAY = date(2026, 11, 18)

RateKey = tuple[str, str, date | None]


class SomeRates:
    """The rates a test wrote down and no others. Counts what it was asked."""

    def __init__(
        self,
        historical: dict[tuple[str, str, date], str] | None = None,
        live: dict[tuple[str, str], str] | None = None,
        *,
        provisional_now: bool = False,
        standing_in: bool = False,
    ) -> None:
        self._historical = dict(historical or {})
        self._live = dict(live or {})
        # The current rates are for a day that is not final.
        self._provisional_now = provisional_now
        # The current rates are daily ones standing in.
        self._standing_in = standing_in
        # Every (base, quote, day) asked for, in order; the day is None for a current rate.
        self.asked: list[RateKey] = []

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        self.asked.append((base, quote, on))
        rate = self._historical.get((base, quote, on))
        return None if rate is None else Rate(D(rate), on)

    def live(self, base: str, quote: str) -> Rate | None:
        self.asked.append((base, quote, None))
        rate = self._live.get((base, quote))
        if rate is None:
            return None
        return Rate(D(rate), TODAY, provisional=self._provisional_now, live=not self._standing_in)


def trade(
    side: Side,
    id: int,
    day: date,
    quantity: str,
    price: str,
    q: str = "USD",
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


JAN = date(2024, 1, 10)
FEB = date(2024, 2, 1)
MAR = date(2024, 3, 1)
JUN = date(2024, 6, 10)

# The trades of the golden cases B1, B4 and B5.
B1 = trade("buy", 1, JAN, "20", "50", "EUR", paid_currency="GBP", paid_total="860.00")
B4 = trade(
    "buy", 1, FEB, "10", "100", fees="5", fee_currency="GBP", paid_currency="GBP", paid_total="805"
)
B4B = replace(B4, paid_total=None, fx_rate=D("0.8"))
B4C = replace(B4, paid_total=None)
B5 = trade(
    "buy", 1, MAR, "100", "2000", "JPY", fees="500", paid_currency="GBP", paid_total="1105.00"
)
B4C_DAY = {("GBP", "USD", FEB): "1.25", ("USD", "GBP", FEB): "0.79"}


def held(*trades: Trade, q: str, display: str, price: str, rates: SomeRates) -> Gain:
    return open_gain(build_position(trades, [], "fifo").open, q, display, D(price), rates)


def b1(rates: SomeRates | None = None) -> Gain:
    rates = rates or SomeRates(live={("EUR", "GBP"): "0.90"})
    return held(B1, q="EUR", display="GBP", price="60", rates=rates)


def b4c() -> Gain:
    rates = SomeRates(historical=B4C_DAY, live={("USD", "GBP"): "0.75"})
    return held(B4C, q="USD", display="GBP", price="120", rates=rates)


def b5(display: str) -> Gain:
    rates = SomeRates(live={("JPY", "GBP"): "0.0052"})
    return held(B5, q="JPY", display=display, price="2500", rates=rates)


# A trade in the quote currency.


def test_a_sell_takes_its_fees_off_what_it_brought_in() -> None:
    sold = trade("sell", 4, date(2024, 4, 10), "10", "40", fees="10")
    assert amount_in_quote(sold, "USD", SomeRates()) == Amount(D("390"), "USD")


def test_fees_of_a_sell_in_the_paid_currency_use_the_sells_own_rate() -> None:
    # Sell 10 at 100 USD, fees 5 GBP, received 795 GBP: (795 + 5) / 1000 = 0.8,
    # so the fees are 6.25 USD.
    sold = trade(
        "sell", 2, JUN, "10", "100", fees="5", fee_currency="GBP", paid_currency="GBP",
        paid_total="795",
    )  # fmt: skip
    assert amount_in_quote(sold, "USD", SomeRates()) == Amount(D("993.75"), "USD")


def test_a_total_that_leaves_nothing_for_the_shares_falls_back_to_the_days_rate() -> None:
    # All 5 GBP paid were fees, so the trade implies no rate: 5 x 1.25 = 6.25 USD of fees.
    nothing_left = replace(B4, paid_total=D("5"))
    rates = SomeRates(historical={("GBP", "USD", FEB): "1.25"})
    assert amount_in_quote(nothing_left, "USD", rates) == Amount(
        D("1006.25"), "USD", estimated=True
    )
    assert rates.asked == [("GBP", "USD", FEB)]


def test_a_received_at_no_price_with_fees_and_a_total_uses_the_days_rate() -> None:
    # Gross is zero, so the trade implies no rate either.
    arrived = trade(
        "received", 1, FEB, "2", "0", fees="5", fee_currency="GBP", paid_currency="GBP",
        paid_total="5",
    )  # fmt: skip
    rates = SomeRates(historical={("GBP", "USD", FEB): "1.25"})
    assert amount_in_quote(arrived, "USD", rates) == Amount(D("6.25"), "USD", estimated=True)


def test_a_fee_in_a_third_currency_is_refused() -> None:
    third = trade("buy", 1, JAN, "10", "100", fees="5", fee_currency="CHF", paid_currency="GBP")
    with pytest.raises(ValueError, match="CHF"):
        amount_in_quote(third, "USD", SomeRates())
    with pytest.raises(ValueError, match="CHF"):
        rates_needed([third], "USD", "GBP", held=True)


def test_a_missing_rate_for_the_fees_is_named() -> None:
    with pytest.raises(NoRate) as missing:
        amount_in_quote(B4C, "USD", SomeRates())
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("GBP", "USD", FEB)


def test_the_amount_in_quote_is_kept_whole() -> None:
    fine = trade("buy", 1, JAN, "0.000000000000000003", "0.000000000000000007")
    assert amount_in_quote(fine, "USD", SomeRates()).value == D("21E-36")


# A trade in the display currency.


def test_a_sell_with_a_typed_rate_takes_its_fees_off_in_the_paid_currency() -> None:
    # 10 x 100 x 0.8 = 800 GBP, less 5 GBP of fees.
    sold = trade(
        "sell", 2, JUN, "10", "100", fees="5", fee_currency="GBP", paid_currency="GBP",
        fx_rate="0.8",
    )  # fmt: skip
    assert amount_in(sold, "USD", "GBP", SomeRates()) == Amount(D("795"), "GBP")


def test_a_typed_rate_carries_fees_in_the_quote_currency_across() -> None:
    # (1000 + 10) USD x 0.8.
    bought = trade("buy", 1, JAN, "10", "100", fees="10", paid_currency="GBP", fx_rate="0.8")
    assert amount_in(bought, "USD", "GBP", SomeRates()) == Amount(D("808"), "GBP")


def test_what_was_paid_is_the_amount_and_no_rate_is_asked() -> None:
    rates = SomeRates()
    assert amount_in(B1, "EUR", "GBP", rates) == Amount(D("860"), "GBP")
    assert rates.asked == []


def test_an_amount_of_zero_asks_for_no_rate() -> None:
    rates = SomeRates()
    free = trade("received", 1, JAN, "2", "0")
    assert amount_in(free, "USD", "GBP", rates) == Amount(D("0"), "GBP")
    assert rates.asked == []


def test_another_currency_is_estimated_at_the_days_rate() -> None:
    rates = SomeRates(historical={("EUR", "USD", JAN): "1.10"})
    assert amount_in(B1, "EUR", "USD", rates) == Amount(D("1100"), "USD", estimated=True)
    with pytest.raises(NoRate) as missing:
        amount_in(B1, "EUR", "CHF", rates)
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("EUR", "CHF", JAN)


# The real rate.


def test_the_real_rate_of_a_sell_adds_its_fees_back() -> None:
    # (795 + 5) GBP for 1000 USD of shares.
    sold = trade(
        "sell", 2, JUN, "10", "100", fees="5", fee_currency="GBP", paid_currency="GBP",
        paid_total="795",
    )  # fmt: skip
    assert real_rate(sold) == D("0.8")


def test_the_real_rate_with_fees_in_the_quote_currency() -> None:
    # A buy: 808 GBP for (1000 + 10) USD. A sell: 792 GBP for (1000 - 10) USD.
    bought = trade("buy", 1, JAN, "10", "100", fees="10", paid_currency="GBP", paid_total="808")
    sold = trade("sell", 2, JUN, "10", "100", fees="10", paid_currency="GBP", paid_total="792")
    assert (real_rate(bought), real_rate(sold)) == (D("0.8"), D("0.8"))


def test_a_typed_rate_is_the_real_rate_even_beside_a_total() -> None:
    assert real_rate(replace(B4, fx_rate=D("0.81"))) == D("0.81")


def test_there_is_no_real_rate_without_shares_paid_for() -> None:
    free = trade("received", 1, JAN, "2", "0", paid_currency="GBP", paid_total="5")
    all_fees = replace(B4, paid_total=D("5"))
    sold_for_its_fees = trade(
        "sell", 2, JUN, "10", "1", fees="10", paid_currency="GBP", paid_total="0"
    )
    assert (real_rate(free), real_rate(all_fees), real_rate(sold_for_its_fees)) == (
        None,
        None,
        None,
    )


# What is still held.


def test_with_nothing_held_there_is_no_gain_and_no_rate_is_asked() -> None:
    rates = SomeRates(live={("USD", "GBP"): "0.8"})
    assert open_gain((), "USD", "GBP", D("10"), rates) == Gain.zero("GBP")
    assert cost_in_quote((), "USD", rates) == Amount(D("0"), "USD")
    assert cost_price((), "USD", rates) is None
    assert rates.asked == []


def test_b4b_in_pounds_costs_what_the_typed_rate_says() -> None:
    rates = SomeRates(live={("USD", "GBP"): "0.75"})
    gain = held(B4B, q="USD", display="GBP", price="120", rates=rates)
    assert gain == Gain("GBP", D("900"), D("805"), D("754.6875"))
    assert rates.asked == [("USD", "GBP", None)]


def test_b4c_in_pounds_is_estimated_at_the_days_rates() -> None:
    assert b4c() == Gain("GBP", D("900"), D("794.9375"), D("754.6875"), estimated=True)


def test_the_current_rate_is_asked_for_once_however_many_lots() -> None:
    rates = SomeRates(live={("USD", "GBP"): "0.75"})
    second = replace(B4, id=2, trade_date=MAR)
    held(B4, second, q="USD", display="GBP", price="120", rates=rates)
    assert rates.asked == [("USD", "GBP", None)]


def test_gains_in_one_currency_add_up_and_keep_the_split_exact() -> None:
    both = b1() + b5("GBP")
    assert (both.value, both.cost, both.cost_at_live) == (D("2380"), D("1965"), D("1942.6"))
    with maths():
        assert both.price + both.fx == both.total


def test_gains_in_two_currencies_do_not_add() -> None:
    with pytest.raises(ValueError, match="GBP"):
        b1() + b5("JPY")


def test_an_estimated_part_makes_the_sum_estimated() -> None:
    assert b1().estimated is False
    assert (b1() + b4c()).estimated is True
    assert (b4c() + b1()).estimated is True


def test_a_daily_rate_standing_in_is_used_like_any_other() -> None:
    standing_in = SomeRates(live={("EUR", "GBP"): "0.90"}, standing_in=True)
    assert b1(standing_in) == b1()


def test_a_current_rate_that_is_not_final_marks_the_gain_provisional() -> None:
    not_final = SomeRates(live={("EUR", "GBP"): "0.90"}, provisional_now=True)
    assert b1(not_final) == replace(b1(), provisional=True)


def test_cost_price_does_not_depend_on_the_callers_decimal_context() -> None:
    position = build_position([trade("buy", 1, JAN, "3", "1")], [], "fifo")
    with localcontext() as ours:
        ours.prec = 5
        assert cost_price(position.open, "USD", SomeRates()) == D("1")
        thirds = build_position([trade("buy", 1, JAN, "3", "1", fees="1")], [], "fifo")
        assert cost_price(thirds.open, "USD", SomeRates()) == D("1." + "3" * 30)


# What was sold.


def test_realised_with_nothing_sold_is_zero() -> None:
    rates = SomeRates()
    assert realised_gain((), "USD", "GBP", rates) == Realised.zero("GBP")
    assert rates.asked == []


def test_a_lot_two_sells_took_is_asked_about_once() -> None:
    trades = [
        trade("buy", 1, JAN, "10", "100"),
        trade("sell", 2, MAR, "4", "150"),
        trade("sell", 3, JUN, "6", "200"),
    ]
    rates = SomeRates(
        historical={
            ("USD", "EUR", JAN): "0.90",
            ("USD", "EUR", MAR): "0.95",
            ("USD", "EUR", JUN): "0.50",
        }
    )
    realised = realised_gain(build_position(trades, [], "fifo").disposals, "USD", "EUR", rates)
    # 600 x 0.95 + 1200 x 0.50 against 1000 x 0.90.
    assert realised == Realised("EUR", D("1170"), D("900"), estimated=True)
    assert sorted(day for _, _, day in rates.asked if day) == [JAN, MAR, JUN]


# The rates a calculation needs.


def test_rates_needed_when_everything_was_sold_has_no_current_rate() -> None:
    trades = [
        trade("buy", 1, JAN, "10", "100", fees="5", fee_currency="GBP", paid_currency="GBP"),
        trade("sell", 2, JUN, "10", "150"),
    ]
    needed = rates_needed(trades, "USD", "EUR", held=False)
    assert needed == {("GBP", "USD", JAN), ("USD", "EUR", JAN), ("USD", "EUR", JUN)}

    given = {
        ("GBP", "USD", JAN): "1.25",
        ("USD", "EUR", JAN): "0.90",
        ("USD", "EUR", JUN): "0.95",
    }
    position = build_position(trades, [], "fifo")
    assert position.open == ()
    rates = SomeRates(historical=given)
    realised = realised_gain(position.disposals, "USD", "EUR", rates)
    # 1500 x 0.95 against (1000 + 5 x 1.25) x 0.90.
    assert realised == Realised("EUR", D("1425"), D("905.625"), estimated=True)
    assert set(rates.asked) == needed
    for taken_away in given:
        without = {key: rate for key, rate in given.items() if key != taken_away}
        with pytest.raises(NoRate) as missing:
            realised_gain(position.disposals, "USD", "EUR", SomeRates(historical=without))
        assert (missing.value.base, missing.value.quote, missing.value.on) == taken_away


def test_rates_needed_adds_the_current_rate_only_for_what_is_held() -> None:
    bought = [trade("buy", 1, JAN, "10", "100")]
    assert rates_needed(bought, "USD", "EUR", held=True) == {
        ("USD", "EUR", JAN),
        ("USD", "EUR", None),
    }
    assert rates_needed(bought, "USD", "USD", held=True) == frozenset()
    assert rates_needed([B1], "EUR", "GBP", held=True) == {("EUR", "GBP", None)}
    assert rates_needed([B1], "EUR", "GBP", held=False) == frozenset()


def test_rates_needed_lists_the_fee_rate_of_a_held_lot_whose_cost_is_what_was_paid() -> None:
    # Shares that arrived at no price: the 5 GBP paid were all fees, so in pounds the cost is
    # exact, but the cost at the current rate goes through dollars at the day's rate.
    arrived = trade(
        "received", 1, FEB, "2", "0", fees="5", fee_currency="GBP", paid_currency="GBP",
        paid_total="5",
    )  # fmt: skip
    needed = rates_needed([arrived], "USD", "GBP", held=True)
    assert needed == {("GBP", "USD", FEB), ("USD", "GBP", None)}
    rates = SomeRates(historical={("GBP", "USD", FEB): "1.25"}, live={("USD", "GBP"): "0.8"})
    gain = held(arrived, q="USD", display="GBP", price="10", rates=rates)
    # 2 x 10 x 0.8 against 5 paid, and 5 x 1.25 x 0.8 at the current rate.
    assert gain == Gain("GBP", D("16"), D("5"), D("5"), estimated=True)
    assert set(rates.asked) == needed


# Rounding for display.


def test_display_parts_with_a_negative_part() -> None:
    assert display_parts(D("94.995"), [D("145.3125"), D("-50.3175")], 2) == (
        D("95.00"),
        (D("145.32"), D("-50.32")),
    )


def test_display_parts_to_no_places_for_yen() -> None:
    assert display_parts(D("221.5"), [D("321.75"), D("-100.25")], 0) == (
        D("222"),
        (D("322"), D("-100")),
    )


def test_display_parts_with_no_parts_is_the_rounded_total() -> None:
    assert display_parts(D("1.005"), [], 2) == (D("1.00"), ())


def test_display_parts_gives_what_is_missing_to_the_first_of_equals() -> None:
    assert display_parts(D("0.01"), [D("0.005"), D("0.005")], 2) == (
        D("0.01"),
        (D("0.01"), D("0.00")),
    )


def test_display_parts_rounds_long_figures_in_any_context() -> None:
    long = D("123456789012345678901234567890.125")
    with localcontext() as ours:
        ours.prec = 5
        assert display_parts(long, [long], 2) == (
            D("123456789012345678901234567890.12"),
            (D("123456789012345678901234567890.12"),),
        )
