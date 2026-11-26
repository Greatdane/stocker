"""The alert form's own arithmetic and checks: the suggestions, the question asked of a
price that looks typed in pence, and what is read from what was typed.

Every symbol and price is made up.
"""

from decimal import Decimal as D

import pytest

from stocker.db.models import AlertDirection
from stocker.services import alerts
from stocker.services.alerts import MAX_NOTE_LENGTH, AlertError, NewAlert
from stocker.services.user_settings import AlertDefaults
from stocker.web import alert_form
from stocker.web.alert_form import (
    AlertTyped,
    Refused,
    beside,
    no_cost_to_follow,
    pence_question,
    read,
    suggested,
    suggestions,
)

DEFAULTS = AlertDefaults()
MINUS = "\N{MINUS SIGN}"
PERCENT_TO_1000 = "Enter a percentage above 0, up to 1,000."
PERCENT_BELOW_100 = "Enter a percentage above 0 and below 100."


# --- the suggestions -----------------------------------------------------------------------


def test_the_suggestions_for_a_rise() -> None:
    # G21: 69.36 x 1.05 = 72.828, x 1.10 = 76.296, x 1.20 = 83.232; the cost, 50 x 1.20.
    got = suggestions(
        "rises_to", D("69.36"), D("50"), D("48.10"), D("81.20"), "EUR", 1, locale="en_GB"
    )
    assert [(s.text, D(s.value)) for s in got] == [
        ("+5%", D("72.83")),
        ("+10%", D("76.30")),
        ("+20%", D("83.23")),
        ("20% above your cost", D("60.00")),
        ("52-week high", D("81.20")),
    ]
    assert [s.follow_pct for s in got] == [None, None, None, "20", None]


def test_the_suggestions_for_a_fall_mirror_them() -> None:
    # G21: 69.36 x 0.95 = 65.892, x 0.90 = 62.424, x 0.80 = 55.488; the cost, 50 x 0.80.
    got = suggestions(
        "falls_to", D("69.36"), D("50"), D("48.10"), D("81.20"), "EUR", 1, locale="en_GB"
    )
    assert [(s.text, D(s.value)) for s in got] == [
        (f"{MINUS}5%", D("65.89")),
        (f"{MINUS}10%", D("62.42")),
        (f"{MINUS}20%", D("55.49")),
        ("20% below your cost", D("40.00")),
        ("52-week low", D("48.10")),
    ]
    assert [s.follow_pct for s in got] == [None, None, None, "20", None]


def test_nothing_held_and_nothing_stored_leave_those_two_out() -> None:
    rises = suggestions("rises_to", D("69.36"), None, None, None, "EUR", 1, locale="en_GB")
    falls = suggestions("falls_to", D("69.36"), None, None, None, "EUR", 1, locale="en_GB")

    assert [s.text for s in rises] == ["+5%", "+10%", "+20%"]
    assert [s.text for s in falls] == [f"{MINUS}5%", f"{MINUS}10%", f"{MINUS}20%"]


def test_with_no_price_only_the_cost_and_the_year_are_suggested() -> None:
    got = suggestions("rises_to", None, D("50"), D("48.10"), D("81.20"), "EUR", 1, locale="en_GB")

    assert [s.text for s in got] == ["20% above your cost", "52-week high"]


def test_a_day_move_has_no_suggestions() -> None:
    assert suggestions("moves", D("69.36"), D("50"), D("48"), D("81"), "EUR", 1, locale="en") == ()


def test_a_price_or_a_cost_of_nothing_suggests_nothing() -> None:
    got = suggestions("falls_to", D("0"), D("0"), D("0"), D("0"), "EUR", 1, locale="en_GB")

    assert got == ()


def test_each_suggestion_shows_its_price_as_the_pages_write_one() -> None:
    euros = suggestions("rises_to", D("69.36"), None, None, None, "EUR", 1, locale="en_GB")
    # 0.742 x 1.05 = 0.7791, x 1.10 = 0.8162, x 1.20 = 0.8904: a pence share reads in pence.
    pence = suggestions("rises_to", D("0.742"), None, None, None, "GBP", 100, locale="en_GB")

    assert [s.price for s in euros] == ["€72.83", "€76.30", "€83.23"]
    assert [(s.value, s.price) for s in pence] == [
        ("0.7791", "77.91p"),
        ("0.8162", "81.62p"),
        ("0.8904", "89.04p"),
    ]


def test_a_value_is_written_as_the_locale_types_it() -> None:
    got = suggestions("rises_to", D("1234.50"), None, None, None, "EUR", 1, locale="de_DE")

    # 1234.50 x 1.05 = 1296.225, half up; x 1.10 = 1357.95.
    assert [s.value for s in got][:2] == ["1296,23", "1357,95"]
    assert got[0].text == "+5\N{NO-BREAK SPACE}%"


def test_a_price_below_one_keeps_six_digits() -> None:
    assert suggested(D("0.742"), 5, "GBP") == D("0.7791")  # 0.742 x 1.05
    # 0.00012345678 x 1.05 = 0.000129629619: six digits that say something.
    assert suggested(D("0.00012345678"), 5, "USD") == D("0.000129630")


def test_a_suggestion_of_one_or_more_is_rounded_half_up_to_the_currencys_decimals() -> None:
    assert suggested(D("69.36"), 5, "EUR") == D("72.83")
    assert suggested(D("69.36"), -20, "EUR") == D("55.49")
    # 2.10 x 1.05 = 2.205: half goes up, where half to even would give 2.20.
    assert suggested(D("2.10"), 5, "EUR") == D("2.21")
    # 2,845.5 yen x 1.10 = 3,130.05: yen has no decimals.
    assert suggested(D("2845.5"), 10, "JPY") == D("3130")
    # 0.99 x 1.05 = 1.0395: it is what is suggested that is 1 or more.
    assert suggested(D("0.99"), 5, "EUR") == D("1.04")


# --- the question of a price in pence ------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "asked"),
    # G18, G19: 160 >= 74.2; 1.6 < 74.2; 74.2 >= 74.2; 74 < 74.2.
    [("80", True), ("0.80", False), ("37.1", True), ("37", False)],
)
def test_a_target_that_looks_typed_in_pence_is_asked_about(typed: str, asked: bool) -> None:
    question = pence_question(D(typed), D("0.742"), "GBP", 100, locale="en_GB")

    assert (question is not None) == asked


def test_the_question_names_both_prices() -> None:
    q = pence_question(D("80"), D("0.742"), "GBP", 100, locale="en_GB")

    assert q is not None
    assert q.sentence == (
        "£80.00 a share is far above its latest price of £0.742. Did you mean £0.80?"
    )
    assert q.meant == "0.8"
    assert (q.use, q.keep) == ("Use £0.80", "Keep £80.00")
    assert q.asked == ""


def test_a_share_not_quoted_in_pence_is_never_asked() -> None:
    assert pence_question(D("8000"), D("0.742"), "GBP", 1, locale="en_GB") is None


def test_with_no_latest_price_nothing_is_asked() -> None:
    assert pence_question(D("80"), None, "GBP", 100, locale="en_GB") is None
    assert pence_question(D("80"), D("0"), "GBP", 100, locale="en_GB") is None


def test_a_price_whose_hundredth_could_not_be_stored_is_not_asked_about() -> None:
    typed = D("80.00000000000000001")  # 17 places: a hundredth of it has 19.

    assert pence_question(typed, D("0.742"), "GBP", 100, locale="en_GB") is None


# --- what was typed, read ------------------------------------------------------------------


def refusals(typed: AlertTyped, locale: str = "en_GB") -> dict[str, str]:
    with pytest.raises(Refused) as refused:
        read(typed, DEFAULTS, locale=locale)
    return dict(refused.value.errors)


def test_a_typed_price_is_read_as_a_price_target() -> None:
    got = read(
        AlertTyped(direction="rises_to", price="76", note="  sell half  "),
        DEFAULTS,
        locale="en_GB",
    )

    assert (got.kind, got.direction, got.threshold) == ("price", "rises_to", D("76"))
    assert (got.follow_pct, got.portfolio_id) == (None, None)
    assert (got.after_fire, got.rearm_margin_pct, got.cooldown_minutes) == ("spend", D(2), 60)
    assert got.note == "sell half"
    assert got.new(7) == NewAlert(
        instrument_id=7, kind="price", direction="rises_to", threshold=D("76"), note="sell half"
    )


def test_a_price_is_read_as_the_locale_types_it_and_never_rounded() -> None:
    got = read(AlertTyped(direction="falls_to", price="13,333333"), DEFAULTS, locale="de_DE")

    assert got.threshold == D("13.333333")


def test_a_days_move_is_read_as_a_percentage() -> None:
    got = read(
        AlertTyped(direction="moves", percent="5", price="76", follow="on", follow_pct="20"),
        DEFAULTS,
        locale="en_GB",
    )

    # What the other directions' fields hold is not read.
    assert (got.kind, got.direction, got.threshold) == ("pct_day", "moves", D("5"))
    assert (got.follow_pct, got.portfolio_id) == (None, None)


def test_a_followed_cost_is_read_without_a_target() -> None:
    got = read(
        AlertTyped(direction="rises_to", price="60", follow="on", follow_pct="20", portfolio="3"),
        DEFAULTS,
        locale="en_GB",
    )

    # The price shown is not read: the target is worked out from the cost (G15: 60).
    assert (got.kind, got.threshold, got.follow_pct, got.portfolio_id) == (
        "pct_cost",
        None,
        D("20"),
        3,
    )
    assert got.new(7, D("60")) == NewAlert(
        instrument_id=7,
        kind="pct_cost",
        direction="rises_to",
        threshold=D("60"),
        follow_pct=D("20"),
        portfolio_id=3,
    )


def test_all_portfolios_is_no_portfolio_and_one_is_read_only_when_following() -> None:
    every = read(
        AlertTyped(direction="falls_to", follow="on", follow_pct="10"), DEFAULTS, locale="en_GB"
    )
    typed_price = read(
        AlertTyped(direction="falls_to", price="54", portfolio="3"), DEFAULTS, locale="en_GB"
    )

    assert every.portfolio_id is None
    assert (typed_price.kind, typed_price.portfolio_id) == ("price", None)


def test_a_target_worked_out_is_needed_for_a_followed_cost_and_for_nothing_else() -> None:
    followed = read(
        AlertTyped(direction="rises_to", follow="on", follow_pct="20"), DEFAULTS, locale="en_GB"
    )
    typed_price = read(AlertTyped(direction="rises_to", price="76"), DEFAULTS, locale="en_GB")

    with pytest.raises(ValueError, match="target"):
        followed.new(7)
    with pytest.raises(ValueError, match="target"):
        typed_price.new(7, D("60"))


def test_what_happens_after_it_fires_is_read() -> None:
    got = read(
        AlertTyped(
            direction="rises_to", price="400", after_fire="keep", margin="2.5", cooldown="90"
        ),
        DEFAULTS,
        locale="en_GB",
    )

    assert (got.after_fire, got.rearm_margin_pct, got.cooldown_minutes) == ("keep", D("2.5"), 90)


def test_what_is_left_empty_after_it_fires_is_as_the_defaults_have_it() -> None:
    got = read(
        AlertTyped(direction="rises_to", price="400"),
        AlertDefaults("keep", D(3), 30),
        locale="en_GB",
    )

    assert (got.after_fire, got.rearm_margin_pct, got.cooldown_minutes) == ("keep", D(3), 30)


@pytest.mark.parametrize("direction", ["", "up", "RISES_TO"])
def test_a_direction_that_is_none_of_the_three_is_refused(direction: str) -> None:
    assert refusals(AlertTyped(direction=direction, price="76")) == {
        "direction": "Choose Rises to, Falls to or Moves in a day."
    }


@pytest.mark.parametrize("price", ["", "abc", "0", "-5", "1e3"])
def test_a_price_that_cannot_be_read_is_refused_beside_it(price: str) -> None:
    assert refusals(AlertTyped(direction="rises_to", price=price)) == {
        "price": "Enter a price above zero, like 76.50."
    }


@pytest.mark.parametrize("percent", ["", "abc", "0", "-5", "1000.01", "1001"])
def test_a_days_move_is_above_nothing_and_a_thousand_percent_at_most(percent: str) -> None:
    assert refusals(AlertTyped(direction="moves", percent=percent)) == {"percent": PERCENT_TO_1000}


def test_a_days_move_of_a_thousand_percent_is_read() -> None:
    got = read(AlertTyped(direction="moves", percent="1,000"), DEFAULTS, locale="en_GB")

    assert got.threshold == D("1000")


@pytest.mark.parametrize("percent", ["", "abc", "0", "-20", "1000.5"])
def test_a_followed_rise_is_above_nothing_and_a_thousand_percent_at_most(percent: str) -> None:
    typed = AlertTyped(direction="rises_to", follow="on", follow_pct=percent)

    assert refusals(typed) == {"follow_pct": PERCENT_TO_1000}


@pytest.mark.parametrize("percent", ["", "abc", "0", "-20", "100", "250"])
def test_a_followed_fall_is_above_nothing_and_below_a_hundred_percent(percent: str) -> None:
    typed = AlertTyped(direction="falls_to", follow="on", follow_pct=percent)

    assert refusals(typed) == {"follow_pct": PERCENT_BELOW_100}


def test_the_ends_of_what_a_followed_cost_can_be_are_read() -> None:
    rise = read(
        AlertTyped(direction="rises_to", follow="on", follow_pct="1000"), DEFAULTS, locale="en_GB"
    )
    fall = read(
        AlertTyped(direction="falls_to", follow="on", follow_pct="99.99"), DEFAULTS, locale="en_GB"
    )

    assert (rise.follow_pct, fall.follow_pct) == (D("1000"), D("99.99"))


@pytest.mark.parametrize("portfolio", ["abc", "-1", "1.5", "0"])
def test_a_portfolio_that_is_no_portfolio_is_refused(portfolio: str) -> None:
    typed = AlertTyped(direction="rises_to", follow="on", follow_pct="20", portfolio=portfolio)

    assert refusals(typed) == {"portfolio": "That portfolio is no longer there."}


@pytest.mark.parametrize("digits", ["9" * 10, "9" * 5000])
def test_a_whole_number_longer_than_any_is_refused_and_never_read(digits: str) -> None:
    """Python reads no number of 5000 digits: it would be a ValueError and no sentence."""
    typed = AlertTyped(
        direction="rises_to", follow="on", follow_pct="20", portfolio=digits, cooldown=digits
    )

    assert refusals(typed) == {
        "portfolio": "That portfolio is no longer there.",
        "cooldown": "Enter a whole number of minutes, like 60.",
    }


def test_the_ends_of_a_followed_cost_are_the_writers() -> None:
    """One rule: the form reads the numbers the writer refuses by."""
    assert (D(1000), D(100)) == (alerts.MAX_FOLLOW_RISE_PCT, alerts.FOLLOW_FALL_BELOW_PCT)
    assert alert_form.MAX_FOLLOW_RISE_PCT is alerts.MAX_FOLLOW_RISE_PCT
    assert alert_form.FOLLOW_FALL_BELOW_PCT is alerts.FOLLOW_FALL_BELOW_PCT


def test_a_note_too_long_is_refused_and_one_just_long_enough_is_not() -> None:
    longest = "n" * MAX_NOTE_LENGTH
    kept = read(
        AlertTyped(direction="rises_to", price="76", note=f"  {longest}  "),
        DEFAULTS,
        locale="en_GB",
    )

    assert kept.note == longest
    assert refusals(AlertTyped(direction="rises_to", price="76", note=longest + "n")) == {
        "note": "Keep the note to 200 characters or fewer."
    }


def test_what_cannot_be_read_after_it_fires_is_refused_beside_its_field() -> None:
    typed = AlertTyped(
        direction="rises_to", price="76", after_fire="often", margin="lots", cooldown="1.5"
    )

    assert refusals(typed) == {
        "after_fire": "Choose Stop after it fires once or Keep alerting.",
        "margin": "Enter an amount, like 21.93.",
        "cooldown": "Enter a whole number of minutes, like 60.",
    }


def test_every_refusal_is_said_at_once_each_beside_its_field() -> None:
    typed = AlertTyped(direction="falls_to", price="", note="n" * 201, margin="x")

    assert set(refusals(typed)) == {"price", "note", "margin"}


def test_a_refusal_is_in_no_way_a_number_out_of_range_that_the_writer_refuses() -> None:
    # The writer's own bounds stay the writer's: 51 percent and a fortnight are read.
    got = read(
        AlertTyped(direction="rises_to", price="76", margin="51", cooldown="20160"),
        DEFAULTS,
        locale="en_GB",
    )

    assert (got.rearm_margin_pct, got.cooldown_minutes) == (D("51"), 20160)


# --- where the writer's refusal stands, and the cost there is not ---------------------------


@pytest.mark.parametrize(
    ("field", "direction", "following", "expected"),
    [
        ("threshold", "rises_to", False, "price"),
        ("threshold", "moves", False, "percent"),
        ("threshold", "falls_to", True, "follow"),
        ("follow_pct", "rises_to", True, "follow_pct"),
        ("rearm_margin_pct", "rises_to", False, "margin"),
        ("cooldown_minutes", "rises_to", False, "cooldown"),
        ("portfolio_id", "rises_to", True, "portfolio"),
        ("follow", "rises_to", True, "follow"),
        ("direction", "rises_to", False, "direction"),
        ("note", "rises_to", False, "note"),
    ],
)
def test_the_writers_refusal_stands_beside_the_field_that_was_typed(
    field: str, direction: AlertDirection, following: bool, expected: str
) -> None:
    follow = "on" if following else ""
    typed = AlertTyped(direction=direction, follow=follow)

    assert beside(AlertError(field, "No."), typed) == expected


def test_no_cost_to_follow_says_which_of_the_two_it_is() -> None:
    assert no_cost_to_follow("VOW3", held=False) == (
        "Nothing is held of VOW3, so there is no cost to follow."
    )
    assert no_cost_to_follow("VOW3", held=True) == (
        "The cost of VOW3 cannot be worked out just now, so there is no cost to follow."
    )
