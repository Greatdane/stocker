"""What a form asks, or says, about a price typed for a share quoted in a smaller unit.

A price is typed in the major unit of the stock's currency: pounds, also for a share
quoted in pence. One that looks typed in the smaller unit is asked about before it is
stored (``Question``), and the form says above the field which unit is which
(``unit_hint``). The form of a trade and the form of an alert both do, and neither
has to know the other for it.
"""

from dataclasses import dataclass

from fastapi import Request

from stocker.db.models import Instrument
from stocker.i18n import _, format_money_in_full, format_quoted
from stocker.web.pages import data_of, locale_of


@dataclass(frozen=True)
class Question:
    """What is asked before a price that looks typed in the smaller unit is stored."""

    sentence: str
    # The price that is asked about, as it was typed.
    asked: str
    # The smaller price, as it would be typed, and what the two buttons say.
    meant: str
    use: str
    keep: str


def unit_hint(request: Request, instrument: Instrument) -> str | None:
    """For a share quoted in a smaller unit, its latest price both ways, so that the
    unit the price is typed in is plain. None when no price of it is remembered: no
    source is asked for one for this."""
    if instrument.quote_unit_scale <= 1:
        return None
    quote = data_of(request).quotes.remembered(instrument.id)
    if quote is None or quote.currency != instrument.quote_currency:
        return None
    locale = locale_of(request)
    major = format_money_in_full(quote.price, quote.currency, locale)
    quoted = format_quoted(quote.price, quote.currency, instrument.quote_unit_scale, locale)
    if quoted == major:
        return None
    return _("This share is quoted in a smaller unit: {quoted} is {major}.").format(
        quoted=quoted, major=major
    )
