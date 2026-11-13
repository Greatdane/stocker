from decimal import Decimal

import pytest

from stocker.domain.minor_units import MINOR_UNITS, to_major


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
    assert scale == 100
