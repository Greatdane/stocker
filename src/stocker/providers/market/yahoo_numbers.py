"""How a number, a currency code or a moment from Yahoo becomes one of ours.

Everything that reads Yahoo goes through here, so a price never leaves as a
float, a currency Stocker cannot price in is never guessed at, and a time is
always an aware one in UTC.

Yahoo sends two kinds of price. One it states itself (``regularMarketPrice``),
which is exact: ``positive_decimal`` takes it as written. The other comes from
a price chart and is a float32 widened to a double (74.2 arrives as
74.19999694824219): ``without_float_noise`` rounds that back to what it says.
``stated_price`` is for a price Yahoo states that might still be of the second
kind: it is kept as written unless it is shown to be one.

A price in a chart's history is of the second kind too, with one difference
(``history_price``): Yahoo has divided it by every split since, so it may have
more decimal places than a price is quoted with today. Where float noise
cannot be rounded away by the hint, the shortest decimal that is still the same
float32 is what was meant (``_shortest_for``).

An amount that is no price, such as a dividend, is ``stated_amount``. Yahoo
divides a dividend by every split since, as it does prices, and
``amount_before_splits`` undoes that.
"""

import math
import struct
from datetime import UTC, datetime
from decimal import Context, Decimal, InvalidOperation
from fractions import Fraction

from babel import numbers

from stocker.domain.minor_units import is_currency

# What a float32 can hold. Yahoo's chart prices are float32 widened to double.
_FLOAT32_DIGITS = Context(prec=7)
# Room to round any price Yahoo could send to any number of places it could hint at.
_ROUNDING = Context(prec=60)
_MAX_PRICE_HINT = 18
# An amount Yahoo states with more decimal places than this was not written by anyone:
# they are what arithmetic left behind.
MAX_STATED_PLACES = 10
# A float32 is told from every other by nine significant digits, and often by fewer.
_FLOAT32_TELLING_DIGITS = 9
# Yahoo states an amount it has divided by splits to at least this many decimal places,
# whatever fewer it is written with: 0.205 is 0.205000.
STATED_AMOUNT_PLACES = 6
# An amount restored from one Yahoo divided is given no more decimal places than this.
_MAX_RESTORED_PLACES = 12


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

    It is kept exactly as written, however long, unless it is float noise, which is
    tested and not guessed from its length. A price is noise when all of this holds:
    it is exactly a float32 widened to a double; it is not already written with the
    places ``priceHint`` and ``major_currency`` call for; and rounding it as
    ``without_float_noise`` does takes nothing but the widening away, which is to say
    the rounded price is still that same float32. Then the rounded price is
    returned. A float32 that rounding to the hint would change (the hint is too
    coarse for it) becomes the shortest decimal that is still that float32:
    0.07432100176811218 is 0.074321, and 271.0625, which is a float32 exactly and
    also what Yahoo meant, stays 271.0625.
    """
    price = positive_decimal(value)
    if price is None:
        return None
    sent = _as_float32(price)
    if sent is None or sent != float(price):
        return price
    rounded = without_float_noise(price, price_hint, major_currency)
    if rounded is None or rounded == price:
        return price
    if _as_float32(rounded) == sent:
        return rounded
    return _shortest_for(price, sent)


def _as_float32(number: Decimal) -> float | None:
    """The float32 nearest to ``number``, or None if it is too large to be one."""
    try:
        nearest: float = struct.unpack("f", struct.pack("f", float(number)))[0]
    except (OverflowError, struct.error):
        return None
    return nearest


def _shortest_for(price: Decimal, sent: float) -> Decimal:
    """The shortest decimal that is the float32 ``sent``, which ``price`` is too.

    That is what was written before it became a float32, as far as anyone can tell.
    Neighbouring float32s give decimals in the same order, which rounding each to a
    fixed number of significant digits does not.
    """
    for digits in range(1, _FLOAT32_TELLING_DIGITS):
        shorter = Context(prec=digits).plus(price)
        if _as_float32(shorter) == sent:
            return plain(shorter)
    return plain(Context(prec=_FLOAT32_TELLING_DIGITS).plus(price))


def history_price(value: object, price_hint: object, major_currency: str) -> Decimal | None:
    """A price from a chart's history, or None if it is not a usable one.

    ``value`` is in the quoted unit, a float32 widened to a double like every
    chart price. A price that was quoted with no more decimal places than
    ``priceHint`` gives is rounded to them, as ``without_float_noise`` rounds
    it. But history is adjusted for splits: a close of 12.05 before two
    ten-for-one splits arrives as 0.1205, and rounding that to two places
    would move it by a part in thirty. So the rounded price is kept only if it
    is the same float32 as the one that came, which is to say that nothing but
    noise was rounded away. Otherwise the price is the shortest decimal that is
    that float32. A value that is no float32 at all is kept as it is written.
    """
    price = positive_decimal(value)
    if price is None:
        return None
    sent = _as_float32(price)
    if sent is None or sent != float(price):
        return plain(price)
    hinted = without_float_noise(price, price_hint, major_currency)
    if hinted is not None and _as_float32(hinted) == sent:
        return hinted
    return _shortest_for(price, sent)


def stated_amount(value: object) -> Decimal | None:
    """An amount Yahoo states that is not a price, such as a dividend, or None if it
    is not a usable one.

    It is taken as written. Only one written with more than ``MAX_STATED_PLACES``
    decimal places is rounded, to seven significant digits: 0.30000000000000004
    is 0.3.
    """
    amount = positive_decimal(value)
    if amount is None:
        return None
    if -int(amount.as_tuple().exponent) <= MAX_STATED_PLACES:
        return plain(amount)
    return plain(_FLOAT32_DIGITS.plus(amount))


def amount_before_splits(stated: Decimal, splits_since: Fraction) -> Decimal:
    """The amount that was paid for each share, from the one Yahoo states for it.

    Yahoo divides an amount by every split since, and ``splits_since`` is what it
    divided by: new shares for each old one, all those splits multiplied. The
    product is exact. But Yahoo rounded after dividing, to the places ``stated`` is
    written with and to no fewer than ``STATED_AMOUNT_PLACES``, so the product is
    only known to within half a unit of that last place, times ``splits_since``.
    The amount paid is taken to be the decimal with the fewest places that lies
    that close: 0.000536, divided by 224, is 0.120064 give or take 0.000112, and
    0.12 was paid. An amount no split has touched is returned as it is.
    """
    if splits_since == 1:
        return stated
    places = max(-int(stated.as_tuple().exponent), STATED_AMOUNT_PLACES)
    exact = Fraction(stated) * splits_since
    slack = splits_since / (2 * 10**places)
    for fewer in range(_MAX_RESTORED_PLACES):
        units = round(exact * 10**fewer)
        if units > 0 and abs(Fraction(units, 10**fewer) - exact) <= slack:
            return plain(Decimal(units).scaleb(-fewer))
    return plain(Decimal(round(exact * 10**_MAX_RESTORED_PLACES)).scaleb(-_MAX_RESTORED_PLACES))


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
