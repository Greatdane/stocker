"""Translation and locale-aware formatting.

Every string shown to a user passes through ``_`` (or ``{% trans %}`` in a
template), and every number, money amount, percentage and date through the
``format_*`` helpers here.
"""

import unicodedata
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from babel import Locale, dates, numbers
from jinja2 import Environment, FileSystemLoader

from stocker.config import Settings

TEMPLATES_DIR = Path(__file__).parent / "web" / "templates"

_PERCENT_PLACES = Decimal("0.01")


def _(message: str) -> str:
    """Mark ``message`` for translation and return it translated.

    There is no catalog yet, so the message comes back unchanged. This is the
    single place a catalog is plugged in for Python code.
    """
    return message


class PriceError(ValueError):
    """Text a user typed could not be read as a price. ``message`` is safe to show them."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def format_money(amount: Decimal, currency: str, locale: str) -> str:
    """Format ``amount`` with the currency's standard number of decimals.

    An amount smaller than one unit with more decimals than that (a sub-cent
    crypto price) keeps all of its digits instead of rounding to zero.
    """
    places = -int(amount.as_tuple().exponent) if amount.is_finite() else 0
    is_small_and_precise = abs(amount) < 1 and places > numbers.get_currency_precision(currency)
    return numbers.format_currency(
        amount,
        currency,
        locale=locale,
        currency_digits=True,
        decimal_quantization=not is_small_and_precise,
    )


def format_number(value: Decimal, locale: str, max_places: int = 8) -> str:
    """Format ``value`` with at most ``max_places`` decimals.

    Trailing zeros the value carries are kept up to two places (``76.50``) and
    dropped beyond that.
    """
    places = max(-int(value.as_tuple().exponent), 0)
    pattern = numbers.parse_pattern(Locale.parse(locale).decimal_formats[None].pattern)
    pattern.frac_prec = (min(places, 2, max_places), max_places)
    return str(pattern.apply(value, locale))


def format_percent(value: Decimal, locale: str) -> str:
    """Format a percentage with up to two decimals. ``Decimal("9.6")`` means 9.6%."""
    fraction = value.quantize(_PERCENT_PLACES) / 100
    return numbers.format_percent(fraction, locale=locale, decimal_quantization=False)


def format_when(moment: datetime, locale: str, tz: str) -> str:
    """Format a timezone-aware ``moment`` as a date and time in the ``tz`` timezone."""
    return dates.format_datetime(
        moment, format="medium", tzinfo=dates.get_timezone(tz), locale=locale
    )


def parse_price(text: str, locale: str) -> Decimal:
    """Read a price a user typed, written the way ``locale`` writes numbers.

    Currency symbols and surrounding whitespace are ignored. Anything that is
    not a plain number above zero raises ``PriceError``.
    """
    error = PriceError(_("Enter a price above zero, like 76.50."))
    cleaned = "".join(ch for ch in text if unicodedata.category(ch) != "Sc").strip()
    # Babel would read "1e3", "NaN" and "Infinity" as numbers; a typed price has no letters.
    if any(ch.isalpha() for ch in cleaned):
        raise error
    try:
        value = numbers.parse_decimal(cleaned, locale=locale, strict=True)
    except numbers.NumberFormatError:
        raise error from None
    if not value.is_finite() or value <= 0:
        raise error
    return value


def make_jinja_env(settings: Settings) -> Environment:
    """Build the template environment: escaping on, translation and format filters installed."""
    env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        extensions=["jinja2.ext.i18n"],
    )
    env.install_null_translations(newstyle=True)  # type: ignore[attr-defined]

    locale = settings.locale

    def money(amount: Decimal, currency: str) -> str:
        return format_money(amount, currency, locale)

    def number(value: Decimal, max_places: int = 8) -> str:
        return format_number(value, locale, max_places)

    def percent(value: Decimal) -> str:
        return format_percent(value, locale)

    def when(moment: datetime, tz: str = "UTC") -> str:
        return format_when(moment, locale, tz)

    env.filters.update(money=money, number=number, percent=percent, when=when)
    # For <html lang dir>: the language tag and the direction the locale is written in.
    parsed = Locale.parse(locale)
    env.globals.update(lang=locale.replace("_", "-"), dir=parsed.text_direction)
    return env
