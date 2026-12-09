"""Deciding what a quote does to an alert: fire it, arm it again, or nothing.

Pure functions: no database and no clock. The caller pairs each alert with
the quote for its own instrument, and passes in the current time, whether the
exchange was trading at the quote's own time, the exchange's time zone and
the splits that take effect today.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from stocker.db.models import AfterFire, AlertDirection, AlertKind, AlertStatus
from stocker.domain.exact import divide, from_fraction, maths
from stocker.domain.types import Quote
from stocker.services.calendars import Trading

# A quote older than this is too old to act on.
MAX_QUOTE_AGE = timedelta(minutes=60)
# A price no later than this after the day's first open can have "opened past" a target.
OPENING_WINDOW = timedelta(minutes=10)

# On the day of a split, how far from the stored close of the session before the
# previous close read from the source may be, as a part of that stored close, and still
# be believed (``close_to_measure_from``). Both are the close of one session, so they
# differ by what two sources round or adjust differently, a few percent at most. The two
# readings of a 3-for-2, the smallest common split, are a third apart, so a tenth cannot
# take the wrong one for the right one; and a stored close that is not of that session
# after all, or is wrong, is within a tenth of neither unless the price hardly moved.
CLOSE_BAND = Decimal("0.10")

Cause = Literal["target_reached", "opened_past", "moved_in_a_day"]

_HUNDRED = Decimal(100)


@dataclass(frozen=True)
class AlertView:
    """The part of a stored alert that evaluation needs."""

    id: int
    direction: AlertDirection
    # A price in the major unit of the instrument's currency, as quote prices are. For
    # the kind "pct_day" it is the percent the price has to move in a day.
    threshold: Decimal
    status: AlertStatus
    kind: AlertKind = "price"
    after_fire: AfterFire = "spend"
    # False after a firing, until a price is seen that arms the alert again.
    armed: bool = True
    rearm_margin_pct: Decimal = Decimal(2)
    cooldown_minutes: int = 60
    last_fired_at: datetime | None = None
    # When its latest notification was written. The cooldown counts from it, or from
    # ``last_fired_at`` when that is later or none is known: a move within a day that
    # is told after midnight is fired at the time of its price, which is earlier.
    last_notified_at: datetime | None = None
    # When the target was typed. None: the alert never "opened past" its target.
    target_typed_at: datetime | None = None
    # False while a target that follows the cost has no cost to follow.
    target_known: bool = True


@dataclass(frozen=True)
class SplitToday:
    """The splits of an instrument that take effect today, and what tells the two
    readings of a previous close apart on such a day."""

    # What a price from before today's splits is multiplied by: a third for a 3-for-1.
    factor: Fraction
    # The daily close stored for the session before today, as shares are counted today.
    # None when none is stored for that session, and when it is not known which session
    # that was.
    close_before: Decimal | None = None
    # When today began where the instrument trades. None when that was not worked out.
    began: datetime | None = None


@dataclass(frozen=True)
class Fire:
    """An alert that has just been triggered, and the quote that triggered it."""

    alert_id: int
    # The direction and threshold the quote was judged against.
    direction: AlertDirection
    threshold: Decimal
    price: Decimal
    cause: Cause
    # The ``id`` of the provider the quote came from.
    source: str
    as_of: datetime
    kind: AlertKind = "price"
    # For the kind "pct_day": the day's move in percent, signed.
    moved: Decimal | None = None
    # Set by the job when the split guard gave up: the stock's splits were not checked.
    unchecked_splits: bool = False
    # The moment the firing counts from, when that is not the moment it is recorded: the
    # time of the price, for a move within a day that is told on a later day than its
    # price was made on. None: it counts from when it is recorded.
    counts_from: datetime | None = None


@dataclass(frozen=True)
class Rearm:
    """An alert that fired before and may now fire again."""

    alert_id: int
    # The direction and threshold the quote was judged against.
    direction: AlertDirection
    threshold: Decimal


def target_met(direction: str, threshold: Decimal, price: Decimal) -> bool:
    """Whether ``price`` has reached ``threshold`` in the alert's direction."""
    if direction == "rises_to":
        return price >= threshold
    if direction == "falls_to":
        return price <= threshold
    raise ValueError(f"unknown alert direction: {direction!r}")


def rearm_level(direction: str, threshold: Decimal, margin_pct: Decimal) -> Decimal:
    """The price a waiting alert is armed again at: ``threshold`` moved back by the margin.

    Rises to: the threshold less ``margin_pct`` percent of it. Falls to: the threshold
    plus it.
    """
    margin = divide(margin_pct, _HUNDRED)
    with maths():
        if direction == "rises_to":
            return threshold * (1 - margin)
        if direction == "falls_to":
            return threshold * (1 + margin)
    raise ValueError(f"unknown alert direction: {direction!r}")


def back_across(direction: str, threshold: Decimal, margin_pct: Decimal, price: Decimal) -> bool:
    """Whether ``price`` is back on the near side of ``threshold`` by ``margin_pct`` percent.

    Rises to: at or below ``rearm_level``. Falls to: at or above it.
    """
    level = rearm_level(direction, threshold, margin_pct)
    return price <= level if direction == "rises_to" else price >= level


def day_move(price: Decimal, prev_close: Decimal | None) -> Decimal | None:
    """How far ``price`` is from ``prev_close``, in percent, signed.

    None when there is no previous close, or it is not above zero.
    """
    if prev_close is None or prev_close <= 0:
        return None
    with maths():
        return divide(price - prev_close, prev_close) * _HUNDRED


def evaluate(
    alert: AlertView,
    quote: Quote,
    now: datetime,
    *,
    trading: Trading | None = None,
    zone: tzinfo = UTC,
    split_today: SplitToday | None = None,
) -> Fire | Rearm | None:
    """What ``quote`` does to ``alert``: a ``Fire``, a ``Rearm``, or None for nothing.

    ``trading`` is whether the exchange was trading at the quote's own time; None, for
    no exchange, and unknown hours are both judged. ``zone`` is where the alert's day
    is counted. ``split_today`` is the splits that take effect today, None for none.
    """
    if alert.status != "active" or not alert.target_known:
        return None
    if now - quote.as_of > MAX_QUOTE_AGE:
        return None
    if trading is not None and trading.state == "outside":
        return None
    if not alert.armed:
        return _rearm(alert, quote, zone)
    told = _last_told(alert)
    if (
        alert.after_fire == "keep"
        and told is not None
        and now - told < timedelta(minutes=alert.cooldown_minutes)
    ):
        return None
    if alert.kind == "pct_day":
        moved = _moved(alert.threshold, quote, split_today)
        if moved is None:
            return None
        fire = _fire(alert, quote, "moved_in_a_day", moved)
        return replace(fire, counts_from=_day_it_is_of(alert, quote, now, zone))
    if not target_met(alert.direction, alert.threshold, quote.price):
        return None
    opened_past = _opened_past(alert, quote, trading, split_today)
    return _fire(alert, quote, "opened_past" if opened_past else "target_reached", None)


def _last_told(alert: AlertView) -> datetime | None:
    """When the alert last told of a firing: what its cooldown counts from.

    The later of its latest notification and ``last_fired_at``. They are the same
    moment but for a move within a day told on a later day than its price was made
    on, which is fired at the time of the price (``_day_it_is_of``): the notification
    went out later, and the cooldown is a rest from notifications.
    """
    moments = [at for at in (alert.last_fired_at, alert.last_notified_at) if at is not None]
    return max(moments, default=None)


def _day_it_is_of(alert: AlertView, quote: Quote, now: datetime, zone: tzinfo) -> datetime | None:
    """The moment a day's move that ``quote`` fires counts from, if that is not ``now``.

    A move is of the day its price was made on. An alert that keeps alerting waits,
    once fired, for a price of a later day than the one it fired on (``_rearm``). So
    when a price from just before midnight is first judged just after it, the firing
    is the old day's and counts from the time of the price: were it to count from now,
    the alert would have fired on the new day, and would wait the whole of it out
    without measuring its move. A coin, which trades through midnight in UTC, is what
    this happens to. None in every other case.
    """
    if alert.after_fire != "keep":
        return None
    made = quote.as_of.astimezone(zone).date()
    return quote.as_of if made < now.astimezone(zone).date() else None


def _rearm(alert: AlertView, quote: Quote, zone: tzinfo) -> Rearm | None:
    """The ``Rearm`` for an alert that is waiting, if ``quote`` or the day arms it again."""
    if alert.kind == "pct_day":
        # Once a day at the exchange: the previous close it measures from changes then.
        # The day is the one the price was made on, not the one it is judged on: a price
        # from just before midnight, judged just after, still measures from the old close.
        # And the day it fired on is the day of the price that fired it (``_day_it_is_of``).
        fired = alert.last_fired_at
        made = quote.as_of.astimezone(zone).date()
        again = fired is None or made > fired.astimezone(zone).date()
    else:
        again = back_across(alert.direction, alert.threshold, alert.rearm_margin_pct, quote.price)
    if not again:
        return None
    return Rearm(alert_id=alert.id, direction=alert.direction, threshold=alert.threshold)


def close_to_measure_from(
    price: Decimal,
    prev_close: Decimal | None,
    split_today: SplitToday | None,
    made: datetime | None = None,
) -> Decimal | None:
    """The previous close that today's move to ``price`` is measured from.

    ``prev_close`` as the source gives it, on every day but that of a split
    (``split_today`` is None when nothing splits today). On the day of a split nothing
    says whether the source has scaled the previous close yet, so it is read both ways:
    as given, and scaled by the day's splits.

    The reading nearer the daily close stocker has stored for the session before
    today, as shares are counted today, is the one: that close says which basis the
    source's is on, whatever the price has done since. This needs that stored close; a
    reading no further than ``CLOSE_BAND`` of it from it, since the two are the close of
    one session; and a price made today (``made``, the price's own time, is not before
    the day began): a price from before the split is on the old basis itself, and the
    stored close says nothing about it.

    Without those, the reading that gives the smaller move is the one, so that a split
    alone is never a move; a real move of about the split's own size is then misread.

    An alert reads the day's move so (``day_move_on``), and so does every page that
    shows today's change, so that they agree. None when there is no previous close.
    One that is not above zero is given back as it is: nothing is measured from it.
    """
    if prev_close is None or split_today is None or prev_close <= 0:
        return prev_close
    scaled = from_fraction(Fraction(prev_close) * split_today.factor)
    stored = split_today.close_before
    if (
        stored is not None
        and stored > 0
        and made is not None
        and split_today.began is not None
        and made >= split_today.began
    ):
        with maths():
            nearer = scaled if abs(scaled - stored) < abs(prev_close - stored) else prev_close
            if abs(nearer - stored) <= CLOSE_BAND * stored:
                return nearer
    as_given, across = day_move(price, prev_close), day_move(price, scaled)
    if as_given is None or across is None:
        return prev_close
    return scaled if abs(across) < abs(as_given) else prev_close


def day_move_on(
    price: Decimal,
    prev_close: Decimal | None,
    split_today: SplitToday | None,
    made: datetime | None = None,
) -> Decimal | None:
    """The day's move, in percent, signed, as a "moves in a day" alert reads it.

    From ``close_to_measure_from``, which says how the previous close is read on the
    day of a split. None when there is nothing to measure from.
    """
    return day_move(price, close_to_measure_from(price, prev_close, split_today, made))


def _moved(threshold: Decimal, quote: Quote, split_today: SplitToday | None) -> Decimal | None:
    """The day's move, in percent, if it is at least ``threshold`` either way. Else None.

    The move is ``day_move_on``'s, which says how the previous close is read on the
    day of a split.
    """
    moved = day_move_on(quote.price, quote.prev_close, split_today, quote.as_of)
    if moved is None:
        return None
    return moved if abs(moved) >= threshold else None


def _opened_past(
    alert: AlertView, quote: Quote, trading: Trading | None, split_today: SplitToday | None
) -> bool:
    """Whether a target that ``quote`` meets was passed while the exchange was shut.

    So: a price from the first minutes of a session, a target typed before that
    session opened, and a previous close that had not met it. Never on the day of a
    split, when the previous close may be on the old basis.
    """
    if trading is None or trading.state != "session" or trading.opened_at is None:
        return False
    if split_today is not None:
        return False
    opened = trading.opened_at
    if not opened <= quote.as_of <= opened + OPENING_WINDOW:
        return False
    if alert.target_typed_at is None or alert.target_typed_at >= opened:
        return False
    if quote.prev_close is None:
        return False
    return not target_met(alert.direction, alert.threshold, quote.prev_close)


def _fire(alert: AlertView, quote: Quote, cause: Cause, moved: Decimal | None) -> Fire:
    return Fire(
        alert_id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        price=quote.price,
        cause=cause,
        source=quote.source,
        as_of=quote.as_of,
        kind=alert.kind,
        moved=moved,
    )
