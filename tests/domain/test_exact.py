from decimal import Decimal, InvalidOperation, getcontext, localcontext
from fractions import Fraction

import pytest

from stocker.domain.exact import (
    EXACT,
    MATHS,
    MAX_PLACES,
    divide,
    exact,
    from_fraction,
    maths,
    places,
)

EIGHTEEN_PLACES = Decimal("1.000000000000000001")


def test_a_division_is_rounded_once_to_thirty_places() -> None:
    assert divide(Decimal(1), Decimal(3)) == Decimal("0." + "3" * 30)
    assert divide(Decimal(2), Decimal(3)) == Decimal("0." + "6" * 29 + "7")


def test_a_half_in_the_thirty_first_place_goes_to_the_even_digit() -> None:
    assert exact(Decimal("0." + "0" * 29 + "25")) == Decimal("0." + "0" * 29 + "2")
    assert exact(Decimal("0." + "0" * 29 + "35")) == Decimal("0." + "0" * 29 + "4")
    assert places(EXACT) == 30


def test_dividing_by_zero_is_an_error() -> None:
    with pytest.raises(ZeroDivisionError):
        divide(Decimal(1), Decimal(0))
    with pytest.raises(ZeroDivisionError):
        divide(Decimal(0), Decimal("0.00"))


def test_a_fraction_becomes_a_decimal_the_same_way() -> None:
    assert from_fraction(Fraction(4000, 300)) == Decimal("13." + "3" * 30)
    assert from_fraction(Fraction(3, 2)) == Decimal("1.5")


def test_the_context_holds_a_product_of_two_eighteen_place_numbers_whole() -> None:
    with maths():
        product = EIGHTEEN_PLACES * Decimal("1000.000000000000000001")
    assert product == Decimal("1000.000000000000001001000000000000000001")
    assert places(EIGHTEEN_PLACES) == MAX_PLACES


def test_the_callers_context_is_left_as_it_was() -> None:
    with localcontext() as ours:
        ours.prec = 5
        with maths():
            pass
        assert getcontext().prec == 5
    assert MATHS.prec == 100


def test_nothing_here_depends_on_the_callers_context() -> None:
    long = Decimal("123456789012.000000000000000001")
    with localcontext() as ours:
        ours.prec = 5
        assert exact(long) == long
        assert divide(long, Decimal(1)) == long
        assert from_fraction(Fraction(123456789, 1000)) == Decimal("123456.789")
        assert places(long) == 18
    # The default context cannot hold this figure to thirty places, which is why.
    with pytest.raises(InvalidOperation):
        long.quantize(EXACT)


def test_places_counts_what_is_written_and_not_trailing_zeros() -> None:
    written = ("1", "1.50", "0.000000000000000001", "3E+2", "0.00", "-2.5", "1E-19")
    assert [places(Decimal(text)) for text in written] == [0, 1, 18, 0, 0, 1, 19]


@pytest.mark.parametrize("text", ["NaN", "Infinity", "-Infinity"])
def test_what_is_not_a_number_has_no_places(text: str) -> None:
    with pytest.raises(ValueError, match="not a finite number"):
        places(Decimal(text))
