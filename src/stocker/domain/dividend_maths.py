"""Dividends: the shares they were paid on, and whether an amount can be right.

A dividend is stored per share as it was paid on its ex-date, and no split
since has changed it. It is multiplied by the shares held when the ex-date
began, counted as shares were counted that day: a buy on the ex-date came too
late for it, a sell on the ex-date did not lose it, and a split on the ex-date
had already happened.

A stored closing price is the other way about. It is on today's share basis,
adjusted for every split up to the day its series was adjusted through, so it
is multiplied back by the splits after its own day before it is put beside a
dividend as paid.

A dividend is checked against that close because providers disagree about
units (pence for pounds, a whole year's payments for one). One payment is
believable between ``YIELD_FLOOR`` and ``YIELD_CEILING`` of the share price,
and the limits themselves pass.

Dividends are not part of a gain unless the user asks for them to be counted.
They are always shown beside it.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from stocker.domain.gains import Amount, Gain, Rates
from stocker.domain.lots import Trade
from stocker.domain.types import Split

UnitCheck = Literal["ok", "too_small", "too_large"]
# The least and the most of a share's price that one dividend is believed to be.
YIELD_FLOOR = Decimal("0.0001")  # 0.01%
YIELD_CEILING = Decimal("0.5")  # 50%


@dataclass(frozen=True)
class GainParts:
    """A gain split into where it came from, with the dividends beside it."""

    # From the share price.
    price: Decimal
    # From exchange rates.
    fx: Decimal
    dividends: Decimal
    # ``price`` and ``fx`` together, and ``dividends`` as well when they are counted.
    total: Decimal
    # Whether the dividends are part of ``total``.
    counted: bool


def shares_on(trades: Sequence[Trade], splits: Sequence[Split], ex_date: date) -> Decimal:
    """How many shares were held when ``ex_date`` began, as they were counted that day.

    Trades before ``ex_date`` count and trades on it do not. Splits with an
    ex-date up to and including ``ex_date`` are applied and later ones are not.
    """
    raise NotImplementedError


def close_as_traded(
    adjusted_close: Decimal, splits: Sequence[Split], on: date, adjusted_through: date
) -> Decimal:
    """A stored close for ``on`` as the share really traded that day.

    ``adjusted_close`` is multiplied back by every split with an ex-date after
    ``on`` and up to ``adjusted_through``, the day its series is adjusted through.
    """
    raise NotImplementedError


def unit_check(per_share: Decimal, close: Decimal) -> UnitCheck | None:
    """Whether a dividend of ``per_share`` is believable for a share that closed at ``close``.

    Both are in the same currency and on the same share basis. None when
    ``close`` is zero, and nothing can be said.
    """
    raise NotImplementedError


def dividend_in(total: Decimal, currency: str, on: date, display: str, rates: Rates) -> Amount:
    """A dividend of ``total`` in ``currency`` as an amount in ``display``.

    As received when the two are the same currency. Otherwise at the rate of
    ``on``, and estimated. Raises ``NoRate`` when there is no rate for that day.
    """
    raise NotImplementedError


def with_dividends(gain: Gain, dividends: Decimal, *, count: bool) -> GainParts:
    """``gain`` in its parts, with ``dividends`` added to the total only when ``count`` is set."""
    raise NotImplementedError
