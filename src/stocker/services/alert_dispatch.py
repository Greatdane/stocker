"""Turning a triggered alert into a spent alert, an in-app entry and sent messages.

``record_fire`` is the one place an alert becomes fired, and it is the guard
that makes an alert fire exactly once: whoever calls it second gets
``AlreadyFired``. Delivery happens afterwards and can never undo or repeat it.
"""

import contextlib
import logging
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, NotificationLog
from stocker.db.models import Notifier as NotifierRow
from stocker.i18n import _, format_credit, format_money, format_when
from stocker.providers.base import Notifier
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.providers.registry import Credit
from stocker.secrets import SecretError, mask, unseal
from stocker.services.alert_eval import Fire

logger = logging.getLogger(__name__)

IN_APP_CHANNEL = "in_app"


class AlreadyFired(Exception):
    """The alert was no longer active when it came to be fired. Nothing was changed."""


class StaleEvaluation(Exception):
    """The alert's direction or target was edited after it was evaluated. Nothing was changed."""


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

    ``credit`` is what the price's source asks to have shown beside its prices: it
    follows the price as a sentence of its own.
    """
    price = format_money(fire.price, instrument.quote_currency, locale)
    title = _("{name} reached {price}").format(name=instrument.name, price=price)
    if alert.direction == "rises_to":
        sentence = _(
            "{ticker} rose to {price}, at or above your target of {target}. "
            "Price from {source} at {time}."
        )
    else:
        sentence = _(
            "{ticker} fell to {price}, at or below your target of {target}. "
            "Price from {source} at {time}."
        )
    body = sentence.format(
        ticker=instrument.ticker,
        price=price,
        target=format_money(alert.threshold, instrument.quote_currency, locale),
        source=source_name,
        time=format_when(fire.as_of, locale, tz),
    )
    if credit is not None:
        body = f"{body} {format_credit(credit.text, credit.url)}"
    if alert.note:
        body = f"{body}\n{alert.note}"
    return title, body


def record_fire(
    session: Session,
    fire: Fire,
    now: datetime,
    locale: str,
    tz: str = "UTC",
    *,
    source_name: str,
    credit: Credit | None = None,
) -> NotificationLog:
    """Mark the alert as fired and write its in-app entry, in one committed transaction.

    Raises ``AlreadyFired`` if the alert is not active any more, and
    ``StaleEvaluation`` if its direction or threshold is no longer what ``fire``
    was evaluated against; either way nothing is changed. ``session`` must hold
    no uncommitted changes: SQLite refuses to start the transaction otherwise.
    ``source_name`` is the provider's display name, shown in the message. ``credit`` is
    the credit that provider asks for beside its prices, if it asks for one: it is added
    to the message, which every notifier is then sent as it stands.
    """
    # Take SQLite's write lock before reading the alert: of two callers, the second
    # waits here and then sees what the first one did.
    session.execute(text("BEGIN IMMEDIATE"))
    try:
        alert = session.get(Alert, fire.alert_id, populate_existing=True)
        if alert is None or alert.status != "active":
            raise AlreadyFired(f"alert {fire.alert_id} is no longer active")
        if (alert.direction, alert.threshold) != (fire.direction, fire.threshold):
            raise StaleEvaluation(f"alert {fire.alert_id} was edited after it was evaluated")
        instrument = session.get_one(Instrument, alert.instrument_id, populate_existing=True)
        title, body = _message(alert, instrument, fire, locale, tz, source_name, credit)
        # Every alert is spent, whatever its ``after_fire``: the re-arm rules for
        # "keep alerting" (margin and cooldown) arrive with the full alerts plan.
        alert.status = "fired"
        alert.last_fired_at = now
        entry = NotificationLog(
            alert_id=alert.id,
            sent_at=now,
            cause=fire.cause,
            price=fire.price,
            channel=IN_APP_CHANNEL,
            title=title,
            body=body,
            delivered=True,
        )
        session.add(entry)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    return entry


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
