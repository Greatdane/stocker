"""What the scheduler runs, each as one pass that can be run by hand as well.

The alert check: fetch prices, fire what is due, send what is waiting to be sent. And the two steps
of the daily job: fetch the splits and dividends of every instrument somebody follows,
then bring the stored daily prices of each up to date.
"""

import asyncio
import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, tzinfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, NotificationLog, Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.errors import ProviderError, RateLimited, SymbolNotSupported
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import Quote, QuoteBatch
from stocker.providers.base import Notifier
from stocker.providers.registry import Credit
from stocker.providers.router import InstrumentRef
from stocker.services.alert_dispatch import (
    IN_APP_CHANNEL,
    AlreadyFired,
    Channel,
    StaleEvaluation,
    rearm,
    record_fire,
)
from stocker.services.alert_eval import (
    MAX_QUOTE_AGE,
    AlertView,
    Fire,
    Rearm,
    SplitToday,
    evaluate,
)
from stocker.services.alert_targets import FollowTargets
from stocker.services.calendars import CalendarService, Trading
from stocker.services.corporate_actions import day_zone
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
    split_today,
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
    # Alerts that had fired and waited, and that this run armed again. Counted in ``checked``.
    armed: int = 0
    # Alerts whose price was made while their exchange was closed. Not counted in
    # ``checked`` or in ``failures``: nothing went wrong, and nothing was judged.
    closed: int = 0
    # Alerts that follow a cost when there is none to follow. Not counted in ``checked``
    # or in ``failures`` either.
    waiting: int = 0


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
# What the log calls the costs that alerts follow, when they cannot be worked out.
_COSTS_SUBJECT = "Followed costs"


@dataclass(frozen=True)
class _ActiveAlert:
    view: AlertView
    instrument_id: int
    # The currency the alert's target is in: the instrument's, in its major unit.
    currency: str


@dataclass(frozen=True)
class _Loaded:
    """What one run reads before it asks for a price."""

    alerts: list[_ActiveAlert]
    # Of every instrument an alert is on.
    refs: Mapping[int, InstrumentRef]
    # For each instrument a split takes effect on today: see ``splits.split_today``.
    splits_today: Mapping[int, SplitToday]


@dataclass
class _Sitting:
    """What one run knows of an instrument that its alerts are judged with."""

    quote: Quote
    # Whether the exchange was trading when the price was made. None: there is no
    # asking, or nobody was asked.
    trading: Trading | None
    # Where the instrument's day is counted.
    zone: tzinfo
    # What a price from before today's splits is multiplied by. None: no split today.
    # Read again once the split guard has run.
    split_today: SplitToday | None


def _load(
    session_factory: sessionmaker[Session],
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None,
) -> _Loaded:
    """Every active alert, and what is stored about the instruments they are on.

    Reads the database: for a worker thread.
    """
    with session_factory() as session:
        alerts = _load_active_alerts(session)
        refs = instrument_refs(session, {alert.instrument_id for alert in alerts})
        splits_today = {
            instrument_id: factor
            for instrument_id, ref in refs.items()
            if (factor := split_today(session, ref, now, exchanges, calendars)) is not None
        }
    return _Loaded(alerts=alerts, refs=refs, splits_today=splits_today)


def _load_active_alerts(session: Session) -> list[_ActiveAlert]:
    rows = session.execute(
        select(Alert, Instrument.quote_currency)
        .join(Instrument, Instrument.id == Alert.instrument_id)
        .where(Alert.status == "active")
        .order_by(Alert.id)
    ).all()
    notified = _last_notified(session, [alert.id for alert, _currency in rows])
    return [
        _ActiveAlert(
            view=_view(alert, notified.get(alert.id)),
            instrument_id=alert.instrument_id,
            currency=currency,
        )
        for alert, currency in rows
    ]


def _last_notified(session: Session, alert_ids: Sequence[int]) -> dict[int, datetime]:
    """When the latest notification of each of the alerts was written, for those with one.

    The entry written into the app, which every firing has (``record_fire``). The
    cooldown of an alert counts from it.
    """
    if not alert_ids:
        return {}
    rows = session.execute(
        select(NotificationLog.alert_id, func.max(NotificationLog.sent_at))
        .where(
            NotificationLog.alert_id.in_(alert_ids),
            NotificationLog.channel == IN_APP_CHANNEL,
        )
        .group_by(NotificationLog.alert_id)
    )
    found: dict[int, datetime] = {}
    for alert_id, sent_at in rows:
        if alert_id is not None and sent_at is not None:
            # An aggregate comes back as the column is stored: with no time zone.
            found[alert_id] = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC)
    return found


def _view(alert: Alert, last_notified_at: datetime | None) -> AlertView:
    """What evaluation needs of a stored alert, of whatever kind."""
    return AlertView(
        id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        status=alert.status,
        kind=alert.kind,
        after_fire=alert.after_fire,
        armed=alert.armed,
        rearm_margin_pct=alert.rearm_margin_pct,
        cooldown_minutes=alert.cooldown_minutes,
        last_fired_at=alert.last_fired_at,
        last_notified_at=last_notified_at,
        target_typed_at=alert.target_typed_at,
        target_known=alert.target_known,
    )


def _read_again(
    session_factory: sessionmaker[Session],
    alert_id: int,
    ref: InstrumentRef,
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None,
) -> tuple[AlertView | None, SplitToday | None]:
    """The alert as it is stored now, and today's splits of its instrument as stored now.

    No alert if it is no longer there. Reads the database: for a worker thread.
    """
    with session_factory() as session:
        alert = session.get(Alert, alert_id)
        view = (
            None
            if alert is None
            else _view(alert, _last_notified(session, [alert.id]).get(alert.id))
        )
        return view, split_today(session, ref, now, exchanges, calendars)


def _arm_again(session_factory: sessionmaker[Session], waited: Rearm) -> bool:
    """Arm the alert that ``waited``. For a worker thread.

    False if it turned out not to be waiting any more, or was edited meanwhile.
    """
    with session_factory() as session:
        return rearm(session, waited)


def _hours_subject(symbol: str) -> str:
    """What the log calls the trading hours of a stock, when they cannot be asked about."""
    return f"Trading hours of {symbol}"


def _splits_subject(symbol: str) -> str:
    """What the log calls the splits of a stock, when they cannot be checked."""
    return f"Splits of {symbol}"


class _SplitChecks:
    """The split guard of one run: each instrument's splits are asked for once at most.

    However many alerts on it are due, to fire or to be armed again, and whatever the
    answer was.
    """

    def __init__(self, guard: SplitGuard | None, failure_log: FailureLog) -> None:
        self._guard = guard
        self._failure_log = failure_log
        self._answers: dict[int, SplitCheck] = {}
        # Every instrument the guard was asked about, one it raised for included.
        self._asked: set[int] = set()

    async def before_firing(
        self, ref: InstrumentRef, quote: Quote, symbol: str, *, rearming: bool = False
    ) -> SplitCheck | None:
        """What came of asking for the splits of ``ref`` in this run.

        None when they were not asked for: there is no guard, or it did not want them.
        ``rearming`` says that the alert is due to be armed again, not to fire: the
        guard then wants the splits of whatever can split, however lately they were
        fetched. An answer this run already has is the answer, so that too is one
        request for an instrument in a run, however many of its alerts wait.
        """
        answer = self._answers.get(ref.instrument_id)
        if (
            answer is not None
            or self._guard is None
            or not self._guard.wanted(ref, quote, rearming=rearming)
        ):
            return answer
        self._asked.add(ref.instrument_id)
        answer = self._answers[ref.instrument_id] = await self._guard.check(ref)
        if answer == "cannot_know":
            self._failure_log.failing(
                _splits_subject(symbol),
                "cannot be checked by any provider in use; alerts fire on price alone",
            )
        elif answer == "gave_up":
            self._failure_log.failing(
                _splits_subject(symbol),
                "could not be fetched for as long as an alert waits for them; "
                "alerts fire without that check, and none is armed again",
            )
        elif answer == "checked":
            self._failure_log.working(_splits_subject(symbol))
        return answer

    def over(self, priced: Collection[int]) -> None:
        """Tell the guard that this run is over, and what it was asked in it.

        ``priced`` are the instruments the run had a price for that an alert can be
        judged on. What had one and was not asked about is not held any more; what
        had none is left as it was.
        """
        if self._guard is not None:
            self._guard.run_over(self._asked, priced)


class _FollowedCosts:
    """The costs that alerts follow, as one run can trust them.

    A target that follows a cost is stored, and is never trusted for long: it is
    worked out again when the run starts, and again for a stock whose splits the guard
    has just fetched. Once that has failed, no alert that follows a cost is judged
    for the rest of the run: its target may be for what was held before.
    """

    def __init__(self, follow: FollowTargets | None, failure_log: FailureLog) -> None:
        self._follow = follow
        self._failure_log = failure_log
        self.trusted = True

    async def work_out(self, instrument_id: int | None = None) -> None:
        """Work the targets out again: all of them, or those on one instrument.

        Never raises. Without anything to work them out with, they are taken as stored.
        """
        if self._follow is None:
            return
        try:
            await self._follow.refresh(instrument_id)
        except Exception as exc:
            self.trusted = False
            # Only the class: a database error's text repeats the row it could not write.
            self._failure_log.failing(
                _COSTS_SUBJECT,
                "could not be worked out, the alerts that follow one were not checked "
                f"({type(exc).__name__})",
            )
            return
        if instrument_id is None:
            self._failure_log.working(_COSTS_SUBJECT)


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
    calendars: CalendarService | None = None,
    exchanges: ExchangeTable | None = None,
    follow: FollowTargets | None = None,
    resolve: Resolve | None = None,
) -> CheckResult:
    """Check every active alert once, then send every notification that is due.

    An alert is judged on a price only if the price is a session's: with ``calendars``,
    the exchange is asked whether it was trading when the price was made, which is not
    when it was fetched. A price from outside the session fires nothing and arms
    nothing: the alert is counted as ``closed``, which is no failure and is not logged.
    A coin, a fund, and anything with no exchange or with hours nobody knows are judged
    on any fresh price. Without ``calendars`` nothing is asked, and everything is.
    ``exchanges`` says where each instrument's day is counted; without them it is UTC.

    With ``follow``, the target of every alert that follows a cost is worked out again
    from what is held before anything is read, and again for a stock once the split
    guard has fetched its splits: a split leaves such a target on the old share basis
    until then. If that cannot be done, no alert that follows a cost is judged in the
    rest of the run: each is counted as not checked, and it is logged once. Without
    ``follow`` the targets are judged as they are stored.

    An alert that follows a cost while there is none to follow is counted as
    ``waiting``, and is not judged on the target it had before.

    An alert that has fired and waits is armed again when the price says so, whatever
    it does after firing, and counted in ``armed``. It is not judged again in the run
    that arms it: the next run fires it, if it is due then.

    A firing is written with one row for each place it is to be sent, and nothing is
    sent while the alerts are checked. When all are checked, what is due is sent once
    (``outbox.deliver_due_once``): this run's firings, and whatever else waits, an
    earlier failure that is due again included. Given ``notifiers``, a firing is to be
    sent to those, each found by its channel's name. Given none, it is to be sent to
    the saved notifiers, found through ``resolve``, or, without one, built here over a
    client of this run's own.

    With a ``guard``, an alert of any kind that is due is not fired at once, and one
    that waits is not armed at once, when the guard wants the stock's splits fetched
    first: on the day a split takes effect the price falls to a fraction, and the
    target has to be scaled before the two are compared. Before a firing the guard
    wants them once a day, and again after a large move. Before an alert that waits
    is armed again it wants them every time, for whatever can split: once for a stock
    in a run, and only in a run whose price is back across a waiting alert's target.
    Then the alert and today's
    splits are read again and the alert is judged again on the same price, with what
    was known of the session, and fires, or is armed, only if that is still due. If
    the splits cannot be fetched this time, the alert is held back, counted as not
    checked, and the next run tries again; once it has been held at every run for
    ``Settings.split_guard_hold_minutes``, it is judged on the price alone, and if it
    fires its message says that its splits could not be checked. Only a firing is let
    through like that: an alert that waits stays held, and is armed again by the first
    run that has its splits, since one armed on a price from after a split fires a
    second time. If no provider in use has the stock's splits at all, the alert is
    judged on the price alone, to fire or to be armed, and that is logged once for
    the stock. Without a guard, nothing asks about splits.

    Whatever cannot be checked is logged through ``failure_log``. Pass the same
    one to every run and a lasting failure is logged once; without one, each
    run logs its failures afresh. An alert that fails never stops the others,
    and nothing that goes wrong while prices are fetched gets out of here: the
    alerts are counted as not checked, and the next run tries again.

    Safe to run while another run is in progress: ``record_fire`` lets only one
    of them fire any given alert. Every read and write of the database is made in a
    worker thread.
    """
    if failure_log is None:
        failure_log = FailureLog()
    split_checks = _SplitChecks(guard, failure_log)
    # First, so that every target read below is for what is held now.
    costs = _FollowedCosts(follow, failure_log)
    await costs.work_out()
    loaded = await asyncio.to_thread(_load, session_factory, clock.now(), exchanges, calendars)
    alerts, refs = loaded.alerts, loaded.refs
    # The instruments with an alert that follows a cost.
    following = {alert.instrument_id for alert in alerts if alert.view.kind == "pct_cost"}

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
            # There was no price to judge anything on: what the guard holds, it holds.
            split_checks.over(())
            # What waits from an earlier run is still due.
            await _send_what_is_due(session_factory, settings, clock, notifiers, resolve)
            return CheckResult(checked=0, fired=0, failures=len(alerts))
    failure_log.working(_FETCH_SUBJECT)

    prices_subject = "Prices from " + _names([quotes.source_name(source) for source in sources])
    # Everything this run looked at; a failure of anything else is out of date.
    current = {_FETCH_SUBJECT, _COSTS_SUBJECT}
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
    # Each instrument that has a price, with what its alerts are judged with. An
    # instrument whose exchange could not be asked about has none.
    sittings: dict[int, _Sitting] = {}
    for instrument_id, ref in asked.items():
        quote = batch.quotes.get(instrument_id)
        if quote is None:
            continue
        trading: Trading | None = None
        # Only for a price fresh enough to act on, and once however many alerts watch
        # the instrument: an old price fires nothing whenever it was made, and a
        # calendar cannot say what happened before the days it was read for.
        if calendars is not None and now - quote.as_of <= MAX_QUOTE_AGE:
            hours_subject = _hours_subject(symbols[instrument_id])
            current.add(hours_subject)
            try:
                trading = await asyncio.to_thread(
                    calendars.trading_of, ref.kind, ref.mic, quote.as_of
                )
            except Exception as exc:
                # Only the class: the text of an error can repeat what it was working on.
                failure_log.failing(
                    hours_subject,
                    f"could not be asked about, its alerts were not checked ({type(exc).__name__})",
                )
                continue
            failure_log.working(hours_subject)
        sittings[instrument_id] = _Sitting(
            quote=quote,
            trading=trading,
            zone=day_zone(ref.kind, ref.mic, exchanges),
            split_today=loaded.splits_today.get(instrument_id),
        )

    channels = _given_channels(notifiers)
    checked = fired = failures = armed = closed = waiting = 0
    for alert in alerts:
        subject = f"Alert {alert.view.id}"
        current.add(subject)
        if alert.instrument_id not in asked:
            failures += 1
            failure_log.failing(
                subject, "not checked, no provider in use has a symbol for its stock"
            )
            continue
        if alert.instrument_id not in batch.quotes:
            # Logged above, once for the symbol rather than once for each alert on it.
            failures += 1
            continue
        sitting = sittings.get(alert.instrument_id)
        if sitting is None:
            # Its exchange could not be asked about. Logged above, once for the stock.
            failures += 1
            continue
        quote = sitting.quote
        if quote.currency != alert.currency:
            # A target in one currency says nothing about a price in another.
            failures += 1
            failure_log.failing(
                subject,
                f"not checked, the price of {symbols[alert.instrument_id]} came in "
                f"{quote.currency} and the alert is in {alert.currency}",
            )
            continue
        if alert.view.kind == "pct_cost" and not costs.trusted:
            # Its target may be for what was held before. Logged once, for all of them.
            failures += 1
            continue
        if not alert.view.target_known:
            # There is no cost to follow: the target stored is the one it had before.
            waiting += 1
            failure_log.working(subject)
            continue
        if sitting.trading is not None and sitting.trading.state == "outside":
            closed += 1
            failure_log.working(subject)
            continue
        try:
            ref = asked[alert.instrument_id]
            result = _judge(alert.view, sitting, now)
            if result is not None:
                # Before an alert fires, and before one that waits is armed again: on
                # the day of a split a price that is a fraction of the last one has not
                # come back across a target that is still on the old share basis.
                symbol = symbols[alert.instrument_id]
                rearming = isinstance(result, Rearm)
                splits = await split_checks.before_firing(ref, quote, symbol, rearming=rearming)
                # Given up on, a firing goes ahead and says so. An arming does not: a
                # wrong one is a second fire, so it waits for as long as a fire is held.
                if splits == "try_later" or (splits == "gave_up" and rearming):
                    failures += 1
                    failure_log.failing(
                        subject, f"held back, the splits of {symbol} could not be checked"
                    )
                    continue
                if splits is not None:
                    if alert.instrument_id in following:
                        # A split stored just now is in no target that follows a cost
                        # yet: what is held is counted in today's shares from here on.
                        await costs.work_out(alert.instrument_id)
                        if alert.view.kind == "pct_cost" and not costs.trusted:
                            failures += 1
                            continue
                    again = await _judged_again(
                        session_factory, alert.view.id, ref, sitting, clock, exchanges, calendars
                    )
                    # Only what it was due for: one that was to fire is not armed
                    # instead, and one that was to be armed does not fire instead.
                    result = again if type(again) is type(result) else None
                    if splits == "gave_up" and isinstance(result, Fire):
                        # It waited as long as it is made to: it fires, and says so.
                        result = replace(result, unchecked_splits=True)
            if isinstance(result, Rearm):
                if await asyncio.to_thread(_arm_again, session_factory, result):
                    armed += 1
            elif result is not None:
                fire = result
                if await asyncio.to_thread(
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
    split_checks.over(
        [
            instrument_id
            for instrument_id, sitting in sittings.items()
            if now - sitting.quote.as_of <= MAX_QUOTE_AGE
        ]
    )
    await _send_what_is_due(session_factory, settings, clock, notifiers, resolve)
    return CheckResult(
        checked=checked,
        fired=fired,
        failures=failures,
        armed=armed,
        closed=closed,
        waiting=waiting,
    )


async def check_and_deliver(
    data: DataLayer, settings: Settings, clock: Clock, *, failure_log: FailureLog
) -> CheckResult:
    """The alert check as the scheduler runs it: ``check_alerts_once`` over all of ``data``.

    With its split guard, its calendars and exchanges, its working out of followed
    costs, and its saved notifiers. The check sends what is due when it has checked
    every alert, so a firing is on its way in the run that fired it. If the check
    fails before that, what is waiting is sent all the same, and the failure is then
    raised. Sending does not depend on this: the scheduler also sends on a timer of
    its own (``runner.DELIVERY_JOB_ID``), which is what sends a notice no check wrote.
    """
    try:
        return await check_alerts_once(
            data.session_factory,
            data.quotes,
            settings,
            clock,
            failure_log=failure_log,
            guard=data.split_guard,
            calendars=data.calendars,
            exchanges=data.exchanges,
            follow=data.follow_targets,
            resolve=data.notifier_for,
        )
    except Exception:
        await deliver_due_once(data.session_factory, settings, clock, resolve=data.notifier_for)
        raise


def _judge(view: AlertView, sitting: _Sitting, now: datetime) -> Fire | Rearm | None:
    """What the price of ``sitting`` does to ``view``. The one way the check judges."""
    return evaluate(
        view,
        sitting.quote,
        now,
        trading=sitting.trading,
        zone=sitting.zone,
        split_today=sitting.split_today,
    )


async def _judged_again(
    session_factory: sessionmaker[Session],
    alert_id: int,
    ref: InstrumentRef,
    sitting: _Sitting,
    clock: Clock,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None,
) -> Fire | Rearm | None:
    """An alert that was due to fire or to be armed, judged again once the split guard has run.

    The sync may have stored a split and scaled the target, and took a while. So the
    alert and today's splits are read as they are stored now, and the alert is judged
    on the price it was due on, with what was known of the session, and by the time
    it is now: a price that grew too old meanwhile fires nothing. Today's splits are
    kept on ``sitting``, for the alerts of the instrument that are judged after this one.
    """
    view, sitting.split_today = await asyncio.to_thread(
        _read_again, session_factory, alert_id, ref, clock.now(), exchanges, calendars
    )
    if view is None:
        return None
    return _judge(view, sitting, clock.now())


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
    follow: FollowTargets | None = None,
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

    With ``follow``, a split that is new to this sync has the target of each alert
    that follows the cost of that instrument worked out again at once, as a split
    typed on a page has: the cost of a share is another one now. If that cannot be
    done it is logged by its class and fails nothing: the split is stored, and the
    next alert check works the targets out before it judges any.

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
            if follow is not None and synced.result.new_splits:
                await _follow_after_split(follow, ref)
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


async def _follow_after_split(follow: FollowTargets, ref: InstrumentRef) -> None:
    """Work out again the targets that follow the cost of ``ref``. Never raises."""
    try:
        await follow.refresh(ref.instrument_id)
    except Exception as exc:
        # Only the class: a database error's text repeats the row it could not write.
        logger.warning(
            "Followed costs of %s: could not be worked out after its split, "
            "the next alert check does it (%s)",
            _symbol(ref),
            type(exc).__name__,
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
    follow: FollowTargets | None = None,
) -> tuple[ActionsResult, BackfillResult]:
    """The daily job, once: ``sync_actions_once``, then ``backfill_history_once``.

    In that order: a split that is new, or recent, discards the stored prices, and the
    second step fetches them whole. ``follow`` is passed to the first.

    When it started is stored before anything is asked, and when it ran to its end is
    stored after both steps, whatever failed for one instrument or another: so that a
    start of the app soon afterwards does not ask for everything again (see
    ``DailyRuns``). A run that is cut short stores no end.
    """
    await asyncio.to_thread(_record, session_factory, DAILY_STARTED_KEY, clock.now())
    actions = await sync_actions_once(
        session_factory, splits, dividends, failure_log=actions_log, follow=follow
    )
    filled = await backfill_history_once(session_factory, history, clock, failure_log=history_log)
    await asyncio.to_thread(_record, session_factory, DAILY_COMPLETED_KEY, clock.now())
    return actions, filled
