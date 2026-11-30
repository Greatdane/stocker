from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from jinja2 import FileSystemLoader
from markupsafe import Markup

from stocker.config import Settings
from stocker.domain.minor_units import MINOR_UNITS
from stocker.i18n import (
    QUOTED_PATTERNS,
    AmountError,
    DayError,
    PriceError,
    _,
    currency_places,
    format_compact,
    format_compact_money,
    format_countdown,
    format_date,
    format_day,
    format_money,
    format_money_in_full,
    format_month,
    format_number,
    format_percent,
    format_price,
    format_quoted,
    format_time,
    format_typed,
    format_weekday,
    format_weekday_and_day,
    format_when,
    format_zone,
    make_jinja_env,
    ngettext,
    parse_amount,
    parse_day,
    parse_price,
)

NBSP = "\N{NO-BREAK SPACE}"
NARROW_NBSP = "\N{NARROW NO-BREAK SPACE}"


def test_money_follows_locale() -> None:
    assert format_money(Decimal("69.36"), "EUR", "en_GB") == "€69.36"
    assert format_money(Decimal("69.36"), "EUR", "de_DE") == f"69,36{NBSP}€"
    assert format_money(Decimal("2845"), "JPY", "en_GB") == "JP¥2,845"


def test_compact_money() -> None:
    assert [
        format_compact_money(Decimal(v), c, "en_GB")
        for v, c in (
            ("38190000000", "EUR"),
            ("34371000000", "GBP"),
            ("20000000000", "GBP"),
            ("950000", "GBP"),
        )
    ] == ["€38.19B", "£34.37B", "£20B", "£950K"]


def test_compact_money_follows_the_locale_and_keeps_the_sign() -> None:
    assert format_compact_money(Decimal("38190000000"), "EUR", "de_DE") == (
        f"38,19{NBSP}Mrd.{NBSP}€"
    )
    assert format_compact_money(Decimal("38190000000"), "EUR", "ja_JP") == "€381.9億"
    assert format_compact_money(Decimal("-38190000000"), "EUR", "en_GB") == "-€38.19B"
    assert format_compact_money(Decimal("1234500000000"), "USD", "en_US") == "$1.23T"


def test_compact_money_too_small_to_shorten_is_written_as_money_is() -> None:
    assert format_compact_money(Decimal("999.999"), "GBP", "en_GB") == "£1,000.00"
    assert format_compact_money(Decimal("12.346"), "GBP", "en_GB") == "£12.35"
    assert format_compact_money(Decimal("0"), "GBP", "en_GB") == "£0.00"
    assert format_compact_money(Decimal("845"), "JPY", "en_GB") == "JP¥845"


def test_compact_money_never_writes_a_thousand_of_a_unit() -> None:
    # Rounded to two places these reach the next unit, and are written in it.
    assert [
        format_compact_money(Decimal(v), "GBP", "en_GB")
        for v in ("999994", "999995", "999999", "999999999", "999995000000", "-999999")
    ] == ["£999.99K", "£1M", "£1M", "£1B", "£1T", "-£1M"]
    # Japanese counts in ten-thousands: a thousand of those is how it is said.
    assert format_compact_money(Decimal("10000000"), "EUR", "ja_JP") == "€1000万"
    assert format_compact_money(Decimal("99999999"), "EUR", "ja_JP") == "€1億"


def test_compact_money_with_no_short_form_for_its_size_is_written_as_money_is() -> None:
    # German has no short form for thousands of a currency.
    assert format_compact_money(Decimal("950000"), "EUR", "de_DE") == f"950.000,00{NBSP}€"
    assert format_compact_money(Decimal("999999"), "EUR", "de_DE") == f"999.999,00{NBSP}€"
    assert format_compact_money(Decimal("999999999"), "EUR", "de_DE") == f"1{NBSP}Mrd.{NBSP}€"


def test_a_compact_count() -> None:
    assert [format_compact(v, "en_GB") for v in (1_240_000, 1_000, 950_500, 0, 845, 999_999)] == [
        "1.24M",
        "1K",
        "950.5K",
        "0",
        "845",
        "1M",
    ]
    assert format_compact(12_345_678, "de_DE") == f"12,35{NBSP}Mio."
    assert format_compact(123_456, "de_DE") == "123.456"


def test_compact_money_is_exact_arithmetic_and_refuses_what_is_not_a_number() -> None:
    # Eighteen places and a figure no float holds: neither is turned into one on the way.
    assert format_compact_money(Decimal("38190000000.000000000000000001"), "EUR", "en_GB") == (
        "€38.19B"
    )
    assert format_compact_money(Decimal("9007199254740993"), "USD", "en_US") == "$9007.2T"
    for odd in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(ValueError):
            format_compact_money(Decimal(odd), "EUR", "en_GB")


def test_a_currency_has_its_own_number_of_decimals() -> None:
    assert [currency_places(code) for code in ("GBP", "JPY", "KWD")] == [2, 0, 3]


def test_money_shows_the_standard_decimals_of_the_currency() -> None:
    assert format_money(Decimal("5"), "USD", "en_US") == "$5.00"
    assert format_money(Decimal("0.5"), "USD", "en_US") == "$0.50"
    assert format_money(Decimal("1234.5"), "GBP", "en_GB") == "£1,234.50"
    assert format_money(Decimal("1.2345"), "USD", "en_US") == "$1.23"
    assert format_money(Decimal("2845.4"), "JPY", "en_GB") == "JP¥2,845"


def test_money_keeps_small_crypto_prices() -> None:
    assert format_money(Decimal("0.00000433"), "USD", "en_US") == "$0.00000433"
    assert format_money(Decimal("0.00000433"), "USD", "en_GB") == "US$0.00000433"
    assert format_money(Decimal("-0.00000433"), "USD", "en_US") == "-$0.00000433"


def test_money_in_full_keeps_every_decimal_typed() -> None:
    assert format_money_in_full(Decimal("123.4567"), "USD", "en_US") == "$123.4567"
    assert format_money_in_full(Decimal("1234.5"), "GBP", "en_GB") == "£1,234.50"
    assert format_money_in_full(Decimal("200"), "EUR", "en_GB") == "€200.00"
    assert format_money_in_full(Decimal("200.00000"), "EUR", "en_GB") == "€200.00"
    assert format_money_in_full(Decimal("2845.5"), "JPY", "en_GB") == "JP¥2,845.5"
    assert format_money_in_full(Decimal("2845"), "JPY", "en_GB") == "JP¥2,845"
    assert format_money_in_full(Decimal("-0.00000433"), "USD", "en_US") == "-$0.00000433"
    assert format_money_in_full(Decimal("1234.5678"), "EUR", "de_DE") == f"1.234,5678{NBSP}€"
    eighteen = Decimal("123456789012345678.123456789012345678")
    assert (
        format_money_in_full(eighteen, "USD", "en_US")
        == "$123,456,789,012,345,678.123456789012345678"
    )
    with pytest.raises(ValueError):
        format_money_in_full(Decimal("NaN"), "USD", "en_US")


def test_number_drops_trailing_zeros_beyond_two_places() -> None:
    assert format_number(Decimal("1234.5"), "en_GB") == "1,234.5"
    assert format_number(Decimal("76.50"), "en_GB") == "76.50"
    assert format_number(Decimal("76.5000"), "en_GB") == "76.50"
    assert format_number(Decimal("10"), "en_GB") == "10"
    assert format_number(Decimal("0.00000433"), "en_GB") == "0.00000433"
    assert format_number(Decimal("1234.5"), "de_DE") == "1.234,5"


def test_number_rounds_to_max_places() -> None:
    assert format_number(Decimal("0.123456789"), "en_GB") == "0.12345679"
    assert format_number(Decimal("1.23456"), "en_GB", max_places=2) == "1.23"
    assert format_number(Decimal("1.50"), "en_GB", max_places=0) == "2"


def test_percent() -> None:
    assert format_percent(Decimal("9.6"), "en_GB") == "9.6%"
    assert format_percent(Decimal("9.60"), "en_GB") == "9.6%"
    assert format_percent(Decimal("10"), "en_GB") == "10%"
    assert format_percent(Decimal("-3.456"), "en_GB") == "-3.46%"
    assert format_percent(Decimal("9.6"), "de_DE") == f"9,6{NBSP}%"


def test_when_follows_locale_and_timezone() -> None:
    moment = datetime(2026, 11, 13, 14, 5, tzinfo=UTC)
    assert format_when(moment, "en_GB", "UTC") == "13 Nov 2026, 14:05 UTC"
    assert format_when(moment, "en_GB", "Europe/Berlin") == "13 Nov 2026, 15:05 CET"
    assert format_when(moment, "en_US", "UTC") == f"Nov 13, 2026, 2:05{NARROW_NBSP}PM UTC"
    assert format_when(moment, "de_DE", "UTC") == "13.11.2026, 14:05 UTC"


def test_date_follows_locale() -> None:
    assert format_date(date(2026, 11, 7), "en_GB") == "7 Nov 2026"
    assert format_date(date(2026, 11, 7), "en_US") == "Nov 7, 2026"
    assert format_date(date(2026, 11, 7), "de_DE") == "07.11.2026"


def test_when_always_names_the_zone_and_never_shows_seconds() -> None:
    moment = datetime(2026, 11, 13, 14, 5, 59, tzinfo=UTC)
    assert format_when(moment, "en_GB", "America/New_York") == (
        "13 Nov 2026, 09:05 Eastern Standard Time"
    )
    assert format_when(moment, "de_DE", "America/New_York") == "13.11.2026, 09:05 -0500"
    # The date is the one in the zone asked for, not the one in UTC.
    late = datetime(2026, 11, 13, 23, 30, tzinfo=UTC)
    assert format_when(late, "en_GB", "Europe/Berlin") == "14 Nov 2026, 00:30 CET"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("76", "76"),
        ("76.50", "76.50"),
        ("€76", "76"),
        (" 1,234.5 ", "1234.5"),
        ("$0.00000433", "0.00000433"),
    ],
)
def test_parse_price_accepts(text: str, expected: str) -> None:
    assert parse_price(text, "en_GB") == Decimal(expected)


@pytest.mark.parametrize("text", ["", "abc", "76,50", "0", "-5", "1e3", "NaN"])
def test_parse_price_refuses(text: str) -> None:
    with pytest.raises(PriceError):
        parse_price(text, "en_GB")


@pytest.mark.parametrize("text", ["Infinity", "0.00", "€", "1E3", "7 6"])
def test_parse_price_refuses_other_non_prices(text: str) -> None:
    with pytest.raises(PriceError):
        parse_price(text, "en_GB")


@pytest.mark.parametrize(
    "text",
    [
        "1" + "0" * 12,  # 13 integer digits
        "9" * 35,
        "0." + "0" * 18 + "1",  # 19 decimal places
        "76." + "5" * 19,
        "1," + "000," * 4 + "000",
    ],
)
def test_parse_price_refuses_a_number_too_long_to_be_a_price(text: str) -> None:
    with pytest.raises(PriceError) as caught:
        parse_price(text, "en_GB")
    assert caught.value.message == "Enter a price above zero, like 76.50."


def test_parse_price_accepts_the_longest_prices() -> None:
    assert parse_price("9" * 12, "en_GB") == Decimal("9" * 12)
    assert parse_price("0." + "0" * 17 + "1", "en_GB") == Decimal("1E-18")
    assert parse_price("9" * 12 + "." + "9" * 18, "en_GB") == Decimal("9" * 12 + "." + "9" * 18)


HUGE = [
    Decimal("9" * 35),
    Decimal("-" + "9" * 60 + ".5"),
    Decimal("1E+40"),
    Decimal("1." + "3" * 40),
    Decimal("1E-40"),
    Decimal("0E-50"),
]


@pytest.mark.parametrize("value", HUGE)
def test_formatting_never_fails_on_a_finite_number(value: Decimal) -> None:
    for locale in ("en_GB", "de_DE"):
        assert format_money(value, "EUR", locale)
        assert format_number(value, locale)
        assert format_percent(value, locale)


def test_formatting_a_huge_number_keeps_its_digits() -> None:
    assert (
        format_money(Decimal("9" * 35), "EUR", "en_GB")
        == "€" + ",".join(["99"] + ["999"] * 11) + ".00"
    )
    assert format_number(Decimal("1E+30"), "en_GB") == "1" + ",000" * 10
    assert format_percent(Decimal("1E+30"), "en_GB") == "1" + ",000" * 10 + "%"


@pytest.mark.parametrize("value", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")])
def test_formatting_refuses_a_number_that_is_not_finite(value: Decimal) -> None:
    for format_it in (
        lambda: format_money(value, "EUR", "en_GB"),
        lambda: format_number(value, "en_GB"),
        lambda: format_percent(value, "en_GB"),
    ):
        with pytest.raises(ValueError, match="finite"):
            format_it()


def test_parse_price_follows_locale() -> None:
    assert parse_price("76,50 €", "de_DE") == Decimal("76.50")
    assert parse_price("1.234,5", "de_DE") == Decimal("1234.5")


def test_price_error_carries_a_message_for_the_user() -> None:
    with pytest.raises(PriceError) as caught:
        parse_price("abc", "en_GB")
    assert caught.value.message == "Enter a price above zero, like 76.50."
    assert str(caught.value) == caught.value.message


def test_python_strings_are_translatable() -> None:
    assert _("Save alert") == "Save alert"


def test_template_strings_are_translatable() -> None:
    env = make_jinja_env(Settings())
    assert env.from_string("{{ _('Save alert') }}").render() == "Save alert"
    assert env.from_string("{% trans %}Save alert{% endtrans %}").render() == "Save alert"


def test_template_placeholders_are_named_and_escaped() -> None:
    env = make_jinja_env(Settings())
    template = env.from_string("{{ _('Alert for %(name)s', name=name) }}")
    assert template.render(name="<b>") == "Alert for &lt;b&gt;"


def test_templates_escape_by_default() -> None:
    env = make_jinja_env(Settings())
    assert env.from_string("{{ value }}").render(value="<b>") == "&lt;b&gt;"
    assert env.from_string("{{ value }}").render(value=Markup("<b>")) == "<b>"


def test_template_filters_use_the_configured_locale() -> None:
    env = make_jinja_env(Settings(locale="de_DE"))
    moment = datetime(2026, 11, 13, 14, 5, tzinfo=UTC)
    # No filter writes money: a view writes it (``web.figures``), a price per share in full.
    assert "money" not in env.filters
    assert env.from_string("{{ value | number }}").render(value=Decimal("1234.5")) == "1.234,5"
    assert env.from_string("{{ value | percent }}").render(value=Decimal("9.6")) == f"9,6{NBSP}%"
    assert (
        env.from_string("{{ moment | when('Europe/Berlin') }}").render(moment=moment)
        == "13.11.2026, 15:05 MEZ"
    )


def test_templates_load_from_the_package() -> None:
    env = make_jinja_env(Settings())
    assert isinstance(env.loader, FileSystemLoader)
    (searchpath,) = env.loader.searchpath
    assert Path(searchpath).is_dir()
    assert Path(searchpath).parts[-3:] == ("stocker", "web", "templates")


def test_templates_know_the_language_and_its_direction() -> None:
    page = "<html lang='{{ lang }}' dir='{{ dir }}'>"
    assert make_jinja_env(Settings(locale="en_GB")).from_string(page).render() == (
        "<html lang='en-GB' dir='ltr'>"
    )
    assert make_jinja_env(Settings(locale="ar_EG")).from_string(page).render() == (
        "<html lang='ar-EG' dir='rtl'>"
    )


def test_a_price_is_written_the_way_its_market_quotes_it() -> None:
    assert format_quoted(Decimal("0.742"), "GBP", 100, "en_GB") == "74.2p"
    assert format_quoted(Decimal("11.24"), "GBP", 100, "en_GB") == "1,124p"
    assert format_quoted(Decimal("0.008"), "GBP", 100, "en_GB") == "0.8p"
    assert format_quoted(Decimal("0.742"), "GBP", 1, "en_GB") == "£0.742"
    # No pattern: the major form.
    assert format_quoted(Decimal("5"), "CHF", 100, "en_GB") == format_money(
        Decimal("5"), "CHF", "en_GB"
    )


def test_a_quoted_price_drops_the_zeros_at_its_end() -> None:
    # Pre-flight ruling 47: 74.2p and 80p, never 74.20p or 80.00p.
    assert format_quoted(Decimal("0.7420"), "GBP", 100, "en_GB") == "74.2p"
    assert format_quoted(Decimal("0.80"), "GBP", 100, "en_GB") == "80p"
    assert format_quoted(Decimal("0.8000"), "GBP", 100, "en_GB") == "80p"
    assert format_quoted(Decimal("0"), "GBP", 100, "en_GB") == "0p"


def test_a_quoted_price_keeps_every_digit_and_follows_the_locale() -> None:
    eighteen = Decimal("0.123456789012345678")
    assert format_quoted(eighteen, "GBP", 100, "en_GB") == "12.3456789012345678p"
    assert format_quoted(Decimal("11.245"), "GBP", 100, "de_DE") == "1.124,5p"
    assert format_quoted(Decimal("-0.004"), "GBP", 100, "en_GB") == "-0.4p"
    with pytest.raises(ValueError):
        format_quoted(Decimal("NaN"), "GBP", 100, "en_GB")


def test_each_minor_unit_is_written_in_its_own_way() -> None:
    assert format_quoted(Decimal("1.5"), "ZAR", 100, "en_GB") == "150c"
    assert format_quoted(Decimal("1.234"), "ILS", 100, "en_GB") == "123.4 ag."
    assert format_quoted(Decimal("0.2505"), "KWD", 1000, "en_GB") == "250.5 fils"
    # Pounds are quoted in hundredths only: a scale that is not theirs has no pattern.
    assert format_quoted(Decimal("0.742"), "GBP", 1000, "en_GB") == "£0.742"


def test_every_minor_unit_stocker_knows_has_a_pattern() -> None:
    assert {(major, scale) for major, scale in MINOR_UNITS.values()} <= set(QUOTED_PATTERNS)
    # And every unit listed is one the formatter really writes: not the major form.
    for major, scale in QUOTED_PATTERNS:
        one = Decimal(1)
        assert format_quoted(one, major, scale, "en_GB") != format_money(one, major, "en_GB")


# --- how long until, and the time of day -------------------------------------------------


def test_countdowns() -> None:
    assert [format_countdown(timedelta(minutes=m), "en_GB") for m in (5, 245, 60, 3060)] == [
        "5m",
        "4h 05m",
        "1h 00m",
        "2d 3h",
    ]
    assert format_countdown(timedelta(seconds=-5), "en_GB") == "0m"
    assert format_countdown(timedelta(0), "en_GB") == "0m"


def test_a_countdown_never_says_less_than_a_started_minute() -> None:
    # A change 20 seconds away is not "0m" away, and 59m 01s is an hour.
    assert format_countdown(timedelta(seconds=20), "en_GB") == "1m"
    assert format_countdown(timedelta(minutes=4, seconds=1), "en_GB") == "5m"
    assert format_countdown(timedelta(minutes=59, seconds=1), "en_GB") == "1h 00m"
    assert format_countdown(timedelta(hours=23, minutes=59, seconds=30), "en_GB") == "1d 0h"
    # With days in it, the minutes are left off.
    assert format_countdown(timedelta(days=2, hours=7, minutes=30), "en_GB") == "2d 7h"


def test_a_time_of_day_is_in_the_zone_asked_for() -> None:
    moment = datetime(2026, 7, 3, 16, 35, tzinfo=UTC)
    assert format_time(moment, "en_GB", "Europe/London") == "17:35"
    assert format_time(moment, "en_GB", "UTC") == "16:35"
    assert format_time(moment, "en_US", "America/New_York") == f"12:35{NARROW_NBSP}PM"


def test_a_zone_is_named_by_the_short_name_the_locale_has_for_it() -> None:
    winter = datetime(2026, 1, 2, 16, 35, tzinfo=UTC)
    summer = datetime(2026, 7, 2, 16, 35, tzinfo=UTC)
    assert format_zone(winter, "en_GB", "Europe/Berlin") == "CET"
    assert format_zone(summer, "en_GB", "Europe/Berlin") == "CEST"
    assert format_zone(summer, "en_GB", "Europe/London") == "BST"
    assert format_zone(winter, "en_GB", "UTC") == "UTC"
    assert format_zone(winter, "en_GB", "Asia/Tokyo") == "+0900"
    assert format_zone(winter, "en_US", "America/New_York") == "EST"
    # What ``format_when`` ends with.
    assert format_when(winter, "en_GB", "Europe/Berlin").endswith(" CET")


def test_a_zone_the_locale_would_write_out_in_full_has_no_short_name() -> None:
    winter = datetime(2026, 1, 2, 16, 35, tzinfo=UTC)
    # British English has "Eastern Standard Time" and nothing shorter.
    assert format_zone(winter, "en_GB", "America/New_York") is None


def test_a_weekday_is_the_day_in_the_zone_asked_for() -> None:
    # Midnight on Monday in UTC is Monday morning in Tokyo and Sunday evening in New York.
    moment = datetime(2026, 3, 9, 0, 0, tzinfo=UTC)
    assert format_weekday(moment, "en_GB", "Asia/Tokyo") == "Monday"
    assert format_weekday(moment, "en_GB", "America/New_York") == "Sunday"
    assert format_weekday(moment, "de_DE", "UTC") == "Montag"


def test_a_sentence_with_a_count_in_it_has_a_form_for_one_and_a_form_for_the_rest() -> None:
    forms = ("{count} alert target was moved", "{count} alert targets were moved")
    assert ngettext(*forms, 1) == forms[0]
    assert [ngettext(*forms, count) for count in (0, 2, 11, 21)] == [forms[1]] * 4


def test_a_day_without_its_year_and_a_month_with_it_are_written_as_the_locale_has_them() -> None:
    day = date(2026, 1, 2)
    assert (format_day(day, "en_GB"), format_month(day, "en_GB")) == ("2 Jan", "Jan 2026")
    assert (format_day(day, "en_US"), format_month(day, "en_US")) == ("Jan 2", "Jan 2026")
    assert format_day(day, "de_DE") == "2. Jan."


def test_a_day_named_by_its_weekday() -> None:
    assert format_weekday_and_day(date(2025, 11, 14), "en_GB") == "Friday 14 November"
    assert format_weekday_and_day(date(2025, 11, 14), "de_DE") == "Freitag, 14. November"


# --- an amount and a day typed into a form ---------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("21.93", "21.93"),
        (" 3.87 ", "3.87"),
        ("£21.93", "21.93"),
        ("1,234.5", "1234.5"),
        ("0", "0"),
    ],
)
def test_parse_amount_accepts(text: str, expected: str) -> None:
    assert parse_amount(text, "en_GB") == Decimal(expected)


def test_parse_amount_follows_locale() -> None:
    assert parse_amount("21,93", "de_DE") == Decimal("21.93")
    assert parse_amount("1.234,5 €", "de_DE") == Decimal("1234.5")


@pytest.mark.parametrize("text", ["", "abc", "-5", "1e3", "NaN", "Infinity", "7 6", "21,93", "€"])
def test_parse_amount_refuses(text: str) -> None:
    with pytest.raises(AmountError) as caught:
        parse_amount(text, "en_GB")
    assert caught.value.message == "Enter an amount, like 21.93."
    assert str(caught.value) == caught.value.message


def test_parse_amount_takes_zero_unless_told_not_to() -> None:
    assert parse_amount("0.00", "en_GB") == Decimal("0.00")
    with pytest.raises(AmountError) as caught:
        parse_amount("0.00", "en_GB", allow_zero=False)
    assert caught.value.message == "Enter an amount above zero, like 21.93."
    assert parse_amount("0.01", "en_GB", allow_zero=False) == Decimal("0.01")


def test_parse_amount_refuses_a_number_too_long_to_be_stored() -> None:
    assert parse_amount("9" * 12 + "." + "9" * 18, "en_GB") == Decimal("9" * 12 + "." + "9" * 18)
    for text in ("9" * 13, "0." + "0" * 18 + "1"):
        with pytest.raises(AmountError):
            parse_amount(text, "en_GB")


@pytest.mark.parametrize(
    "typed",
    [
        "\uff11\uff12\uff13\uff14",
        "\u0661\u0662\u0663",
        "\u0ae7\u0ae8",
        "1_000",
        "_1",
        "1__0",
        "\uff11.5",
    ],
)
def test_digits_that_are_not_ascii_are_not_a_number(typed: str) -> None:
    # Full-width, Arabic-Indic and Gujarati digits, and underscores.
    # Each was read before: as 1234, 123, 12, 1000, 1, 10 and 1.5.
    with pytest.raises(PriceError) as price:
        parse_price(typed, "en_GB")
    assert price.value.message == "Enter a price above zero, like 76.50."
    with pytest.raises(AmountError) as amount:
        parse_amount(typed, "en_GB")
    assert amount.value.message == "Enter an amount, like 21.93."
    with pytest.raises(AmountError) as above_zero:
        parse_amount(typed, "en_GB", allow_zero=False)
    assert above_zero.value.message == "Enter an amount above zero, like 21.93."


def test_digits_of_a_locales_own_script_are_not_a_number_either() -> None:
    # stocker writes the digits 0 to 9 in every locale, so it reads only those.
    for typed in ("\u0663", "\u0663 \u00a3", "1\u0663"):
        with pytest.raises(AmountError):
            parse_amount(typed, "ar")
    assert parse_amount("3", "ar") == Decimal("3")


def test_a_locales_own_separators_are_still_read() -> None:
    for parse in (parse_price, parse_amount):
        assert parse("1,234.5", "en_GB") == Decimal("1234.5")
        assert parse("1\u2019234.5", "de_CH") == Decimal("1234.5")
        assert parse("1\u202f234,5", "fr_FR") == Decimal("1234.5")
        assert parse("1.234,5", "de_DE") == Decimal("1234.5")


def test_a_no_break_space_is_still_not_a_french_group_sign() -> None:
    # Only the narrow one (U+202F) is French's group sign; neither of these was ever read.
    for typed in ("1\u00a0234,5", "1 234,5"):
        with pytest.raises(PriceError):
            parse_price(typed, "fr_FR")
        with pytest.raises(AmountError):
            parse_amount(typed, "fr_FR")


def test_a_currency_sign_is_still_ignored() -> None:
    for parse in (parse_price, parse_amount):
        assert parse("\u00a376.50", "en_GB") == Decimal("76.50")
        assert parse("76,50 \u20ac", "de_DE") == Decimal("76.50")
        assert parse("76,50\u00a0\u20ac", "de_DE") == Decimal("76.50")


def test_parse_amount_is_never_a_float() -> None:
    assert isinstance(parse_amount("0.1", "en_GB"), Decimal)
    assert parse_amount("0.1", "en_GB") + parse_amount("0.2", "en_GB") == Decimal("0.3")


def test_parse_day_reads_what_a_date_field_sends() -> None:
    assert parse_day("2026-06-10") == date(2026, 6, 10)
    assert parse_day(" 2026-06-10 ") == date(2026, 6, 10)


@pytest.mark.parametrize(
    "text",
    ["", "10/06/2026", "2026-13-01", "2026-02-30", "20260610", "2026-W01-1", "2026-6-1", "x"],
)
def test_parse_day_refuses_what_is_no_day(text: str) -> None:
    with pytest.raises(DayError) as caught:
        parse_day(text)
    assert caught.value.message == "Enter a date as year-month-day, like 2026-06-10."


def test_a_number_for_a_field_is_written_as_the_locale_types_it() -> None:
    assert format_typed(Decimal("1234.50"), "en_GB") == "1234.5"
    assert format_typed(Decimal("21.930"), "de_DE") == "21,93"
    assert format_typed(Decimal("0"), "en_GB") == "0"
    assert format_typed(Decimal("0.000000000000000001"), "en_GB") == "0.000000000000000001"
    # What is written is read back as it was.
    assert parse_amount(format_typed(Decimal("1234.5"), "de_DE"), "de_DE") == Decimal("1234.5")


def test_a_price_is_written_the_same_in_a_message_as_on_a_page() -> None:
    assert format_price(Decimal("13.333333"), "USD", "en_GB") == "US$13.3333"  # G29
    assert format_price(Decimal("0.80"), "GBP", "en_GB", unit_scale=100) == "80p"  # G20
    assert format_price(Decimal("0.742"), "GBP", "en_GB", unit_scale=100) == "74.2p"
    assert format_price(Decimal("2845.5"), "JPY", "en_GB") == "JP¥2,845.5"
    assert format_price(Decimal("412"), "USD", "en_GB") == "US$412.00"


def test_a_price_in_a_unit_there_is_no_way_of_writing_is_in_the_major_unit() -> None:
    assert format_price(Decimal("0.742"), "EUR", "en_GB", unit_scale=100) == "€0.742"
