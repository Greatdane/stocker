"""Translation and locale-aware formatting.

Every string shown to a user passes through ``_`` (or ``{% trans %}`` in a
template), and every number, money amount, percentage and date through the
``format_*`` helpers here.
"""

import re
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from babel import Locale, dates, numbers
from jinja2 import Environment, FileSystemLoader

from stocker.config import Settings
from stocker.domain.exact import MAX_PLACES, maths

TEMPLATES_DIR = Path(__file__).parent / "web" / "templates"

_PERCENT_PLACES = Decimal("0.01")

# The longest price a user may type: digits before and after the decimal point.
MAX_PRICE_INTEGER_DIGITS = 12
MAX_PRICE_DECIMAL_PLACES = 18


# The units smaller than a currency that some market quotes its prices in, each as its
# currency and how many of the unit make one of it. `_quoted_pattern` writes each one.
QUOTED_PATTERNS: frozenset[tuple[str, int]] = frozenset(
    {("GBP", 100), ("ZAR", 100), ("ILS", 100), ("KWD", 1000)}
)


def _(message: str) -> str:
    """Mark ``message`` for translation and return it translated.

    There is no catalog yet, so the message comes back unchanged. This is the
    single place a catalog is plugged in for Python code.
    """
    return message


def ngettext(singular: str, plural: str, count: int) -> str:
    """Mark a message that has a count in it for translation, and return the form for
    ``count``, translated.

    There is no catalog yet, so it is English's own rule: ``singular`` for one, and
    ``plural`` for every other count. A catalog brings its language's rule with it.
    """
    return singular if count == 1 else plural


class AmountError(ValueError):
    """An amount typed into a form that cannot be read. ``message`` says so to the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class DayError(ValueError):
    """A day typed into a form that cannot be read. ``message`` says so to the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class PriceError(ValueError):
    """Text a user typed could not be read as a price. ``message`` is safe to show them."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# No locale has a short form for an amount under a thousand.
_SHORTENED_FROM = 1000
# How many decimals of a shortened figure are kept.
_COMPACT_PLACES = 2


@contextmanager
def _room_for(value: Decimal) -> Iterator[None]:
    """Decimal arithmetic precise enough to format ``value``, however long it is.

    Raises ``ValueError`` for NaN and the infinities, which have no written form here.
    """
    if not value.is_finite():
        raise ValueError(f"only a finite number can be formatted, not {value}")
    _sign, digits, exponent = value.as_tuple()
    with localcontext() as context:
        # Every digit of the value, its zeros on either side, and room to spare for rounding.
        context.prec = max(context.prec, len(digits) + abs(int(exponent)) + 10)
        yield


def format_money(amount: Decimal, currency: str, locale: str) -> str:
    """Format ``amount`` with the currency's standard number of decimals.

    An amount smaller than one unit with more decimals than that (a sub-cent
    crypto price) keeps all of its digits instead of rounding to zero.
    Raises ``ValueError`` if ``amount`` is not finite.
    """
    with _room_for(amount):
        places = -int(amount.as_tuple().exponent)
        is_small_and_precise = abs(amount) < 1 and places > numbers.get_currency_precision(currency)
        return numbers.format_currency(
            amount,
            currency,
            locale=locale,
            currency_digits=True,
            decimal_quantization=not is_small_and_precise,
        )


def _to_its_unit(
    amount: Decimal, formats: Mapping[str, Mapping[str, str | numbers.NumberPattern]]
) -> Decimal | None:
    """``amount`` rounded to the two decimals of the unit the locale shortens it to.

    ``formats`` is the locale's short forms, by plural form and then by size. Rounded
    here, before it is written, 999,999 is a million and is written as one: left to
    the formatter it would be a thousand thousands. None when the locale has no short
    form for an amount of this size.
    """
    patterns = formats["other"]
    for size in sorted((int(key) for key in patterns), reverse=True):
        if abs(amount) < size:
            continue
        pattern = numbers.parse_pattern(patterns[str(size)]).pattern
        if pattern == "0":
            return None
        # A pattern with three zeros is of hundreds of its unit: the unit is a
        # hundredth of the size it is listed under.
        unit: int = size // 10 ** (pattern.count("0") - 1)
        return round(amount / unit, _COMPACT_PLACES) * unit
    return None


def format_compact_money(amount: Decimal, currency: str, locale: str) -> str:
    """Format a large ``amount`` shortly, as the locale does: ``€38.19B``, ``£20B``, ``£950K``.

    At most two decimals of the shortened figure are kept, and none that are zero. For
    a company's market value, where the last pound does not matter. A figure that
    rounds up to the next unit is written in that unit: ``£1M``, never ``£1000K``. An
    amount too small to shorten (under a thousand), and one of a size the locale has
    no short form for, is written as ``format_money`` writes it.
    Raises ``ValueError`` if ``amount`` is not finite.
    """
    with _room_for(amount):
        if abs(amount) < _SHORTENED_FROM:
            return format_money(amount, currency, locale)
        rounded = _to_its_unit(amount, Locale.parse(locale).compact_currency_formats["short"])
        if rounded is None:
            return format_money(amount, currency, locale)
        return numbers.format_compact_currency(
            rounded, currency, locale=locale, fraction_digits=_COMPACT_PLACES
        )


def format_compact(value: int, locale: str) -> str:
    """Format a large count shortly, as the locale does: ``1.24M``, ``950.5K``.

    At most two decimals of the shortened figure are kept, and none that are zero. For
    how many shares changed hands in a day. A count the locale has no short form for
    is written out whole.
    """
    count = Decimal(value)
    with _room_for(count):
        rounded = _to_its_unit(count, Locale.parse(locale).compact_decimal_formats["short"])
        if rounded is None:
            return numbers.format_decimal(value, locale=locale)
        return numbers.format_compact_decimal(
            rounded, locale=locale, fraction_digits=_COMPACT_PLACES
        )


def currency_places(currency: str) -> int:
    """How many decimals ``currency`` is written with: 2 for pounds, none for yen.

    What a worked-out amount is rounded to before ``format_money`` is given it.
    """
    return int(numbers.get_currency_precision(currency))


def format_money_in_full(amount: Decimal, currency: str, locale: str) -> str:
    """Format ``amount`` with every decimal it has, and the currency's standard number at least.

    For money shown as it was typed, a price of 123.4567 a share say, which
    ``format_money`` would round. Zeros at the end beyond the standard number are
    dropped. Raises ``ValueError`` if ``amount`` is not finite.
    """
    with _room_for(amount):
        return numbers.format_currency(
            amount, currency, locale=locale, currency_digits=True, decimal_quantization=False
        )


def _quoted_pattern(currency: str, unit_scale: int) -> str | None:
    """How a price in the unit that is ``unit_scale`` to one of ``currency`` is written.

    None for a unit there is no way of writing. Each pattern is spelt out here, so that
    each is found for translation and comes with what its unit is.
    """
    unit = (currency, unit_scale)
    if unit == ("GBP", 100):
        # Translators: a price in British pence, a hundredth of a pound: "74.2p".
        return _("{amount}p")
    if unit == ("ZAR", 100):
        # Translators: a price in South African cents, a hundredth of a rand: "150c".
        return _("{amount}c")
    if unit == ("ILS", 100):
        # Translators: a price in Israeli agorot, a hundredth of a shekel: "123.4 ag.".
        return _("{amount} ag.")
    if unit == ("KWD", 1000):
        # Translators: a price in Kuwaiti fils, a thousandth of a dinar: "250.5 fils".
        return _("{amount} fils")
    return None


def format_quoted(price: Decimal, currency: str, unit_scale: int, locale: str) -> str:
    """Format a price per share the way its market quotes it: ``74.2p`` for 0.742 pounds.

    ``price`` is in the major unit of ``currency``, as every stored price is, and
    ``unit_scale`` is how many of the quoted unit make one of it. In the quoted unit
    the price keeps every digit it has, and no zeros at its end. Quoted in the major
    unit, or in a unit there is no way of writing, it is as ``format_money`` has it.

    It is for a price per share only: a total is always in the major unit.
    Raises ``ValueError`` if ``price`` is not finite.
    """
    pattern = None if unit_scale == 1 else _quoted_pattern(currency, unit_scale)
    if pattern is None:
        return format_money(price, currency, locale)
    with maths():
        quoted = (price * unit_scale).normalize()
    if quoted.is_zero():
        # Never a zero below nothing.
        quoted = abs(quoted)
    return pattern.format(amount=format_number(quoted, locale, MAX_PRICE_DECIMAL_PLACES))


# A price per share of 1 or more: this many decimals beyond the currency's, and never
# fewer than the least. Below 1: this many digits that say something.
_PRICE_EXTRA_PLACES = 2
_PRICE_LEAST_PLACES = 4
_PRICE_DIGITS = 6


def _cut_for_reading(value: Decimal, currency: str) -> Decimal:
    """A price per share, or a difference of two, with as many decimals as are read.

    Of 1 or more: the currency's decimals and two more, and never fewer than four. Of
    less than 1: six digits that say something. Never past eighteen places.
    """
    with maths():
        if abs(value) >= 1:
            places = max(currency_places(currency) + _PRICE_EXTRA_PLACES, _PRICE_LEAST_PLACES)
        elif value.is_zero():
            places = currency_places(currency)
        else:
            # ``adjusted`` is where the first digit that is not zero stands: -5 in 0.0000123.
            places = _PRICE_DIGITS - 1 - value.adjusted()
        return value.quantize(Decimal(1).scaleb(-min(places, MAX_PLACES)))


def format_price_in_full(value: Decimal, currency: str, locale: str, *, unit_scale: int = 1) -> str:
    """A price per share in the unit its market quotes in, with every digit it has.

    ``value`` is in the major unit of ``currency``. Nothing is rounded here: what is
    given is what is written, less the zeros at its end beyond the currency's decimals.
    """
    if unit_scale != 1 and (currency, unit_scale) in QUOTED_PATTERNS:
        return format_quoted(value, currency, unit_scale, locale)
    # Not ``format_quoted``, whose major form rounds to the currency's decimals.
    return format_money_in_full(value, currency, locale)


def format_price(value: Decimal, currency: str, locale: str, *, unit_scale: int = 1) -> str:
    """A price per share, or a difference of two, cut for reading, as its market quotes it.

    The one way a price per share is written, in a page and in a message alike: a
    quote, a cost per share, an alert's target and how far a price is from it. So the
    same price is the same string wherever it is. It is never rounded to the
    currency's decimals, where a move of 0.4p would vanish and 2,845.5 yen would be
    2,846. ``value`` is in the major unit of ``currency``, and of a share its market
    quotes in a smaller unit (``unit_scale`` above 1) it is written in that unit:
    0.742 pounds is ``74.2p``.

    Cut: of 1 or more, to the currency's decimals and two more, and never fewer than
    four; of less than 1, to six digits that say something; never past eighteen
    places. Zeros at the end beyond the currency's decimals are dropped.
    """
    return format_price_in_full(
        _cut_for_reading(value, currency), currency, locale, unit_scale=unit_scale
    )


def format_number(value: Decimal, locale: str, max_places: int = 8) -> str:
    """Format ``value`` with at most ``max_places`` decimals.

    Trailing zeros the value carries are kept up to two places (``76.50``) and
    dropped beyond that. Raises ``ValueError`` if ``value`` is not finite.
    """
    with _room_for(value):
        places = max(-int(value.as_tuple().exponent), 0)
        pattern = numbers.parse_pattern(Locale.parse(locale).decimal_formats[None].pattern)
        pattern.frac_prec = (min(places, 2, max_places), max_places)
        return str(pattern.apply(value, locale))


def format_percent(value: Decimal, locale: str) -> str:
    """Format a percentage with up to two decimals. ``Decimal("9.6")`` means 9.6%.

    Raises ``ValueError`` if ``value`` is not finite.
    """
    with _room_for(value):
        fraction = value.quantize(_PERCENT_PLACES) / 100
        return numbers.format_percent(fraction, locale=locale, decimal_quantization=False)


def format_when(moment: datetime, locale: str, tz: str) -> str:
    """Format a timezone-aware ``moment`` in the ``tz`` timezone, to the minute.

    The result names the zone ("13 Nov 2026, 14:05 UTC"), so that a time kept
    in a message is never mistaken for the reader's own.
    """
    zone = dates.get_timezone(tz)
    parsed = Locale.parse(locale)
    time = dates.format_time(
        moment, format=f"{parsed.time_formats['short'].pattern} z", tzinfo=zone, locale=locale
    )
    date = dates.format_date(moment.astimezone(zone), format="medium", locale=locale)
    # The locale's own way of joining a date and a time: "{1}, {0}" in English.
    joined = str(dates.get_datetime_format("medium", locale=locale)).replace("'", "")
    return joined.replace("{0}", time).replace("{1}", date)


def format_time(moment: datetime, locale: str, tz: str) -> str:
    """The time of day of a timezone-aware ``moment`` in the ``tz`` timezone ("17:35").

    The zone is not named: say whose time it is beside it, or use ``format_when``.
    """
    return dates.format_time(moment, format="short", tzinfo=dates.get_timezone(tz), locale=locale)


def format_zone(moment: datetime, locale: str, tz: str) -> str | None:
    """The short name ``locale`` has for the time ``tz`` keeps at ``moment``: "CET", "+0900".

    It is what ``format_when`` ends with. None when the locale has nothing short and
    would write the name out ("Eastern Standard Time" in British English): whose time
    it is, is then better said another way.
    """
    local = moment.astimezone(dates.get_timezone(tz))
    short = dates.get_timezone_name(local, width="short", locale=locale)
    return None if short == dates.get_timezone_name(local, width="long", locale=locale) else short


def format_weekday(moment: datetime, locale: str, tz: str) -> str:
    """The day of the week a timezone-aware ``moment`` falls on in the ``tz`` timezone."""
    local = moment.astimezone(dates.get_timezone(tz))
    return dates.format_date(local, format="EEEE", locale=locale)


_ONE_MINUTE = timedelta(minutes=1)


def format_countdown(delta: timedelta, locale: str) -> str:
    """How long ``delta`` is, in its two largest units: "5m", "4h 05m", "2d 3h".

    A started minute counts as a whole one, so what is 20 seconds away is "1m" away
    and only what is due is "0m". With days in it, the minutes are left off. A time
    that has passed is "0m", never a negative wait.
    """
    minutes = max(-(-delta // _ONE_MINUTE), 0)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)

    def whole(count: int, pattern: str = "0") -> str:
        return numbers.format_decimal(count, format=pattern, locale=locale)

    if days:
        return _("{days}d {hours}h").format(days=whole(days), hours=whole(hours))
    if hours:
        return _("{hours}h {minutes}m").format(hours=whole(hours), minutes=whole(minutes, "00"))
    return _("{minutes}m").format(minutes=whole(minutes))


def format_date(day: date, locale: str) -> str:
    """Format a calendar day the way ``format_when`` writes its date ("13 Nov 2026")."""
    return dates.format_date(day, format="medium", locale=locale)


def format_day(day: date, locale: str) -> str:
    """A calendar day without its year ("2 Jan"), for where the year is said nearby."""
    return dates.format_skeleton("MMMd", day, locale=locale)


def format_weekday_and_day(day: date, locale: str) -> str:
    """A calendar day by its weekday, without its year: "Friday 14 November".

    For a day near enough to today that the weekday says which. It is the locale's
    own order and punctuation, with the weekday written out.
    """
    # Every locale has this one, with the weekday and the month short: both are
    # written out here, where they stand.
    pattern = str(Locale.parse(locale).datetime_skeletons["MMMEd"])
    pattern = re.sub(r"E+|c+", "EEEE", pattern)
    pattern = re.sub(r"M{3,}|L{3,}", "MMMM", pattern)
    return dates.format_date(day, format=pattern, locale=locale)


def format_month(day: date, locale: str) -> str:
    """The month ``day`` is in, with its year ("Jan 2026")."""
    return dates.format_skeleton("yMMM", day, locale=locale)


def format_credit(credit: str, url: str) -> str:
    """The credit a source asks for, with the address it is to link to, as plain text.

    The wording is the source's own, and is not translated: only how the two are set
    side by side is.
    """
    return _("{credit} ({url})").format(credit=credit, url=url)


# The digits of a typed number.
_DIGITS = "0123456789"


def _typed_number(text: str, locale: str) -> Decimal | None:
    """The number a user typed, written the way ``locale`` writes numbers. None for what
    is not one, and for one too long to be stored exactly.

    Currency symbols and surrounding whitespace are ignored. Its digits are 0 to 9 and
    no others, in every locale: those are the digits stocker writes.
    """
    cleaned = "".join(ch for ch in text if unicodedata.category(ch) != "Sc").strip()
    # Babel would read "1e3", "NaN" and "Infinity" as numbers; a typed number has no letters.
    if any(ch.isalpha() for ch in cleaned):
        return None
    # It would read the digits of any script too (full-width "1234" as 1234), and an underscore
    # among them ("1_000" as 1000).
    if "_" in cleaned:
        return None
    if any(unicodedata.category(ch) == "Nd" and ch not in _DIGITS for ch in cleaned):
        return None
    try:
        value = numbers.parse_decimal(cleaned, locale=locale, strict=True)
    except numbers.NumberFormatError:
        return None
    if not value.is_finite():
        return None
    integer_digits = value.adjusted() + 1
    decimal_places = -int(value.as_tuple().exponent)
    if integer_digits > MAX_PRICE_INTEGER_DIGITS or decimal_places > MAX_PRICE_DECIMAL_PLACES:
        return None
    return value


def parse_price(text: str, locale: str) -> Decimal:
    """Read a price a user typed, written the way ``locale`` writes numbers.

    Currency symbols and surrounding whitespace are ignored. Anything that is
    not a plain number above zero raises ``PriceError``, and so does a number
    with more than 12 digits before the decimal point or more than 18 after it.
    """
    value = _typed_number(text, locale)
    if value is None or value <= 0:
        raise PriceError(_("Enter a price above zero, like 76.50."))
    return value


def parse_amount(text: str, locale: str, *, allow_zero: bool = True) -> Decimal:
    """Read an amount a user typed, written the way ``locale`` writes numbers.

    As ``parse_price`` reads a price, but nothing is a valid amount unless
    ``allow_zero`` is False: the tax withheld from a dividend can be none. Anything
    that is not a plain number, or is below zero, raises ``AmountError``, and so does
    a number with more than 12 digits before the decimal point or more than 18 after it.
    """
    value = _typed_number(text, locale)
    if allow_zero:
        if value is None or value < 0:
            raise AmountError(_("Enter an amount, like 21.93."))
    elif value is None or value <= 0:
        raise AmountError(_("Enter an amount above zero, like 21.93."))
    return value


def format_typed(value: Decimal, locale: str) -> str:
    """A number as it is typed into a field in ``locale``: its decimal sign, no grouping,
    and no zeros at its end. ``parse_amount`` and ``parse_price`` read it back as it was.
    """
    with _room_for(value):
        return numbers.format_decimal(
            value, format="0." + "#" * MAX_PRICE_DECIMAL_PLACES, locale=locale
        )


# What a date field of a form sends, whatever the locale it is shown in.
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_day(text: str) -> date:
    """Read the day a date field sent: year, month and day, as in 2026-06-10.

    A browser sends that whatever the locale it shows the date in. Anything else, and
    a day no calendar has, raises ``DayError``.
    """
    cleaned = text.strip()
    if _DAY.fullmatch(cleaned) is not None:
        try:
            return date.fromisoformat(cleaned)
        except ValueError:
            pass
    raise DayError(_("Enter a date as year-month-day, like 2026-06-10."))


def make_jinja_env(settings: Settings) -> Environment:
    """Build the template environment: escaping on, translation and format filters installed."""
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        extensions=["jinja2.ext.i18n"],
    )
    env.install_null_translations(newstyle=True)  # type: ignore[attr-defined]

    locale = settings.locale

    def number(value: Decimal, max_places: int = 8) -> str:
        return format_number(value, locale, max_places)

    def percent(value: Decimal) -> str:
        return format_percent(value, locale)

    def when(moment: datetime, tz: str) -> str:
        return format_when(moment, locale, tz)

    env.filters.update(number=number, percent=percent, when=when)
    # For <html lang dir>: the language tag and the direction the locale is written in.
    parsed = Locale.parse(locale)
    env.globals.update(lang=locale.replace("_", "-"), dir=parsed.text_direction)
    return env
