"""How a number, a currency code or a moment from Yahoo becomes one of ours.

Everything that reads Yahoo goes through here, so a price never leaves as a
float, a currency Stocker cannot price in is never guessed at, and a time is
always an aware one in UTC.

Yahoo sends two kinds of price. One it states itself (``regularMarketPrice``),
which is exact: ``positive_decimal`` takes it as written. The other comes from
a price chart and is a float32 widened to a double (74.2 arrives as
74.19999694824219): ``without_float_noise`` rounds that back to what it says.
``stated_price`` is for a price Yahoo states that might still be of the second
kind: it is kept as written unless it has the digits that give the noise away.
"""

import math
from datetime import UTC, datetime
from decimal import Context, Decimal, InvalidOperation

from babel import numbers

from stocker.domain.minor_units import is_currency

# What a float32 can hold. Yahoo's chart prices are float32 widened to double.
_FLOAT32_DIGITS = Context(prec=7)
# Room to round any price Yahoo could send to any number of places it could hint at.
_ROUNDING = Context(prec=60)
_MAX_PRICE_HINT = 18
# A price Yahoo states may have this many decimal places more than its hint, or its
# currency, leads one to expect before the extra ones are taken for float noise.
NOISE_MARGIN_PLACES = 2


def positive_decimal(value: object) -> Decimal | None:
    """Convert a number from Yahoo, or return None if it is not a usable price."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number


def currency_code(value: object) -> str | None:
    """``value`` if it is a currency code Stocker can price in, else None."""
    if not isinstance(value, str) or not value or not is_currency(value):
        return None
    return value


def plain(number: Decimal) -> Decimal:
    """``number``, which is finite, without trailing zeros after the point or E notation."""
    stripped = number.normalize(_ROUNDING)
    if int(stripped.as_tuple().exponent) > 0:
        return stripped.quantize(Decimal(1), context=_ROUNDING)
    return stripped


def without_float_noise(price: Decimal, price_hint: object, major_currency: str) -> Decimal | None:
    """Round a price that came as a float32 widened to double (74.19999694824219) to what it says.

    ``price`` is in the quoted unit. It is rounded to the number of decimal
    places Yahoo's ``priceHint`` gives, and never to fewer than the standard
    places of ``major_currency``: for a price in pence that leaves two places
    of pence, four of pounds. Without a usable hint, or with one so coarse it
    would round the price to nothing, seven significant digits are kept,
    which is all a float32 holds.
    """
    try:
        hinted = _hinted_places(price_hint)
        if hinted is not None:
            places = max(hinted, numbers.get_currency_precision(major_currency))
            rounded = price.quantize(Decimal(1).scaleb(-places), context=_ROUNDING)
            if rounded > 0:
                return plain(rounded)
        return plain(_FLOAT32_DIGITS.plus(price))
    except InvalidOperation:
        return None


def _hinted_places(price_hint: object) -> int | None:
    """The decimal places Yahoo's ``priceHint`` names, or None if it names none."""
    if (
        isinstance(price_hint, int)
        and not isinstance(price_hint, bool)
        and 0 <= price_hint <= _MAX_PRICE_HINT
    ):
        return price_hint
    return None


def stated_price(value: object, price_hint: object, major_currency: str) -> Decimal | None:
    """A price Yahoo states itself, or None if it is not a usable one.

    It is taken exactly as written, unless it is written with more decimal
    places than its ``priceHint`` and ``major_currency`` call for, and
    ``NOISE_MARGIN_PLACES`` more: then it is a float32 widened to a double
    after all, and is rounded as ``without_float_noise`` rounds one.
    """
    price = positive_decimal(value)
    if price is None:
        return None
    expected = max(_hinted_places(price_hint) or 0, numbers.get_currency_precision(major_currency))
    if -int(price.as_tuple().exponent) <= expected + NOISE_MARGIN_PLACES:
        return price
    return without_float_noise(price, price_hint, major_currency)


def utc_moment(value: object) -> datetime | None:
    """The moment Yahoo means by ``value``, in UTC, or None if it names none.

    Yahoo writes a moment as seconds since 1970, and yfinance turns some of
    those into a pandas ``Timestamp`` with a time zone. Anything else is no
    moment: a time that is missing, zero or negative, or one with no zone.
    """
    if isinstance(value, datetime):
        # A pandas Timestamp is a datetime, and so is its "not a time", which has no zone.
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        there = value.astimezone(UTC)
        # Built anew, so what leaves is a plain datetime whatever came in.
        return datetime(
            there.year,
            there.month,
            there.day,
            there.hour,
            there.minute,
            there.second,
            there.microsecond,
            tzinfo=UTC,
        )
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None
