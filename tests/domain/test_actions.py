from decimal import Decimal
from fractions import Fraction

import pytest

from stocker.domain.actions import MAX_SPLIT_TERM, split_ratio


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # New shares for each old one -> (ratio_from, ratio_to).
        (4.0, (1, 4)),
        (2.0, (1, 2)),
        (3, (1, 3)),
        (0.1, (10, 1)),
        (1.5, (2, 3)),
        (0.05, (20, 1)),
        (0.875, (8, 7)),
        # What dividing two whole numbers leaves in a float.
        (6 / 11, (11, 6)),
        (1 / 3, (3, 1)),
        (7 / 3, (3, 7)),
        (1 / 30, (30, 1)),
        (Decimal("0.25"), (4, 1)),
        (Decimal("1.5"), (2, 3)),
        ("2.5", (2, 5)),
        (float(MAX_SPLIT_TERM), (1, MAX_SPLIT_TERM)),
        (1 / MAX_SPLIT_TERM, (MAX_SPLIT_TERM, 1)),
    ],
)
def test_a_ratio_becomes_two_whole_numbers(value: object, expected: tuple[int, int]) -> None:
    ratio = split_ratio(value)
    assert ratio == expected
    assert ratio is not None
    assert all(type(term) is int and term > 0 for term in ratio)


@pytest.mark.parametrize(
    "value",
    [None, True, False, "", "two", float("nan"), float("inf"), -float("inf"), 0, 0.0, -2.0, [2]],
)
def test_what_is_no_ratio_is_none(value: object) -> None:
    assert split_ratio(value) is None


@pytest.mark.parametrize("value", [1, 1.0, Decimal("1"), Decimal("1.000"), "1"])
def test_one_for_one_is_no_split(value: object) -> None:
    assert split_ratio(value) is None


@pytest.mark.parametrize(
    "value",
    [
        # Close to 3 for 1, to 1 for 3 and to 3 for 2, and none of them.
        3.14159265,
        0.333333,
        0.33333,
        1.4999,
        2.0000001,
        0.9999999,
        # Whole numbers too large to be a split anyone made.
        float(MAX_SPLIT_TERM + 1),
        1 / (MAX_SPLIT_TERM + 1),
        123456.0,
        0.00001,
        Decimal("1e-30"),
        Decimal("1e30"),
    ],
)
def test_a_ratio_that_is_not_small_whole_numbers_is_refused_not_rounded(value: object) -> None:
    assert split_ratio(value) is None


def test_every_small_ratio_survives_being_written_as_a_float() -> None:
    for old in range(1, 60):
        for new in range(1, 60):
            exact = Fraction(new, old)
            if exact == 1:
                assert split_ratio(new / old) is None
            else:
                assert split_ratio(new / old) == (exact.denominator, exact.numerator)
