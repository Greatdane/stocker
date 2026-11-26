"""The form that adds an alert or edits one: what it suggests, asks and reads.

The prices one click fills in, the question asked before a price that looks typed in
pence is stored, and what is read from what was typed. Pure: nothing here reads the
database or asks for a price.

A typed price is in the major unit of the instrument's currency, pounds for a share
quoted in pence, as a trade's is. It is read as it was typed and never rounded. Only
a suggestion is rounded, since it is a price nobody typed: to what the currency is
written with.

What is read here is what only the form can know: what the text in each field says.
What an alert can be is the writer's to say (``services.alerts``), and its refusal is
put beside the field it is about by ``beside``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from stocker.db.models import AfterFire, AlertDirection, AlertKind
from stocker.domain.exact import MAX_PLACES, maths, places
from stocker.i18n import (
    AmountError,
    PriceError,
    _,
    currency_places,
    format_money_in_full,
    format_percent,
    format_typed,
    parse_amount,
    parse_price,
)
from stocker.services.alerts import MAX_DAY_MOVE_PCT, MAX_NOTE_LENGTH, AlertError, NewAlert
from stocker.services.user_settings import AlertDefaults
from stocker.web import figures
from stocker.web.routes_trades import Question

# How far from the price a click suggests, in percent, and how far from the cost.
_STEPS = (5, 10, 20)
_FROM_COST = 20
# A suggestion below 1 keeps this many digits that say something.
_SMALL_DIGITS = 6
# The most a followed rise can be above the cost, in percent; a followed fall is less
# than all of the cost, or its target would be nothing or less.
MAX_FOLLOW_RISE_PCT = Decimal(1000)
_ALL_OF_IT = Decimal(100)


# --- the suggestions -----------------------------------------------------------------------


@dataclass(frozen=True)
class Suggestion:
    """A price one click fills in."""

    # What the button says: "+5%", "20% above your cost", "52-week high".
    text: str
    # The price as it would be typed into the field, in the major unit.
    value: str
    # How far from the cost, as it would be typed: only on a suggestion from the cost,
    # which can be followed.
    follow_pct: str | None
    # The price as every page writes one, to stand beside the button: in pence for a
    # share quoted in pence.
    price: str


def suggested(price: Decimal, percent: int, currency: str) -> Decimal:
    """The price ``percent`` percent from ``price``: above it, or below it for a
    ``percent`` below nothing.

    Of 1 or more it is rounded to the decimals ``currency`` is written with, half up.
    Below 1 it keeps six digits that say something, and never more than eighteen
    places: a price in pence or of a coin would be nothing in two decimals.
    """
    with maths():
        # A hundredth is exact: nothing is divided.
        raw = (price * (100 + percent)).scaleb(-2)
        if raw.is_zero():
            return raw
        if abs(raw) >= 1:
            kept = currency_places(currency)
        else:
            # ``adjusted`` is where the first digit that is not zero stands: -4 in 0.00012.
            kept = min(_SMALL_DIGITS - 1 - raw.adjusted(), MAX_PLACES)
        return raw.quantize(Decimal(1).scaleb(-kept), rounding=ROUND_HALF_UP)


def suggestions(
    direction: AlertDirection,
    price: Decimal | None,
    cost_each: Decimal | None,
    year_low: Decimal | None,
    year_high: Decimal | None,
    currency: str,
    unit_scale: int,
    *,
    locale: str,
) -> tuple[Suggestion, ...]:
    """What one click fills the price with, for an alert in ``direction``.

    For a rise: 5, 10 and 20 percent above ``price``, 20 percent above ``cost_each``,
    and ``year_high``. For a fall the same below, and ``year_low``. Each is left out
    when what it is worked out from is not known, or is nothing: no price, nothing
    held or no cost of it, no year of prices stored. A move within a day has none.

    Every price is in the major unit of ``currency``. One the price has passed already
    is suggested all the same: the form asks before it stores a target already met.
    """
    if direction == "rises_to":
        sign = 1
        step = _("+{percent}")
        from_cost = _("{percent} above your cost")
        of_year, year = _("52-week high"), year_high
    elif direction == "falls_to":
        sign = -1
        # Written by its name: the sign itself in a string is one ruff takes for a hyphen.
        step = _("\N{MINUS SIGN}{percent}")
        from_cost = _("{percent} below your cost")
        of_year, year = _("52-week low"), year_low
    else:
        return ()

    def one(text: str, value: Decimal, follow_pct: str | None = None) -> Suggestion:
        return Suggestion(
            text=text,
            value=format_typed(value, locale),
            follow_pct=follow_pct,
            price=figures.price(value, currency, unit_scale=unit_scale, locale=locale),
        )

    found: list[Suggestion] = []
    if price is not None and price > 0:
        found.extend(
            one(
                step.format(percent=format_percent(Decimal(percent), locale)),
                suggested(price, sign * percent, currency),
            )
            for percent in _STEPS
        )
    if cost_each is not None and cost_each > 0:
        found.append(
            one(
                from_cost.format(percent=format_percent(Decimal(_FROM_COST), locale)),
                suggested(cost_each, sign * _FROM_COST, currency),
                format_typed(Decimal(_FROM_COST), locale),
            )
        )
    if year is not None and year > 0:
        found.append(one(of_year, year))
    return tuple(found)


# --- the question of a price in pence ------------------------------------------------------


def pence_question(
    typed: Decimal, latest: Decimal | None, currency: str, unit_scale: int, *, locale: str
) -> Question | None:
    """What to ask before a target of ``typed`` is stored, when it looks typed in the
    smaller unit its share is quoted in: pence for pounds. None for nothing to ask.

    ``latest`` is the latest price that is remembered, in the major unit of
    ``currency``; ``unit_scale`` is how many of the quoted unit make one of it. The
    rule is the one a trade's price is asked about by (``routes_trades``): asked when
    the price is at least half as many times the latest as the smaller unit goes into
    the larger, fifty times for pence. With no latest price there is nothing to set
    it beside, and a share quoted in its major unit is never asked about.

    ``asked`` is left empty: whoever asks writes in the text that was typed.
    """
    if unit_scale <= 1 or latest is None:
        return None
    with maths():
        if not latest > 0 or typed * 2 < latest * unit_scale:
            return None
        smaller = typed / unit_scale
    if places(smaller) > MAX_PLACES:
        # Nothing smaller could be stored as it is.
        return None
    was_typed = format_money_in_full(typed, currency, locale)
    meant = format_money_in_full(smaller, currency, locale)
    return Question(
        sentence=_(
            "{typed} a share is far above its latest price of {price}. Did you mean {smaller}?"
        ).format(
            typed=was_typed, price=format_money_in_full(latest, currency, locale), smaller=meant
        ),
        asked="",
        meant=format_typed(smaller, locale),
        use=_("Use {price}").format(price=meant),
        keep=_("Keep {price}").format(price=was_typed),
    )


# --- what was typed, read ------------------------------------------------------------------


@dataclass(frozen=True)
class AlertTyped:
    """What was typed into the form, each field as it was typed. Empty: not typed."""

    # "rises_to", "falls_to" or "moves".
    direction: str = ""
    # The target of a rise or a fall, in the major unit.
    price: str = ""
    # How far a move within a day is, in percent.
    percent: str = ""
    # Anything but empty: the target follows the cost. Not read for a move within a day.
    follow: str = ""
    # How far from the cost, in percent, and the id of the portfolio whose cost it is.
    # An empty portfolio is all of them. Both are read only when the cost is followed.
    follow_pct: str = ""
    portfolio: str = ""
    # "spend" or "keep", and for one that keeps alerting how far back the price has to
    # move, in percent, and the least minutes between two firings.
    after_fire: str = ""
    margin: str = ""
    cooldown: str = ""
    note: str = ""


class Refused(ValueError):
    """What was typed cannot be read. ``errors`` has a sentence for the user for each
    field at fault, by its name in ``AlertTyped``."""

    def __init__(self, errors: Mapping[str, str]) -> None:
        super().__init__("; ".join(errors.values()))
        self.errors = errors


@dataclass(frozen=True)
class AlertRead:
    """What was typed, read: an alert but for its stock, and for the target of one
    that follows a cost."""

    kind: AlertKind
    direction: AlertDirection
    # The price typed, or the percent of a move within a day. None when the cost is
    # followed: its target is worked out from the cost, by whoever stores the alert.
    threshold: Decimal | None
    follow_pct: Decimal | None
    portfolio_id: int | None
    after_fire: AfterFire
    rearm_margin_pct: Decimal
    cooldown_minutes: int
    note: str

    def new(self, instrument_id: int, target: Decimal | None = None) -> NewAlert:
        """The alert to hand the writer. ``target`` is the price worked out from the
        cost: given for an alert that follows a cost, and for no other.

        Raises ``ValueError`` for a target that is missing, or is given beside one typed.
        """
        if (self.threshold is None) == (target is None):
            raise ValueError("a target is worked out for a followed cost, and only for one")
        threshold = self.threshold if self.threshold is not None else target
        assert threshold is not None
        return NewAlert(
            instrument_id=instrument_id,
            kind=self.kind,
            direction=self.direction,
            threshold=threshold,
            follow_pct=self.follow_pct,
            portfolio_id=self.portfolio_id,
            after_fire=self.after_fire,
            rearm_margin_pct=self.rearm_margin_pct,
            cooldown_minutes=self.cooldown_minutes,
            note=self.note,
        )


def read(typed: AlertTyped, defaults: AlertDefaults, *, locale: str) -> AlertRead:
    """What ``typed`` says, each number read the way ``locale`` writes numbers.

    A move within a day is its percent. A rise or a fall is the price typed, or, when
    the cost is followed, the percent from it and the portfolio: the price in the
    field is then one that was shown, and is not read. What was left empty of what
    happens after a firing is as ``defaults`` has it.

    Only what the text says is judged here, and what the writer has no sentence for:
    how far a day's move and a followed cost can be. The rest the writer refuses
    (``AlertError``), and ``beside`` says where that stands.

    Raises ``Refused`` with every sentence at once, each by its field.
    """
    errors: dict[str, str] = {}
    direction = _direction(typed.direction)
    threshold: Decimal | None = None
    follow_pct: Decimal | None = None
    portfolio_id: int | None = None
    kind: AlertKind = "price"
    if direction is None:
        errors["direction"] = _("Choose Rises to, Falls to or Moves in a day.")
    elif direction == "moves":
        kind = "pct_day"
        threshold = _percent(typed.percent, locale)
        if threshold is None or threshold > MAX_DAY_MOVE_PCT:
            errors["percent"] = _("Enter a percentage above 0, up to 1,000.")
    elif _following(typed):
        kind = "pct_cost"
        follow_pct = _percent(typed.follow_pct, locale)
        if direction == "rises_to":
            if follow_pct is None or follow_pct > MAX_FOLLOW_RISE_PCT:
                errors["follow_pct"] = _("Enter a percentage above 0, up to 1,000.")
        elif follow_pct is None or follow_pct >= _ALL_OF_IT:
            errors["follow_pct"] = _("Enter a percentage above 0 and below 100.")
        chosen = typed.portfolio.strip()
        if chosen:
            portfolio_id = _whole(chosen)
            if not portfolio_id:
                errors["portfolio"] = _("That portfolio is no longer there.")
    else:
        try:
            threshold = parse_price(typed.price, locale)
        except PriceError as error:
            errors["price"] = error.message

    after_fire = _after_fire(typed.after_fire, defaults)
    if after_fire is None:
        errors["after_fire"] = _("Choose Stop after it fires once or Keep alerting.")
    margin = defaults.rearm_margin_pct
    if typed.margin.strip():
        try:
            margin = parse_amount(typed.margin, locale)
        except AmountError as error:
            errors["margin"] = error.message
    cooldown: int | None = defaults.cooldown_minutes
    if typed.cooldown.strip():
        cooldown = _whole(typed.cooldown.strip())
        if cooldown is None:
            errors["cooldown"] = _("Enter a whole number of minutes, like 60.")
    note = typed.note.strip()
    if len(note) > MAX_NOTE_LENGTH:
        errors["note"] = _("Keep the note to {limit} characters or fewer.").format(
            limit=MAX_NOTE_LENGTH
        )

    if errors or direction is None or after_fire is None or cooldown is None:
        raise Refused(errors)
    return AlertRead(
        kind=kind,
        direction=direction,
        threshold=threshold,
        follow_pct=follow_pct,
        portfolio_id=portfolio_id,
        after_fire=after_fire,
        rearm_margin_pct=margin,
        cooldown_minutes=cooldown,
        note=note,
    )


def beside(error: AlertError, typed: AlertTyped) -> str:
    """The field of ``AlertTyped`` the writer's refusal stands beside.

    The writer names a field of ``NewAlert``. Its threshold is the percent of a move
    within a day, the price that was typed, or, when the cost is followed, a target
    nobody typed: that is said beside the choice to follow.
    """
    if error.field == "threshold":
        if _direction(typed.direction) == "moves":
            return "percent"
        return "follow" if _following(typed) else "price"
    return {
        "rearm_margin_pct": "margin",
        "cooldown_minutes": "cooldown",
        "portfolio_id": "portfolio",
    }.get(error.field, error.field)


def no_cost_to_follow(ticker: str, *, held: bool) -> str:
    """Why the cost of ``ticker`` cannot be followed, to say beside the choice to.

    ``held``: shares of it are held where the alert looks, and it is their cost that
    cannot be worked out, for want of a rate say. Otherwise nothing is held there.
    """
    if held:
        return _(
            "The cost of {ticker} cannot be worked out just now, so there is no cost to follow."
        ).format(ticker=ticker)
    return _("Nothing is held of {ticker}, so there is no cost to follow.").format(ticker=ticker)


def _direction(text: str) -> AlertDirection | None:
    if text == "rises_to":
        return "rises_to"
    if text == "falls_to":
        return "falls_to"
    if text == "moves":
        return "moves"
    return None


def _following(typed: AlertTyped) -> bool:
    """Whether the target follows the cost: never for a move within a day."""
    return bool(typed.follow.strip()) and _direction(typed.direction) != "moves"


def _after_fire(text: str, defaults: AlertDefaults) -> AfterFire | None:
    if not text.strip():
        return defaults.after_fire
    if text == "spend":
        return "spend"
    if text == "keep":
        return "keep"
    return None


def _percent(text: str, locale: str) -> Decimal | None:
    """The percent typed, or None for what is not a number above nothing."""
    try:
        return parse_amount(text, locale, allow_zero=False)
    except AmountError:
        return None


def _whole(text: str) -> int | None:
    """The whole number typed, of nothing or more. None for anything else."""
    if not (text.isascii() and text.isdigit()):
        return None
    return int(text)
