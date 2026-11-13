"""One pass over the active alerts: fetch prices, fire what is due, send the messages."""

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import Alert, Instrument, InstrumentSymbol
from stocker.domain.errors import ProviderError
from stocker.domain.types import QuoteBatch, QuoteRequest
from stocker.providers.base import MarketDataProvider, Notifier
from stocker.services.alert_dispatch import (
    AlreadyFired,
    StaleEvaluation,
    deliver,
    load_notifiers,
    record_fire,
)
from stocker.services.alert_eval import AlertView, Fire, evaluate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    # Alerts that were compared with a quote.
    checked: int
    # Alerts this run fired.
    fired: int
    # Alerts that could not be checked: no usable quote was to be had, or checking failed.
    failures: int


class FailureLog:
    """What is failing at the moment, so that a lasting failure is logged once.

    A failure is logged when it starts and when its reason changes, its end is
    logged once, and nothing is logged in between. Kept in memory only: after
    a restart, whatever still fails is logged again.
    """

    def __init__(self) -> None:
        # Reason by subject, for everything that failed when last looked at.
        self._reasons: dict[str, str] = {}

    def failing(self, subject: str, reason: str) -> None:
        """Note that ``subject`` fails for ``reason``; log it unless that was already known."""
        if self._reasons.get(subject) == reason:
            return
        self._reasons[subject] = reason
        logger.warning("%s: %s", subject, reason)

    def working(self, subject: str) -> None:
        """Note that ``subject`` works; log it if it was failing."""
        if self._reasons.pop(subject, None) is not None:
            logger.info("%s: working again", subject)

    def forget_all_but(self, subjects: Collection[str]) -> None:
        """Drop, without logging, every subject not in ``subjects``: nobody watches it now."""
        self._reasons = {s: r for s, r in self._reasons.items() if s in subjects}


@dataclass(frozen=True)
class _ActiveAlert:
    view: AlertView
    instrument_id: int
    # The currency the alert's target is in: the instrument's, in its major unit.
    currency: str
    # The provider's name for the instrument, or None if it has none.
    symbol: str | None


def _load_active_alerts(session: Session, provider_id: str) -> list[_ActiveAlert]:
    rows = session.execute(
        select(Alert, Instrument.quote_currency, InstrumentSymbol.symbol)
        .join(Instrument, Instrument.id == Alert.instrument_id)
        .outerjoin(
            InstrumentSymbol,
            and_(
                InstrumentSymbol.instrument_id == Alert.instrument_id,
                InstrumentSymbol.provider == provider_id,
            ),
        )
        .where(Alert.status == "active")
        .order_by(Alert.id)
    ).all()
    return [
        _ActiveAlert(
            view=AlertView(
                id=alert.id,
                direction=alert.direction,
                threshold=alert.threshold,
                status=alert.status,
            ),
            instrument_id=alert.instrument_id,
            currency=currency,
            symbol=symbol,
        )
        for alert, currency, symbol in rows
    ]


async def _fire(
    session_factory: sessionmaker[Session],
    fire: Fire,
    now: datetime,
    settings: Settings,
    source_name: str,
    notifiers: list[Notifier] | None,
) -> bool:
    """Record ``fire`` and send its messages. False if the alert turned out not to be due."""
    with session_factory() as session:
        try:
            entry = record_fire(session, fire, now, settings.locale, source_name=source_name)
        except AlreadyFired:
            # Another run got there first, or the alert was paused or deleted meanwhile.
            return False
        except StaleEvaluation:
            # The alert was edited meanwhile; the next run evaluates it as it now is.
            return False
        if notifiers is None:
            notifiers = load_notifiers(session, settings)
        await deliver(session, entry, notifiers)
    return True


async def check_alerts_once(
    session_factory: sessionmaker[Session],
    provider: MarketDataProvider,
    settings: Settings,
    clock: Clock,
    notifiers: list[Notifier] | None = None,
    *,
    failure_log: FailureLog | None = None,
) -> CheckResult:
    """Check every active alert once. ``notifiers=None`` uses the saved notifiers.

    Whatever cannot be checked is logged through ``failure_log``. Pass the same
    one to every run and a lasting failure is logged once; without one, each
    run logs its failures afresh. An alert that fails never stops the others.

    Safe to run while another run is in progress: ``record_fire`` lets only one
    of them fire any given alert.
    """
    if failure_log is None:
        failure_log = FailureLog()
    with session_factory() as session:
        alerts = _load_active_alerts(session, provider.id)

    prices_subject = f"Prices from {provider.display_name}"
    # Everything this run looked at; a failure of anything else is out of date.
    current = {prices_subject}

    # One request per instrument, however many alerts watch it.
    symbols = {a.instrument_id: a.symbol for a in alerts if a.symbol is not None}
    requests = [
        QuoteRequest(instrument_id=instrument_id, symbol=symbol)
        for instrument_id, symbol in symbols.items()
    ]
    batch = QuoteBatch(quotes={}, failures={})
    if requests:
        try:
            batch = await provider.get_quotes(requests)
        except ProviderError as exc:
            failure_log.failing(
                prices_subject, f"none to be had, alerts were not checked ({type(exc).__name__})"
            )
            return CheckResult(checked=0, fired=0, failures=len(alerts))
        failure_log.working(prices_subject)

    for instrument_id, symbol in symbols.items():
        subject = f"Price of {symbol}"
        current.add(subject)
        error = batch.failures.get(instrument_id)
        if error is not None:
            failure_log.failing(subject, f"not available ({type(error).__name__})")
        elif instrument_id in batch.quotes:
            failure_log.working(subject)
        else:
            failure_log.failing(subject, "not available (the provider did not answer for it)")

    now = clock.now()
    checked = fired = failures = 0
    for alert in alerts:
        subject = f"Alert {alert.view.id}"
        current.add(subject)
        if alert.symbol is None:
            failures += 1
            failure_log.failing(
                subject, f"not checked, its stock has no {provider.display_name} symbol"
            )
            continue
        quote = batch.quotes.get(alert.instrument_id)
        if quote is None:
            # Logged above, once for the symbol rather than once for each alert on it.
            failures += 1
            continue
        if quote.currency != alert.currency:
            # A target in one currency says nothing about a price in another.
            failures += 1
            failure_log.failing(
                subject,
                f"not checked, the price of {alert.symbol} came in {quote.currency} "
                f"and the alert is in {alert.currency}",
            )
            continue
        try:
            fire = evaluate(alert.view, quote, now)
            if fire is not None and await _fire(
                session_factory, fire, now, settings, provider.display_name, notifiers
            ):
                fired += 1
        except Exception as exc:
            # Only the class: the text of an error can repeat what it was working on.
            failures += 1
            failure_log.failing(subject, f"could not be checked ({type(exc).__name__})")
            continue
        checked += 1
        failure_log.working(subject)

    failure_log.forget_all_but(current)
    return CheckResult(checked=checked, fired=fired, failures=failures)
