"""Prices quoted in a minor unit (pence, cents) and their major currency.

Some exchanges quote in a hundredth or a thousandth of the currency. Stocker
stores and compares every price in the major unit, so providers convert at
their boundary.
"""

from decimal import Decimal
from functools import cache

from babel import Locale

# Quoted unit -> (ISO code of the major currency, quoted units per major unit).
# The codes are case-sensitive: "GBp" is pence, "GBP" is pounds.
MINOR_UNITS: dict[str, tuple[str, int]] = {
    "GBp": ("GBP", 100),
    "GBX": ("GBP", 100),
    "ZAc": ("ZAR", 100),
    "ILA": ("ILS", 100),
    "KWF": ("KWD", 1000),
}

# The major currencies that some exchange quotes in a smaller unit.
MAJORS_WITH_MINOR_UNITS: frozenset[str] = frozenset(major for major, _ in MINOR_UNITS.values())


@cache
def _iso_codes() -> frozenset[str]:
    """Every ISO 4217 code Babel has a name for."""
    return frozenset(Locale("en").currencies)


def is_currency(code: str) -> bool:
    """Whether ``code`` is a unit Stocker can price in.

    That is a minor unit it knows how to convert, or an ISO 4217 code, written
    exactly. Anything else may be a minor unit it does not know, and a price
    read in the wrong unit is a hundred times out.
    """
    return code in MINOR_UNITS or code in _iso_codes()


def major_currency_or_none(code: str) -> str | None:
    """``code`` if it is a currency in its major unit, written exactly, else None.

    An exchange rate is between major units. A minor unit is refused rather than
    converted: a rate for pence that was read as one for pounds is a hundred times out.
    """
    return code if is_currency(code) and code not in MINOR_UNITS else None


def to_major(currency: str, amount: Decimal) -> tuple[str, Decimal, int]:
    """Convert ``amount`` to the major unit.

    Returns the major currency code, the amount in that currency, and the
    scale that was divided out (1 when ``currency`` is already a major unit).
    """
    if currency not in MINOR_UNITS:
        return currency, amount, 1
    major, scale = MINOR_UNITS[currency]
    return major, amount / scale, scale
