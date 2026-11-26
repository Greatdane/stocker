"""Alerts: made, edited, paused, switched back on and deleted. The one writer of them.

Two other things write an alert, and each writes its own columns only: firing
(``alert_dispatch.record_fire``) and a split, which works a typed price target out
again (``splits.rescale_alerts``).

An alert's target is one of three things, by its ``kind``. A "price" is a price that
was typed, in the major unit of the instrument's currency. A "pct_day" is the percent
the price has to move within a day, either way. A "pct_cost" is a price that follows
the cost of what is held, ``follow_pct`` percent above or below it: its caller works
the price out and passes it as the threshold.

What was typed and the day it was typed go together: ``original_threshold`` and
``target_typed_at`` are written at the same moment or not at all, since a split is
worked into a target only when its ex-date is after the day the target was typed. An
edit that leaves the target as the form showed it writes neither, so a target a split
has scaled stays scaled, from what was typed, and an edit of a note arms nothing.

Each function takes a session and reads or writes on the calling thread; the caller
holds the write lock and commits. What cannot be right is refused with ``AlertError``
before anything is written.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, get_args

from sqlalchemy import delete
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from stocker.db.models import (
    AfterFire,
    Alert,
    AlertDirection,
    AlertKind,
    Instrument,
    Portfolio,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.exact import MAX_PLACES, places
from stocker.i18n import _
from stocker.services.trades import HOLDABLE
from stocker.services.user_settings import MAX_COOLDOWN_MINUTES, MAX_REARM_MARGIN_PCT

MAX_NOTE_LENGTH = 200
# The most a "pct_day" alert can ask the price to move in a day, in percent.
MAX_DAY_MOVE_PCT = Decimal(1000)

StatusAction = Literal["pause", "resume", "switch_on"]


@dataclass(frozen=True)
class NewAlert:
    """An alert as it is asked for: a new one, or what an edit makes of a stored one."""

    instrument_id: int
    kind: AlertKind
    direction: AlertDirection
    # A price in the major unit, or the percent of "pct_day"; for "pct_cost" the target
    # worked out by the caller.
    threshold: Decimal
    # How far from the cost, in percent: with "pct_cost" and with no other kind.
    follow_pct: Decimal | None = None
    # The portfolio whose cost is followed: only with "pct_cost". None = all of them.
    portfolio_id: int | None = None
    after_fire: AfterFire = "spend"
    rearm_margin_pct: Decimal = Decimal(2)
    cooldown_minutes: int = 60
    # The spaces around it are not kept.
    note: str = ""


class AlertError(ValueError):
    """An alert that is refused.

    ``field`` names the form field at fault: a field of ``NewAlert``, or ``follow`` for
    what is wrong with following a cost. ``message`` is a sentence for the user.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def create_alert(session: Session, new: NewAlert, now: datetime) -> Alert:
    """Store a new alert: active, armed, its target typed ``now``.

    Raises ``AlertError`` for one that cannot be right, and ``LookupError`` when the
    instrument is not stored.
    """
    checked = _checked(session, new)
    ensure_local_user(session)
    alert = Alert(
        user_id=LOCAL_USER_ID,
        instrument_id=checked.instrument_id,
        kind=checked.kind,
        direction=checked.direction,
        threshold=checked.threshold,
        original_threshold=checked.threshold,
        follow_pct=checked.follow_pct,
        portfolio_id=checked.portfolio_id,
        after_fire=checked.after_fire,
        rearm_margin_pct=checked.rearm_margin_pct,
        cooldown_minutes=checked.cooldown_minutes,
        note=checked.note,
        status="active",
        armed=True,
        target_known=True,
        created_at=now,
        target_typed_at=now,
    )
    session.add(alert)
    session.flush()
    return alert


def edit_alert(session: Session, alert_id: int, new: NewAlert, now: datetime) -> Alert:
    """Make the stored alert what ``new`` says, and say its target was typed ``now``
    only if the target is another one.

    The target is changed when the kind, the direction, the percent from the cost or
    the portfolio differs, or when ``new.threshold`` is not the target in use, which
    is what the form showed: after a split that is the scaled target, not the one
    typed. A changed target is typed now: it is the target in use and the one typed,
    no split is worked into it yet, and the alert is armed and its target known. A
    target that is not changed is not touched at all, nor is whether the alert is
    armed. The note and what happens after a firing are written either way. When the
    alert was made, its status and when it last fired are never written.

    Raises ``LookupError`` when the alert is gone, ``AlertError`` as ``create_alert``
    does, and ``ValueError`` for another instrument than the alert's own: an alert is
    never moved to another stock.
    """
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise LookupError(f"alert {alert_id} is not stored")
    if new.instrument_id != alert.instrument_id:
        raise ValueError(f"alert {alert_id} cannot be moved to another instrument")
    checked = _checked(session, new)
    changed = (
        checked.kind != alert.kind
        or checked.direction != alert.direction
        or checked.follow_pct != alert.follow_pct
        or checked.portfolio_id != alert.portfolio_id
        or checked.threshold != alert.threshold
    )
    if changed:
        alert.kind = checked.kind
        alert.direction = checked.direction
        alert.follow_pct = checked.follow_pct
        alert.portfolio_id = checked.portfolio_id
        # These five go together: see the module's docstring.
        alert.threshold = checked.threshold
        alert.original_threshold = checked.threshold
        alert.target_typed_at = now
        alert.split_adjusted_through = None
        alert.armed = True
        alert.target_known = True
    alert.note = checked.note
    alert.after_fire = checked.after_fire
    alert.rearm_margin_pct = checked.rearm_margin_pct
    alert.cooldown_minutes = checked.cooldown_minutes
    session.flush()
    return alert


def set_status(session: Session, alert_id: int, action: StatusAction) -> Alert:
    """Pause the alert, resume it, or switch it back on after it fired.

    Each action applies only from the status it starts from, and changes nothing
    from any other: "pause" an active alert, "resume" a paused one, "switch_on" a
    fired one.

    Switching back on arms the alert: it was asked to fire again. Resuming leaves an
    alert that keeps alerting as it was, so one that has fired and waits for the price
    to move back still waits, and a pause is no way round the wait. Resuming an alert
    that fires once arms it: it has no move back to wait for, and one that was not
    armed would not fire while its target stayed met.

    Raises ``LookupError`` when the alert is gone.
    """
    if action not in get_args(StatusAction):
        raise ValueError(f"unknown action on an alert: {action!r}")
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise LookupError(f"alert {alert_id} is not stored")
    if action == "pause" and alert.status == "active":
        alert.status = "paused"
    elif action == "resume" and alert.status == "paused":
        alert.status = "active"
        if alert.after_fire == "spend":
            alert.armed = True
    elif action == "switch_on" and alert.status == "fired":
        alert.status = "active"
        alert.armed = True
    session.flush()
    return alert


def delete_alerts(session: Session, alert_ids: Collection[int]) -> int:
    """Delete these alerts, and return how many there were to delete.

    What they sent stays in the notification log, which then names no alert and still
    names its stock. An id that is not stored is passed over.
    """
    if not alert_ids:
        return 0
    result = session.execute(delete(Alert).where(Alert.id.in_(alert_ids)))
    assert isinstance(result, CursorResult)
    return result.rowcount


def _checked(session: Session, new: NewAlert) -> NewAlert:
    """``new`` with its note trimmed, or the ``AlertError`` for what is wrong with it.

    Raises ``LookupError`` when its instrument is not stored.
    """
    instrument = session.get(Instrument, new.instrument_id)
    if instrument is None:
        raise LookupError(f"instrument {new.instrument_id} is not stored")
    _check_shape(session, new, instrument)
    _check_threshold(new)
    margin = new.rearm_margin_pct
    if not margin.is_finite() or not 0 <= margin <= MAX_REARM_MARGIN_PCT:
        raise AlertError(
            "rearm_margin_pct", _("How far back the price has to move is from 0 to 50 percent.")
        )
    cooldown = new.cooldown_minutes
    # A bool is an int to Python, and is not a number of minutes.
    if isinstance(cooldown, bool) or not 0 <= cooldown <= MAX_COOLDOWN_MINUTES:
        raise AlertError(
            "cooldown_minutes",
            _("The time between two alerts is from 0 to 10080 minutes, which is a week."),
        )
    note = new.note.strip()
    if len(note) > MAX_NOTE_LENGTH:
        raise AlertError("note", _("Keep the note to 200 characters or fewer."))
    if note == new.note:
        return new
    return NewAlert(
        instrument_id=new.instrument_id,
        kind=new.kind,
        direction=new.direction,
        threshold=new.threshold,
        follow_pct=new.follow_pct,
        portfolio_id=new.portfolio_id,
        after_fire=new.after_fire,
        rearm_margin_pct=new.rearm_margin_pct,
        cooldown_minutes=new.cooldown_minutes,
        note=note,
    )


def _check_shape(session: Session, new: NewAlert, instrument: Instrument) -> None:
    """Refuse what the table's own checks would refuse, with a sentence instead."""
    if new.kind not in get_args(AlertKind):
        raise ValueError(f"unknown kind of alert: {new.kind!r}")
    if new.after_fire not in get_args(AfterFire):
        raise ValueError(f"unknown choice for after an alert fires: {new.after_fire!r}")
    if new.kind == "pct_day":
        if new.direction != "moves":
            raise AlertError(
                "direction", _("An alert for a move within a day is for a move either way.")
            )
    elif new.direction not in ("rises_to", "falls_to"):
        raise AlertError("direction", _("Choose Rises to or Falls to."))
    if new.kind == "pct_cost":
        if instrument.kind not in HOLDABLE:
            raise AlertError(
                "follow",
                _("This can be watched but not held, so it has no cost for an alert to follow."),
            )
        follow = new.follow_pct
        if follow is None or not follow.is_finite() or follow <= 0:
            raise AlertError("follow", _("Enter how far from your cost, as a percent above 0."))
        if places(follow) > MAX_PLACES:
            raise AlertError("follow", _("A percent can have 18 decimal places at most."))
        if new.portfolio_id is not None and session.get(Portfolio, new.portfolio_id) is None:
            raise AlertError("portfolio_id", _("That portfolio is no longer there."))
    else:
        if new.follow_pct is not None:
            raise AlertError(
                "follow", _("Only an alert that follows your cost has a percent from it.")
            )
        if new.portfolio_id is not None:
            raise AlertError(
                "portfolio_id", _("Only an alert that follows your cost belongs to a portfolio.")
            )


def _check_threshold(new: NewAlert) -> None:
    threshold = new.threshold
    if not threshold.is_finite() or threshold <= 0:
        if new.kind == "pct_day":
            raise AlertError("threshold", _("Enter a percent above 0."))
        raise AlertError("threshold", _("Enter a price above 0."))
    if places(threshold) > MAX_PLACES:
        if new.kind == "pct_day":
            raise AlertError("threshold", _("A percent can have 18 decimal places at most."))
        raise AlertError("threshold", _("A price can have 18 decimal places at most."))
    if new.kind == "pct_day" and threshold > MAX_DAY_MOVE_PCT:
        raise AlertError("threshold", _("A move within a day can be 1000 percent at most."))
