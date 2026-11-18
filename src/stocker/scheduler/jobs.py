"""One pass over the active alerts: fetch prices, fire what is due, send the messages."""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import Alert, Instrument
from stocker.domain.errors import ProviderError, RateLimited, SymbolNotSupported
from stocker.domain.types import Quote, QuoteBatch
from stocker.providers.base import Notifier
from stocker.providers.registry import Credit
from stocker.providers.router import InstrumentRef
from stocker.services.alert_dispatch import (
    AlreadyFired,
    StaleEvaluation,
    deliver,
    load_notifiers,
    record_fire,
)
from stocker.services.alert_eval import AlertView, Fire, evaluate
from stocker.services.instruments import instrument_refs
from stocker.services.quotes import QuoteService
from stocker.services.splits import SplitCheck, SplitGuard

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


# What the log calls the fetching of prices as a whole, when it goes wrong as a whole.
_FETCH_SUBJECT = "Fetching prices"


@dataclass(frozen=True)
class _ActiveAlert:
    view: AlertView
    instrument_id: int
    # The currency the alert's target is in: the instrument's, in its major unit.
    currency: str


def _load_active_alerts(session: Session) -> list[_ActiveAlert]:
    rows = session.execute(
        select(Alert, Instrument.quote_currency)
        .join(Instrument, Instrument.id == Alert.instrument_id)
        .where(Alert.status == "active")
        .order_by(Alert.id)
    ).all()
    return [
        _ActiveAlert(view=_view(alert), instrument_id=alert.instrument_id, currency=currency)
        for alert, currency in rows
    ]


def _view(alert: Alert) -> AlertView:
    return AlertView(
        id=alert.id, direction=alert.direction, threshold=alert.threshold, status=alert.status
    )


def _stored_view(session_factory: sessionmaker[Session], alert_id: int) -> AlertView | None:
    """The alert as it is stored now. None if it is no longer there. Reads the database."""
    with session_factory() as session:
        alert = session.get(Alert, alert_id)
        return None if alert is None else _view(alert)


def _splits_subject(symbol: str) -> str:
    """What the log calls the splits of a stock, when they cannot be checked."""
    return f"Splits of {symbol}"


class _SplitChecks:
    """The split guard of one run: each instrument's splits are asked for once at most.

    However many alerts on it are due, and whatever the answer was.
    """

    def __init__(self, guard: SplitGuard | None, failure_log: FailureLog) -> None:
        self._guard = guard
        self._failure_log = failure_log
        self._answers: dict[int, SplitCheck] = {}

    async def before_firing(
        self, ref: InstrumentRef, quote: Quote, symbol: str
    ) -> SplitCheck | None:
        """What came of asking for the splits of ``ref`` in this run.

        None when they were not asked for: there is no guard, or it did not want them.
        """
        answer = self._answers.get(ref.instrument_id)
        if answer is not None or self._guard is None or not self._guard.wanted(ref, quote):
            return answer
        answer = self._answers[ref.instrument_id] = await self._guard.check(ref)
        if answer == "cannot_know":
            self._failure_log.failing(
                _splits_subject(symbol),
                "cannot be checked by any provider in use; alerts fire on price alone",
            )
        elif answer == "checked":
            self._failure_log.working(_splits_subject(symbol))
        return answer


class _Notifiers:
    """The notifiers of one run: those it was given, else the saved ones, loaded once.

    Loaded when the first alert fires, so a run that fires nothing unseals no address.
    """

    def __init__(self, given: list[Notifier] | None, settings: Settings) -> None:
        self._notifiers = given
        self._settings = settings

    def get(self, session: Session) -> list[Notifier]:
        if self._notifiers is None:
            self._notifiers = load_notifiers(session, self._settings)
        return self._notifiers


async def _fire(
    session_factory: sessionmaker[Session],
    fire: Fire,
    now: datetime,
    settings: Settings,
    source_name: str,
    credit: Credit | None,
    notifiers: _Notifiers,
) -> bool:
    """Record ``fire`` and send its messages. False if the alert turned out not to be due.

    ``credit`` is what the source of the price asks to have shown beside it, if anything.
    """
    with session_factory() as session:
        try:
            entry = record_fire(
                session, fire, now, settings.locale, source_name=source_name, credit=credit
            )
        except AlreadyFired:
            # Another run got there first, or the alert was paused or deleted meanwhile.
            return False
        except StaleEvaluation:
            # The alert was edited meanwhile; the next run evaluates it as it now is.
            return False
        await deliver(session, entry, notifiers.get(session))
    return True


def _cause(error: ProviderError) -> str:
    """What the log calls the reason a price was not to be had.

    A refusal, and being left alone because of one, are one cause under one name: a
    back-off is the same failure from its first refusal to its end, not a new one each run.
    """
    return RateLimited.__name__ if isinstance(error, RateLimited) else type(error).__name__


def _names(items: Collection[str]) -> str:
    return ", ".join(items)


async def check_alerts_once(
    session_factory: sessionmaker[Session],
    quotes: QuoteService,
    settings: Settings,
    clock: Clock,
    notifiers: list[Notifier] | None = None,
    *,
    failure_log: FailureLog | None = None,
    guard: SplitGuard | None = None,
) -> CheckResult:
    """Check every active alert once. ``notifiers=None`` uses the saved notifiers.

    With a ``guard``, an alert whose target the price has met is not fired at once when
    the guard wants the stock's splits fetched first: on the day a split takes effect
    the price falls to a fraction, and the target has to be scaled before the two are
    compared. Then the alert is read again and judged again on the same price, and
    fires only if it is still due. If the splits cannot be fetched this time, the
    alert is held back, counted as not checked, and the next run tries again. If no
    provider in use has the stock's splits at all, the alert fires on the price alone,
    and that is logged once for the stock. Without a guard, nothing asks about splits.

    Whatever cannot be checked is logged through ``failure_log``. Pass the same
    one to every run and a lasting failure is logged once; without one, each
    run logs its failures afresh. An alert that fails never stops the others,
    and nothing that goes wrong while prices are fetched gets out of here: the
    alerts are counted as not checked, and the next run tries again.

    Safe to run while another run is in progress: ``record_fire`` lets only one
    of them fire any given alert.
    """
    if failure_log is None:
        failure_log = FailureLog()
    with session_factory() as session:
        alerts = _load_active_alerts(session)
        refs = instrument_refs(session, {alert.instrument_id for alert in alerts})

    # One request per instrument, however many alerts watch it, in the order of the alerts.
    asked: dict[int, InstrumentRef] = {}
    # For each instrument asked about: the symbol the log names it by.
    symbols: dict[int, str] = {}
    # The providers that can be asked about any of them, each once.
    sources: dict[str, None] = {}
    for instrument_id in dict.fromkeys(alert.instrument_id for alert in alerts):
        ref = refs[instrument_id]
        providers = quotes.providers_for(ref)
        if providers:
            asked[instrument_id] = ref
            symbols[instrument_id] = ref.symbols[providers[0]]
            sources.update(dict.fromkeys(providers))

    batch = QuoteBatch(quotes={}, failures={})
    if asked:
        try:
            # No ``max_age``: each provider's own cache age decides what is fetched.
            batch = await quotes.get(list(asked.values()))
        except Exception as exc:
            # A fault in a provider or in the fetching itself, not an answer. Only the
            # class: the text of an error can repeat what it was working on.
            failure_log.failing(
                _FETCH_SUBJECT, f"failed, alerts were not checked ({type(exc).__name__})"
            )
            return CheckResult(checked=0, fired=0, failures=len(alerts))
    failure_log.working(_FETCH_SUBJECT)

    prices_subject = "Prices from " + _names([quotes.source_name(source) for source in sources])
    # Everything this run looked at; a failure of anything else is out of date.
    current = {_FETCH_SUBJECT}
    # Nobody answered for anything, and not because the symbols are unknown: that is one
    # thing to say about the providers, not one thing to say about each symbol.
    outage = (
        bool(asked)
        and not batch.quotes
        and not any(isinstance(error, SymbolNotSupported) for error in batch.failures.values())
    )
    if asked:
        current.add(prices_subject)
        if outage:
            classes = sorted({_cause(error) for error in batch.failures.values()})
            failure_log.failing(
                prices_subject,
                f"none to be had ({_names(classes)}), asked for {_names(symbols.values())}",
            )
        else:
            failure_log.working(prices_subject)

    for instrument_id, symbol in symbols.items():
        if guard is not None:
            # Known for as long as the stock is watched, not only while an alert is due.
            current.add(_splits_subject(symbol))
        subject = f"Price of {symbol}"
        current.add(subject)
        if outage:
            # Said once, above. What was known about the symbol before stays known.
            continue
        error = batch.failures.get(instrument_id)
        if error is not None:
            failure_log.failing(subject, f"not available ({_cause(error)})")
        elif instrument_id in batch.quotes:
            failure_log.working(subject)
        else:
            failure_log.failing(subject, "not available (the provider did not answer for it)")

    now = clock.now()
    run_notifiers = _Notifiers(notifiers, settings)
    split_checks = _SplitChecks(guard, failure_log)
    checked = fired = failures = 0
    for alert in alerts:
        subject = f"Alert {alert.view.id}"
        current.add(subject)
        if alert.instrument_id not in asked:
            failures += 1
            failure_log.failing(
                subject, "not checked, no provider in use has a symbol for its stock"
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
                f"not checked, the price of {symbols[alert.instrument_id]} came in "
                f"{quote.currency} and the alert is in {alert.currency}",
            )
            continue
        try:
            fire = evaluate(alert.view, quote, now)
            if fire is not None:
                symbol = symbols[alert.instrument_id]
                splits = await split_checks.before_firing(asked[alert.instrument_id], quote, symbol)
                if splits == "try_later":
                    failures += 1
                    failure_log.failing(
                        subject, f"held back, the splits of {symbol} could not be checked"
                    )
                    continue
                if splits is not None:
                    # The sync may have scaled the target, and took a while: the alert
                    # is judged as it is stored now, on the price it was due on, and by
                    # the time it is now, so a price that grew too old meanwhile fires nothing.
                    view = await asyncio.to_thread(_stored_view, session_factory, alert.view.id)
                    fire = None if view is None else evaluate(view, quote, clock.now())
            if fire is not None and await _fire(
                session_factory,
                fire,
                now,
                settings,
                quotes.source_name(quote.source),
                # Whatever the spec of the provider that supplied this quote asks for.
                quotes.price_credit(quote.source),
                run_notifiers,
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
