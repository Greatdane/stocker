from decimal import Decimal

import pytest

from stocker.domain.minor_units import (
    MAJORS_WITH_MINOR_UNITS,
    MINOR_UNITS,
    is_currency,
    major_currency_or_none,
    to_major,
)


def test_pence_become_pounds() -> None:
    assert to_major("GBp", Decimal("74.2")) == ("GBP", Decimal("0.742"), 100)
    assert to_major("GBX", Decimal("1234")) == ("GBP", Decimal("12.34"), 100)


def test_other_minor_units_become_their_major_currency() -> None:
    assert to_major("ZAc", Decimal("15050")) == ("ZAR", Decimal("150.5"), 100)
    assert to_major("ILA", Decimal("1999")) == ("ILS", Decimal("19.99"), 100)


def test_major_currencies_are_untouched() -> None:
    assert to_major("GBP", Decimal("74.2")) == ("GBP", Decimal("74.2"), 1)
    assert to_major("JPY", Decimal("2845")) == ("JPY", Decimal("2845"), 1)


@pytest.mark.parametrize("code", sorted(MINOR_UNITS))
def test_every_minor_unit_maps_to_a_major_iso_code(code: str) -> None:
    major, scale = MINOR_UNITS[code]
    assert major.isupper()
    assert len(major) == 3
    assert major not in MINOR_UNITS
    assert scale in (100, 1000)


def test_fils_become_dinars() -> None:
    assert to_major("KWF", Decimal("1012")) == ("KWD", Decimal("1.012"), 1000)


def test_unknown_three_letter_code_is_not_a_currency() -> None:
    assert not is_currency("XQZ") and not is_currency("GBx") and not is_currency("")


def test_known_codes_are_currencies() -> None:
    assert all(is_currency(c) for c in ("GBP", "GBp", "JPY", "KWF", "KWD", "ILA", "ZAc"))


@pytest.mark.parametrize("code", ["usd", "US", "EURO", " USD", "USD ", "\uff35\uff33\uff24"])
def test_a_code_must_be_written_exactly(code: str) -> None:
    assert not is_currency(code)


def test_the_majors_that_have_a_minor_unit_follow_the_table() -> None:
    assert frozenset({"GBP", "ZAR", "ILS", "KWD"}) == MAJORS_WITH_MINOR_UNITS
    assert {major for major, _scale in MINOR_UNITS.values()} == MAJORS_WITH_MINOR_UNITS


def test_a_major_currency_is_itself_and_nothing_else_is_one() -> None:
    assert [major_currency_or_none(code) for code in ("GBP", "JPY", "KWD", "USD")] == [
        "GBP",
        "JPY",
        "KWD",
        "USD",
    ]
    # A minor unit is a currency Stocker can price in, and not a major one.
    for code in MINOR_UNITS:
        assert is_currency(code) and major_currency_or_none(code) is None
    for code in ("XQZ", "gbp", "Gbp", "GBPX", " GBP", "GB", ""):
        assert major_currency_or_none(code) is None
