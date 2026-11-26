"""How near an alert is, said one way for every page.

What an alert is for, its target, how far the price is from it, the one number every
list of alerts is sorted by, what the alert is doing now, and the track a stock's
targets are drawn along. Pure: nothing here reads the database or asks for a price.

A price target is measured by its distance as a part of the price; a day's move by
the part of its threshold not yet reached. "Target reached" is one rule, the one
the alert fires by: ``alert_eval.target_met``.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from stocker.db.models import Alert, AlertDirection, AlertKind, AlertStatus
from stocker.domain.exact import divide, maths
from stocker.domain.types import Quote
from stocker.i18n import _, format_date, format_percent, format_when
from stocker.services.alert_eval import day_move_on, rearm_level, target_met
from stocker.services.alerts import StatusAction
from stocker.web import figures

_TENTH = Decimal("0.1")
_HUNDRED = Decimal(100)


# --- what it is for, and its target --------------------------------------------------------


def label(kind: AlertKind, direction: AlertDirection, held: bool) -> str:
    """What an alert is for, told from its kind, its direction and whether the stock is held."""
    if kind == "pct_day":
        return _("Moves")
    if direction == "rises_to":
        return _("Sell") if held else _("Watch")
    return _("Warn me") if held else _("Buy")


def label_with_price(direction: AlertDirection, held: bool) -> str:
    """``label`` of a price target with ``{price}`` after it, each one whole for a translator."""
    if direction == "rises_to":
        return _("Sell {price}") if held else _("Watch {price}")
    return _("Warn me {price}") if held else _("Buy {price}")


def target_text(alert: Alert, currency: str, unit_scale: int, *, locale: str) -> str:
    """What ``alert`` waits for: "€76.00", "80p", "5% in a day", "€72.00, 20% above your cost".

    A price is never rounded to the currency's decimals (a target a split made has
    more), and is in pence for a share quoted in pence. A target that follows the cost
    while there is no cost to follow names no price: the one stored is from before.
    """
    if alert.kind == "pct_day":
        return _("{percent} in a day").format(percent=format_percent(alert.threshold, locale))
    price = figures.price(alert.threshold, currency, unit_scale=unit_scale, locale=locale)
    if alert.kind != "pct_cost" or alert.follow_pct is None:
        return price
    percent = format_percent(alert.follow_pct, locale)
    above = alert.direction == "rises_to"
    if not alert.target_known:
        if above:
            return _("{percent} above your cost").format(percent=percent)
        return _("{percent} below your cost").format(percent=percent)
    if above:
        return _("{price}, {percent} above your cost").format(price=price, percent=percent)
    return _("{price}, {percent} below your cost").format(price=price, percent=percent)


# --- how near ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Distance:
    """How far a price is from an alert's target, the way the alert looks."""

    # The price is at the target or past it: the alert has nothing left to wait for.
    reached: bool
    # How far, written as a price is: "€6.64", "5.8p". None once reached.
    amount: str | None
    # What part of the price that is: "9.57%". None once reached, and with no price.
    percent: str | None
    # The same as a fraction of the price, never signed, and 0 once reached: what
    # "nearest" is sorted by. None when the price is nothing and the target not reached.
    fraction: Decimal | None


def distance(
    direction: AlertDirection,
    target: Decimal,
    price: Decimal,
    currency: str,
    scale: int,
    locale: str,
) -> Distance:
    """How far ``price`` is from ``target``, for an alert that waits for it in ``direction``.

    The one rule for "Target reached", on every page that says how far an alert is:
    reached when the alert would fire on the price, as ``target_met`` has it.
    """
    if target_met(direction, target, price):
        return Distance(reached=True, amount=None, percent=None, fraction=Decimal(0))
    with maths():
        moved = target - price
    change = figures.price_change(moved, currency, scale, of=price, locale=locale)
    return Distance(
        reached=False,
        amount=change.money.text,
        percent=change.percent,
        fraction=None if price.is_zero() else divide(abs(moved), price),
    )


def away(
    direction: AlertDirection,
    target: Decimal,
    price: Decimal,
    currency: str,
    scale: int,
    locale: str,
) -> str:
    """How far the price is from a target, and what part of the price that is.

    Never rounded to the currency's decimals, and in pence for a share quoted in pence.
    "Target reached" once the price is at the target or past it, the way the alert
    looks. The watchlists and the pinned stocks say it with this too, so that a
    distance reads the same everywhere.
    """
    return _away(distance(direction, target, price, currency, scale, locale))


def _away(far: Distance) -> str:
    if far.reached:
        return _("Target reached")
    if far.percent is None:
        return _("{amount} away").format(amount=far.amount)
    return _("{amount} away ({percent})").format(amount=far.amount, percent=far.percent)


@dataclass(frozen=True)
class Progress:
    """How near an alert is to firing, for any kind of alert."""

    # A price target the price is at or past, or a day's move at or past its threshold.
    reached: bool
    # "€6.64 away (9.57%)", "Target reached", "moved 1.8% of 5% today", or why nothing
    # can be said: "No price just now".
    text: str
    # What lists sort by, smallest first. A price target: the distance as a part of
    # the price. A day's move: the part of its threshold not yet reached. 0 once
    # reached. None when it cannot be measured, which sorts last.
    to_go: Decimal | None
    # "€6.64": how far a price target not yet reached is. None for anything else.
    amount: str | None = None
    # "9.57%": what part of the price that is.
    percent: str | None = None


def progress(
    alert: Alert,
    quote: Quote | None,
    currency: str,
    unit_scale: int,
    *,
    locale: str,
    split_today: Fraction | None,
    quote_day: date | None,
) -> Progress:
    """How near ``alert`` is, measured from ``quote``.

    ``currency`` is the instrument's quote currency, the one the target is in: a
    quote in another is not measured from. A target that follows the cost while there
    is no cost to follow says so whatever the price is: the target stored is from
    before, and is neither near nor reached.

    ``split_today`` is what a price from before today's splits is multiplied by (a
    third for a 3-for-1), None with no split today. A day's move is then read as the
    alert reads it, ``alert_eval.day_move_on``: never reached on the split alone.

    ``quote_day`` is the day the price is from when that is not today where the
    instrument trades, else None: ``quote_day`` here works it out. A day's move
    measured from a price of another day names that day, and is not said of today.
    Neither is used for a target that is a price.
    """
    if alert.kind == "pct_cost" and not alert.target_known:
        return _nothing(
            _("No cost to follow just now: nothing is held, or its cost cannot be worked out")
        )
    if quote is None or quote.currency != currency:
        return _nothing(_("No price just now"))
    if alert.kind == "pct_day":
        return _day_progress(alert.threshold, quote, split_today, quote_day, locale)
    far = distance(alert.direction, alert.threshold, quote.price, currency, unit_scale, locale)
    return Progress(
        reached=far.reached,
        text=_away(far),
        to_go=far.fraction,
        amount=far.amount,
        percent=far.percent,
    )


def _nothing(text: str) -> Progress:
    return Progress(reached=False, text=text, to_go=None)


def quote_day(as_of: datetime, zone: tzinfo, now: datetime) -> date | None:
    """The day a price was made on, when that is not today. None when it is today's.

    ``as_of`` is the quote's own time and ``zone`` where the instrument's day is
    counted: its exchange's zone, UTC for a coin and for what has no exchange.
    """
    made = as_of.astimezone(zone).date()
    return None if made == now.astimezone(zone).date() else made


def _day_progress(
    threshold: Decimal,
    quote: Quote,
    split_today: Fraction | None,
    quote_day: date | None,
    locale: str,
) -> Progress:
    """The day's move as a share of ``threshold``, a rise and a fall alike."""
    moved = day_move_on(quote.price, quote.prev_close, split_today)
    if moved is None:
        return _nothing(_("No previous close to measure from"))
    size = abs(moved)
    reached = size >= threshold
    with maths():
        to_go = Decimal(0) if reached else 1 - divide(size, threshold)
    moved_text = format_percent(size, locale)
    threshold_text = format_percent(threshold, locale)
    if quote_day is None:
        text = _("moved {moved} of {threshold} today").format(
            moved=moved_text, threshold=threshold_text
        )
    else:
        # The price is from another day: a weekend, a holiday, before the open.
        text = _("moved {moved} of {threshold} on {day}").format(
            moved=moved_text, threshold=threshold_text, day=format_date(quote_day, locale)
        )
    return Progress(reached=reached, text=text, to_go=to_go)


def order(progress: Progress, alert_id: int) -> tuple[int, Decimal, int]:
    """What a list of alerts is sorted by: the nearest first, then the one made first.

    One that cannot be measured comes after every one that can.
    """
    if progress.to_go is None:
        return 1, Decimal(0), alert_id
    return 0, progress.to_go, alert_id


# --- what it is doing ----------------------------------------------------------------------


def status_text(alert: Alert, zone: str, currency: str, unit_scale: int, *, locale: str) -> str:
    """ "Active", "Paused", "Fired 4 Mar 2026, 14:40 UTC", and what a fired alert that
    keeps alerting waits for before it can fire again.

    The level it waits for is the one that arms it: ``alert_eval.rearm_level``. None
    is named for a target that follows the cost while there is no cost to follow: it
    waits for a cost.
    """
    if alert.status == "paused":
        return _("Paused")
    fired = alert.last_fired_at
    time = None if fired is None else format_when(fired, locale, zone)
    if alert.status == "fired":
        return _("Fired") if time is None else _("Fired {time}").format(time=time)
    if alert.armed:
        return _("Active")
    if alert.kind == "pct_day":
        if time is None:
            return _("Waits for the next day")
        return _("Fired {time}; waits for the next day").format(time=time)
    if not alert.target_known:
        if time is None:
            return _("Waits for a cost to follow")
        return _("Fired {time}; waits for a cost to follow").format(time=time)
    level = figures.price(
        rearm_level(alert.direction, alert.threshold, alert.rearm_margin_pct),
        currency,
        unit_scale=unit_scale,
        locale=locale,
    )
    if time is None:
        return _("Waits for the price to go back past {level}").format(level=level)
    return _("Fired {time}; waits for the price to go back past {level}").format(
        time=time, level=level
    )


def next_action(status: AlertStatus) -> StatusAction:
    """What an alert of ``status`` can be told to do next, as its address says it:
    one that waits is paused, a paused one resumed, a fired one switched back on."""
    if status == "active":
        return "pause"
    return "resume" if status == "paused" else "switch_on"


# --- the track -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Mark:
    kind: Literal["target", "cost", "price"]
    # Where along the track, from 0 at the lowest value to 100 at the highest: a
    # plain number with one decimal at most, "38.5".
    at: str
    # "Sell €76.00", "Cost €50.00", "Price €69.36".
    label: str
    # Which end of a label written at the mark stands at it, so that one near an end
    # of the track stays within it.
    anchor: Literal["start", "middle", "end"] = "middle"


@dataclass(frozen=True)
class Track:
    # From the lowest value to the highest.
    marks: tuple[Mark, ...]
    # "€6.64 to go before your sell reminder (9.57%)": the nearest target still to
    # reach. None when every target is reached.
    sentence: str | None


def track(
    alerts: Sequence[Alert],
    quote: Quote | None,
    cost_each: Decimal | None,
    held: bool,
    currency: str,
    unit_scale: int,
    *,
    locale: str,
) -> Track | None:
    """The price targets of one stock along a line, with its price and what a share cost.

    The targets are those of the active and paused alerts of ``alerts`` whose target
    is a price that is known: a day's move has none, and neither has a target that
    follows the cost with no cost to follow. ``cost_each`` is the cost of a share,
    None when there is none to show. Of marks at one place the cost comes first, then
    the targets in the order made, then the price.

    None without a price in ``currency``, without a target, and when every value is
    the same: there is nowhere along a line to put them.
    """
    if quote is None or quote.currency != currency:
        return None
    targets = sorted(
        (
            alert
            for alert in alerts
            if alert.status in ("active", "paused")
            and alert.kind != "pct_day"
            and alert.target_known
        ),
        key=lambda alert: alert.id,
    )
    if not targets:
        return None

    def written(value: Decimal) -> str:
        return figures.price(value, currency, unit_scale=unit_scale, locale=locale)

    placed: list[tuple[Decimal, Literal["target", "cost", "price"], str]] = []
    if cost_each is not None:
        placed.append((cost_each, "cost", _("Cost {price}").format(price=written(cost_each))))
    for alert in targets:
        said = label_with_price(alert.direction, held).format(price=written(alert.threshold))
        placed.append((alert.threshold, "target", said))
    placed.append((quote.price, "price", _("Price {price}").format(price=written(quote.price))))
    low = min(value for value, _kind, _label in placed)
    high = max(value for value, _kind, _label in placed)
    if low == high:
        return None
    # Stable: marks at one place stay in the order they were put down in.
    placed.sort(key=lambda mark: mark[0])
    marks = tuple(
        Mark(kind, _along(value, low, high), said, _anchor(value, low, high))
        for value, kind, said in placed
    )
    return Track(marks, _to_go_sentence(targets, quote, held, currency, unit_scale, locale))


def _anchor(value: Decimal, low: Decimal, high: Decimal) -> Literal["start", "middle", "end"]:
    """A label in the first fifth of the track begins at its mark, one in the last
    fifth ends at it, and any other is centred on it."""
    with maths():
        fifth = divide(high - low, Decimal(5))
        if value - low < fifth:
            return "start"
        return "end" if high - value < fifth else "middle"


def _along(value: Decimal, low: Decimal, high: Decimal) -> str:
    """Where ``value`` is between ``low`` and ``high``, of 100, to one decimal: "38.5", "100"."""
    with maths():
        at = (divide(value - low, high - low) * _HUNDRED).quantize(_TENTH)
        # Not ``str``: 100.0 without its zeros is 1E+2.
        return format(at.normalize(), "f")


def _to_go_sentence(
    targets: Sequence[Alert],
    quote: Quote,
    held: bool,
    currency: str,
    unit_scale: int,
    locale: str,
) -> str | None:
    """About the target still to reach that the price is nearest to. None with none."""
    nearest: tuple[tuple[int, Decimal, int], Alert, Progress] | None = None
    for alert in targets:
        # Price targets only: neither a split today nor the price's day changes them.
        near = progress(
            alert, quote, currency, unit_scale, locale=locale, split_today=None, quote_day=None
        )
        if near.reached or near.to_go is None or near.amount is None or near.percent is None:
            continue
        key = order(near, alert.id)
        if nearest is None or key < nearest[0]:
            nearest = (key, alert, near)
    if nearest is None:
        return None
    _key, alert, near = nearest
    if alert.direction == "rises_to":
        pattern = (
            _("{amount} to go before your sell reminder ({percent})")
            if held
            else _("{amount} to go before your watch alert ({percent})")
        )
    else:
        pattern = (
            _("{amount} to go before your warning ({percent})")
            if held
            else _("{amount} to go before your buy reminder ({percent})")
        )
    return pattern.format(amount=near.amount, percent=near.percent)
