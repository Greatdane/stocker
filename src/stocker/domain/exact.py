"""Arithmetic on money that does not depend on who is asking.

Python's decimal context belongs to the calling thread, and its usual 28
digits are fewer than two eighteen-place numbers multiplied together have.
So every figure is worked out in the context here, which holds 100 digits,
and is rounded in one place only: ``exact``, to thirty decimal places, half
to even. ``divide`` and ``from_fraction`` round through it; nothing else in
the domain rounds at all. Sums, differences and products are kept whole.

Each function here works in that context itself, whatever context its caller
has set.
"""

from contextlib import AbstractContextManager
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext
from fractions import Fraction

# The context every figure is worked out in.
MATHS = Context(prec=100, rounding=ROUND_HALF_EVEN)
# What a figure is rounded to: thirty decimal places.
EXACT = Decimal(1).scaleb(-30)
# The most decimal places a typed value may have.
MAX_PLACES = 18


def maths() -> AbstractContextManager[Context]:
    """The context for money arithmetic, for the length of a ``with`` block.

    The caller's own context is put back as it was afterwards.
    """
    return localcontext(MATHS)


def exact(value: Decimal) -> Decimal:
    """``value`` to thirty decimal places, half to even."""
    with maths():
        return value.quantize(EXACT)


def divide(a: Decimal, b: Decimal) -> Decimal:
    """``a`` over ``b``, rounded once, to thirty decimal places.

    Raises ``ZeroDivisionError`` when ``b`` is zero, whatever ``a`` is.
    """
    if b.is_zero():
        raise ZeroDivisionError(f"{a} cannot be divided by zero")
    with maths():
        return exact(a / b)


def from_fraction(value: Fraction) -> Decimal:
    """A fraction as a decimal, rounded as ``divide`` rounds."""
    return divide(Decimal(value.numerator), Decimal(value.denominator))


def places(value: Decimal) -> int:
    """How many decimal places ``value`` is written with, trailing zeros not counted.

    1.50 has one, 3E+2 has none. Raises ``ValueError`` for NaN and the infinities.
    """
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError(f"{value} is not a finite number")
    if not any(digits):
        return 0
    # Counted from the digits as they are, so that no context has a say in it.
    written = len(digits)
    while digits[written - 1] == 0:
        written -= 1
    return max(0, -exponent - (len(digits) - written))
