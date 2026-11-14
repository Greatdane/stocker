"""How numbers, currency codes and moments from Yahoo are read. Every value is made up."""

import struct
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pandas as pd
import pytest

from stocker.providers.market.yahoo_numbers import (
    currency_code,
    history_price,
    plain,
    positive_decimal,
    stated_amount,
    stated_price,
    utc_moment,
    without_float_noise,
)

EPOCH = 1794578400
MOMENT = datetime(2026, 11, 13, 14, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (74.2, "74.2"),
        (1012, "1012"),
        (0.00001234, "0.00001234"),
        (100.0, "100.0"),
        ("12.5", "12.5"),
        (Decimal("0.742"), "0.742"),
    ],
)
def test_a_price_is_taken_as_it_is_written(value: object, written: str) -> None:
    number = positive_decimal(value)
    assert isinstance(number, Decimal)
    assert str(plain(number)) == str(plain(Decimal(written)))
    assert number == Decimal(written)


@pytest.mark.parametrize(
    "value", [None, True, False, 0, 0.0, -1.0, float("nan"), float("inf"), "n/a", "", [], {}]
)
def test_what_is_no_price_is_none(value: object) -> None:
    assert positive_decimal(value) is None


@pytest.mark.parametrize("code", ["USD", "GBP", "JPY", "GBp", "GBX", "ZAc", "ILA", "KWF"])
def test_a_currency_stocker_can_price_in_is_kept(code: str) -> None:
    assert currency_code(code) == code


@pytest.mark.parametrize(
    "value", [None, "", "XQZ", "GBx", "USd", "usd", "US", "EURO", " USD", 826, ["USD"]]
)
def test_any_other_currency_is_none(value: object) -> None:
    assert currency_code(value) is None


@pytest.mark.parametrize(
    ("number", "written"),
    [("2800.0", "2800"), ("2.8E+3", "2800"), ("0.7420", "0.742"), ("0.00001234", "0.00001234")],
)
def test_plain_drops_trailing_zeros_and_e_notation(number: str, written: str) -> None:
    assert str(plain(Decimal(number))) == written


@pytest.mark.parametrize(
    ("price", "hint", "currency", "written"),
    [
        (74.19999694824219, 2, "GBP", "74.2"),
        (69.36000061035156, 2, "EUR", "69.36"),
        (0.12345678359270096, 8, "USD", "0.12345678"),
        # Never fewer places than the currency has.
        (10.130000114440918, 0, "USD", "10.13"),
        (2845.5, 0, "JPY", "2846"),
        # A hint too coarse for the price: seven significant digits, all a float32 holds.
        (1.2339999557298142e-05, 2, "USD", "0.00001234"),
        # No usable hint: the same.
        (10.130000114440918, None, "USD", "10.13"),
        (10.130000114440918, True, "USD", "10.13"),
        (10.130000114440918, "2", "USD", "10.13"),
        (10.130000114440918, -1, "USD", "10.13"),
        (10.130000114440918, 99, "USD", "10.13"),
    ],
)
def test_float_noise_is_rounded_away(price: float, hint: Any, currency: str, written: str) -> None:
    rounded = without_float_noise(Decimal(str(price)), hint, currency)
    assert rounded is not None and str(rounded) == written


@pytest.mark.parametrize("seconds", [EPOCH, float(EPOCH)])
def test_seconds_since_1970_are_a_moment_in_utc(seconds: float) -> None:
    moment = utc_moment(seconds)
    assert moment == MOMENT
    assert moment is not None and moment.tzinfo is UTC and type(moment) is datetime


def test_half_seconds_are_kept() -> None:
    assert utc_moment(EPOCH + 0.5) == MOMENT + timedelta(milliseconds=500)


@pytest.mark.parametrize(
    "value",
    [
        pd.Timestamp(EPOCH, unit="s", tz="UTC"),
        pd.Timestamp(EPOCH, unit="s", tz="UTC").tz_convert("Asia/Tokyo"),
        pd.Timestamp(EPOCH, unit="s", tz="UTC").tz_convert("America/New_York"),
        MOMENT.astimezone(timezone(timedelta(hours=-5))),
    ],
)
def test_a_timestamp_with_a_zone_is_the_same_moment_in_utc(value: datetime) -> None:
    moment = utc_moment(value)
    assert moment == MOMENT
    # A plain datetime leaves, whatever came in.
    assert moment is not None and moment.tzinfo is UTC and type(moment) is datetime


@pytest.mark.parametrize(
    "value",
    [
        None,
        "soon",
        "1794578400",
        0,
        -5,
        0.0,
        True,
        float("nan"),
        float("inf"),
        1e30,
        10**30,
        pd.NaT,
        pd.Timestamp("2026-11-13 14:00"),
        datetime(2026, 11, 13, 14, 0),
        Decimal(EPOCH),
        [EPOCH],
    ],
)
def test_what_names_no_moment_is_none(value: object) -> None:
    assert utc_moment(value) is None


@pytest.mark.parametrize(
    ("value", "hint", "currency", "written"),
    [
        # Not a float32 widened to a double: exactly as written, however long.
        (74.2, 2, "GBP", "74.2"),
        (12.3456, 2, "USD", "12.3456"),
        (12.34567, 2, "USD", "12.34567"),
        (0.1234567891, 8, "USD", "0.1234567891"),
        (0.000012345678, 8, "USD", "0.000012345678"),
        (140123456.789, None, "USD", "140123456.789"),
        (140123456.789, 2, "USD", "140123456.789"),
        (2845.55, 0, "JPY", "2845.55"),
        (2845.5500488, 0, "JPY", "2845.5500488"),
        (0.00001234, 2, "USD", "0.00001234"),
        (1012, 2, "KWD", "1012"),
        # A currency with three decimal places.
        (1.012, 2, "KWD", "1.012"),
        (0.385, 3, "BHD", "0.385"),
        # A float32 exactly, and a price as it stands: kept.
        (0.5, 2, "USD", "0.5"),
        (74.25, 2, "GBP", "74.25"),
        (2845.0, 0, "JPY", "2845"),
        (2845.5, 0, "JPY", "2845.5"),
        (0.125, 3, "KWD", "0.125"),
        (16777216.0, None, "USD", "16777216"),
        # A float32 exactly, with more places than hinted, that rounding would change
        # by more than noise: kept.
        (271.0625, 2, "USD", "271.0625"),
        (0.125, 2, "USD", "0.125"),
        (12.375, None, "USD", "12.375"),
        # A float32 widened to a double: rounded as a chart price is.
        (74.19999694824219, 2, "GBP", "74.2"),
        (73.4000015258789, 2, "GBP", "73.4"),
        (0.12345678359270096, 8, "USD", "0.12345678"),
        (69.36000061035156, None, "EUR", "69.36"),
        (10.130000114440918, 0, "USD", "10.13"),
        (1.2339999557298142e-05, 2, "USD", "0.00001234"),
    ],
)
def test_a_stated_price_is_exact_unless_it_is_float_noise(
    value: object, hint: Any, currency: str, written: str
) -> None:
    price = stated_price(value, hint, currency)
    assert price is not None and str(plain(price)) == written


@pytest.mark.parametrize("value", [None, True, 0, -1.0, float("nan"), float("inf"), "n/a"])
def test_a_stated_price_that_is_no_price_is_none(value: object) -> None:
    assert stated_price(value, 2, "USD") is None


def float32(number: float) -> float:
    """``number`` as Yahoo's chart sends it: a float32 widened to a double."""
    widened: float = struct.unpack("f", struct.pack("f", number))[0]
    return widened


@pytest.mark.parametrize(
    ("value", "hint", "currency", "written"),
    [
        # A price with no more places than the hint: rounded to the hint, as a quote is.
        (74.19999694824219, 2, "GBP", "74.2"),
        (float32(74.2), 2, "GBP", "74.2"),
        (73.0, 2, "GBP", "73"),
        (72.25, 2, "GBP", "72.25"),
        (float32(69.36), 2, "EUR", "69.36"),
        # Seven digits would be one too few here; the hint says what was meant.
        (float32(123456.78), 2, "USD", "123456.78"),
        (float32(10.13), 0, "USD", "10.13"),
        (0.00000433, 8, "USD", "0.00000433"),
        # A price that splits since have divided: it has more places than the hint, and
        # rounding it to the hint would move it. All that the float32 held is kept.
        (float32(17.192667), 2, "USD", "17.19267"),
        (float32(0.100446), 2, "USD", "0.100446"),
        (float32(0.004), 2, "USD", "0.004"),
        (float32(457.334015), 2, "USD", "457.334"),
        (float32(2845.5), 0, "JPY", "2845.5"),
        # No usable hint: seven significant digits.
        (float32(10.13), None, "USD", "10.13"),
        (float32(17.192667), "2", "USD", "17.19267"),
    ],
)
def test_a_price_from_history_keeps_what_a_split_made_of_it(
    value: float, hint: Any, currency: str, written: str
) -> None:
    price = history_price(value, hint, currency)
    assert isinstance(price, Decimal) and str(price) == written


@pytest.mark.parametrize(
    "value", [None, True, 0, 0.0, -1.0, float("nan"), float("inf"), "n/a", pd.NA, pd.NaT]
)
def test_a_price_from_history_that_is_no_price_is_none(value: object) -> None:
    assert history_price(value, 2, "USD") is None


def test_a_price_too_large_for_a_float32_is_still_a_price() -> None:
    assert history_price(1e39, 2, "USD") == Decimal("1e39")


@pytest.mark.parametrize(
    ("value", "written"),
    [
        (4.5, "4.5"),
        (0.24, "0.24"),
        (0.000536, "0.000536"),
        (2, "2"),
        # Ten decimal places are still an amount someone wrote.
        (0.1234567891, "0.1234567891"),
        # More are what arithmetic left behind.
        (0.12345678912345678, "0.1234568"),
        (4.499999999999999, "4.5"),
        (1 / 3, "0.3333333"),
    ],
)
def test_an_amount_is_kept_as_written_unless_it_shows_noise(value: object, written: str) -> None:
    amount = stated_amount(value)
    assert isinstance(amount, Decimal) and str(amount) == written


@pytest.mark.parametrize("value", [None, True, 0, 0.0, -0.5, float("nan"), float("inf"), "n/a"])
def test_an_amount_that_is_none_is_none(value: object) -> None:
    assert stated_amount(value) is None
