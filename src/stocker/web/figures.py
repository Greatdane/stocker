"""The one place the pages round money and mark it.

A service hands over exact figures. What is here rounds them for printing, writes them
the way the locale does, and says which way each one points. A page prints what it is
given: no template rounds, adds or formats a figure itself.

What is printed adds up as printed, by the rules of ``cli_portfolio._gain_line``, which
the command line prints by: the value and the cost are each rounded, the gain is the
difference of the two as rounded, and its parts are rounded together to add up to it.
A test holds the two against each other.

Two kinds of amount are kept apart. A total (a value, a cost, a gain, a day's change of
a holding) is rounded to the decimals its currency is written with: ``money`` and
``change``. A price per share is not rounded to them, as a move of 0.4p would vanish
and a price of 2,845.5 yen would be 2,846: ``price`` writes every one, a quote, a cost
per share, a target and the difference of two prices alike, cut for reading, so that
the same price is the same string on every page. ``per_share`` gives it in full too.

Nothing here reads the database or the clock, and nothing here knows about HTML: the
arrow, the colour and the brackets round a mark are the templates'.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from stocker.domain.dividend_maths import with_dividends
from stocker.domain.exact import MAX_PLACES, divide, maths
from stocker.domain.gains import Amount, Gain, Realised, display_parts
from stocker.i18n import (
    QUOTED_PATTERNS,
    _,
    currency_places,
    format_date,
    format_money,
    format_money_in_full,
    format_number,
    format_percent,
    format_quoted,
)
from stocker.services.holdings import DayChange, Holding, MissingRate, figures_missing

Direction = Literal["up", "down", "flat"]

_SMALLEST_PLACE = Decimal(1).scaleb(-MAX_PLACES)
# A per-share cost of 1 or more: this many decimals beyond the currency's, and never
# fewer than the least. Below 1: this many digits that say something.
_PER_SHARE_EXTRA_PLACES = 2
_PER_SHARE_LEAST_PLACES = 4
_PER_SHARE_DIGITS = 6
# A share of a whole is printed to one decimal: there are a thousand tenths in 100%.
_TENTHS = 1000


@dataclass(frozen=True)
class Money:
    # As ``format_money`` writes ``amount``: "£3,280.00", "-£72.71".
    text: str
    # As printed: rounded to the currency's decimals, and never a zero below nothing.
    # (Of a price per share, from ``price_change``: exact, and not rounded at all.)
    amount: Decimal
    currency: str


@dataclass(frozen=True)
class Marks:
    estimated: bool
    provisional: bool
    # "", "estimated", "a recent day's rate, not final", or both: without brackets.
    text: str


@dataclass(frozen=True)
class Change:
    """An amount with a direction: printed as an arrow and a size."""

    # By the sign of the amount as printed, and "flat" when it prints as zero.
    direction: Direction
    # The size, never signed: "£510.00".
    money: Money
    # The size: "18.41%". None when there is nothing to take it of.
    percent: str | None


@dataclass(frozen=True)
class Part:
    kind: Literal["price", "fx", "dividends"]
    # Signed.
    money: Money
    direction: Direction


@dataclass(frozen=True)
class GainView:
    value: Money
    cost: Money
    total: Change
    # () when nothing came from exchange rates and no dividends are counted.
    parts: tuple[Part, ...]
    # Of the gain, and of the dividends counted in it.
    marks: Marks
    cost_marks: Marks


@dataclass(frozen=True)
class SoldView:
    total: Change
    # The part of it that is dividends, when they are counted in it.
    dividends: Money | None
    marks: Marks


def _rounded(value: Decimal, currency: str) -> Decimal:
    """``value`` to the decimals ``currency`` is written with, and never a zero below nothing."""
    with maths():
        rounded = value.quantize(Decimal(1).scaleb(-currency_places(currency)))
    return abs(rounded) if rounded.is_zero() else rounded


def _direction(value: Decimal) -> Direction:
    if value.is_zero():
        return "flat"
    return "down" if value.is_signed() else "up"


def _percent(value: Decimal, of: Decimal | None, locale: str) -> str | None:
    """The size of ``value`` as a percentage of ``of``, from the exact figures."""
    if of is None or of.is_zero():
        return None
    with maths():
        percent = abs(divide(value, of)) * 100
    return format_percent(percent, locale)


def money(value: Decimal, currency: str, *, locale: str) -> Money:
    """A worked-out amount, rounded to its currency's decimals."""
    rounded = _rounded(value, currency)
    return Money(format_money(rounded, currency, locale), rounded, currency)


def marks(*, estimated: bool, provisional: bool) -> Marks:
    """What to say of a figure an exchange rate of the past, or one not final, went into.

    The words are the ones ``cli_portfolio._marked`` puts in brackets.
    """
    # Not "today's": yesterday's rate is not final either.
    if estimated and provisional:
        text = _("estimated; a recent day's rate, not final")
    elif provisional:
        text = _("a recent day's rate, not final")
    elif estimated:
        text = _("estimated")
    else:
        text = ""
    return Marks(estimated, provisional, text)


def marked(text: str, marks: Marks) -> str:
    """A figure with its marks after it in brackets, for one that stands inside a sentence.

    A figure on its own line is marked by the template, which styles the mark.
    """
    if not marks.text:
        return text
    return _("{figure} ({mark})").format(figure=text, mark=marks.text)


def change(value: Decimal, currency: str, *, of: Decimal | None = None, locale: str) -> Change:
    """A total that went up or down: its size, its direction and, of ``of``, its percentage.

    The direction is of the amount as printed, so one that prints as zero is flat. The
    percentage is ``value`` over ``of``, of the exact figures. For totals only: a change
    in a price per share is ``price_change``'s, which rounds nothing away.
    """
    rounded = _rounded(value, currency)
    return Change(
        _direction(rounded),
        money(abs(rounded), currency, locale=locale),
        _percent(value, of, locale),
    )


def price_change(
    value: Decimal, currency: str, unit_scale: int, *, of: Decimal | None, locale: str
) -> Change:
    """A change in a price per share: the day's move, how far a price is from a target.

    Never rounded to the currency's decimals, where a move of 0.4p would be nothing and
    one of 12.5 yen would be 12. The direction is of the exact figure and is flat only
    at exactly zero, and ``Change.money.amount`` is the exact size, in the major unit of
    ``currency``. The size is written as ``price`` writes a price.
    """
    size = abs(value)
    text = price(size, currency, unit_scale=unit_scale, locale=locale)
    return Change(_direction(value), Money(text, size, currency), _percent(value, of, locale))


def _quoted_in_a_smaller_unit(currency: str, unit_scale: int) -> bool:
    """Whether a price is written in a unit smaller than ``currency``, as ``format_quoted`` can."""
    return unit_scale != 1 and (currency, unit_scale) in QUOTED_PATTERNS


def _cut_for_reading(value: Decimal, currency: str) -> Decimal:
    """A price per share, or a difference of two, with as many decimals as are read.

    Of 1 or more: the currency's decimals and two more, and never fewer than four. Of
    less than 1: six digits that say something. Never past eighteen places.
    """
    with maths():
        if abs(value) >= 1:
            places = max(
                currency_places(currency) + _PER_SHARE_EXTRA_PLACES, _PER_SHARE_LEAST_PLACES
            )
        elif value.is_zero():
            places = currency_places(currency)
        else:
            # ``adjusted`` is where the first digit that is not zero stands: -5 in 0.0000123.
            places = _PER_SHARE_DIGITS - 1 - value.adjusted()
        return value.quantize(Decimal(1).scaleb(-min(places, MAX_PLACES)))


def gain_view(
    gain: Gain, *, in_parts: bool, dividends: Amount | None = None, locale: str
) -> GainView:
    """The gain on what is held, as ``cli_portfolio._gain_line`` prints it, step for step.

    With ``dividends``, the dividends that are counted in it, they are in the total and
    are its last part. The part from the share price is there whenever another part is
    beside it, and the part from exchange rates only when ``in_parts``.

    The value and the cost are each rounded, so the gain is the rounded value less the
    rounded cost. The dividends are rounded and added. The parts from the share price
    and from exchange rates are rounded together to add up to the value less the cost.
    The percentage is of the exact figures, and of what was paid.
    """
    currency = gain.currency
    counted = with_dividends(gain, Decimal(0) if dividends is None else dividends.value, count=True)
    value = money(gain.value, currency, locale=locale)
    cost = money(gain.cost, currency, locale=locale)
    with maths():
        value_less_cost = value.amount - cost.amount
        from_dividends = _rounded(counted.dividends, currency)
        total = value_less_cost + from_dividends
    from_price, from_rates = display_parts(
        value_less_cost, [counted.price, counted.fx], currency_places(currency)
    )[1]
    shown = _rounded(total, currency)
    parts: list[Part] = []
    if in_parts or dividends is not None:
        parts.append(_part("price", from_price, currency, locale))
    if in_parts:
        parts.append(_part("fx", from_rates, currency, locale))
    if dividends is not None:
        parts.append(_part("dividends", from_dividends, currency, locale))
    return GainView(
        value=value,
        cost=cost,
        total=Change(
            _direction(shown),
            money(abs(shown), currency, locale=locale),
            _percent(counted.total, gain.cost, locale),
        ),
        parts=tuple(parts),
        marks=marks(
            estimated=gain.estimated or (dividends is not None and dividends.estimated),
            provisional=gain.provisional or (dividends is not None and dividends.provisional),
        ),
        # At the rates of the days it was paid, unless it was paid in this currency.
        cost_marks=marks(estimated=gain.estimated, provisional=gain.provisional),
    )


def _part(
    kind: Literal["price", "fx", "dividends"], value: Decimal, currency: str, locale: str
) -> Part:
    shown = money(value, currency, locale=locale)
    return Part(kind, shown, _direction(shown.amount))


def sold_view(realised: Realised, dividends: Amount | None = None, *, locale: str) -> SoldView:
    """The gain on what was sold, as ``cli_portfolio._sold_line`` prints it.

    With ``dividends``, those counted in it, they are in the total, and how much of it
    they are is given too. It has no percentage.
    """
    currency = realised.currency
    if dividends is None:
        return SoldView(
            change(realised.gain, currency, locale=locale),
            None,
            marks(estimated=realised.estimated, provisional=realised.provisional),
        )
    with maths():
        whole = realised.gain + dividends.value
    total, (_from_sales, from_dividends) = display_parts(
        whole, [realised.gain, dividends.value], currency_places(currency)
    )
    return SoldView(
        change(total, currency, locale=locale),
        money(from_dividends, currency, locale=locale),
        marks(
            estimated=realised.estimated or dividends.estimated,
            provisional=realised.provisional or dividends.provisional,
        ),
    )


def day_view(day: DayChange, *, locale: str) -> Change:
    """What today's price moves came to, and as a percentage of the worth before them."""
    return change(day.amount, day.currency, of=day.before, locale=locale)


def per_share(
    value: Decimal, currency: str, *, unit_scale: int = 1, locale: str
) -> tuple[str, str]:
    """A cost per share, cut for reading, and in full.

    Cut: of 1 or more, to the currency's decimals and two more, and never fewer than
    four; of less than 1, to six digits that say something; never past eighteen places.
    In full: to eighteen places, which is as far as a typed value goes. Zeros at the end
    beyond the currency's decimals are dropped from both.

    ``value`` is in the major unit of ``currency``. Of a share its market quotes in a
    smaller unit (``unit_scale`` above 1) both are rounded so and then written in that
    unit: 0.7664 pounds is ``76.64p``.
    """
    with maths():
        full = value.quantize(_SMALLEST_PLACE)
    return (
        price(value, currency, unit_scale=unit_scale, locale=locale),
        _as_quoted(full, currency, unit_scale, locale),
    )


def price(value: Decimal, currency: str, *, unit_scale: int = 1, locale: str) -> str:
    """A price per share, or a difference of two, cut for reading, as its market quotes it.

    The one way every page writes one: a quote, the price before the open, a close on
    the chart, a cost per share, an alert's target and how far a price is from it. So
    the same price is the same string wherever it is. ``value`` is in the major unit
    of ``currency``; cut as ``per_share`` says.
    """
    return _as_quoted(_cut_for_reading(value, currency), currency, unit_scale, locale)


def _as_quoted(value: Decimal, currency: str, unit_scale: int, locale: str) -> str:
    """``value`` written in the unit its market quotes in, with every digit it has."""
    if _quoted_in_a_smaller_unit(currency, unit_scale):
        return format_quoted(value, currency, unit_scale, locale)
    # Not ``format_quoted``, whose major form rounds to the currency's decimals.
    return format_money_in_full(value, currency, locale)


def quantity(value: Decimal, *, locale: str) -> str:
    """How many are held, as the command line writes "Held"."""
    with maths():
        # A count that was worked out carries thirty places: none of its zeros is shown.
        shown = value.quantize(_SMALLEST_PLACE).normalize()
    return format_number(shown, locale, MAX_PLACES)


def missing_rate(rate: MissingRate, *, locale: str) -> str:
    """Why a rate is not there. That no source had it is said of when it was asked, no more."""
    pair = {"base": rate.base, "quote": rate.quote}
    if rate.on is None:
        if rate.why == "none":
            return _("No source had a current rate from {base} to {quote} when asked.").format(
                **pair
            )
        return _(
            "The current rate from {base} to {quote} could not be asked for just now. "
            "Try again later."
        ).format(**pair)
    day = format_date(rate.on, locale)
    if rate.why == "none":
        return _("No source had a rate from {base} to {quote} for {day} when asked.").format(
            day=day, **pair
        )
    return _(
        "The rate from {base} to {quote} for {day} could not be asked for just now. "
        "Try again later."
    ).format(day=day, **pair)


def left_out(holding: Holding, instrument: str, portfolio: str, *, locale: str) -> str:
    """Which totals a holding is not in, and every reason why.

    As ``cli_portfolio._left_out_line`` has it, without the commands it names. A holding
    whose value is known though its gain is not says what it is worth as well.
    """
    where = {"instrument": instrument, "portfolio": portfolio}
    held, sold = figures_missing(holding)
    if held and sold:
        what = _("{instrument} in {portfolio} is left out of both totals.")
    elif sold:
        what = _("{instrument} in {portfolio} is left out of the gain from shares you sold.")
    else:
        what = _("{instrument} in {portfolio} is left out of the gain since you bought.")
    sentences = [what.format(**where)]
    quote = holding.quote
    for found in holding.problems:
        if found == "oversold":
            sentences.append(
                _(
                    "A sell of it is for more than was held at the time: check its trades, "
                    "and whether a split of it is missing."
                )
            )
        elif found == "no_price":
            sentences.append(_("No price could be had for it just now."))
        elif found == "currency_mismatch" and quote is not None:
            sentences.append(
                _("Its price came in {got} and not in {expected}, so it is not used.").format(
                    got=quote.currency, expected=holding.quote_currency
                )
            )
    sentences.extend(missing_rate(rate, locale=locale) for rate in holding.missing_rates)
    worth = holding.value
    if worth is not None and holding.gain is None:
        sentences.append(
            _("It is worth {value} at today's price, which is not in the total.").format(
                value=money(worth.value, worth.currency, locale=locale).text
            )
        )
    return " ".join(sentences)


def shares_of(values: Sequence[Decimal], *, locale: str) -> tuple[str, ...]:
    """Each of ``values`` as a percentage of their sum, to one decimal, adding up to 100%.

    By largest remainder: each share is rounded down to a tenth, and the tenths then
    missing from 100% go one at a time to the shares that lost most by it. Of two that
    lost the same, the larger value comes first, and then the one given first.
    Nothing, or values that add up to nothing, have no shares: ``()``.

    Raises ``ValueError`` for a value below zero, which is no share of anything.
    """
    if any(value < 0 for value in values):
        raise ValueError("a share of a whole cannot be taken of a value below zero")
    whole = sum((Fraction(value) for value in values), Fraction(0))
    if whole == 0:
        return ()
    exact = [Fraction(value) * _TENTHS / whole for value in values]
    tenths = [share.numerator // share.denominator for share in exact]
    by_what_was_lost = sorted(
        range(len(values)), key=lambda at: (tenths[at] - exact[at], -exact[at], at)
    )
    for at in by_what_was_lost[: _TENTHS - sum(tenths)]:
        tenths[at] += 1
    return tuple(format_percent(Decimal(count) / 10, locale) for count in tenths)
