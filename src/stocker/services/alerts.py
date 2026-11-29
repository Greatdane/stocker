"""Alerts: made, edited, paused, switched back on and deleted. The one writer of them.

Two other things write an alert, and each writes its own columns only: firing
(``alert_dispatch.record_fire``) and a split, which works a typed price target out
again (``splits.rescale_alerts``). The target of an alert that follows a cost is
written here too (``follow_cost``), for ``alert_targets``, which works it out.

An alert's target is one of three things, by its ``kind``. A "price" is a price that
was typed, in the major unit of the instrument's currency. A "pct_day" is the percent
the price has to move within a day, either way. A "pct_cost" is a price that follows
the cost of what is held, ``follow_pct`` percent above or below it: its caller works
the price out and passes it as the threshold, and it is worked out again whenever
what is held may have changed (``follow_cost``). That is no typing of a target: the
day it was typed stays.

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
# The most a followed rise can be above the cost, in percent. A followed fall is less
# than all of the cost: its target would be nothing or less.
MAX_FOLLOW_RISE_PCT = Decimal(1000)
FOLLOW_FALL_BELOW_PCT = Decimal(100)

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

    Switching back on arms the alert: it was asked to fire again. Resuming never
    writes whether it is armed, whatever happens after it fires: one that has fired
    and waits for the price to move back still waits, and a pause is no way round the
    wait. A waiting alert is armed again by the price alone, when the check sees it
    back across the target.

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
    elif action == "switch_on" and alert.status == "fired":
        alert.status = "active"
        alert.armed = True
    session.flush()
    return alert


@dataclass(frozen=True)
class Followed:
    """What the target of an alert that follows a cost was worked out for."""

    alert_id: int
    direction: AlertDirection
    follow_pct: Decimal
    # None: the cost over every portfolio.
    portfolio_id: int | None


def follow_cost(session: Session, worked: Followed, target: Decimal | None) -> bool:
    """Write the target worked out from what is held now, and say whether a row changed.

    ``target`` is the price ``worked.follow_pct`` percent from the cost. It is the
    target in use and the one a split has no part in, and the alert's target is
    known. Whether the alert is armed is never written, whether the target moved or
    not: a split moves a followed target as it moves the price, and an alert that
    has fired and waits would fire a second time at what is the same price. Such an
    alert is armed again as one on a typed price is after a split, by a price seen
    back across its new target by the margin (``alert_dispatch.rearm``). The same
    target as before, known already, changes nothing. None is for no cost to
    follow: the target is then not known, and the last one stays where it is, to
    be shown.

    The day the target was typed is never written, nor the alert's status: a fired
    alert and a paused one follow the cost as an active one does.

    Nothing is written, and the answer is False, when the alert is gone or is no
    longer what the target was worked out for: of another kind, another direction,
    another percent or another portfolio. Somebody changed it meanwhile, and what
    they typed stands.

    Raises ``ValueError`` for a target that is not a price above nothing with 18
    decimal places at most.
    """
    if target is not None and (
        not target.is_finite() or target <= 0 or places(target) > MAX_PLACES
    ):
        raise ValueError(f"{target} is not a target an alert can have")
    alert = session.get(Alert, worked.alert_id)
    if (
        alert is None
        or alert.kind != "pct_cost"
        or alert.direction != worked.direction
        or alert.follow_pct != worked.follow_pct
        or alert.portfolio_id != worked.portfolio_id
    ):
        return False
    if target is None:
        if not alert.target_known:
            return False
        alert.target_known = False
        session.flush()
        return True
    if alert.threshold == target and alert.original_threshold == target and alert.target_known:
        return False
    alert.threshold = target
    alert.original_threshold = target
    alert.target_known = True
    session.flush()
    return True


def restore_firing(
    session: Session, alert_id: int, *, armed: bool, last_fired_at: datetime | None
) -> Alert:
    """Give an alert that was just made from a file what the file says of its firing.

    An alert that fired and waits for the price to move back, ``armed`` False, still
    waits: made armed, it would fire a second time on the crossing it has fired on
    already. So this can take the arming away and can never give it: with ``armed``
    True, whether the alert is armed is not written at all. When it last fired is
    written as given, None for never. Its status is not written.

    Raises ``LookupError`` when the alert is gone, and ``ValueError`` for a moment
    that says no offset from UTC.
    """
    if last_fired_at is not None and last_fired_at.tzinfo is None:
        raise ValueError("when an alert last fired is a moment with its offset from UTC")
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise LookupError(f"alert {alert_id} is not stored")
    if not armed:
        alert.armed = False
    alert.last_fired_at = last_fired_at
    session.flush()
    return alert


def restore_target(
    session: Session, alert_id: int, *, original_threshold: Decimal, target_typed_at: datetime
) -> Alert:
    """Give an alert that was just made from a file the target that was typed, and when.

    The two go together, as everywhere here: with them a split that was worked into
    the target can be taken out of it again, and one whose ex-date is before the day
    the target was typed is never worked into it. The target in use is not written,
    nor whether the alert is armed: ``splits.rescale_alerts`` works the target in use
    out again from these two and the stored splits, and its caller asks it to.

    Only a price that was typed has a target a split moves. For any other kind the
    target that was typed is the target in use, and another one is refused.

    Raises ``LookupError`` when the alert is gone, ``AlertError`` (``original_threshold``)
    for a target that cannot be one, and ``ValueError`` for a moment that says no
    offset from UTC.
    """
    if target_typed_at.tzinfo is None:
        raise ValueError("when a target was typed is a moment with its offset from UTC")
    alert = session.get(Alert, alert_id)
    if alert is None:
        raise LookupError(f"alert {alert_id} is not stored")
    if (
        not original_threshold.is_finite()
        or original_threshold <= 0
        or places(original_threshold) > MAX_PLACES
    ):
        raise AlertError(
            "original_threshold",
            _("The target as it was typed is above 0, with 18 decimal places at most."),
        )
    if alert.kind != "price" and original_threshold != alert.threshold:
        raise AlertError(
            "original_threshold",
            _(
                "Only a price that was typed can differ from the target in use: no "
                "split moves a percent, or a target that follows a cost."
            ),
        )
    alert.original_threshold = original_threshold
    alert.target_typed_at = target_typed_at
    alert.split_adjusted_through = None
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


def check_firing_again(rearm_margin_pct: Decimal, cooldown_minutes: int) -> None:
    """Raise the ``AlertError`` for a margin or a wait that no alert can have.

    The one rule, and its sentences, for an alert that is stored and for what a new
    alert starts with (the Settings page). It reads and writes nothing.
    """
    if not rearm_margin_pct.is_finite() or not 0 <= rearm_margin_pct <= MAX_REARM_MARGIN_PCT:
        raise AlertError(
            "rearm_margin_pct", _("How far back the price has to move is from 0 to 50 percent.")
        )
    # A bool is an int to Python, and is not a number of minutes.
    if isinstance(cooldown_minutes, bool) or not 0 <= cooldown_minutes <= MAX_COOLDOWN_MINUTES:
        raise AlertError(
            "cooldown_minutes",
            _("The time between two alerts is from 0 to 10080 minutes, which is a week."),
        )


def _checked(session: Session, new: NewAlert) -> NewAlert:
    """``new`` with its note trimmed, or the ``AlertError`` for what is wrong with it.

    Raises ``LookupError`` when its instrument is not stored.
    """
    instrument = session.get(Instrument, new.instrument_id)
    if instrument is None:
        raise LookupError(f"instrument {new.instrument_id} is not stored")
    _check_shape(session, new, instrument)
    _check_threshold(new)
    check_firing_again(new.rearm_margin_pct, new.cooldown_minutes)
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
        if new.direction == "rises_to" and follow > MAX_FOLLOW_RISE_PCT:
            raise AlertError("follow_pct", _("Enter a percentage above 0, up to 1,000."))
        if new.direction == "falls_to" and follow >= FOLLOW_FALL_BELOW_PCT:
            raise AlertError("follow_pct", _("Enter a percentage above 0 and below 100."))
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
