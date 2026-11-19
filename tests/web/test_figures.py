"""The one place the pages round money and mark it, held against what the command line prints."""

from datetime import UTC, date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from typing import cast

import pytest

from stocker import cli_portfolio
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.domain.gains import Amount, Gain, Realised
from stocker.domain.types import Quote
from stocker.services.holdings import DayChange, Holding, MissingRate
from stocker.web.figures import (
    Change,
    Money,
    change,
    day_view,
    gain_view,
    left_out,
    marks,
    missing_rate,
    money,
    per_share,
    price_change,
    quantity,
    shares_of,
    sold_view,
)

# The golden dashboard's total, in pounds and in dollars.
G = Gain("GBP", value=D("3280"), cost=D("2770"), cost_at_live=D("2697.2875"))
G_USD = Gain("USD", D("4325"), D("3509.75"), D("3559.5"), estimated=True)
# docs/money.md's one holding: 20 shares bought for 860 pounds, now worth 1,080.
ZZZE = Gain("GBP", D("1080"), D("860"), D("900"))


@pytest.fixture
def data(settings: Settings) -> DataLayer:
    """As much of the data layer as the command line's gain lines read: the locale."""
    return cast(DataLayer, SimpleNamespace(settings=settings))


def _holding(**changes: object) -> Holding:
    fields: dict[str, object] = {
        "portfolio_id": 1,
        "instrument_id": 7,
        "quote_currency": "EUR",
        "method": "fifo",
        "quantity": D("20"),
        "cost_in_quote": None,
        "cost_price": None,
        "quote": None,
        "live_rate": None,
        "gain": None,
        "realised": None,
        "problems": (),
    }
    return Holding(**(fields | changes))  # type: ignore[arg-type]


# --- a gain ------------------------------------------------------------------------------


def test_the_golden_total_prints_as_worked() -> None:
    v = gain_view(G, in_parts=True, locale="en_GB")
    assert (v.value.text, v.cost.text) == ("£3,280.00", "£2,770.00")
    assert (v.total.direction, v.total.money.text, v.total.percent) == ("up", "£510.00", "18.41%")
    assert [(p.kind, p.money.text, p.direction) for p in v.parts] == [
        ("price", "£582.71", "up"),
        ("fx", "-£72.71", "down"),
    ]
    assert v.marks.text == "" and v.cost_marks.text == ""


def test_the_golden_total_in_dollars_is_marked_estimated() -> None:
    v = gain_view(G_USD, in_parts=True, locale="en_GB")
    assert (v.value.text, v.cost.text, v.total.money.text, v.total.percent) == (
        "US$4,325.00",
        "US$3,509.75",
        "US$815.25",
        "23.23%",
    )
    assert [p.money.text for p in v.parts] == ["US$765.50", "US$49.75"]
    assert v.marks.text == v.cost_marks.text == "estimated"


def test_printed_value_less_printed_cost_is_the_printed_gain() -> None:
    v = gain_view(
        Gain("GBP", D("100.006"), D("50.004"), D("50.004")), in_parts=False, locale="en_GB"
    )
    assert (v.value.text, v.cost.text, v.total.money.text, v.parts) == (
        "£100.01",
        "£50.00",
        "£50.01",
        (),
    )
    assert v.total.money.amount == v.value.amount - v.cost.amount


def test_the_cent_goes_to_the_larger_part() -> None:
    # docs/money.md: 15.01 from 10.005 and 5.005, each of which alone rounds to an even cent.
    v = gain_view(Gain("GBP", D("115.01"), D("100"), D("105.005")), in_parts=True, locale="en_GB")
    assert v.total.money.text == "£15.01"
    assert [p.money.text for p in v.parts] == ["£10.01", "£5.00"]
    assert sum(p.money.amount for p in v.parts) == v.total.money.amount


def test_dividends_counted_are_a_third_part_and_in_the_total() -> None:
    v = gain_view(ZZZE, in_parts=True, dividends=Amount(D("21.93"), "GBP"), locale="en_GB")
    assert (v.total.money.text, v.total.percent) == ("£241.93", "28.13%")
    assert [(p.kind, p.money.text) for p in v.parts] == [
        ("price", "£180.00"),
        ("fx", "£40.00"),
        ("dividends", "£21.93"),
    ]


def test_the_parts_are_the_ones_the_command_line_names() -> None:
    # Pre-flight ruling 13: the price whenever anything is beside it, rates only in parts.
    counted = Amount(D("21.93"), "GBP")
    same_money = Gain("GBP", D("1080"), D("860"), D("860"))
    kinds = [
        [p.kind for p in gain_view(gain, in_parts=in_parts, dividends=d, locale="en_GB").parts]
        for gain, in_parts, d in (
            (same_money, False, None),
            (ZZZE, True, None),
            (same_money, False, counted),
            (ZZZE, True, counted),
        )
    ]
    assert kinds == [[], ["price", "fx"], ["price", "dividends"], ["price", "fx", "dividends"]]


def test_a_gain_carries_the_marks_of_the_dividends_counted_in_it_and_its_cost_does_not() -> None:
    v = gain_view(
        ZZZE,
        in_parts=True,
        dividends=Amount(D("21.93"), "GBP", estimated=True, provisional=True),
        locale="en_GB",
    )
    assert v.marks.text == "estimated; a recent day's rate, not final"
    assert v.cost_marks.text == ""
    provisional = Gain("USD", D("10"), D("8"), D("9"), provisional=True)
    v = gain_view(provisional, in_parts=True, locale="en_GB")
    assert v.marks.text == v.cost_marks.text == "a recent day's rate, not final"


def test_a_loss_points_down_and_prints_its_size() -> None:
    c = change(D("-61"), "GBP", of=D("2650"), locale="en_GB")
    assert (c.direction, c.money.text, c.percent) == ("down", "£61.00", "2.3%")
    v = gain_view(Gain("GBP", D("2589"), D("2650"), D("2600")), in_parts=True, locale="en_GB")
    assert (v.total.direction, v.total.money.text, v.total.percent) == ("down", "£61.00", "2.3%")
    assert [(p.money.text, p.direction) for p in v.parts] == [
        ("-£11.00", "down"),
        ("-£50.00", "down"),
    ]


def test_an_amount_that_prints_as_nothing_is_flat_and_never_minus_zero() -> None:
    c = change(D("-0.004"), "GBP", of=D("100"), locale="en_GB")
    assert (c.direction, c.money.text) == ("flat", "£0.00")
    assert not c.money.amount.is_signed()
    m = money(D("-0.004"), "GBP", locale="en_GB")
    assert (m.text, m.amount.is_signed()) == ("£0.00", False)
    v = gain_view(Gain("GBP", D("100"), D("100"), D("100.004")), in_parts=True, locale="en_GB")
    assert [(p.money.text, p.direction) for p in v.parts] == [("£0.00", "flat"), ("£0.00", "flat")]


def test_a_cost_of_nothing_has_no_percentage() -> None:
    v = gain_view(Gain("GBP", D("120"), D("0"), D("0")), in_parts=False, locale="en_GB")
    assert (v.total.direction, v.total.money.text, v.total.percent) == ("up", "£120.00", None)
    assert change(D("5"), "GBP", locale="en_GB").percent is None
    assert change(D("5"), "GBP", of=D("0"), locale="en_GB").percent is None


def test_money_is_rounded_to_its_currency_and_keeps_what_was_printed() -> None:
    assert money(D("3280"), "GBP", locale="en_GB") == Money("£3,280.00", D("3280.00"), "GBP")
    assert money(D("-72.7125"), "GBP", locale="en_GB") == Money("-£72.71", D("-72.71"), "GBP")
    assert money(D("1234.5"), "EUR", locale="de_DE").text == "1.234,50\N{NO-BREAK SPACE}€"


def test_yen_have_no_decimals_and_a_price_below_one_keeps_its_digits() -> None:
    assert money(D("2845.4"), "JPY", locale="en_GB") == Money("JP¥2,845", D("2845"), "JPY")
    v = gain_view(
        Gain("JPY", D("260000.4"), D("200000.6"), D("230000")), in_parts=True, locale="en_GB"
    )
    assert (v.value.text, v.cost.text, v.total.money.text) == (
        "JP¥260,000",
        "JP¥200,001",
        "JP¥59,999",
    )
    assert [p.money.text for p in v.parts] == ["JP¥30,000", "JP¥29,999"]
    assert per_share(D("0.000012345678"), "USD", locale="en_GB")[0] == "US$0.0000123457"


# --- marks -------------------------------------------------------------------------------


def test_each_mark_is_worded_as_the_command_line_words_it() -> None:
    cases = ((False, False), (True, False), (False, True), (True, True))
    assert [marks(estimated=e, provisional=p).text for e, p in cases] == [
        "",
        "estimated",
        "a recent day's rate, not final",
        "estimated; a recent day's rate, not final",
    ]
    for estimated, provisional in cases:
        made = marks(estimated=estimated, provisional=provisional)
        assert (made.estimated, made.provisional) == (estimated, provisional)
        # The very words the command line puts in brackets after a figure.
        printed = cli_portfolio._marked("x", estimated=estimated, provisional=provisional)
        assert printed == (f"x ({made.text})" if made.text else "x")


# --- what was sold, and today ------------------------------------------------------------


def test_what_was_sold_prints_as_the_command_line_prints_it(data: DataLayer) -> None:
    realised = Realised("GBP", proceeds=D("500.004"), cost=D("450"), estimated=True)
    v = sold_view(realised, locale="en_GB")
    assert (v.total.direction, v.total.money.text, v.total.percent) == ("up", "£50.00", None)
    assert (v.dividends, v.marks.text) == (None, "estimated")
    assert cli_portfolio._sold_line(data, realised) == "From shares you sold: £50.00 (estimated)"

    lost = sold_view(Realised("GBP", D("400"), D("450")), locale="en_GB")
    assert (lost.total.direction, lost.total.money.text) == ("down", "£50.00")


def test_dividends_counted_in_what_was_sold_are_in_its_total_and_named(data: DataLayer) -> None:
    realised = Realised("GBP", proceeds=D("510.005"), cost=D("500"))
    dividends = Amount(D("5.005"), "GBP", provisional=True)
    v = sold_view(realised, dividends, locale="en_GB")
    assert v.total.money.text == "£15.01"
    assert v.dividends is not None and v.dividends.text == "£5.00"
    assert v.marks.text == "a recent day's rate, not final"
    line = cli_portfolio._sold_line(data, realised, dividends)
    assert "From shares you sold: £15.01" in line and "from dividends: £5.00" in line


def test_the_golden_days_change() -> None:
    assert day_view(DayChange("GBP", D("20.60"), D("3259.40"), False), locale="en_GB") == Change(
        "up", money(D("20.60"), "GBP", locale="en_GB"), "0.63%"
    )
    fell = day_view(DayChange("GBP", D("-5.60"), D("2380.00")), locale="en_GB")
    assert (fell.direction, fell.money.text, fell.percent) == ("down", "£5.60", "0.24%")
    assert day_view(DayChange("GBP", D("0"), D("0")), locale="en_GB").percent is None


# --- a price per share -------------------------------------------------------------------


def test_per_share_cost_is_cut_for_reading_and_kept_in_full() -> None:
    assert per_share(D("13.333333333333333333"), "USD", locale="en_GB") == (
        "US$13.3333",
        "US$13.333333333333333333",
    )
    assert per_share(D("20"), "GBP", locale="en_GB")[0] == "£20.00"
    assert per_share(D("0.000012345678"), "USD", locale="en_GB")[0] == "US$0.0000123457"
    # A count that was worked out carries thirty places: the full figure stops at eighteen.
    third = D("40") / D("3")
    assert per_share(third, "USD", locale="en_GB")[1] == "US$13.333333333333333333"
    # Yen have no decimals of their own, and still never fewer than four here.
    assert per_share(D("2845.123456"), "JPY", locale="en_GB")[0] == "JP¥2,845.1235"
    assert per_share(D("0"), "GBP", locale="en_GB") == ("£0.00", "£0.00")


def test_a_per_share_cost_of_a_pence_share_is_in_pence() -> None:
    assert per_share(D("0.7664"), "GBP", unit_scale=100, locale="en_GB")[0] == "76.64p"
    assert per_share(D("0.766412345678"), "GBP", unit_scale=100, locale="en_GB") == (
        "76.6412p",
        "76.6412345678p",
    )
    # A unit with no way of writing it is in the major unit, and not rounded to its cents.
    assert per_share(D("5.1234"), "CHF", unit_scale=100, locale="en_GB")[0] == "CHF5.1234"


def test_a_move_of_less_than_a_penny_is_not_rounded_away() -> None:
    # Pre-flight ruling 47: a difference in a price per share keeps every digit.
    c = price_change(D("0.004"), "GBP", 100, of=D("0.742"), locale="en_GB")
    assert (c.direction, c.money.text, c.percent) == ("up", "0.4p", "0.54%")
    assert c.money.amount == D("0.004")
    # Given to `change`, which is for totals, the same move would print as nothing.
    assert change(D("0.004"), "GBP", locale="en_GB").direction == "flat"


def test_a_move_of_a_fraction_of_a_cent_is_not_rounded_away() -> None:
    c = price_change(D("-0.0004"), "USD", 1, of=D("0.0123"), locale="en_GB")
    assert (c.direction, c.money.text, c.percent) == ("down", "US$0.0004", "3.25%")
    assert c.money == Money("US$0.0004", D("0.0004"), "USD")


def test_a_move_of_one_or_more_is_not_rounded_to_the_currency_either() -> None:
    # Pre-flight ruling 65: cut as a per-share cost is, never to the currency's decimals.
    yen = price_change(D("12.5"), "JPY", 1, of=D("2845"), locale="en_GB")
    assert (yen.direction, yen.money.text, yen.money.amount) == ("up", "JP¥12.5", D("12.5"))
    dollars = price_change(D("-1.2345"), "USD", 1, of=None, locale="en_GB")
    assert (dollars.direction, dollars.money.text) == ("down", "US$1.2345")
    # What a source's arithmetic left at the far end is cut off; the amount is kept whole.
    noisy = price_change(D("1.2300000000000002"), "USD", 1, of=None, locale="en_GB")
    assert (noisy.money.text, noisy.money.amount) == ("US$1.23", D("1.2300000000000002"))
    # A unit with no way of writing it is in the major unit, and cut the same way.
    assert price_change(D("5.12345"), "CHF", 100, of=None, locale="en_GB").money.text == (
        "CHF5.1234"
    )
    # In its market's unit a move is cut as a price is (ruling 82), and keeps no noise.
    assert price_change(D("1.23456"), "GBP", 100, of=None, locale="en_GB").money.text == ("123.46p")
    away = price_change(D("0.011333333333333333"), "GBP", 100, of=None, locale="en_GB")
    assert away.money.text == "1.13333p"


def test_a_price_that_did_not_move_is_flat_and_only_then() -> None:
    still = price_change(D("0.000"), "GBP", 100, of=D("0.742"), locale="en_GB")
    assert (still.direction, still.money.text, still.percent) == ("flat", "0p", "0%")
    assert not still.money.amount.is_signed()
    tiny = price_change(D("-0.000000000000000001"), "USD", 1, of=None, locale="en_GB")
    assert (tiny.direction, tiny.percent) == ("down", None)
    assert price_change(D("1"), "USD", 1, of=D("0"), locale="en_GB").percent is None


def test_a_quantity_is_written_as_the_command_line_writes_held() -> None:
    assert quantity(D("20"), locale="en_GB") == "20"
    assert quantity(D("1500.000000000000000000000000000000"), locale="en_GB") == "1,500"
    assert quantity(D("0.123456789012345678"), locale="en_GB") == "0.123456789012345678"
    assert quantity(D("2") / D("3"), locale="en_GB") == "0.666666666666666667"


# --- shares of a whole -------------------------------------------------------------------


def test_shares_add_up_to_a_hundred_as_printed() -> None:
    assert shares_of([D("1080"), D("1300"), D("900")], locale="en_GB") == (
        "32.9%",
        "39.6%",
        "27.5%",
    )


def test_the_missing_tenths_go_one_at_a_time_to_the_largest_remainders() -> None:
    # Seven equal shares are 14.2857...% each: 14.2 seven times is 99.4, so six get a tenth.
    assert shares_of([D("1")] * 7, locale="en_GB") == ("14.3%",) * 6 + ("14.2%",)
    # Equal remainders: the larger value first, then the one that came first.
    assert shares_of([D("1"), D("1"), D("1")], locale="en_GB") == ("33.4%", "33.3%", "33.3%")
    assert shares_of([D("5"), D("15")], locale="en_GB") == ("25%", "75%")
    assert shares_of([D("12.5")], locale="en_GB") == ("100%",)


def test_no_shares_are_made_of_nothing() -> None:
    assert shares_of([], locale="en_GB") == ()
    assert shares_of([D("0"), D("0")], locale="en_GB") == ()
    with pytest.raises(ValueError):
        shares_of([D("5"), D("-1")], locale="en_GB")


# --- the page and the command line -------------------------------------------------------

COUNTED = Amount(D("21.93"), "GBP", estimated=True)
CASES = [
    pytest.param(G, True, None, id="the golden total"),
    pytest.param(G_USD, True, None, id="the golden total in dollars"),
    pytest.param(Gain("GBP", D("2380"), D("1965"), D("1942.6")), True, None, id="Broker A"),
    pytest.param(Gain("GBP", D("900"), D("805"), D("754.6875")), True, None, id="Broker B"),
    pytest.param(Gain("GBP", D("2589"), D("2650"), D("2600")), True, None, id="a loss"),
    pytest.param(Gain("JPY", D("260000.4"), D("200000.6"), D("230000")), True, None, id="yen"),
    pytest.param(ZZZE, True, COUNTED, id="dividends counted"),
    pytest.param(
        Gain("GBP", D("1080"), D("860"), D("860")), False, COUNTED, id="dividends, one currency"
    ),
    pytest.param(Gain("GBP", D("100.006"), D("50.004"), D("50.004")), False, None, id="rounding"),
    pytest.param(Gain("GBP", D("115.01"), D("100"), D("105.005")), True, None, id="the cent"),
    pytest.param(Gain("GBP", D("120"), D("0"), D("0")), False, None, id="a cost of nothing"),
]


@pytest.mark.parametrize("gain, in_parts, dividends", CASES)
def test_the_page_and_the_command_line_print_the_same_figures(
    gain: Gain, in_parts: bool, dividends: Amount | None, data: DataLayer
) -> None:
    line = cli_portfolio._gain_line(data, gain, in_parts=in_parts, dividends=dividends)
    v = gain_view(gain, in_parts=in_parts, dividends=dividends, locale="en_GB")
    assert v.total.money.text in line and (v.total.percent is None or v.total.percent in line)
    assert all(p.money.text in line for p in v.parts)
    # Not only somewhere in the line: each figure where the command line has it.
    sign = "-" if v.total.direction == "down" else ""
    total = f"Since you bought: {sign}{v.total.money.text}"
    if v.total.percent is not None:
        total += f" ({'-' if gain.total + (dividends.value if dividends else 0) < 0 else ''}"
        total += f"{v.total.percent})"
    label = {
        "price": "from the share price",
        "fx": "from exchange rates",
        "dividends": "from dividends",
    }
    pieces = [total, *(f"{label[p.kind]}: {p.money.text}" for p in v.parts)]
    assert line == cli_portfolio._marked(
        "  ".join(pieces), estimated=v.marks.estimated, provisional=v.marks.provisional
    )


# --- what is left out --------------------------------------------------------------------


def test_a_left_out_holding_with_a_value_says_what_it_is_worth() -> None:
    holding = _holding(
        problems=("no_rate",),
        missing_rates=(MissingRate("EUR", "USD", date(2024, 1, 10), "none"),),
        value=Amount(D("1500.004"), "USD"),
    )
    assert left_out(holding, "XETR:ZZZE", "Broker A", locale="en_GB") == (
        "XETR:ZZZE in Broker A is left out of the gain since you bought. "
        "No source had a rate from EUR to USD for 10 Jan 2024 when asked. "
        "It is worth US$1,500.00 at today's price, which is not in the total."
    )


def test_a_left_out_holding_says_which_totals_and_every_reason() -> None:
    quote = Quote(
        instrument_id=7,
        price=D("60"),
        currency="USD",
        prev_close=None,
        as_of=datetime(2026, 1, 2, 15, 0, tzinfo=UTC),
        market_state=None,
        source="fake",
    )
    mismatch = _holding(problems=("currency_mismatch",), quote=quote)
    assert left_out(mismatch, "XETR:ZZZE", "Broker A", locale="en_GB") == (
        "XETR:ZZZE in Broker A is left out of the gain since you bought. "
        "Its price came in USD and not in EUR, so it is not used."
    )
    sold = _holding(
        quantity=D("0"),
        sold=True,
        problems=("rate_later",),
        missing_rates=(MissingRate("EUR", "GBP", None, "later"),),
    )
    assert left_out(sold, "XETR:ZZZE", "Broker A", locale="en_GB") == (
        "XETR:ZZZE in Broker A is left out of the gain from shares you sold. "
        "The current rate from EUR to GBP could not be asked for just now. Try again later."
    )
    no_price = _holding(sold=True, problems=("no_price",))
    assert left_out(no_price, "XETR:ZZZE", "Broker A", locale="en_GB") == (
        "XETR:ZZZE in Broker A is left out of both totals. No price could be had for it just now."
    )


def test_a_left_out_sentence_names_no_command(data: DataLayer) -> None:
    holding = _holding(problems=("oversold",))
    sentence = left_out(holding, "XETR:ZZZE", "Broker A", locale="en_GB")
    assert sentence == (
        "XETR:ZZZE in Broker A is left out of both totals. "
        "A sell of it is for more than was held at the time: check its trades, "
        "and whether a split of it is missing."
    )
    assert "`" not in sentence and "stocker " not in sentence
    # The command line's own sentence, less its hint.
    names = cli_portfolio._Names({1: "Broker A"}, {7: ("XETR:ZZZE", "", "UTC")})
    printed = cli_portfolio._left_out_line(data, holding, names)
    assert printed.replace(" with `stocker trade list`", "") == sentence


@pytest.mark.parametrize(
    "rate",
    [
        MissingRate("EUR", "USD", None, "none"),
        MissingRate("EUR", "USD", None, "later"),
        MissingRate("EUR", "USD", date(2024, 1, 10), "none"),
        MissingRate("EUR", "USD", date(2024, 1, 10), "later"),
    ],
)
def test_a_missing_rate_is_worded_as_the_command_line_words_it(
    rate: MissingRate, data: DataLayer
) -> None:
    assert missing_rate(rate, locale="en_GB") == cli_portfolio._missing_rate(data, rate)
