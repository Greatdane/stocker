"""Sending what is waiting to be sent, again when it fails, and giving up in the end.

A firing leaves one row in ``notification_log`` for every place it is to be sent
(``alert_dispatch.enqueue``). ``deliver_due_once`` sends the rows that are due. Before
anything is sent, a row is *claimed*: its count of tries goes up and its next time is
moved on, in one transaction. So two runs never send the same row, and a row whose
send was never finished (the app stopped) is simply due again at that next time.

Delivery is therefore at least once: an app that stops after a message arrived and
before that was written down sends it a second time.

No database work is done on the event loop, and nothing here is logged but a
channel's name and the class of an error: an address is a secret, and an error's
text may repeat it.
"""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import httpx
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import NotificationLog, NotifierKind
from stocker.db.models import Notifier as NotifierRow
from stocker.i18n import _
from stocker.providers.base import Notifier
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.providers.notify.webhook_notifier import WebhookNotifier
from stocker.secrets import unseal
from stocker.services.alert_dispatch import redact, stock_link

logger = logging.getLogger(__name__)

# How long after each failed try the next one is made. After the last, it is given up.
RETRY_AFTER = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=6),
)
MAX_ATTEMPTS = 6


@dataclass(frozen=True)
class Due:
    """A row that was claimed: what to send, and where."""

    id: int
    # None for a place that is not a saved notifier.
    notifier_id: int | None
    channel: str
    title: str
    body: str
    # The page of the stock it is about: a path where ``public_url`` is not known.
    link: str | None
    # What a webhook is sent. None for every other channel.
    payload: dict[str, Any] | None
    # Which try this is, from 1.
    attempt: int


@dataclass(frozen=True)
class Sent:
    """What one run came to, by rows."""

    delivered: int
    # Not delivered, and to be tried again.
    failed: int
    # Not delivered, and never to be tried again: it failed for the last time, or the
    # place it was to be sent to is gone or switched off.
    given_up: int


class SwitchedOff(Exception):
    """What a ``Resolve`` raises for a row whose notifier is saved but switched off.

    The message never names the notifier's address.
    """


# The notifier a claimed row goes through, or None when there is none any more. It
# raises ``SwitchedOff`` when there is one and it is switched off. Anything else it
# raises (an address that cannot be unsealed, a database that cannot be read) makes
# the try a failed one, tried again like any other, with only the error's class kept.
# Called only on ``deliver_due_once``'s worker thread, so it may read the database.
Resolve = Callable[[Due], Notifier | None]


def claim_due(
    session_factory: sessionmaker[Session], now: datetime, public_url: str | None
) -> list[Due]:
    """Claim every row that is due at ``now``, in one transaction, oldest first.

    Claiming a row counts the try and sets when the next one is due, or that there is
    none after the last. A row claimed is not due again until then, whatever becomes
    of the try.
    """
    with session_factory() as session:
        # SQLite's write lock first: of two callers, the second waits here and then
        # sees what the first one claimed.
        session.execute(text("BEGIN IMMEDIATE"))
        try:
            rows = session.scalars(
                select(NotificationLog)
                .where(NotificationLog.next_attempt_at <= now)
                .order_by(NotificationLog.id)
            ).all()
            claimed: list[Due] = []
            for row in rows:
                row.attempts += 1
                row.next_attempt_at = (
                    now + RETRY_AFTER[row.attempts - 1] if row.attempts < MAX_ATTEMPTS else None
                )
                claimed.append(
                    Due(
                        id=row.id,
                        notifier_id=row.notifier_id,
                        channel=row.channel,
                        title=row.title,
                        body=row.body,
                        link=stock_link(row.instrument_id, public_url),
                        payload=row.payload,
                        attempt=row.attempts,
                    )
                )
            session.commit()
        except BaseException:
            session.rollback()
            raise
    return claimed


def build_notifier(
    kind: NotifierKind, name: str, address: str, http: httpx.AsyncClient
) -> Notifier:
    """The notifier for a saved channel of ``kind``. Sends nothing."""
    if kind == "webhook":
        return WebhookNotifier(name, address, http)
    return AppriseNotifier(name, address)


def saved_notifiers(
    session_factory: sessionmaker[Session], settings: Settings, http: httpx.AsyncClient
) -> Resolve:
    """A ``Resolve`` over the saved notifiers. Reads nothing until it is called.

    What it returns reads the row's notifier and unseals its address, so it is for a
    worker thread. It gives None for a row that names no saved notifier and for one
    whose notifier was removed. It raises ``SwitchedOff`` for one whose notifier was
    switched off after the row was written, and ``secrets.SecretError`` for one whose
    address cannot be unsealed: that is a failed try, as the secret key may only be
    missing or wrong for now.
    """

    def resolve(due: Due) -> Notifier | None:
        if due.notifier_id is None:
            return None
        with session_factory() as session:
            row = session.get(NotifierRow, due.notifier_id)
            if row is None:
                return None
            if not row.enabled:
                raise SwitchedOff(f"notifier {row.id} is switched off")
            kind, name, sealed = row.kind, row.name, row.address_sealed
        # ``SecretError`` if it cannot be unsealed: the key may be right again later.
        return build_notifier(kind, name, unseal(sealed, settings), http)

    return resolve


@dataclass(frozen=True)
class _Claimed:
    due: Due
    notifier: Notifier | None
    # The class of what ``resolve`` raised, if it raised anything but ``SwitchedOff``.
    unresolved: str | None = None
    # ``resolve`` raised ``SwitchedOff``.
    switched_off: bool = False


@dataclass(frozen=True)
class _Result:
    due: Due
    outcome: Literal["delivered", "failed", "gone"]
    error: str | None = None


def _claim_and_resolve(
    session_factory: sessionmaker[Session],
    now: datetime,
    public_url: str | None,
    resolve: Resolve,
) -> list[_Claimed]:
    """Claim what is due and find each row its notifier. For a worker thread."""
    claimed: list[_Claimed] = []
    for due in claim_due(session_factory, now, public_url):
        try:
            claimed.append(_Claimed(due, resolve(due)))
        except SwitchedOff:
            claimed.append(_Claimed(due, None, switched_off=True))
        except Exception as error:
            # The row is claimed, so this was a try: it comes round again.
            claimed.append(_Claimed(due, None, unresolved=type(error).__name__))
    return claimed


def _error_text(error: BaseException) -> str:
    """The class of ``error``, and what it says if it says anything."""
    said = str(error)
    return f"{type(error).__name__}: {said}" if said else type(error).__name__


async def _send(claimed: _Claimed, timeout: int, link_is_whole: bool) -> _Result:
    """Send one claimed row. Never raises."""
    due, notifier = claimed.due, claimed.notifier
    if claimed.unresolved is not None:
        logger.warning(
            "Notification through %s was not sent: its channel could not be looked up (%s)",
            due.channel,
            claimed.unresolved,
        )
        return _Result(due, "failed", claimed.unresolved)
    if claimed.switched_off:
        logger.warning(
            "Notification through %s is given up: the channel is switched off", due.channel
        )
        return _Result(due, "gone", _("The place this was to be sent to is switched off."))
    if notifier is None:
        logger.warning("Notification through %s is given up: the channel is gone", due.channel)
        return _Result(due, "gone", _("The place this was to be sent to is gone."))
    try:
        await asyncio.wait_for(
            notifier.send(
                due.title,
                due.body,
                # A push is no place for a link that is only a path.
                url=due.link if link_is_whole else None,
                payload=due.payload,
            ),
            timeout,
        )
    except Exception as error:
        logger.warning(
            "Notification through %s was not delivered (%s)", due.channel, type(error).__name__
        )
        return _Result(due, "failed", redact(_error_text(error), notifier.address))
    return _Result(due, "delivered")


def _record(session_factory: sessionmaker[Session], results: Sequence[_Result]) -> None:
    """Write down what became of each try, in one transaction. For a worker thread.

    Each by the row's id alone: a row deleted meanwhile changes nothing and raises
    nothing.
    """
    with session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        try:
            for result in results:
                values: dict[str, Any]
                if result.outcome == "delivered":
                    values = {"delivered": True, "error": None, "next_attempt_at": None}
                elif result.outcome == "gone":
                    values = {"error": result.error, "next_attempt_at": None}
                else:
                    # When it is tried again, if it is, was settled as it was claimed.
                    values = {"error": result.error}
                session.execute(
                    update(NotificationLog)
                    .where(NotificationLog.id == result.due.id)
                    .values(**values)
                )
            session.commit()
        except BaseException:
            session.rollback()
            raise


async def deliver_due_once(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: Clock,
    *,
    resolve: Resolve,
) -> Sent:
    """Send every row that is due now, and write down what became of each.

    The rows are claimed first, then all sent at once, each with
    ``Settings.notify_timeout_seconds`` to arrive in, so a notifier that does not
    answer holds up no other. ``resolve`` is called on a worker thread. A row it gives
    None for, or says is switched off, is given up at once; one it fails on in any
    other way has failed this try. Nothing raises from here.
    """
    try:
        claimed = await asyncio.to_thread(
            _claim_and_resolve, session_factory, clock.now(), settings.public_url, resolve
        )
    except Exception as error:
        # Only the class: a database error's text repeats the rows it was reading.
        logger.warning("What is waiting to be sent could not be read (%s)", type(error).__name__)
        return Sent(delivered=0, failed=0, given_up=0)
    if not claimed:
        return Sent(delivered=0, failed=0, given_up=0)
    link_is_whole = settings.public_url is not None
    results = await asyncio.gather(
        *(_send(one, settings.notify_timeout_seconds, link_is_whole) for one in claimed)
    )
    try:
        await asyncio.to_thread(_record, session_factory, results)
    except Exception as error:
        # What was claimed stands, so each of these is sent again at its next time.
        logger.warning(
            "What became of %d notifications could not be saved (%s)",
            len(results),
            type(error).__name__,
        )
    delivered = sum(1 for result in results if result.outcome == "delivered")
    given_up = sum(
        1
        for result in results
        if result.outcome == "gone"
        or (result.outcome == "failed" and result.due.attempt >= MAX_ATTEMPTS)
    )
    return Sent(delivered=delivered, failed=len(results) - delivered - given_up, given_up=given_up)
