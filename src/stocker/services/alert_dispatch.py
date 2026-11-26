"""Turning a triggered alert into a fired alert, an in-app entry and what is to be sent.

``record_fire`` is the one place an alert becomes fired, and it is the guard
that makes an alert fire exactly once: whoever calls it second gets
``AlreadyFired``. In the same transaction it writes one row for every place the
message is to be sent, so a firing and what is owed for it are stored together
or not at all. Sending happens afterwards and can never undo or repeat it.
"""

import contextlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, NotificationLog, NotifierKind
from stocker.db.models import Notifier as NotifierRow
from stocker.i18n import _, format_credit, format_percent, format_price, format_when
from stocker.providers.base import Notifier
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.providers.registry import Credit
from stocker.secrets import SecretError, mask, unseal
from stocker.services.alert_eval import Fire, Rearm
from stocker.services.instruments import display_symbol

logger = logging.getLogger(__name__)

IN_APP_CHANNEL = "in_app"
WEBHOOK_KIND: NotifierKind = "webhook"


class AlreadyFired(Exception):
    """The alert was not active and armed when it came to be fired. Nothing was changed."""


class StaleEvaluation(Exception):
    """The alert's kind, direction or target was edited after it was evaluated.

    Nothing was changed.
    """


@dataclass(frozen=True)
class Channel:
    """A place a notification is to be sent, as much of it as a waiting row needs."""

    # None for a place that is not a saved notifier.
    notifier_id: int | None
    name: str
    kind: NotifierKind


def saved_channels(session: Session) -> list[Channel]:
    """The enabled notifiers, in the order they were saved."""
    rows = session.scalars(
        select(NotifierRow).where(NotifierRow.enabled).order_by(NotifierRow.id)
    ).all()
    return [Channel(notifier_id=row.id, name=row.name, kind=row.kind) for row in rows]


def stock_link(instrument_id: int | None, public_url: str | None) -> str | None:
    """Where a stock's page is: a path, or a whole address when ``public_url`` is known.

    None without an instrument.
    """
    if instrument_id is None:
        return None
    return f"{public_url or ''}/stocks/{instrument_id}"


def enqueue(
    session: Session,
    entry: NotificationLog,
    channels: Sequence[Channel],
    payload: dict[str, Any],
) -> int:
    """Add one row for each of ``channels`` that says ``entry`` is to be sent there.

    Each row says what ``entry`` says and is due at once. ``payload`` goes on the rows
    of webhooks only, which are sent it; every other place is sent the words. Nothing
    is committed: the rows are part of the caller's transaction. Returns how many
    rows were added.
    """
    for channel in channels:
        session.add(
            NotificationLog(
                alert_id=entry.alert_id,
                instrument_id=entry.instrument_id,
                sent_at=entry.sent_at,
                cause=entry.cause,
                price=entry.price,
                target=entry.target,
                channel=channel.name,
                notifier_id=channel.notifier_id,
                title=entry.title,
                body=entry.body,
                delivered=False,
                attempts=0,
                next_attempt_at=entry.sent_at,
                payload=payload if channel.kind == WEBHOOK_KIND else None,
            )
        )
    return len(channels)


def _first_sentence(
    alert: Alert, instrument: Instrument, fire: Fire, locale: str
) -> tuple[str, str]:
    """The title of the notification for ``fire``, and the sentence its body begins with.

    Every price is written as the pages write it (``format_price``): in pence for a
    share quoted in pence, and never rounded to the currency's decimals.
    """
    currency, scale = instrument.quote_currency, instrument.quote_unit_scale
    name, ticker = instrument.name, instrument.ticker
    price = format_price(fire.price, currency, locale, unit_scale=scale)
    if fire.cause == "moved_in_a_day":
        if fire.moved is None:
            raise ValueError(f"the firing of alert {fire.alert_id} does not say how far it moved")
        # A size, never signed: the sentence says which way. Formatted, as the move
        # comes with every zero the division left it.
        moved = format_percent(abs(fire.moved), locale)
        title = _("{name} moved {moved} today").format(name=name, moved=moved)
        if fire.moved > 0:
            sentence = _(
                "{ticker} is up {moved} today, at {price}. "
                "Your alert is for a move of {threshold} in a day."
            )
        else:
            sentence = _(
                "{ticker} is down {moved} today, at {price}. "
                "Your alert is for a move of {threshold} in a day."
            )
        return title, sentence.format(
            ticker=ticker,
            moved=moved,
            price=price,
            threshold=format_percent(fire.threshold, locale),
        )
    if fire.kind == "pct_day":
        raise ValueError(f"alert {fire.alert_id} has no price target to have reached")
    target = format_price(fire.threshold, currency, locale, unit_scale=scale)
    if fire.cause == "opened_past":
        title = _("{name} opened at {price}").format(name=name, price=price)
        sentence = _("{ticker} opened at {price}, past your {target} target.")
        return title, sentence.format(ticker=ticker, price=price, target=target)
    title = _("{name} reached {price}").format(name=name, price=price)
    rose = fire.direction == "rises_to"
    if fire.kind == "pct_cost":
        if alert.follow_pct is None:
            raise ValueError(f"alert {fire.alert_id} does not say how far from the cost it is")
        if rose:
            sentence = _(
                "{ticker} rose to {price}, at or above {target}, "
                "which is {percent} above your cost."
            )
        else:
            sentence = _(
                "{ticker} fell to {price}, at or below {target}, "
                "which is {percent} below your cost."
            )
        return title, sentence.format(
            ticker=ticker,
            price=price,
            target=target,
            percent=format_percent(alert.follow_pct, locale),
        )
    if rose:
        sentence = _("{ticker} rose to {price}, at or above your target of {target}.")
    else:
        sentence = _("{ticker} fell to {price}, at or below your target of {target}.")
    return title, sentence.format(ticker=ticker, price=price, target=target)


def _message(
    alert: Alert,
    instrument: Instrument,
    fire: Fire,
    locale: str,
    tz: str,
    source_name: str,
    credit: Credit | None,
) -> tuple[str, str]:
    """The title and body of the notification for ``fire``.

    The body is whole sentences, in this order: what happened; where the price is
    from and when; that the stock's splits could not be checked, if they could not;
    the credit the price's source asks to have shown beside its prices; and the
    alert's note, on a line of its own. It says nothing of what the shares cost or of
    any other currency: nothing held is read while an alert fires.
    """
    title, first = _first_sentence(alert, instrument, fire, locale)
    sentences = [
        first,
        _("Price from {source} at {time}.").format(
            source=source_name, time=format_when(fire.as_of, locale, tz)
        ),
    ]
    if fire.unchecked_splits:
        sentences.append(_("Its splits could not be checked first, so a split may be behind this."))
    if credit is not None:
        sentences.append(format_credit(credit.text, credit.url))
    body = " ".join(sentences)
    if alert.note:
        body = f"{body}\n{alert.note}"
    return title, body


def _plain(value: Decimal) -> str:
    """``value`` as a string of digits, as stored: never a float, never an exponent."""
    return format(value, "f")


def _payload(
    alert: Alert,
    instrument: Instrument,
    fire: Fire,
    entry: NotificationLog,
    public_url: str | None,
) -> dict[str, Any]:
    """What a webhook is sent for ``fire``. Every decimal is a string.

    ``price`` and ``target`` are in the major unit of the stock's currency, as stored:
    "0.69" for 69p. ``target`` is a price and nothing else: for a move within a day it
    is null, and the percentage is ``alert.percent``, which for a followed cost is how
    far from the cost the target is.
    """
    percent: Decimal | None
    if fire.kind == "pct_day":
        percent = fire.threshold
    elif fire.kind == "pct_cost":
        percent = alert.follow_pct
    else:
        percent = None
    return {
        "event": "alert",
        "cause": fire.cause,
        "stock": {
            "symbol": display_symbol(instrument),
            "name": instrument.name,
            "currency": instrument.quote_currency,
        },
        "alert": {
            "id": alert.id,
            "kind": fire.kind,
            "direction": fire.direction,
            "percent": None if percent is None else _plain(percent),
        },
        "target": None if entry.target is None else _plain(entry.target),
        "price": _plain(fire.price),
        "time": entry.sent_at.astimezone(UTC).isoformat(),
        "note": alert.note,
        "link": stock_link(instrument.id, public_url),
        "title": entry.title,
        "body": entry.body,
    }


def record_fire(
    session: Session,
    fire: Fire,
    now: datetime,
    locale: str,
    tz: str = "UTC",
    *,
    source_name: str,
    credit: Credit | None = None,
    channels: Sequence[Channel] | None = None,
    public_url: str | None = None,
) -> NotificationLog:
    """Fire the alert: mark it, write its in-app entry and a row for every place to send it.

    All in one committed transaction. An alert that is spent by firing becomes
    "fired". One that keeps alerting stays active and is no longer armed: it waits
    for ``rearm``.

    Raises ``AlreadyFired`` if the alert is not active and armed any more, and
    ``StaleEvaluation`` if its kind, direction or threshold is no longer what ``fire``
    was evaluated against; either way nothing is changed. ``session`` must hold
    no uncommitted changes: SQLite refuses to start the transaction otherwise.
    ``source_name`` is the provider's display name, shown in the message. ``credit`` is
    the credit that provider asks for beside its prices, if it asks for one: it is added
    to the message, which every place is then sent as it stands.

    ``channels`` are the places to send it; None for every saved notifier that is
    enabled. ``public_url`` is where stocker is reached from outside, which makes the
    link a webhook is sent a whole address. Returns the in-app entry.
    """
    # Take SQLite's write lock before reading the alert: of two callers, the second
    # waits here and then sees what the first one did.
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        alert = session.get(Alert, fire.alert_id, populate_existing=True)
        if alert is None or alert.status != "active" or not alert.armed:
            raise AlreadyFired(f"alert {fire.alert_id} is not active and armed any more")
        if (alert.kind, alert.direction, alert.threshold) != (
            fire.kind,
            fire.direction,
            fire.threshold,
        ):
            raise StaleEvaluation(f"alert {fire.alert_id} was edited after it was evaluated")
        instrument = session.get_one(Instrument, alert.instrument_id, populate_existing=True)
        title, body = _message(alert, instrument, fire, locale, tz, source_name, credit)
        if alert.after_fire == "keep":
            alert.armed = False
        else:
            alert.status = "fired"
        alert.last_fired_at = now
        entry = NotificationLog(
            alert_id=alert.id,
            instrument_id=instrument.id,
            sent_at=now,
            cause=fire.cause,
            price=fire.price,
            # A price target only: the number of a move within a day is a percentage.
            target=None if fire.kind == "pct_day" else fire.threshold,
            channel=IN_APP_CHANNEL,
            title=title,
            body=body,
            delivered=True,
        )
        session.add(entry)
        if channels is None:
            channels = saved_channels(session)
        enqueue(session, entry, channels, _payload(alert, instrument, fire, entry, public_url))
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return entry


def rearm(session: Session, rearm: Rearm) -> bool:
    """Arm an alert that fired and has waited, in one committed transaction.

    Only an alert that is active, not armed, and still has the direction and
    threshold ``rearm`` was worked out from. True if it armed the alert; False, and
    nothing changed, otherwise. ``session`` must hold no uncommitted changes.
    """
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        alert = session.get(Alert, rearm.alert_id, populate_existing=True)
        armed = (
            alert is not None
            and alert.status == "active"
            and not alert.armed
            and (alert.direction, alert.threshold) == (rearm.direction, rearm.threshold)
        )
        if alert is not None and armed:
            alert.armed = True
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return armed


def redact(error_text: str, address: str | None) -> str:
    """Remove a notifier's address, with or without its scheme, from ``error_text``."""
    if not address:
        return error_text
    redacted = error_text.replace(address, mask(address))
    _scheme, separator, rest = address.partition("://")
    if separator and rest:
        redacted = redacted.replace(rest, "…")
    return redacted


async def deliver(session: Session, entry: NotificationLog, notifiers: list[Notifier]) -> None:
    """Send ``entry`` through every notifier, logging one row per notifier.

    A notifier that fails is recorded with its error and the rest still send.
    A row that cannot be written is given up on, and the rest still send.
    Neither failure raises from here.
    """
    alert_id, sent_at, cause, price = entry.alert_id, entry.sent_at, entry.cause, entry.price
    title, body = entry.title, entry.body
    for notifier in notifiers:
        error: str | None = None
        try:
            await notifier.send(title, body)
        except Exception as exc:
            error = redact(f"{type(exc).__name__}: {exc}", notifier.address)
            logger.warning("Notification through %s was not delivered: %s", notifier.channel, error)
        try:
            session.add(
                NotificationLog(
                    alert_id=alert_id,
                    sent_at=sent_at,
                    cause=cause,
                    price=price,
                    channel=notifier.channel,
                    title=title,
                    body=body,
                    delivered=error is None,
                    error=error,
                )
            )
            session.commit()
        except Exception as exc:
            # Only the class name: a database error's text repeats the row it could not write.
            logger.warning(
                "The log entry for the notification through %s could not be saved (%s)",
                notifier.channel,
                type(exc).__name__,
            )
            with contextlib.suppress(Exception):
                session.rollback()


def load_notifiers(session: Session, settings: Settings) -> list[Notifier]:
    """Build a notifier for each enabled Apprise row, with its address unsealed."""
    rows = session.scalars(
        select(NotifierRow)
        .where(NotifierRow.enabled, NotifierRow.kind == "apprise")
        .order_by(NotifierRow.id)
    ).all()
    notifiers: list[Notifier] = []
    for row in rows:
        try:
            address = unseal(row.address_sealed, settings)
        except SecretError as exc:
            logger.warning("Notifier %r is skipped: %s", row.name, exc)
            continue
        notifiers.append(AppriseNotifier(row.name, address))
    return notifiers
