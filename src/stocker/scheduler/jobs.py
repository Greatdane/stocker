"""One pass over the active alerts: fetch prices, fire what is due, send the messages."""

import logging
from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import Alert, InstrumentSymbol
from stocker.domain.errors import ProviderError
from stocker.domain.types import QuoteRequest
from stocker.providers.base import MarketDataProvider, Notifier
from stocker.services.alert_dispatch import (
    AlreadyFired,
    StaleEvaluation,
    deliver,
    load_notifiers,
    record_fire,
)
from stocker.services.alert_eval import AlertView, evaluate

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CheckResult:
    # Alerts that were compared with a quote.
    checked: int
    # Alerts this run fired.
    fired: int
    # Alerts that could not be checked because no quote was to be had.
    failures: int


@dataclass(frozen=True)
class _ActiveAlert:
    view: AlertView
    instrument_id: int
    # The provider's name for the instrument, or None if it has none.
    symbol: str | None


def _load_active_alerts(session: Session, provider_id: str) -> list[_ActiveAlert]:
    rows = session.execute(
        select(Alert, InstrumentSymbol.symbol)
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
            symbol=symbol,
        )
        for alert, symbol in rows
    ]


async def check_alerts_once(
    session_factory: sessionmaker[Session],
    provider: MarketDataProvider,
    settings: Settings,
    clock: Clock,
    notifiers: list[Notifier] | None = None,
) -> CheckResult:
    """Check every active alert once. ``notifiers=None`` uses the saved notifiers.

    Safe to run while another run is in progress: ``record_fire`` lets only one
    of them fire any given alert.
    """
    with session_factory() as session:
        alerts = _load_active_alerts(session, provider.id)

    # One request per instrument, however many alerts watch it.
    symbols = {a.instrument_id: a.symbol for a in alerts if a.symbol is not None}
    requests = [
        QuoteRequest(instrument_id=instrument_id, symbol=symbol)
        for instrument_id, symbol in symbols.items()
    ]
    if not requests:
        return CheckResult(checked=0, fired=0, failures=len(alerts))
    try:
        batch = await provider.get_quotes(requests)
    except ProviderError as exc:
        logger.warning(
            "Alerts were not checked: %s gave no prices (%s: %s)",
            provider.display_name,
            type(exc).__name__,
            exc,
        )
        return CheckResult(checked=0, fired=0, failures=len(alerts))

    now = clock.now()
    checked = fired = failures = 0
    for alert in alerts:
        quote = batch.quotes.get(alert.instrument_id)
        if alert.symbol is None or quote is None:
            failures += 1
            continue
        checked += 1
        fire = evaluate(alert.view, quote, now)
        if fire is None:
            continue
        with session_factory() as session:
            try:
                entry = record_fire(
                    session, fire, now, settings.locale, source_name=provider.display_name
                )
            except AlreadyFired:
                # Another run got there first, or the alert was paused or deleted meanwhile.
                continue
            except StaleEvaluation:
                # The alert was edited meanwhile; the next run evaluates it as it now is.
                continue
            fired += 1
            if notifiers is None:
                notifiers = load_notifiers(session, settings)
            await deliver(session, entry, notifiers)
    return CheckResult(checked=checked, fired=fired, failures=failures)
