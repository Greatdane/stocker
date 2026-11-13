"""Prices quoted in a minor unit (pence, cents) and their major currency.

Some exchanges quote in a hundredth of the currency. Stocker stores and
compares every price in the major unit, so providers convert at their boundary.
"""

from decimal import Decimal

# Quoted unit -> (ISO code of the major currency, quoted units per major unit).
# The codes are case-sensitive: "GBp" is pence, "GBP" is pounds.
MINOR_UNITS: dict[str, tuple[str, int]] = {
    "GBp": ("GBP", 100),
    "GBX": ("GBP", 100),
    "ZAc": ("ZAR", 100),
    "ILA": ("ILS", 100),
}


def to_major(currency: str, amount: Decimal) -> tuple[str, Decimal, int]:
    """Convert ``amount`` to the major unit.

    Returns the major currency code, the amount in that currency, and the
    scale that was divided out (1 when ``currency`` is already a major unit).
    """
    if currency not in MINOR_UNITS:
        return currency, amount, 1
    major, scale = MINOR_UNITS[currency]
    return major, amount / scale, scale
