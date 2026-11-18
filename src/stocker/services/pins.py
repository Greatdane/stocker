"""The stocks pinned to the dashboard: pinned, moved along and removed.

A pin is an instrument and its place in the order. Any kind of instrument can be
pinned, an index or a coin as well as a share, each of them once and no more than
``MAX_PINS`` in all. A pinned instrument is one somebody follows, so the daily sync
keeps its stored prices up to date.

Each function takes a session and reads or writes on the calling thread; the caller
commits. What cannot be done is refused with ``PinError``, before anything is
written. Removing a pin deletes no instrument.

``MAX_PINS`` holds only when the caller holds the write lock from the count to the
commit: every route that pins writes in ``pages.writing`` (``BEGIN IMMEDIATE``), on a
worker thread.
"""

from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stocker.db.models import DashboardPin, Instrument
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.i18n import _

MAX_PINS = 20


class PinError(ValueError):
    """What was asked of a pin cannot be done. ``message`` is a sentence for the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def pinned(session: Session) -> list[Instrument]:
    """The pinned instruments, in their order: the first pinned first, until one is moved."""
    return list(
        session.scalars(
            select(Instrument)
            .join(DashboardPin, DashboardPin.instrument_id == Instrument.id)
            .where(DashboardPin.user_id == LOCAL_USER_ID)
            .order_by(DashboardPin.sort_order, DashboardPin.instrument_id)
        )
    )


def pinned_instrument_ids(session: Session) -> set[int]:
    """Every instrument that is pinned."""
    return set(
        session.scalars(
            select(DashboardPin.instrument_id).where(DashboardPin.user_id == LOCAL_USER_ID)
        )
    )


def add_pin(session: Session, instrument_id: int) -> None:
    """Pin the instrument, after those pinned already.

    One that is pinned already stays where it is: that is no error. Raises
    ``PinError`` when the instrument is not stored, or ``MAX_PINS`` are pinned.
    """
    ensure_local_user(session)
    if session.get(Instrument, instrument_id) is None:
        raise PinError(_("That instrument is not stored."))
    if session.get(DashboardPin, (LOCAL_USER_ID, instrument_id)) is not None:
        return
    count, last = session.execute(
        select(func.count(), func.max(DashboardPin.sort_order)).where(
            DashboardPin.user_id == LOCAL_USER_ID
        )
    ).one()
    if count >= MAX_PINS:
        raise PinError(
            _("You can pin up to {most} stocks. Remove one first.").format(most=MAX_PINS)
        )
    session.add(
        DashboardPin(
            user_id=LOCAL_USER_ID,
            instrument_id=instrument_id,
            sort_order=0 if last is None else last + 1,
        )
    )
    session.flush()


def remove_pin(session: Session, instrument_id: int) -> None:
    """Take the pin away. The instrument itself stays stored.

    Raises ``PinError`` when the instrument is not pinned.
    """
    session.delete(_pin(session, instrument_id))
    session.flush()


def move_pin(session: Session, instrument_id: int, by: Literal[-1, 1]) -> None:
    """Move the pin one place: towards the front with -1, towards the end with 1.

    It changes places with its neighbour. One that is at that end already stays
    where it is: that is no error. Raises ``PinError`` when the instrument is not
    pinned.
    """
    _pin(session, instrument_id)
    pins = list(
        session.scalars(
            select(DashboardPin)
            .where(DashboardPin.user_id == LOCAL_USER_ID)
            .order_by(DashboardPin.sort_order, DashboardPin.instrument_id)
        )
    )
    place = next(n for n, pin in enumerate(pins) if pin.instrument_id == instrument_id)
    other = place + (1 if by > 0 else -1)
    if not 0 <= other < len(pins):
        return
    pins[place], pins[other] = pins[other], pins[place]
    # Every place is written anew, so two pins that shared one no longer do.
    for n, pin in enumerate(pins):
        pin.sort_order = n
    session.flush()


def _pin(session: Session, instrument_id: int) -> DashboardPin:
    pin = session.get(DashboardPin, (LOCAL_USER_ID, instrument_id))
    if pin is None:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            raise PinError(_("That instrument is not stored."))
        raise PinError(
            _("{instrument} is not pinned.").format(
                instrument=instrument.canonical_id or instrument.ticker
            )
        )
    return pin
