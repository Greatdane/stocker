"""What a provider's word for a corporate action becomes.

A split is stored as two whole numbers, ``ratio_to`` new shares for every
``ratio_from`` old ones. Providers send the same thing as one number, new
shares for each old one (2.0, 0.1, 1.5), often a float that two whole numbers
were divided into. Every provider turns it back here, so that none of them
rounds a ratio its own way.
"""

from decimal import Decimal, InvalidOperation
from fractions import Fraction

# The largest whole number either side of a split may be. Real splits are of a few
# shares for a few (the largest are in the thousands, when a share is consolidated).
MAX_SPLIT_TERM = 10_000
# How far the whole numbers may be from the number that was sent, as a part of it: what
# a float loses of the division of one by the other, and no more.
_FLOAT_ERROR = Fraction(1, 10**12)


def split_ratio(value: object) -> tuple[int, int] | None:
    """``(ratio_from, ratio_to)`` for a split of ``value`` new shares for each old one.

    4.0 is ``(1, 4)``, four for one; 0.1 is ``(10, 1)``, one for ten; 1.5 is
    ``(2, 3)``, three for two. The two numbers have no common factor.

    None if ``value`` is no split at all: missing, not a number, not finite,
    zero or less, or exactly 1. None as well if it is not the ratio of two
    whole numbers up to ``MAX_SPLIT_TERM``: such a number is refused, never
    rounded to the nearest ratio that is, because a split applied in the
    wrong ratio makes every price before it wrong.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        sent = Decimal(str(value))
    except InvalidOperation:
        return None
    if not sent.is_finite() or sent <= 0 or sent == 1:
        return None
    exact = Fraction(sent)
    ratio = exact.limit_denominator(MAX_SPLIT_TERM)
    if ratio.numerator < 1 or ratio.numerator > MAX_SPLIT_TERM or ratio == 1:
        return None
    if abs(ratio - exact) > exact * _FLOAT_ERROR:
        return None
    return ratio.denominator, ratio.numerator
