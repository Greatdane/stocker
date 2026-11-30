"""The form that adds an alert or edits one: what it suggests, asks, reads and shows.

The prices one click fills in, the question asked before a price that looks typed in
pence is stored, what is read from what was typed, and the form as a page shows it
(``alert_form``). All but the last part, the form as a page shows it, is pure: it
reads no database and asks for no price.

A typed price is in the major unit of the instrument's currency, pounds for a share
quoted in pence, as a trade's is. It is read as it was typed and never rounded. Only
a suggestion is rounded, since it is a price nobody typed: to what the currency is
written with. A target that follows the cost is not typed either: the form shows the
one the alert will have, worked out as it will be stored, not the suggestion.

What is read here is what only the form can know: what the text in each field says.
What an alert can be is the writer's to say (``services.alerts``), and its refusal is
put beside the field it is about by ``beside``.
"""

import asyncio
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from fastapi import Request

from stocker.datalayer import DataLayer
from stocker.db.models import AfterFire, Alert, AlertDirection, AlertKind, Instrument
from stocker.domain.exact import MAX_PLACES, divide, maths, places
from stocker.domain.gains import Rate
from stocker.domain.types import Quote
from stocker.i18n import (
    QUOTED_PATTERNS,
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
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.alert_eval import target_met
from stocker.services.alerts import (
    FOLLOW_FALL_BELOW_PCT,
    MAX_DAY_MOVE_PCT,
    MAX_FOLLOW_RISE_PCT,
    MAX_NOTE_LENGTH,
    AlertError,
    NewAlert,
)
from stocker.services.holdings import cost_and_shares
from stocker.services.instruments import display_symbol
from stocker.services.key_figures import key_figures
from stocker.services.portfolios import PortfolioError, list_portfolios
from stocker.services.ratebook import RateBook
from stocker.services.trades import HOLDABLE
from stocker.services.user_settings import AlertDefaults
from stocker.web import figures
from stocker.web.pages import data_of, locale_of, stock_url
from stocker.web.prices import converted_price, quote_and_rate
from stocker.web.questions import Question, unit_hint

# How far from the price a click suggests, in percent, and how far from the cost.
_STEPS = (5, 10, 20)
_FROM_COST = 20
# A suggestion below 1 keeps this many digits that say something.
_SMALL_DIGITS = 6
# As many digits as a whole number typed into the form can have.
_WHOLE_DIGITS = 9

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
        elif follow_pct is None or follow_pct >= FOLLOW_FALL_BELOW_PCT:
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
    margin, cooldown, again_errors = read_again(
        typed.margin, typed.cooldown, defaults, locale=locale
    )
    errors.update(again_errors)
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


def read_again(
    margin: str, cooldown: str, defaults: AlertDefaults, *, locale: str
) -> tuple[Decimal, int | None, dict[str, str]]:
    """How far back and how long between two firings, as they were typed: the margin
    in percent, the minutes (None when they cannot be read), and what is wrong, by
    field (``margin``, ``cooldown``).

    One left empty is as ``defaults`` has it. Only the text is judged: how much each
    can be is the writer's rule (``alerts.check_firing_again``). The form for an alert
    and the Settings page both read these two here.
    """
    errors: dict[str, str] = {}
    margin_pct = defaults.rearm_margin_pct
    if margin.strip():
        try:
            margin_pct = parse_amount(margin, locale)
        except AmountError as error:
            errors["margin"] = error.message
    minutes: int | None = defaults.cooldown_minutes
    if cooldown.strip():
        minutes = _whole(cooldown.strip())
        if minutes is None:
            errors["cooldown"] = _("Enter a whole number of minutes, like 60.")
    return margin_pct, minutes, errors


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
    """The whole number typed, of nothing or more. None for anything else, and for one
    longer than any id or any number of minutes is."""
    if len(text) > _WHOLE_DIGITS or not (text.isascii() and text.isdigit()):
        return None
    return int(text)


# --- the form as a page shows it -----------------------------------------------------------

# The page the form was opened on: a stock's own, or the Alerts page.
Where = Literal["stock", "alerts"]
# The part of a stock's page its alerts are in.
STOCK_ALERTS_ID = "stock-alerts"
# Of that part, the track and the rows: all but what adds an alert.
STOCK_ALERTS_LIST_ID = "stock-alerts-list"
ALERTS_PATH = "/alerts"


@dataclass(frozen=True)
class Confirm:
    """What is asked before a target the price has met already is stored."""

    sentence: str
    # The credit the source of the price in the sentence asks for beside its prices.
    credit: Credit | None
    # The target it is asked of: "yes" is an answer for that one and for no other.
    asked: str


@dataclass(frozen=True)
class AlertForm:
    """The form that adds an alert or edits one, as a page shows it."""

    # Where it is sent.
    action: str
    editing: bool
    instrument_id: int
    # The stored alert's id. None for a new one.
    alert_id: int | None
    name: str
    ticker: str
    # The currency the price is typed in: the stock's own, in its major unit.
    currency: str
    # What was typed, with what was left empty of what happens after a firing filled
    # in, and the direction always one of the three.
    typed: AlertTyped
    where: Where
    # Where to go to leave the form.
    back: str
    # What the ids of its fields begin with: several forms can be on one page.
    prefix: str
    # Whether the stock can be held, and so has a cost to follow.
    can_follow: bool
    # What one click fills the price with, for the direction chosen.
    suggestions: tuple[Suggestion, ...] = ()
    # The target a followed cost gives now, as a page writes a price. None when no
    # cost is followed, and when there is none to follow.
    followed: str | None = None
    # Why there is no such target just now, to be read and not as a refusal: nothing
    # is held where the alert looks, or its cost cannot be worked out.
    no_cost: str | None = None
    # The price typed, or the followed target, in the display currency: "£68.40". For
    # a share quoted in pence and shown in pounds, the same money in pence.
    converted: str | None = None
    # ``converted`` is the same money, not a conversion: no "approximately" before it.
    same_money: bool = False
    # "at the rate of 17 Nov 2026", or that there is no rate.
    converted_note: str | None = None
    # For a share quoted in a smaller unit: its latest price both ways.
    unit_hint: str | None = None
    # The question about a price that looks typed in pence.
    question: Question | None = None
    # The price that was asked about and is meant as it is: sent along again, so that
    # it is not asked about twice.
    kept: str = ""
    # The question about a target the price has met already.
    confirm: Confirm | None = None
    # Why the price field was emptied: the direction chosen meets it already.
    cleared: str | None = None
    # The sentence beside each field that was refused, by its name in ``AlertTyped``.
    errors: Mapping[str, str] = field(default_factory=dict)
    # Every portfolio's id and name, for whose cost to follow.
    portfolios: tuple[tuple[int, str], ...] = ()

    @property
    def following(self) -> bool:
        """Whether the form shows a target that follows the cost."""
        return self.can_follow and _following(self.typed)

    @property
    def error(self) -> str | None:
        """What no field of the form is at fault for."""
        return next(
            (said for name, said in self.errors.items() if name not in _FIELDS),
            None,
        )


@dataclass(frozen=True)
class NoAlertForm:
    """What stands in the form's place when there is nothing to edit: one sentence."""

    sentence: str


# The fields a refusal can stand beside.
_FIELDS = frozenset(AlertTyped.__dataclass_fields__)


def stock_gone() -> NoAlertForm:
    return NoAlertForm(_("That stock is no longer there."))


def alert_gone() -> NoAlertForm:
    return NoAlertForm(_("That alert is no longer there."))


def back(instrument_id: int, where: Where) -> str:
    """Where leaving the form goes, and an alert saved without scripts: the page the
    form was opened on."""
    if where == "stock":
        return f"{stock_url(instrument_id)}#{STOCK_ALERTS_ID}"
    return ALERTS_PATH


def stored_typed(alert: Alert, locale: str) -> AlertTyped:
    """A stored alert as it would be typed into the form.

    Its target with every digit that is stored, never as a page writes a price: what
    the form sends back is then the target in use, and an edit of the note is no new
    target. The target of one that follows a cost is not typed, and is left out.
    """
    return AlertTyped(
        direction=alert.direction,
        price=format_typed(alert.threshold, locale) if alert.kind == "price" else "",
        percent=format_typed(alert.threshold, locale) if alert.kind == "pct_day" else "",
        follow="1" if alert.kind == "pct_cost" else "",
        follow_pct="" if alert.follow_pct is None else format_typed(alert.follow_pct, locale),
        portfolio="" if alert.portfolio_id is None else str(alert.portfolio_id),
        after_fire=alert.after_fire,
        margin=format_typed(alert.rearm_margin_pct, locale),
        cooldown=str(alert.cooldown_minutes),
        note=alert.note,
    )


def same_target(alert: Alert, read: AlertRead) -> bool:
    """Whether what was read leaves the stored alert's target as it is: the same kind,
    direction, percent from the cost and portfolio, and the target in use where one
    was typed. An edit of the note, or of what happens after a firing."""
    return (
        read.kind == alert.kind
        and read.direction == alert.direction
        and read.follow_pct == alert.follow_pct
        and read.portfolio_id == alert.portfolio_id
        and (read.threshold is None or read.threshold == alert.threshold)
    )


@dataclass(frozen=True)
class _Setting:
    """What the database says before the form is shown."""

    defaults: AlertDefaults
    display: str
    portfolios: tuple[tuple[int, str], ...]


def _setting(request: Request) -> _Setting:
    """For a worker thread: it reads the database."""
    with request.app.state.session_factory() as session:
        return _Setting(
            defaults=user_settings.alert_defaults(session),
            display=user_settings.display_currency(session),
            portfolios=tuple((row.id, row.name) for row in list_portfolios(session)),
        )


async def _held(data: DataLayer, instrument: Instrument, portfolio_id: int | None) -> bool:
    """Whether any of the instrument is held in the portfolio, or in any when none is
    named. Not in a portfolio that is not there."""
    try:
        summary = await data.holdings.summary(
            instrument.quote_currency, portfolio_id, instrument_id=instrument.id, priced=False
        )
    except PortfolioError:
        return False
    return any(holding.quantity > 0 for holding in summary.holdings)


async def _cost_each(data: DataLayer, instrument: Instrument) -> Decimal | None:
    """What one share of what is held cost, over every portfolio, in the instrument's
    currency. None when nothing is held, and when the cost cannot be worked out."""
    summary = await data.holdings.summary(
        instrument.quote_currency, instrument_id=instrument.id, priced=False
    )
    totals = cost_and_shares(summary.holdings)
    if totals is None:
        return None
    cost, shares = totals
    return divide(cost, shares)


async def followed_target(
    data: DataLayer,
    instrument: Instrument,
    direction: AlertDirection,
    follow_pct: Decimal,
    portfolio_id: int | None,
) -> Decimal | str:
    """The target ``follow_pct`` percent from the cost of what is held now, as an alert
    stores it, or the sentence saying why there is none: nothing is held where the
    alert looks, or what is held has a cost that cannot be worked out."""
    target = await data.follow_targets.target_for(
        instrument.id, portfolio_id, direction, follow_pct
    )
    if target is not None:
        return target
    return no_cost_to_follow(
        display_symbol(instrument), held=await _held(data, instrument, portfolio_id)
    )


async def _followed_now(
    data: DataLayer,
    instrument: Instrument,
    typed: AlertTyped,
    portfolios: Collection[int],
    locale: str,
) -> Decimal | str | None:
    """``followed_target`` for what the form says as it stands. None for what cannot
    be read yet: the form says so when it is sent."""
    direction = _direction(typed.direction)
    follow_pct = _percent(typed.follow_pct, locale)
    if direction is None or direction == "moves" or follow_pct is None:
        return None
    if direction == "rises_to" and follow_pct > MAX_FOLLOW_RISE_PCT:
        return None
    if direction == "falls_to" and follow_pct >= FOLLOW_FALL_BELOW_PCT:
        return None
    portfolio_id: int | None = None
    if typed.portfolio.strip():
        portfolio_id = _whole(typed.portfolio.strip())
        if portfolio_id not in portfolios:
            return None
    return await followed_target(data, instrument, direction, follow_pct, portfolio_id)


async def _current_rate(data: DataLayer, currency: str, display: str) -> Rate | None:
    book = RateBook(data.fx)
    await book.load([(currency, display, None)])
    return book.live(currency, display)


async def _beside_price(
    data: DataLayer,
    instrument: Instrument,
    value: Decimal | None,
    display: str,
    rate: Rate | None,
    *,
    typed: bool,
    locale: str,
) -> tuple[str | None, bool, str | None]:
    """What stands beside the price in the form: the text, whether it is the same
    money, and its note. ``typed``: the price is in the field, in the major unit, and
    not shown as a page writes one."""
    if value is None:
        return None, False, None
    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    if display == currency:
        if not typed or scale == 1 or (currency, scale) not in QUOTED_PATTERNS:
            return None, False, None
        # Typed in pounds: beside it, the same money as its market quotes it.
        return figures.price(value, currency, unit_scale=scale, locale=locale), True, None
    if rate is None:
        rate = await _current_rate(data, currency, display)
    return converted_price(value, currency, scale, display, rate, locale)


async def alert_form(
    request: Request,
    instrument: Instrument,
    typed: AlertTyped,
    *,
    alert: Alert | None,
    where: Where,
    errors: Mapping[str, str] | None = None,
    question: Question | None = None,
    confirm: Confirm | None = None,
    kept: str = "",
    switched: bool = False,
) -> AlertForm:
    """The form for an alert on ``instrument`` with ``typed`` in it: a new one, or the
    stored ``alert`` edited.

    The price is asked for, and the cost of what is held and the year's range read,
    for what one click suggests; the display currency's rate, for what stands beside
    the price. None of them is needed: without one, what it is for is left out.

    ``switched`` says the direction was just changed. A typed price the new direction
    meets already is then emptied, and the form says so: it is never left there to be
    saved by a click.

    ``errors``, ``question`` and ``confirm`` are what the form was answered with when
    it was sent; ``kept`` is the price a question about pence was answered for.
    """
    data = data_of(request)
    locale = locale_of(request)
    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    setting = await asyncio.to_thread(_setting, request)
    said = dict(errors or {})

    direction: AlertDirection = _direction(typed.direction) or "rises_to"
    after_fire = _after_fire(typed.after_fire, setting.defaults) or setting.defaults.after_fire
    typed = replace(
        typed,
        direction=direction,
        after_fire=after_fire,
        margin=typed.margin.strip() or format_typed(setting.defaults.rearm_margin_pct, locale),
        cooldown=typed.cooldown.strip() or str(setting.defaults.cooldown_minutes),
    )
    can_follow = instrument.kind in HOLDABLE
    following = can_follow and _following(typed)

    quote: Quote | None
    quote, rate = await quote_and_rate(data, instrument, setting.display)
    if quote is not None and quote.currency != currency:
        # No price of it: nothing is suggested from it, or set beside a target.
        quote = None

    offered: tuple[Suggestion, ...] = ()
    if direction != "moves":
        year = await key_figures(data, instrument, quote)
        offered = suggestions(
            direction,
            None if quote is None else quote.price,
            await _cost_each(data, instrument) if can_follow else None,
            year.year_low,
            year.year_high,
            currency,
            scale,
            locale=locale,
        )

    cleared: str | None = None
    value: Decimal | None = None
    followed: str | None = None
    no_cost: str | None = None
    if following:
        found = await _followed_now(
            data, instrument, typed, [number for number, _name in setting.portfolios], locale
        )
        if isinstance(found, str):
            # Said, not refused: nothing was sent that this is wrong with. A form that
            # was refused for it has the sentence beside the checkbox already.
            no_cost = None if "follow" in said else found
        elif found is not None:
            value = found
            followed = figures.price(found, currency, unit_scale=scale, locale=locale)
    elif direction != "moves":
        try:
            value = parse_price(typed.price, locale)
        except PriceError:
            value = None
        if (
            switched
            and value is not None
            and quote is not None
            and target_met(direction, value, quote.price)
        ):
            value = None
            typed = replace(typed, price="")
            cleared = (
                _(
                    "The price is already at or above that, so it was cleared. "
                    "Type the price it should rise to."
                )
                if direction == "rises_to"
                else _(
                    "The price is already at or below that, so it was cleared. "
                    "Type the price it should fall to."
                )
            )
    converted, same_money, note = await _beside_price(
        data, instrument, value, setting.display, rate, typed=not following, locale=locale
    )
    return AlertForm(
        action=ALERTS_PATH if alert is None else f"{ALERTS_PATH}/{alert.id}",
        editing=alert is not None,
        instrument_id=instrument.id,
        alert_id=None if alert is None else alert.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        currency=currency,
        typed=typed,
        where=where,
        back=back(instrument.id, where),
        prefix=f"alert-new-{instrument.id}" if alert is None else f"alert-{alert.id}",
        can_follow=can_follow,
        suggestions=offered,
        followed=followed,
        no_cost=no_cost,
        converted=converted,
        same_money=same_money,
        converted_note=note,
        unit_hint=unit_hint(request, instrument),
        question=question,
        kept=kept,
        confirm=confirm,
        cleared=cleared,
        errors=said,
        portfolios=setting.portfolios if can_follow else (),
    )
