from datetime import date
from decimal import Decimal, localcontext

import pytest

from stocker.domain.dividend_maths import (
    GainParts,
    close_as_traded,
    dividend_in,
    shares_on,
    unit_check,
    with_dividends,
)
from stocker.domain.gains import Amount, Gain, NoRate, Rate
from stocker.domain.lots import Side, Trade
from stocker.domain.types import Split

D = Decimal

JUN = date(2024, 6, 10)


class SomeRates:
    """The historical rates a test wrote down and no others. Counts what it was asked."""

    def __init__(
        self,
        historical: dict[tuple[str, str, date], str] | None = None,
        *,
        provisional: bool = False,
    ) -> None:
        self._historical = dict(historical or {})
        # The rates are for days that are not final.
        self._provisional = provisional
        self.asked: list[tuple[str, str, date | None]] = []

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        self.asked.append((base, quote, on))
        rate = self._historical.get((base, quote, on))
        return None if rate is None else Rate(D(rate), on, provisional=self._provisional)

    def live(self, base: str, quote: str) -> Rate | None:
        self.asked.append((base, quote, None))
        return None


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


# The shares a dividend was paid on.


def test_a_dividend_before_anything_was_bought_is_on_no_shares() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "10")
    assert shares_on([bought], [], date(2024, 2, 1)) == D("0")
    assert shares_on([], [], date(2024, 2, 1)) == D("0")


def test_a_reverse_split_between_the_buy_and_the_ex_date_is_counted() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "1000")
    one_for_ten = [split(date(2024, 4, 1), 10, 1)]
    assert shares_on([bought], one_for_ten, date(2024, 5, 1)) == D("100")
    # Before the split the thousand were still a thousand.
    assert shares_on([bought], one_for_ten, date(2024, 3, 15)) == D("1000")


def test_shares_received_count_as_shares_bought_do() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "10")
    given = trade("received", 2, date(2024, 3, 5), "2.5")
    sold = trade("sell", 3, date(2024, 3, 8), "4")
    assert shares_on([sold, given, bought], [], date(2024, 3, 9)) == D("8.5")


def test_each_trade_is_scaled_by_the_splits_between_it_and_the_ex_date_only() -> None:
    first = trade("buy", 1, date(2024, 1, 2), "10")
    second = trade("buy", 2, date(2024, 5, 1), "10")
    sold = trade("sell", 3, date(2024, 5, 2), "5")
    splits = [split(date(2024, 4, 1), 1, 2), split(date(2024, 9, 2), 1, 3)]
    # Twenty and ten, less five: the three for one comes after the ex-date.
    assert shares_on([first, second, sold], splits, date(2024, 6, 3)) == D("25")
    assert shares_on([first, second, sold], splits, date(2024, 9, 2)) == D("75")


def test_a_third_of_a_share_is_rounded_once() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "1")
    one_for_three = [split(date(2024, 4, 1), 3, 1)]
    assert shares_on([bought], one_for_three, date(2024, 5, 1)) == D("0." + "3" * 30)


def test_more_sold_than_held_is_no_shares() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "10")
    sold = trade("sell", 2, date(2024, 3, 4), "15")
    assert shares_on([bought, sold], [], date(2024, 3, 5)) == D("0")


def test_a_split_with_no_ratio_is_refused() -> None:
    bought = trade("buy", 1, date(2024, 3, 1), "10")
    with pytest.raises(ValueError, match="has no ratio"):
        shares_on([bought], [split(date(2024, 4, 1), 0, 2)], date(2024, 5, 1))
    with pytest.raises(ValueError, match="has no ratio"):
        close_as_traded(D("10"), [split(date(2024, 4, 1), 0, 2)], JUN, JUN)


# A stored close as the share traded.


def test_a_close_is_multiplied_back_by_the_splits_after_its_day_only() -> None:
    two_for_one = [split(date(2024, 4, 1), 1, 2)]
    through = date(2024, 12, 31)
    assert close_as_traded(D("50"), two_for_one, date(2024, 3, 28), through) == D("100")
    # The bar of the ex-date is in new shares already.
    assert close_as_traded(D("50"), two_for_one, date(2024, 4, 1), through) == D("50")
    assert close_as_traded(D("50"), two_for_one, date(2024, 4, 2), through) == D("50")


def test_a_split_the_series_is_not_adjusted_for_yet_is_not_multiplied_back() -> None:
    two_for_one = [split(date(2024, 4, 1), 1, 2)]
    day = date(2024, 3, 28)
    assert close_as_traded(D("100"), two_for_one, day, date(2024, 3, 31)) == D("100")
    assert close_as_traded(D("50"), two_for_one, day, date(2024, 4, 1)) == D("100")


def test_a_close_before_a_reverse_split_is_divided_back() -> None:
    one_for_three = [split(date(2024, 4, 1), 3, 1)]
    then = close_as_traded(D("10"), one_for_three, date(2024, 3, 28), date(2024, 12, 31))
    assert then == D("3." + "3" * 30)


# Whether an amount can be right.


def test_a_dividend_a_hundred_times_too_small_is_flagged_when_the_yield_shows_it() -> None:
    # 2p a share stated as 0.0002 pounds against a close of 2.50 pounds.
    assert unit_check(D("0.0002"), D("2.50")) == "too_small"


def test_a_dividend_a_hundred_times_too_large_is_flagged() -> None:
    assert unit_check(D("2.00"), D("2.50")) == "too_large"


def test_a_believable_dividend_passes() -> None:
    assert unit_check(D("0.02"), D("2.50")) == "ok"


def test_a_close_that_is_not_above_zero_says_nothing() -> None:
    assert unit_check(D("0.02"), D("0")) is None
    assert unit_check(D("0.02"), D("0.00")) is None
    assert unit_check(D("0.02"), D("-2.50")) is None


def test_a_dividend_of_nothing_is_too_small() -> None:
    assert unit_check(D("0"), D("2.50")) == "too_small"


# A dividend in the display currency.


def test_a_dividend_in_its_own_currency_asks_for_no_rate() -> None:
    rates = SomeRates()
    assert dividend_in(D("21.93"), "GBP", JUN, "GBP", rates) == Amount(D("21.93"), "GBP")
    assert rates.asked == []


def test_a_dividend_in_another_currency_is_at_the_rate_of_its_day() -> None:
    rates = SomeRates({("GBP", "USD", JUN): "1.30"})
    assert dividend_in(D("21.93"), "GBP", JUN, "USD", rates) == Amount(
        D("28.509"), "USD", estimated=True
    )
    assert rates.asked == [("GBP", "USD", JUN)]


def test_a_dividend_of_nothing_needs_no_rate() -> None:
    rates = SomeRates()
    assert dividend_in(D("0"), "GBP", JUN, "USD", rates) == Amount(D("0"), "USD")
    assert rates.asked == []


def test_a_dividend_with_no_rate_says_which() -> None:
    # The rate the other way about is not turned over.
    rates = SomeRates({("USD", "GBP", JUN): "0.77"})
    with pytest.raises(NoRate) as missing:
        dividend_in(D("21.93"), "GBP", JUN, "USD", rates)
    assert (missing.value.base, missing.value.quote, missing.value.on) == ("GBP", "USD", JUN)


def test_a_provisional_rate_marks_the_dividend_provisional() -> None:
    rates = SomeRates({("GBP", "USD", JUN): "1.30"}, provisional=True)
    assert dividend_in(D("21.93"), "GBP", JUN, "USD", rates) == Amount(
        D("28.509"), "USD", estimated=True, provisional=True
    )


# Dividends beside a gain.


def test_dividends_are_shown_beside_a_gain_and_added_only_when_counted() -> None:
    gain = Gain("GBP", D("1080"), D("860"), D("900"))
    assert with_dividends(gain, D("21.93"), count=False) == GainParts(
        D("180"), D("40"), D("21.93"), D("220"), False
    )
    assert with_dividends(gain, D("21.93"), count=True) == GainParts(
        D("180"), D("40"), D("21.93"), D("241.93"), True
    )


def test_figures_do_not_depend_on_the_callers_decimal_context() -> None:
    whole = D("123456789012.123456789012345678")
    gain = Gain("GBP", whole, D("0"), D("0"))
    rates = SomeRates({("GBP", "USD", JUN): "1.000000000000000001"})
    bought = trade("buy", 1, date(2024, 3, 1), "123456789012.123456789012345678")
    one_for_three = [split(date(2024, 4, 1), 3, 1)]

    def figures() -> tuple[object, ...]:
        return (
            shares_on([bought], one_for_three, JUN),
            close_as_traded(whole, one_for_three, date(2024, 3, 1), JUN),
            unit_check(D("1"), whole),
            dividend_in(whole, "GBP", JUN, "USD", rates),
            with_dividends(gain, D("0.000000000000000001"), count=True),
        )

    expected = figures()
    assert expected[4] == GainParts(
        whole, D("0"), D("0.000000000000000001"), D("123456789012.123456789012345679"), True
    )
    with localcontext() as narrow:
        narrow.prec = 6
        assert figures() == expected
