"""The one place the data layer is put together.

``build_data_layer`` reads what the user chose (which providers are switched on, their
keys, limits and chains), builds each provider that can be used, and wires the rate
limiter, the health board, the router and the services that keep what was fetched
(quotes, price history, splits and dividends, exchange rates) around them, the one
that applies splits to alerts and stored history, the guard that has a stock's splits
fetched before an alert on it fires, the one that keeps each portfolio's dividend
entries, the one that works holdings and gains out from those, the one that works
out the target of each alert that follows what the shares held cost, the one that
says whether an exchange is open, and the one that keeps each stock's market value
and price to earnings. It also builds the notifier of a saved channel, over the same
HTTP client.
"""

import asyncio
import logging
import threading
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, get_args

import httpx
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import NotifierKind
from stocker.domain.exchanges import ExchangeTable, load_exchange_table
from stocker.domain.types import Capability
from stocker.providers.base import Notifier, Provider
from stocker.providers.fake import FakeProvider
from stocker.providers.health import Health, HealthBoard
from stocker.providers.ratelimit import Limits, RateLimiter
from stocker.providers.registry import (
    PROVIDER_MODULES,
    ProviderContext,
    Registry,
    fake_registry,
    load_registry,
)
from stocker.providers.router import ProviderRouter
from stocker.services.alert_targets import FollowTargets
from stocker.services.calendars import CalendarService
from stocker.services.corporate_actions import CorporateActionsService
from stocker.services.dividends import DividendService
from stocker.services.fundamentals import FundamentalsService
from stocker.services.fx import FxService
from stocker.services.history import HistoryService
from stocker.services.holdings import HoldingsService
from stocker.services.outbox import Due, build_notifier, saved_notifiers
from stocker.services.provider_config import (
    Chains,
    api_key,
    is_enabled,
    limits_for,
    load_chains,
    probed,
    write_health,
)
from stocker.services.quotes import QuoteService
from stocker.services.splits import SplitGuard, SplitsService

logger = logging.getLogger(__name__)

# How long closing the layer waits for what was begun in the background before it
# stops it. Long enough for what is nearly done, short enough that stopping stocker
# is never held up by a long row of exchange rates.
BACKGROUND_GRACE_SECONDS = 5


@dataclass(frozen=True)
class _Wiring:
    """What the saved settings come to: who is in use, how often, and in which order."""

    providers: Mapping[str, Provider]
    chains: Chains
    probed: Mapping[str, frozenset[Capability]]
    limits: Mapping[str, Limits]


class _HealthRecorder:
    """Logs each change of a provider's health once, and stores it without holding up the loop.

    ``changed`` is the health board's ``on_change``. The board calls it in the middle of
    a request, on the event loop, so the write is handed to a worker thread. A write that
    fails is logged and dropped: the board in memory is what decides anything.
    """

    def __init__(self, registry: Registry, session_factory: sessionmaker[Session]) -> None:
        self._registry = registry
        self._session_factory = session_factory
        # The newest health of each provider that has a write under way or waiting.
        self._latest: dict[str, Health] = {}
        # One write at a time, each of the newest health: none can store an older one last.
        self._lock = threading.Lock()
        self._pending: set[asyncio.Future[None]] = set()

    def changed(self, provider_id: str, health: Health) -> None:
        name = self._registry.get(provider_id).display_name
        if health.state == "ok":
            logger.info("%s is answering again", name)
        elif health.state == "backing_off":
            until = "further notice" if health.blocked_until is None else health.blocked_until
            logger.warning(
                "%s refused a request for being asked too often, and is left alone until %s",
                name,
                until,
            )
        else:
            logger.warning(
                "%s is failing: %d requests in a row went wrong, the last with %s",
                name,
                health.consecutive_failures,
                health.last_error,
            )
        self._latest[provider_id] = health
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Nobody's loop to hold up.
            self._write(provider_id)
            return
        write = loop.run_in_executor(None, self._write, provider_id)
        self._pending.add(write)
        write.add_done_callback(self._pending.discard)

    def _write(self, provider_id: str) -> None:
        with self._lock:
            health = self._latest[provider_id]
            try:
                with self._session_factory.begin() as session:
                    write_health(session, provider_id, health)
            except Exception as error:
                # Only the class: a database error's text repeats what it could not write.
                logger.warning(
                    "The health of %s could not be saved (%s)", provider_id, type(error).__name__
                )

    async def settle(self) -> None:
        """Wait for the writes under way to finish."""
        while self._pending:
            await asyncio.gather(*self._pending)
            # Waiting for what has finished already does not let anything else run,
            # and it is something else that takes a finished write off the list.
            await asyncio.sleep(0)


@dataclass
class DataLayer:
    registry: Registry
    exchanges: ExchangeTable
    limiter: RateLimiter
    health: HealthBoard
    router: ProviderRouter
    quotes: QuoteService
    history: HistoryService
    actions: CorporateActionsService
    splits: SplitsService
    # Asked by the alert check before an alert fires: have the stock's splits been fetched?
    split_guard: SplitGuard
    fx: FxService
    # Keeps each portfolio's dividend entries, and adds up what was received.
    dividends: DividendService
    holdings: HoldingsService
    # The targets of the alerts that follow what the shares held cost.
    follow_targets: FollowTargets
    # Whether an exchange is open. Its first answer for a calendar takes a second: ask it
    # from a worker thread.
    calendars: CalendarService
    # Market value and price to earnings, fetched when a stock's page is looked at.
    fundamentals: FundamentalsService
    # Set only when ``Settings.provider`` is ``fake``.
    fake: FakeProvider | None
    _settings: Settings = field(repr=False)
    _clock: Clock = field(repr=False)
    _session_factory: sessionmaker[Session] = field(repr=False)
    _http: httpx.AsyncClient = field(repr=False)
    # False when the caller gave the client, and so closes it.
    _owns_http: bool = field(repr=False)
    _recorder: _HealthRecorder = field(repr=False)
    # One reload at a time, each reading what is saved when its turn comes: one that
    # read earlier can then never be put in force after one that read later.
    _reloading: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    # What was begun with ``in_background`` and has not finished. A task that nothing
    # else holds can be dropped half done: these are held here until they are.
    _background: set[asyncio.Task[object]] = field(default_factory=set, repr=False)

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def session_factory(self) -> sessionmaker[Session]:
        return self._session_factory

    def notifier_for(self, due: Due) -> Notifier | None:
        """The saved notifier a waiting notification goes through: an ``outbox.Resolve``.

        None when it was removed. Raises ``outbox.SwitchedOff`` when it is saved but
        switched off, and ``secrets.SecretError`` when its address cannot be unsealed,
        which ``deliver_due_once`` counts as a failed try and makes again later. It
        reads the database, so it is for a worker thread: ``deliver_due_once`` calls
        it on one.
        """
        return saved_notifiers(self._session_factory, self._settings, self._http)(due)

    def build_notifier(self, kind: NotifierKind, name: str, address: str) -> Notifier:
        """A notifier for ``address``, saved or not: for sending a test. Sends nothing."""
        return build_notifier(kind, name, address, self._http)

    async def reload(self) -> None:
        """Rebuild the providers and the chains from what is saved now.

        For after a change of settings: a key, a switch, a limit or a chain. Requests
        under way finish with the providers they started with, the alert check's
        included. Two reloads asked for at once run one after the other, so what is in
        force in the end is what was saved last.
        """
        async with self._reloading:
            wiring = await asyncio.to_thread(
                _wire,
                self._settings,
                self._clock,
                self._session_factory,
                self.registry,
                self.exchanges,
                self.limiter,
                self._http,
                self.fake,
            )
            _apply_limits(self.limiter, wiring)
            self.router.reconfigure(wiring.providers, wiring.chains, wiring.probed)

    def in_background(self, coroutine: Coroutine[Any, Any, object]) -> None:
        """Begin ``coroutine`` on the running event loop, and do not wait for it.

        For what follows something that is saved already and need not keep its page
        waiting: what follows an import. It is kept until it has finished. ``aclose``
        waits ``BACKGROUND_GRACE_SECONDS`` for it and then stops it, so only what is
        safe to stop half done belongs here. If it fails, that is logged, by the class
        of the error alone, and nothing else is told: whoever began it has gone.

        Raises ``RuntimeError`` where no event loop is running, with nothing begun.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Closed, so that it is not left as one that was never awaited.
            coroutine.close()
            raise
        task = loop.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._finished)

    async def _settle_background(self) -> None:
        """Wait ``BACKGROUND_GRACE_SECONDS`` for what is in the background, then stop
        what is left, and say how many were stopped."""
        loop = asyncio.get_running_loop()
        until = loop.time() + BACKGROUND_GRACE_SECONDS
        # Again and again: one of them may begin another.
        while self._background and (left := until - loop.time()) > 0:
            await asyncio.wait(set(self._background), timeout=left)
            # A finished one is taken off the list by something else that has to run.
            await asyncio.sleep(0)
        stopped = 0
        while self._background:
            tasks = set(self._background)
            for task in tasks:
                task.cancel()
            stopped += len(tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)
        if stopped:
            logger.info(
                "Stopped %d things begun in the background that had not finished: what "
                "they had not done is done when it is next needed",
                stopped,
            )

    def _finished(self, task: asyncio.Task[object]) -> None:
        self._background.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            # Only the class: the text of an error can repeat what it was given.
            logger.warning(
                "Something begun in the background did not finish (%s)", type(error).__name__
            )

    async def aclose(self) -> None:
        """Let what was begun in the background finish if it soon does, and stop it if
        not; let the fetches begun for a page and the health writes under way finish;
        and close what the layer opened."""
        # What is in the background first: it fetches.
        await self._settle_background()
        # The fetches before the writes: one that fails changes a provider's health.
        await self.fundamentals.settle()
        await self._recorder.settle()
        if self._owns_http:
            await self._http.aclose()


def build_data_layer(
    settings: Settings,
    clock: Clock,
    session_factory: sessionmaker[Session],
    *,
    http: httpx.AsyncClient | None = None,
    modules: Sequence[str] = PROVIDER_MODULES,
) -> DataLayer:
    """Put the data layer together from ``settings`` and what the database holds.

    With ``Settings.provider`` set to ``fake`` the only provider is a ``FakeProvider``
    that knows the demo stocks, asked for everything. Otherwise the providers are the
    registered ones (the ``SPEC`` of each of ``modules``) that are switched on and have
    the key they need. The database must be migrated; nothing is written to it here.

    Close the layer with ``aclose``. An ``http`` client given here is the caller's to close.
    """
    exchanges = load_exchange_table(settings.data_dir)
    fake: FakeProvider | None = None
    if settings.provider == "fake":
        fake = FakeProvider(clock)
        fake.add_demo_stocks()
        registry = fake_registry(fake)
    else:
        registry = load_registry(modules)

    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=settings.backoff_initial_seconds),
        backoff_max=timedelta(seconds=settings.backoff_max_seconds),
        backoff_ceiling=timedelta(hours=settings.backoff_ceiling_hours),
    )
    recorder = _HealthRecorder(registry, session_factory)
    health = HealthBoard(clock, on_change=recorder.changed)
    owns_http = http is None
    if http is None:
        http = httpx.AsyncClient()

    wiring = _wire(settings, clock, session_factory, registry, exchanges, limiter, http, fake)
    _apply_limits(limiter, wiring)
    router = ProviderRouter(
        wiring.providers,
        registry,
        wiring.chains,
        limiter,
        health,
        batch_size=settings.quote_batch_size,
        probed=wiring.probed,
    )
    history = HistoryService(router, session_factory, registry, settings, clock)
    quotes = QuoteService(router, session_factory, registry, settings, clock)
    fx = FxService(router, session_factory, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock, exchanges=exchanges)
    splits = SplitsService(session_factory, actions, history, exchanges, settings, clock)
    dividends = DividendService(session_factory, actions, history, fx, clock, exchanges=exchanges)
    calendars = CalendarService(exchanges, settings.data_dir, clock)
    holdings = HoldingsService(
        session_factory, quotes, fx, dividends, clock, exchanges=exchanges, calendars=calendars
    )
    return DataLayer(
        registry=registry,
        exchanges=exchanges,
        limiter=limiter,
        health=health,
        router=router,
        quotes=quotes,
        history=history,
        actions=actions,
        splits=splits,
        split_guard=SplitGuard(splits, exchanges, settings, clock),
        fx=fx,
        dividends=dividends,
        holdings=holdings,
        follow_targets=FollowTargets(session_factory, holdings),
        calendars=calendars,
        fundamentals=FundamentalsService(router, session_factory, registry, settings, clock),
        fake=fake,
        _settings=settings,
        _clock=clock,
        _session_factory=session_factory,
        _http=http,
        _owns_http=owns_http,
        _recorder=recorder,
    )


def _wire(
    settings: Settings,
    clock: Clock,
    session_factory: sessionmaker[Session],
    registry: Registry,
    exchanges: ExchangeTable,
    limiter: RateLimiter,
    http: httpx.AsyncClient,
    fake: FakeProvider | None,
) -> _Wiring:
    """Read the saved settings and build each provider that is switched on and has its key."""
    providers: dict[str, Provider] = {}
    found: dict[str, frozenset[Capability]] = {}
    limits: dict[str, Limits] = {}
    with session_factory() as session:
        if fake is None:
            chains = load_chains(session, registry)
        else:
            # The fake is asked for everything, whatever chains were saved for real providers.
            everything = dict.fromkeys(get_args(Capability), (fake.id,))
            chains = Chains(default=everything, per_exchange={}, per_kind={})
        for spec in registry.all():
            if not is_enabled(session, registry, spec.id):
                continue
            key = api_key(session, settings, spec.id) if spec.requires_api_key else None
            if spec.requires_api_key and key is None:
                continue
            limits[spec.id] = limits_for(session, registry, spec.id)
            able = probed(session, spec.id)
            if able is not None:
                found[spec.id] = able
            providers[spec.id] = spec.factory(
                ProviderContext(
                    settings=settings,
                    clock=clock,
                    throttle=limiter.throttle(spec.id),
                    http=http,
                    api_key=key,
                    exchanges=exchanges,
                )
            )
    return _Wiring(providers=providers, chains=chains, probed=found, limits=limits)


def _apply_limits(limiter: RateLimiter, wiring: _Wiring) -> None:
    for provider_id, limits in wiring.limits.items():
        limiter.configure(provider_id, limits)
