"""What the scheduler runs, each as one pass that can be run by hand as well.

The alert check: fetch prices, fire what is due, send what is waiting to be sent. And the two steps
of the daily job: fetch the splits and dividends of every instrument somebody follows,
then bring the stored daily prices of each up to date.
"""

import asyncio
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import Alert, Instrument, Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.errors import ProviderError, RateLimited, SymbolNotSupported
from stocker.domain.types import Quote, QuoteBatch
from stocker.providers.base import Notifier
from stocker.providers.registry import Credit
from stocker.providers.router import InstrumentRef
from stocker.services.alert_dispatch import (
    AlreadyFired,
    Channel,
    StaleEvaluation,
    record_fire,
)
from stocker.services.alert_eval import AlertView, Fire, Rearm, evaluate
from stocker.services.dividends import DividendService
from stocker.services.history import HistoryService, NotStorable
from stocker.services.instruments import followed_instrument_ids, instrument_refs
from stocker.services.outbox import Due, Resolve, deliver_due_once, saved_notifiers
from stocker.services.quotes import QuoteService
from stocker.services.splits import (
    SPLITTABLE,
    SplitCheck,
    SplitGuard,
    SplitsService,
    cannot_know,
)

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
        # Only an alert on a typed price is judged: the number of any other kind is a
        # percentage, and judged as a price it would fire on almost any quote.
        .where(Alert.status == "active", Alert.kind == "price")
        .order_by(Alert.id)
    ).all()
    views = ((_view(alert), alert.instrument_id, currency) for alert, currency in rows)
    return [
        _ActiveAlert(view=view, instrument_id=instrument_id, currency=currency)
        for view, instrument_id, currency in views
        if view is not None
    ]


def _view(alert: Alert) -> AlertView | None:
    """What evaluation needs of an alert on a typed price. None for one of any other kind."""
    if alert.kind != "price" or alert.direction == "moves":
        return None
    # ``armed``: an alert that keeps alerting has fired and waits, and is not judged
    # as if it could fire again. Nothing arms it here yet.
    return AlertView(
        id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        status=alert.status,
        armed=alert.armed,
    )


def _firing(result: Fire | Rearm | None) -> Fire | None:
    """The firing in what evaluation decided. A view from ``_view`` is always armed, so
    there is never an alert to arm again here."""
    return result if isinstance(result, Fire) else None


def _stored_view(session_factory: sessionmaker[Session], alert_id: int) -> AlertView | None:
    """The alert as it is stored now. None if it is no longer there, or is no longer on
    a typed price. Reads the database."""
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


def _by_name(notifiers: Sequence[Notifier]) -> Resolve:
    """A ``Resolve`` over ``notifiers``, each found by its channel's name. Reads nothing.

    The first of a name, when two have one. None for a row waiting for any other place.
    """
    named: dict[str, Notifier] = {}
    for notifier in notifiers:
        named.setdefault(notifier.channel, notifier)

    def resolve(due: Due) -> Notifier | None:
        return named.get(due.channel)

    return resolve


def _given_channels(notifiers: Sequence[Notifier] | None) -> list[Channel] | None:
    """The places a firing is to be sent when the check was given ``notifiers``.

    One for each name. None when it was given none: the saved ones are used.
    """
    if notifiers is None:
        return None
    names = dict.fromkeys(notifier.channel for notifier in notifiers)
    return [Channel(notifier_id=None, name=name, kind="apprise") for name in names]


def _fire(
    session_factory: sessionmaker[Session],
    fire: Fire,
    now: datetime,
    settings: Settings,
    source_name: str,
    credit: Credit | None,
    channels: Sequence[Channel] | None,
) -> bool:
    """Record ``fire``, with a row for each place it is to be sent. For a worker thread.

    False if the alert turned out not to be due. Nothing is sent from here.
    ``credit`` is what the source of the price asks to have shown beside it, if anything.
    ``channels`` are the places to send it; None for every saved notifier that is enabled.
    """
    with session_factory() as session:
        try:
            record_fire(
                session,
                fire,
                now,
                settings.locale,
                source_name=source_name,
                credit=credit,
                channels=channels,
                public_url=settings.public_url,
            )
        except AlreadyFired:
            # Another run got there first, or the alert was paused or deleted meanwhile.
            return False
        except StaleEvaluation:
            # The alert was edited meanwhile; the next run evaluates it as it now is.
            return False
    return True


async def _send_what_is_due(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: Clock,
    notifiers: Sequence[Notifier] | None,
    resolve: Resolve | None,
) -> None:
    """Send every notification that is due, whatever it is about. Never raises.

    Through ``notifiers`` when the check was given them, each by its channel's name;
    else through ``resolve``; and with neither, through the saved notifiers, over a
    client that lives no longer than this.
    """
    if notifiers is not None:
        await deliver_due_once(session_factory, settings, clock, resolve=_by_name(notifiers))
    elif resolve is not None:
        await deliver_due_once(session_factory, settings, clock, resolve=resolve)
    else:
        try:
            async with httpx.AsyncClient() as http:
                await deliver_due_once(
                    session_factory,
                    settings,
                    clock,
                    resolve=saved_notifiers(session_factory, settings, http),
                )
        except Exception as error:
            # Only the class: nothing that failed here is the check's to answer for.
            logger.warning("What is waiting could not be sent (%s)", type(error).__name__)


def _cause(error: Exception | type[Exception]) -> str:
    """What the log calls the reason something was not to be had: the error's class.

    Only the class: the text of an error can repeat what it was working on. A refusal,
    and being left alone because of one, are one cause under one name: a back-off is
    the same failure from its first refusal to its end, not a new one each run.
    """
    kind = error if isinstance(error, type) else type(error)
    return RateLimited.__name__ if issubclass(kind, RateLimited) else kind.__name__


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
    resolve: Resolve | None = None,
) -> CheckResult:
    """Check every active alert once, then send every notification that is due.

    A firing is written with one row for each place it is to be sent, and nothing is
    sent while the alerts are checked. When all are checked, what is due is sent once
    (``outbox.deliver_due_once``): this run's firings, and whatever else waits, an
    earlier failure that is due again included. Given ``notifiers``, a firing is to be
    sent to those, each found by its channel's name. Given none, it is to be sent to
    the saved notifiers, found through ``resolve``, or, without one, built here over a
    client of this run's own.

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
            # What waits from an earlier run is still due.
            await _send_what_is_due(session_factory, settings, clock, notifiers, resolve)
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
    channels = _given_channels(notifiers)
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
            fire = _firing(evaluate(alert.view, quote, now))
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
                    fire = None if view is None else _firing(evaluate(view, quote, clock.now()))
            if fire is not None and await asyncio.to_thread(
                _fire,
                session_factory,
                fire,
                now,
                settings,
                quotes.source_name(quote.source),
                # Whatever the spec of the provider that supplied this quote asks for.
                quotes.price_credit(quote.source),
                channels,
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
    await _send_what_is_due(session_factory, settings, clock, notifiers, resolve)
    return CheckResult(checked=checked, fired=fired, failures=failures)


# --- the daily job: splits and dividends, then price history -------------------------------


@dataclass(frozen=True)
class ActionsResult:
    """What one sync of the splits and dividends of everything followed came to."""

    # Instruments asked about.
    instruments: int
    new_splits: int
    new_dividends: int
    alerts_rescaled: int
    # Dividend entries created, updated or removed.
    entries_changed: int
    # Instruments, of those asked about, whose splits and dividends no provider in use
    # has at all: asking again later would come to the same.
    skipped: int
    # Instruments of which something could not be fetched or worked out this time.
    failures: int


@dataclass(frozen=True)
class BackfillResult:
    """What one pass over the daily price history of everything followed came to."""

    # Instruments whose daily history is now stored and up to date.
    instruments: int
    # Not asked about, or nothing kept: no provider in use has a symbol for them,
    # their data may not be kept, or their source had no daily prices to give.
    skipped: int
    # Instruments whose history could not be fetched this time.
    failures: int


# What the log calls each step as a whole, when it cannot even start.
_ACTIONS_SUBJECT = "Splits and dividends"
_HISTORY_SUBJECT = "Price history"


def _followed(session_factory: sessionmaker[Session]) -> list[InstrumentRef]:
    """Every instrument somebody follows, in the order they were stored. Reads the database."""
    with session_factory() as session:
        refs = instrument_refs(session, followed_instrument_ids(session))
    return [refs[instrument_id] for instrument_id in sorted(refs)]


async def _followed_or_none(
    session_factory: sessionmaker[Session], subject: str, failure_log: FailureLog
) -> list[InstrumentRef] | None:
    """``_followed``, from a worker thread. None, and logged, if they could not be read."""
    try:
        refs = await asyncio.to_thread(_followed, session_factory)
    except Exception as exc:
        failure_log.failing(subject, f"failed, nothing was asked about ({_cause(exc)})")
        return None
    failure_log.working(subject)
    return refs


def _symbol(ref: InstrumentRef) -> str:
    """What the log calls the instrument: its symbol at the first provider that has one.

    The first by the provider's id, so it is the same name at every run.
    """
    for provider_id in sorted(ref.symbols):
        if ref.symbols[provider_id]:
            return ref.symbols[provider_id]
    return f"instrument {ref.instrument_id}"


async def sync_actions_once(
    session_factory: sessionmaker[Session],
    splits: SplitsService,
    dividends: DividendService,
    *,
    failure_log: FailureLog | None = None,
) -> ActionsResult:
    """Fetch the splits and dividends of every share and fund somebody follows, once.

    Followed is held, watched, pinned or with an alert. Crypto, indices and currency pairs
    have no splits or dividends and are not asked about. One instrument at a time,
    through the router and its rate limiter: first ``splits.sync``, which stores what
    is new, scales the alert targets and discards a price history that a new or a
    recent split has put on two bases; then ``dividends.refresh`` for every portfolio,
    so that an estimate follows a new split, a new dividend gets one, and so does a
    dividend whose ex-date has begun since the last run. The estimates are refreshed
    from what is stored even when nothing could be fetched.

    An instrument fails when either question could not be asked for a reason that
    passes: what is not known is never taken for "there is none", and the next run
    asks again. It is skipped, not failed, when no provider in use has its splits or
    its dividends at all (none knows the symbol, none can be asked, none is in use for
    them): that is said once in the log while it lasts. When only one of the two
    cannot be known and the other was answered, the instrument is synced. One failure
    never stops the others, and nothing that goes wrong gets out of here. Failures are
    logged through ``failure_log`` as ``check_alerts_once`` logs its own: pass the
    same one to every run and a lasting failure is logged once. It must not be the
    alert check's: each forgets what the other is watching.

    Safe to run beside the alert check: the splits service does one thing at a time
    for an instrument.
    """
    if failure_log is None:
        failure_log = FailureLog()
    refs = await _followed_or_none(session_factory, _ACTIONS_SUBJECT, failure_log)
    if refs is None:
        return ActionsResult(
            instruments=0,
            new_splits=0,
            new_dividends=0,
            alerts_rescaled=0,
            entries_changed=0,
            skipped=0,
            failures=1,
        )

    current = {_ACTIONS_SUBJECT}
    instruments = new_splits = new_dividends = alerts_rescaled = entries_changed = 0
    skipped = failures = 0
    for ref in refs:
        if ref.kind not in SPLITTABLE:
            continue
        instruments += 1
        subject = f"{_ACTIONS_SUBJECT} of {_symbol(ref)}"
        current.add(subject)
        problems: list[str] = []
        unknowable = False
        try:
            synced = await splits.sync(ref)
        except ProviderError as error:
            # Neither question was answered, and the error is that of the splits.
            if cannot_know(error):
                unknowable = True
            else:
                problems.append(f"could not be fetched ({_cause(error)})")
        except Exception as exc:
            problems.append(f"could not be fetched ({_cause(exc)})")
        else:
            new_splits += len(synced.result.new_splits)
            new_dividends += synced.result.new_dividends
            alerts_rescaled += synced.alerts_rescaled
            # One that cannot be known, beside one that was answered, is no problem.
            for what, unanswered in (
                ("splits", synced.result.splits_error),
                ("dividends", synced.result.dividends_error),
            ):
                if unanswered is not None and not cannot_know(unanswered):
                    problems.append(f"the {what} could not be fetched ({_cause(unanswered)})")
        try:
            refreshed = await dividends.refresh(ref)
        except Exception as exc:
            problems.append(f"the dividend estimates could not be worked out ({_cause(exc)})")
        else:
            entries_changed += refreshed.created + refreshed.updated + refreshed.removed
        if problems:
            failures += 1
            failure_log.failing(subject, "; ".join(problems))
        elif unknowable:
            skipped += 1
            failure_log.failing(subject, "not to be had from any provider in use; skipped")
        else:
            failure_log.working(subject)

    failure_log.forget_all_but(current)
    return ActionsResult(
        instruments=instruments,
        new_splits=new_splits,
        new_dividends=new_dividends,
        alerts_rescaled=alerts_rescaled,
        entries_changed=entries_changed,
        skipped=skipped,
        failures=failures,
    )


async def backfill_history_once(
    session_factory: sessionmaker[Session],
    history: HistoryService,
    clock: Clock,
    *,
    failure_log: FailureLog | None = None,
) -> BackfillResult:
    """Bring the stored daily prices of every instrument somebody follows up to date, once.

    Of any kind: a coin has a price history as a share has. One instrument at a time,
    through ``history.get``, which fetches the whole series when nothing is stored
    (as after ``sync_actions_once`` discarded it for a split), adds to it when it is
    due, and asks nobody when it was asked a moment ago. Nothing is read back but the
    bar of this moment, if there is one.

    Skipped, not failed: an instrument no provider in use has a symbol for, which is
    not asked about at all; one whose data may not be kept; and one whose source
    answered with no bars. Everything else that keeps a series from being stored and
    up to date is a failure, an unknown symbol reported by the provider included: the
    next run tries again. A stored series that could not be added to stays as it is,
    and counts as failed.

    One failure never stops the others, and nothing that goes wrong gets out of here.
    Failures are logged through ``failure_log``, as ``sync_actions_once`` logs its
    own; give each of the two its own.
    """
    if failure_log is None:
        failure_log = FailureLog()
    refs = await _followed_or_none(session_factory, _HISTORY_SUBJECT, failure_log)
    if refs is None:
        return BackfillResult(instruments=0, skipped=0, failures=1)

    current = {_HISTORY_SUBJECT}
    instruments = skipped = failures = 0
    for ref in refs:
        providers = history.providers_for(ref, "1d")
        if not providers:
            skipped += 1
            continue
        subject = f"{_HISTORY_SUBJECT} of {ref.symbols[providers[0]]}"
        current.add(subject)
        now = clock.now()
        try:
            await history.get(ref, "1d", now, now)
            stored = await asyncio.to_thread(history.adjusted_through, ref.instrument_id, "1d")
        except NotStorable:
            skipped += 1
            failure_log.working(subject)
            continue
        except Exception as exc:
            failures += 1
            failure_log.failing(subject, f"not available ({_cause(exc)})")
            continue
        # What ``get`` logged and did not raise, having stored bars to answer with.
        behind = history.last_failure(ref.instrument_id, "1d")
        if behind is not None and not issubclass(behind, NotStorable):
            failures += 1
            failure_log.failing(subject, f"could not be brought up to date ({_cause(behind)})")
            continue
        if behind is not None or stored is None:
            skipped += 1
        else:
            instruments += 1
        failure_log.working(subject)

    failure_log.forget_all_but(current)
    return BackfillResult(instruments=instruments, skipped=skipped, failures=failures)


# --- the daily job as a whole, and when it last ran ----------------------------------------

# The keys, in ``settings``, of when the daily job last started and last ran to its end.
DAILY_STARTED_KEY = "daily_sync_started_at"
DAILY_COMPLETED_KEY = "daily_sync_completed_at"


@dataclass(frozen=True)
class DailyRuns:
    """When the daily job last started, and when it last ran to its end. None: never."""

    started: datetime | None = None
    completed: datetime | None = None


def _moment(session: Session, key: str) -> datetime | None:
    row = session.get(Setting, (LOCAL_USER_ID, key))
    if row is None or not isinstance(row.value, str):
        return None
    try:
        moment = datetime.fromisoformat(row.value)
    except ValueError:
        return None
    return None if moment.tzinfo is None else moment


def daily_runs(session_factory: sessionmaker[Session]) -> DailyRuns:
    """What is stored of the daily job's last runs, by the scheduler or by hand.

    Reads the database: call it from a worker thread, not from the event loop.
    """
    with session_factory() as session:
        return DailyRuns(
            started=_moment(session, DAILY_STARTED_KEY),
            completed=_moment(session, DAILY_COMPLETED_KEY),
        )


def _record(session_factory: sessionmaker[Session], key: str, moment: datetime) -> None:
    with session_factory.begin() as session:
        ensure_local_user(session)
        row = session.get(Setting, (LOCAL_USER_ID, key))
        if row is None:
            session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=moment.isoformat()))
        else:
            row.value = moment.isoformat()


async def run_daily_once(
    session_factory: sessionmaker[Session],
    splits: SplitsService,
    dividends: DividendService,
    history: HistoryService,
    clock: Clock,
    *,
    actions_log: FailureLog | None = None,
    history_log: FailureLog | None = None,
) -> tuple[ActionsResult, BackfillResult]:
    """The daily job, once: ``sync_actions_once``, then ``backfill_history_once``.

    In that order: a split that is new, or recent, discards the stored prices, and the
    second step fetches them whole.

    When it started is stored before anything is asked, and when it ran to its end is
    stored after both steps, whatever failed for one instrument or another: so that a
    start of the app soon afterwards does not ask for everything again (see
    ``DailyRuns``). A run that is cut short stores no end.
    """
    await asyncio.to_thread(_record, session_factory, DAILY_STARTED_KEY, clock.now())
    actions = await sync_actions_once(session_factory, splits, dividends, failure_log=actions_log)
    filled = await backfill_history_once(session_factory, history, clock, failure_log=history_log)
    await asyncio.to_thread(_record, session_factory, DAILY_COMPLETED_KEY, clock.now())
    return actions, filled
