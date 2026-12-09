import asyncio
import dataclasses
import logging
import threading
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, get_args

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import (
    Alert,
    DividendEntry,
    Instrument,
    InstrumentSymbol,
    NotificationLog,
    PriceBar,
    Setting,
)
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import (
    CapabilityNotSupported,
    DeliveryError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import ExchangeTable, load_exchange_table
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    InstrumentKind,
    Interval,
    Quote,
    QuoteBatch,
    QuoteRequest,
    Split,
)
from stocker.providers.fake import FAKE_LIMITS, FakeNotifier, FakeProvider, fake_spec
from stocker.providers.health import HealthBoard
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.providers.ratelimit import RateLimiter
from stocker.providers.registry import Credit, Registry
from stocker.providers.router import InstrumentRef, ProviderRouter
from stocker.scheduler import jobs
from stocker.scheduler.jobs import (
    ActionsResult,
    BackfillResult,
    CheckResult,
    DailyRuns,
    FailureLog,
    backfill_history_once,
    check_alerts_once,
    daily_runs,
    run_daily_once,
    sync_actions_once,
)
from stocker.secrets import seal
from stocker.services import outbox
from stocker.services.alert_dispatch import AlreadyFired, record_fire
from stocker.services.alert_eval import Fire
from stocker.services.alert_targets import FollowTargets
from stocker.services.alerts import set_status
from stocker.services.calendars import CalendarService, Trading
from stocker.services.corporate_actions import CorporateActionsService
from stocker.services.dividends import DividendService, RefreshResult, entries
from stocker.services.fx import FxService
from stocker.services.history import DAILY_START, HistoryService
from stocker.services.holdings import HoldingsService
from stocker.services.outbox import Due
from stocker.services.portfolios import create_portfolio
from stocker.services.provider_config import Chains
from stocker.services.quotes import QuoteService
from stocker.services.splits import (
    SPLIT_CAUSE,
    SplitCheck,
    SplitGuard,
    SplitsService,
    SplitSync,
)
from stocker.services.trades import NewTrade, add_trade
from stocker.services.watchlists import add_item, create_watchlist

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
# How long a provider's data may be kept.
Storage = Literal["permanent", "cache_24h"]
SECRET_ADDRESS = "ntfy://ntfy.example/quiet-topic"


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


class RecordingProvider(FakeProvider):
    """A fake provider that remembers each batch asked of it, and lets other tasks run."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__(clock)
        self.batches: list[list[QuoteRequest]] = []

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        self.batches.append(requests)
        await asyncio.sleep(0)
        return await super().get_quotes(requests)


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(NOW)


@pytest.fixture
def fake_provider(clock: FixedClock) -> RecordingProvider:
    return RecordingProvider(clock)


def router_over(
    settings: Settings,
    clock: FixedClock,
    *providers: FakeProvider,
    credits: dict[str, Credit] | None = None,
    storage: Storage = "permanent",
) -> tuple[ProviderRouter, Registry]:
    """A router that asks ``providers``, in that order, and nobody else, and its registry.

    ``credits`` is the credit on the spec of each provider that has one, by provider id.
    ``storage`` is how long the data of every one of them may be kept.
    """
    registry = Registry(
        [
            dataclasses.replace(
                fake_spec(provider), credit=(credits or {}).get(provider.id), storage=storage
            )
            for provider in providers
        ]
    )
    ids = tuple(provider.id for provider in providers)
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=settings.backoff_initial_seconds),
        backoff_max=timedelta(seconds=settings.backoff_max_seconds),
        backoff_ceiling=timedelta(hours=settings.backoff_ceiling_hours),
    )
    for provider in providers:
        limiter.configure(provider.id, FAKE_LIMITS)
    router = ProviderRouter(
        {provider.id: provider for provider in providers},
        registry,
        Chains(default=dict.fromkeys(get_args(Capability), ids), per_exchange={}, per_kind={}),
        limiter,
        HealthBoard(clock),
        batch_size=settings.quote_batch_size,
    )
    return router, registry


def service_over(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    *providers: FakeProvider,
    credits: dict[str, Credit] | None = None,
) -> QuoteService:
    """A quote service whose router asks ``providers``, in that order, and nobody else.

    It remembers no quote from one call to the next, so each check sees the price as the
    test last set it. What is remembered, and for how long, is tested with the service.
    ``credits`` is the credit on the spec of each provider that has one, by provider id.
    """
    settings = settings.model_copy(update={"quote_cache_seconds": 0})
    router, registry = router_over(settings, clock, *providers, credits=credits)
    return QuoteService(router, session_factory, registry, settings, clock)


def guard_over(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    *providers: FakeProvider,
) -> SplitGuard:
    """A split guard whose splits come from ``providers``, in that order."""
    router, registry = router_over(settings, clock, *providers)
    exchanges = load_exchange_table(settings.data_dir)
    history = HistoryService(router, session_factory, registry, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock, exchanges=exchanges)
    splits = SplitsService(session_factory, actions, history, exchanges, settings, clock)
    return SplitGuard(splits, exchanges, settings, clock)


@pytest.fixture
def quotes(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    fake_provider: RecordingProvider,
) -> QuoteService:
    """The quote service the checks go through, over the test's one provider."""
    return service_over(session_factory, settings, clock, fake_provider)


@pytest.fixture
def phone() -> FakeNotifier:
    return FakeNotifier(channel="phone")


@pytest.fixture(autouse=True)
def local_user(session_factory: sessionmaker[Session]) -> None:
    with session_factory.begin() as session:
        ensure_local_user(session)


def add_instrument(
    session_factory: sessionmaker[Session],
    symbol: str | None,
    currency: str = "EUR",
    provider: str = "fake",
    kind: InstrumentKind = "share",
    mic: str | None = None,
    unit_scale: int = 1,
) -> int:
    with session_factory.begin() as session:
        instrument = Instrument(
            kind=kind,
            mic=mic,
            ticker=(symbol or "NONE").split(".")[0],
            name=f"{symbol} plc",
            quote_currency=currency,
            quote_unit_scale=unit_scale,
            created_at=NOW,
        )
        session.add(instrument)
        session.flush()
        if symbol is not None:
            session.add(
                InstrumentSymbol(instrument_id=instrument.id, provider=provider, symbol=symbol)
            )
        return instrument.id


def add_alert(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    threshold: str,
    direction: Literal["rises_to", "falls_to"] = "rises_to",
    status: Literal["active", "paused", "fired"] = "active",
    after_fire: Literal["spend", "keep"] = "spend",
    created: datetime = NOW,
) -> int:
    with session_factory.begin() as session:
        alert = Alert(
            user_id=1,
            instrument_id=instrument_id,
            direction=direction,
            threshold=Decimal(threshold),
            original_threshold=Decimal(threshold),
            status=status,
            after_fire=after_fire,
            created_at=created,
        )
        session.add(alert)
        session.flush()
        return alert.id


def status_of(session_factory: sessionmaker[Session], alert_id: int) -> str:
    with session_factory() as session:
        return session.get_one(Alert, alert_id).status


def log_rows(session_factory: sessionmaker[Session]) -> list[NotificationLog]:
    with session_factory() as session:
        return list(session.scalars(select(NotificationLog).order_by(NotificationLog.id)))


async def test_alert_fires_once_when_target_is_reached(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "VOW3.DE"), "76.00")

    async def check() -> CheckResult:
        return await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    fake_provider.set_quote("VOW3.DE", Decimal("75.00"), "EUR")
    assert await check() == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"

    fake_provider.set_quote("VOW3.DE", Decimal("76.50"), "EUR")
    assert await check() == CheckResult(checked=1, fired=1, failures=0)
    assert status_of(session_factory, alert_id) == "fired"

    assert await check() == CheckResult(checked=0, fired=0, failures=0)  # spent
    assert len(phone.sent) == 1
    title, body, _url = phone.sent[0]
    assert title == "VOW3.DE plc reached €76.50"
    assert body == (
        "VOW3 rose to €76.50, at or above your target of €76.00. "
        "Price from Fake at 4 Mar 2026, 12:00 UTC."
    )
    assert [(row.channel, row.delivered) for row in log_rows(session_factory)] == [
        ("in_app", True),
        ("phone", True),
    ]


async def test_a_fire_carries_the_credit_its_source_asks_for_beside_prices(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    credit = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")
    quotes = service_over(
        session_factory, settings, clock, fake_provider, credits={fake_provider.id: credit}
    )
    alert_id = add_alert(session_factory, add_instrument(session_factory, "VOW3.DE"), "76.00")
    fake_provider.set_quote("VOW3.DE", Decimal("76.50"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert status_of(session_factory, alert_id) == "fired"
    expected = (
        "VOW3 rose to €76.50, at or above your target of €76.00. "
        "Price from Fake at 4 Mar 2026, 12:00 UTC. "
        "Prices by Nobody (https://example.invalid)"
    )
    # What the notifier was sent, the in-app entry and the log of the sending all say it.
    assert [body for _title, body, _url in phone.sent] == [expected]
    assert [(row.channel, row.body) for row in log_rows(session_factory)] == [
        ("in_app", expected),
        ("phone", expected),
    ]


async def test_a_credit_that_belongs_in_the_settings_is_not_put_in_a_fire(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    credit = Credit("Rates by Nobody", "https://example.invalid", "settings")
    quotes = service_over(
        session_factory, settings, clock, fake_provider, credits={fake_provider.id: credit}
    )
    add_alert(session_factory, add_instrument(session_factory, "VOW3.DE"), "76.00")
    fake_provider.set_quote("VOW3.DE", Decimal("76.50"), "EUR")

    await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert [body for _title, body, _url in phone.sent] == [
        "VOW3 rose to €76.50, at or above your target of €76.00. "
        "Price from Fake at 4 Mar 2026, 12:00 UTC."
    ]


@pytest.mark.parametrize("threshold,fired", [("0.75", 0), ("0.74", 1)])
async def test_pence_quote_against_pound_target(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    threshold: str,
    fired: int,
) -> None:
    # A share quoted in pence: its target is typed, and stored, in pounds.
    instrument_id = add_instrument(session_factory, "VOD.L", "GBP", unit_scale=100)
    add_alert(session_factory, instrument_id, threshold)
    fake_provider.set_quote("VOD.L", Decimal("74.2"), "GBp")  # served as 0.742 GBP

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result.fired == fired
    assert len(phone.sent) == fired
    if fired:
        # Written in pence, as the pages write it.
        assert phone.sent[0][0] == "VOD.L plc reached 74.2p"
        assert phone.sent[0][1].startswith("VOD rose to 74.2p, at or above your target of 74p.")


async def test_falls_to_alert_fires_at_or_below_its_target(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    add_alert(session_factory, instrument_id, "62.00", direction="falls_to")
    fake_provider.set_quote("GOOD", Decimal("62.00"), "EUR")
    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])
    assert result.fired == 1
    assert "fell to €62.00, at or below your target of €62.00" in phone.sent[0][1]


async def test_one_bad_symbol_does_not_block_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    bad = add_alert(session_factory, add_instrument(session_factory, "BAD"), "5")
    good = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.fail("BAD", SymbolNotSupported("BAD"))
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert (result.fired, result.failures) == (1, 1)
    assert result.checked == 1
    assert status_of(session_factory, good) == "fired"
    assert status_of(session_factory, bad) == "active"


async def test_alert_without_a_symbol_for_this_provider_is_a_failure(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    no_symbol = add_alert(session_factory, add_instrument(session_factory, None), "5")
    elsewhere = add_alert(
        session_factory, add_instrument(session_factory, "OTHER", provider="yfinance"), "5"
    )
    fake_provider.set_quote("OTHER", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=2)
    assert fake_provider.batches == []  # nothing to ask for
    assert status_of(session_factory, no_symbol) == "active"
    assert status_of(session_factory, elsewhere) == "active"


async def test_provider_outage_fires_nothing(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = add_alert(session_factory, add_instrument(session_factory, "AAA"), "5")
    second = add_alert(session_factory, add_instrument(session_factory, "BBB"), "5")
    fake_provider.set_quote("AAA", Decimal("10"), "EUR")
    fake_provider.set_quote("BBB", Decimal("10"), "EUR")
    fake_provider.fail_all(ProviderUnavailable("no answer"))

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=2)
    assert status_of(session_factory, first) == "active"
    assert status_of(session_factory, second) == "active"
    assert phone.sent == []
    assert log_rows(session_factory) == []
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "Fake" in warnings[0].getMessage()


async def test_failed_delivery_does_not_refire(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    broken = FakeNotifier(
        channel="phone",
        address=SECRET_ADDRESS,
        fail_with=DeliveryError(f"refused by {SECRET_ADDRESS}"),
    )

    with caplog.at_level(logging.DEBUG):
        first = await check_alerts_once(session_factory, quotes, settings, clock, [broken])
        second = await check_alerts_once(session_factory, quotes, settings, clock, [broken])

    assert (first.fired, second.fired) == (1, 0)
    assert status_of(session_factory, alert_id) == "fired"
    rows = log_rows(session_factory)
    assert [(row.channel, row.delivered) for row in rows] == [("in_app", True), ("phone", False)]
    assert rows[1].error is not None and "quiet-topic" not in rows[1].error
    assert "quiet-topic" not in caplog.text


async def test_same_symbol_requested_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    shared = add_instrument(session_factory, "GOOD")
    other = add_instrument(session_factory, "ELSE")
    add_alert(session_factory, shared, "5")
    add_alert(session_factory, shared, "20")
    add_alert(session_factory, other, "20")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    fake_provider.set_quote("ELSE", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=3, fired=1, failures=0)
    assert fake_provider.batches == [
        [
            QuoteRequest(instrument_id=shared, symbol="GOOD"),
            QuoteRequest(instrument_id=other, symbol="ELSE"),
        ]
    ]


async def test_paused_and_fired_alerts_are_not_checked(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    paused = add_alert(session_factory, instrument_id, "5", status="paused")
    add_alert(session_factory, instrument_id, "5", status="fired")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=0)
    assert fake_provider.batches == []
    assert status_of(session_factory, paused) == "paused"
    assert phone.sent == []


async def test_a_percentage_is_not_judged_as_a_price(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    # A move of 5% in a day: the 5 is no price, and a price of 10 is not "at or above" it.
    instrument_id = add_instrument(session_factory, "GOOD")
    with session_factory.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument_id,
                kind="pct_day",
                direction="moves",
                threshold=Decimal(5),
                original_threshold=Decimal(5),
                created_at=NOW,
            )
        )
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR", prev_close=Decimal("9.80"))

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    # Judged, as what it is: up 2.04% of 5%.
    assert result == CheckResult(checked=1, fired=0, failures=0)
    with session_factory() as session:
        assert [alert.status for alert in session.scalars(select(Alert))] == ["active"]
    assert phone.sent == [] and log_rows(session_factory) == []


async def test_quote_too_old_to_act_on_does_not_fire(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR", as_of=NOW - timedelta(hours=3))

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"


async def test_notifiers_are_loaded_from_the_database_when_none_are_given(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[tuple[str, str | None, str]] = []

    async def record_send(
        self: AppriseNotifier,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        sent.append((self.channel, self.address, title))

    monkeypatch.setattr(AppriseNotifier, "send", record_send)
    with session_factory.begin() as session:
        session.add(
            NotifierRow(
                user_id=1,
                kind="apprise",
                name="phone",
                address_sealed=seal(SECRET_ADDRESS, settings),
            )
        )
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    with caplog.at_level(logging.DEBUG):
        result = await check_alerts_once(session_factory, quotes, settings, clock)

    assert result.fired == 1
    assert sent == [("phone", SECRET_ADDRESS, "GOOD plc reached €10.00")]
    assert [row.channel for row in log_rows(session_factory)] == ["in_app", "phone"]
    assert "quiet-topic" not in caplog.text


async def test_overlapping_runs_fire_an_alert_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    # Both runs read the alert as active before either has its quotes.
    results = await asyncio.gather(
        check_alerts_once(session_factory, quotes, settings, clock, [phone]),
        check_alerts_once(session_factory, quotes, settings, clock, [phone]),
    )

    assert len(fake_provider.batches) == 2
    assert sorted(result.fired for result in results) == [0, 1]
    assert [result.checked for result in results] == [1, 1]
    assert len(phone.sent) == 1
    assert status_of(session_factory, alert_id) == "fired"
    assert [row.channel for row in log_rows(session_factory)] == ["in_app", "phone"]


async def test_alert_that_keeps_alerting_fires_once_and_not_on_the_next_run(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(
        session_factory, add_instrument(session_factory, "GOOD"), "5", after_fire="keep"
    )
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    first = await check_alerts_once(session_factory, quotes, settings, clock, [phone])
    second = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert (first.fired, second.fired) == (1, 0)
    assert len(phone.sent) == 1
    # It stays active and waits: the price has not been back across its target.
    with session_factory() as session:
        alert = session.get_one(Alert, alert_id)
        assert (alert.status, alert.armed) == ("active", False)
    assert [row.channel for row in log_rows(session_factory)] == ["in_app", "phone"]


async def test_alert_edited_while_prices_were_fetched_is_left_for_the_next_run(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")

    class EditedMeanwhile(FakeProvider):
        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            with session_factory.begin() as session:
                session.get_one(Alert, alert_id).threshold = Decimal("20")
            return await super().get_quotes(requests)

    provider = EditedMeanwhile(clock)
    provider.set_quote("GOOD", Decimal("10"), "EUR")
    quotes = service_over(session_factory, settings, clock, provider)

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"
    assert phone.sent == []
    assert log_rows(session_factory) == []

    provider.set_quote("GOOD", Decimal("25"), "EUR")
    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])
    assert result.fired == 1
    assert "your target of €20.00" in phone.sent[0][1]


@pytest.mark.parametrize("after_fire", ["spend", "keep"])
def test_two_sessions_racing_on_one_alert_fire_it_once(
    session_factory: sessionmaker[Session], after_fire: Literal["spend", "keep"]
) -> None:
    alert_id = add_alert(
        session_factory, add_instrument(session_factory, "GOOD"), "5", after_fire=after_fire
    )
    fire = Fire(
        alert_id=alert_id,
        direction="rises_to",
        threshold=Decimal("5"),
        price=Decimal("10"),
        cause="target_reached",
        source="fake",
        as_of=NOW,
    )
    racers = 4
    start = threading.Barrier(racers)
    outcomes: list[str] = []

    def race() -> None:
        with session_factory() as session:
            assert session.get_one(Alert, alert_id).status == "active"
            start.wait(timeout=10)
            try:
                record_fire(session, fire, NOW, "en_GB", source_name="Fake")
            except AlreadyFired:
                outcomes.append("already fired")
            else:
                outcomes.append("fired")

    threads = [threading.Thread(target=race) for _ in range(racers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes) == ["already fired"] * (racers - 1) + ["fired"]
    # Spent, it is fired. Kept, it stays active and is not armed: either stops the rest.
    with session_factory() as session:
        alert = session.get_one(Alert, alert_id)
        assert (alert.status, alert.armed) == (
            ("fired", True) if after_fire == "spend" else ("active", False)
        )
    assert len(log_rows(session_factory)) == 1


def messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


async def test_alert_that_cannot_be_fired_does_not_stop_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    broken = add_alert(session_factory, instrument_id, "5")
    sound = add_alert(session_factory, instrument_id, "6")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    real_record_fire = jobs.record_fire

    def record_fire(session: Session, fire: Fire, *args: object, **kwargs: object) -> object:
        if fire.alert_id == broken:
            raise InvalidOperation(f"cannot write {SECRET_ADDRESS}")
        return real_record_fire(session, fire, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(jobs, "record_fire", record_fire)

    with caplog.at_level(logging.INFO):
        result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=1, failures=1)
    assert status_of(session_factory, broken) == "active"
    assert status_of(session_factory, sound) == "fired"
    assert len(phone.sent) == 1
    (warning,) = messages(caplog, logging.WARNING)
    assert f"Alert {broken}" in warning and "InvalidOperation" in warning
    # Only the class of the error is logged: its text could hold anything.
    assert "quiet-topic" not in caplog.text


async def test_an_alert_whose_message_cannot_be_sent_does_not_stop_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    first = add_alert(session_factory, instrument_id, "5")
    second = add_alert(session_factory, instrument_id, "6")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    class FallsOverOnce(FakeNotifier):
        async def send(
            self,
            title: str,
            body: str,
            *,
            url: str | None = None,
            payload: Mapping[str, Any] | None = None,
        ) -> None:
            if not fell_over:
                fell_over.append(title)
                raise RuntimeError("delivery fell over")
            await super().send(title, body, url=url, payload=payload)

    fell_over: list[str] = []
    phone = FallsOverOnce(channel="phone")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    # Sending is no part of firing: both fired, and the one that arrived is sent once.
    assert (result.fired, result.failures) == (2, 0)
    assert (status_of(session_factory, first), status_of(session_factory, second)) == (
        "fired",
        "fired",
    )
    assert len(fell_over) == 1 and len(phone.sent) == 1
    pushes = [row for row in log_rows(session_factory) if row.channel == "phone"]
    assert sorted((row.delivered, row.error) for row in pushes if row.delivered) == [(True, None)]
    (failed,) = [row for row in pushes if not row.delivered]
    assert failed.error == "RuntimeError: delivery fell over"
    assert failed.next_attempt_at == clock.now() + timedelta(minutes=1)


async def test_nothing_is_sent_until_every_alert_is_checked(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    first = add_alert(session_factory, instrument_id, "5")
    second = add_alert(session_factory, instrument_id, "6")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    seen: list[tuple[str, str]] = []

    class Looking(FakeNotifier):
        async def send(
            self,
            title: str,
            body: str,
            *,
            url: str | None = None,
            payload: Mapping[str, Any] | None = None,
        ) -> None:
            statuses = await asyncio.to_thread(
                lambda: (status_of(session_factory, first), status_of(session_factory, second))
            )
            seen.append(statuses)
            await super().send(title, body, url=url, payload=payload)

    phone = Looking(channel="phone")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result.fired == 2
    assert seen == [("fired", "fired"), ("fired", "fired")]
    assert len(phone.sent) == 2


async def test_a_firing_for_given_notifiers_waits_under_each_ones_name(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
) -> None:
    # A saved notifier is no place for a firing that was given its own.
    with session_factory.begin() as session:
        session.add(
            NotifierRow(
                user_id=1,
                kind="apprise",
                name="saved",
                address_sealed=seal(SECRET_ADDRESS, settings),
            )
        )
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    phone, desk = FakeNotifier(channel="phone"), FakeNotifier(channel="desk")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone, desk])

    assert result.fired == 1
    assert len(phone.sent) == 1 and len(desk.sent) == 1
    assert [
        (row.channel, row.notifier_id, row.delivered, row.attempts)
        for row in log_rows(session_factory)
    ] == [("in_app", None, True, 0), ("phone", None, True, 1), ("desk", None, True, 1)]


async def test_a_message_that_failed_is_sent_by_a_later_check_and_the_alert_fires_no_more(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    broken = FakeNotifier(channel="phone", fail_with=DeliveryError("refused"))
    phone = FakeNotifier(channel="phone")

    first = await check_alerts_once(session_factory, quotes, settings, clock, [broken])
    # Not yet due again: half a minute on, nothing is tried.
    clock.moment += timedelta(seconds=30)
    await check_alerts_once(session_factory, quotes, settings, clock, [phone])
    assert phone.sent == []
    clock.moment += timedelta(seconds=30)
    later = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert (first.fired, later.fired) == (1, 0)
    assert status_of(session_factory, alert_id) == "fired"
    assert len(phone.sent) == 1
    rows = log_rows(session_factory)
    assert [(row.channel, row.delivered, row.attempts, row.error) for row in rows] == [
        ("in_app", True, 0, None),
        ("phone", True, 2, None),
    ]


async def test_what_waits_is_sent_though_no_price_could_be_fetched(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    broken = FakeNotifier(channel="phone", fail_with=DeliveryError("refused"))
    await check_alerts_once(session_factory, quotes, settings, clock, [broken])
    add_alert(session_factory, add_instrument(session_factory, "NEXT"), "5")

    async def fall_over(*_args: object, **_kwargs: object) -> QuoteBatch:
        raise RuntimeError("made-up")

    monkeypatch.setattr(quotes, "get", fall_over)
    clock.moment += timedelta(minutes=1)
    phone = FakeNotifier(channel="phone")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=1)
    assert len(phone.sent) == 1


async def test_the_check_sends_through_the_resolve_it_is_given(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
) -> None:
    with session_factory.begin() as session:
        saved = NotifierRow(
            user_id=1, kind="apprise", name="phone", address_sealed=seal(SECRET_ADDRESS, settings)
        )
        session.add(saved)
        session.flush()
        saved_id = saved.id
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    phone = FakeNotifier(channel="phone")
    asked: list[tuple[int | None, str, str]] = []

    def resolve(due: Due) -> FakeNotifier:
        # Where the database may be read: never on the event loop.
        asked.append((due.notifier_id, due.channel, threading.current_thread().name))
        return phone

    result = await check_alerts_once(session_factory, quotes, settings, clock, resolve=resolve)

    assert result.fired == 1
    assert len(phone.sent) == 1
    ((notifier_id, channel, thread),) = asked
    assert (notifier_id, channel) == (saved_id, "phone")
    assert thread != threading.main_thread().name
    assert [(row.channel, row.delivered) for row in log_rows(session_factory)] == [
        ("in_app", True),
        ("phone", True),
    ]


async def test_stored_target_too_long_to_be_a_price_does_not_block_a_later_alert(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    overlong = add_alert(session_factory, instrument_id, "9" * 35, direction="falls_to")
    later = add_alert(session_factory, instrument_id, "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result.failures == 0
    assert status_of(session_factory, later) == "fired"
    assert status_of(session_factory, overlong) == "fired"
    assert [title for title, _body, _url in phone.sent] == ["GOOD plc reached €10.00"] * 2


async def test_failed_symbol_is_logged_once_until_something_changes(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GONE.L"), "5")
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "500")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    fake_provider.fail("GONE.L", SymbolNotSupported("GONE.L"))
    failure_log = FailureLog()

    async def check() -> list[str]:
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await check_alerts_once(
                session_factory, quotes, settings, clock, [phone], failure_log=failure_log
            )
        assert messages(caplog, logging.ERROR) == []
        return messages(caplog, logging.WARNING)

    (first,) = await check()
    assert "GONE.L" in first and "SymbolNotSupported" in first
    assert "GOOD" not in first
    assert await check() == []  # the same failure is not repeated
    assert await check() == []

    fake_provider.fail("GONE.L", RateLimited("GONE.L"))
    (changed,) = await check()
    assert "GONE.L" in changed and "RateLimited" in changed
    assert await check() == []

    fake_provider.set_quote("GONE.L", Decimal("1"), "EUR")
    assert await check() == []
    (recovered,) = messages(caplog, logging.INFO)
    assert "GONE.L" in recovered and "again" in recovered
    assert await check() == []
    assert messages(caplog, logging.INFO) == []

    fake_provider.fail("GONE.L", RateLimited("GONE.L"))
    (again,) = await check()  # failing anew after a recovery is news
    assert "RateLimited" in again


async def test_without_a_failure_log_every_run_reports_its_failures(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GONE.L"), "5")
    fake_provider.fail("GONE.L", SymbolNotSupported("GONE.L"))
    for _ in range(2):
        await check_alerts_once(session_factory, quotes, settings, clock, [phone])
    assert len(messages(caplog, logging.WARNING)) == 2


async def test_provider_outage_is_logged_once_and_its_end_is_logged(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "500")
    down = FakeProvider(clock)
    down.fail_all(ProviderUnavailable("no answer"))
    up = FakeProvider(clock)
    up.set_quote("GOOD", Decimal("10"), "EUR")
    failure_log = FailureLog()

    # A quote service for each provider, as the provider itself used to be handed over.
    while_down = service_over(session_factory, settings, clock, down)
    while_up = service_over(session_factory, settings, clock, up)

    with caplog.at_level(logging.INFO):
        for quotes in (while_down, while_down, while_up, while_up):
            await check_alerts_once(
                session_factory, quotes, settings, clock, [phone], failure_log=failure_log
            )

    (warning,) = messages(caplog, logging.WARNING)
    assert "Fake" in warning and "ProviderUnavailable" in warning
    (recovered,) = messages(caplog, logging.INFO)
    assert "Fake" in recovered and "again" in recovered


async def test_alert_without_a_symbol_is_logged_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, None), "5")
    failure_log = FailureLog()
    for _ in range(2):
        await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )
    (warning,) = messages(caplog, logging.WARNING)
    assert f"Alert {alert_id}" in warning and "symbol" in warning


async def test_failure_of_a_deleted_alert_is_forgotten_quietly(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GONE.L"), "5")
    fake_provider.fail("GONE.L", SymbolNotSupported("GONE.L"))
    failure_log = FailureLog()

    async def check() -> None:
        await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )

    await check()
    with session_factory.begin() as session:
        session.delete(session.get_one(Alert, alert_id))
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await check()
    assert caplog.records == []  # no "working again" for a symbol nobody watches

    add_alert(session_factory, 1, "5")
    await check()
    assert len(messages(caplog, logging.WARNING)) == 1  # and a new alert on it is news again


@pytest.mark.parametrize("direction", ["rises_to", "falls_to"])
async def test_quote_in_another_currency_is_a_failure_and_is_never_evaluated(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
    direction: Literal["rises_to", "falls_to"],
) -> None:
    pounds = add_instrument(session_factory, "VOD.L", "GBP")
    mismatched = add_alert(session_factory, pounds, "0.75", direction=direction)
    sound = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    # Pence that the provider did not recognise as pence: a hundred times too large.
    fake_provider.set_quote("VOD.L", Decimal("74.2"), "GBX_UNKNOWN")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    failure_log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )

    assert await check() == CheckResult(checked=1, fired=1, failures=1)
    assert status_of(session_factory, mismatched) == "active"
    assert status_of(session_factory, sound) == "fired"
    assert len(phone.sent) == 1
    (warning,) = messages(caplog, logging.WARNING)
    assert f"Alert {mismatched}" in warning
    assert "GBX_UNKNOWN" in warning and "GBP" in warning

    caplog.clear()
    assert await check() == CheckResult(checked=0, fired=0, failures=1)
    assert messages(caplog, logging.WARNING) == []  # not repeated

    fake_provider.set_quote("VOD.L", Decimal("74.2"), "GBp")
    with caplog.at_level(logging.INFO):
        result = await check()
    assert result.failures == 0 and result.checked == 1
    (recovered,) = messages(caplog, logging.INFO)
    assert f"Alert {mismatched}" in recovered


async def test_symbol_the_provider_says_nothing_about_is_logged(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "QUIET"), "5")

    class SaysNothing(FakeProvider):
        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            return QuoteBatch(quotes={}, failures={})

    quotes = service_over(session_factory, settings, clock, SaysNothing(clock))
    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=1)
    (warning,) = messages(caplog, logging.WARNING)
    assert "QUIET" in warning


# --- the check through the router: back-off, the cache, more than one provider -----------


async def test_refused_provider_is_left_alone_until_its_back_off_ends(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "VOW3.DE"), "76.00")
    fake_provider.set_quote("VOW3.DE", Decimal("76.50"), "EUR")
    failure_log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )

    fake_provider.fail_all(RateLimited("fake"))
    assert await check() == CheckResult(checked=0, fired=0, failures=1)
    assert len(fake_provider.calls) == 1

    fake_provider.calls.clear()
    clock.moment += timedelta(seconds=30)
    assert (await check()).failures == 1
    assert fake_provider.calls == []  # no request during the back-off
    assert status_of(session_factory, alert_id) == "active"

    clock.moment += timedelta(seconds=settings.backoff_initial_seconds - 30 + 1)
    fake_provider.fail_all(None)
    assert await check() == CheckResult(checked=1, fired=1, failures=0)
    assert len(phone.sent) == 1


async def test_a_stale_cached_price_never_fires(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    # A service that would answer from memory for two hours, were that ever set.
    quotes = service_over(session_factory, settings, clock, fake_provider)
    quotes._settings = settings.model_copy(update={"quote_cache_seconds": 7200})
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    with session_factory() as session:
        refs = jobs.instrument_refs(session, [instrument_id])
    await quotes.get(list(refs.values()))

    alert_id = add_alert(session_factory, instrument_id, "5")
    clock.moment += timedelta(minutes=61)
    fake_provider.fail_all(ProviderUnavailable("down"))
    fake_provider.calls.clear()

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    # The remembered price met the target, and is too old to act on.
    remembered = quotes.remembered(instrument_id)
    assert remembered is not None and remembered.price == Decimal("10")
    assert fake_provider.calls == []
    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"
    assert phone.sent == []


async def test_the_check_leaves_the_cache_age_to_each_provider(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "500")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    quotes = service_over(session_factory, settings, clock, fake_provider)
    # As a provider that asks to be asked less often than the checks run.
    slow = quotes._registry.get("fake")
    object.__setattr__(slow, "quote_cache_seconds", 300)

    for _ in range(3):
        result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])
        assert result == CheckResult(checked=1, fired=0, failures=0)
        clock.moment += timedelta(seconds=settings.alert_interval_seconds)

    # At 0, 120 and 240 seconds: asked once. The setting's own age (zero here) does not win.
    assert len(fake_provider.batches) == 1


async def test_a_run_that_has_nothing_to_send_unseals_no_address(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    async def record_send(
        self: AppriseNotifier,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        sent.append(title)

    monkeypatch.setattr(AppriseNotifier, "send", record_send)
    unsealed: list[int] = []
    real_unseal = outbox.unseal

    def counting(sealed: str, settings: Settings) -> str:
        unsealed.append(1)
        return real_unseal(sealed, settings)

    monkeypatch.setattr(outbox, "unseal", counting)
    with session_factory.begin() as session:
        session.add(
            NotifierRow(
                user_id=1,
                kind="apprise",
                name="phone",
                address_sealed=seal(SECRET_ADDRESS, settings),
            )
        )
    instrument_id = add_instrument(session_factory, "GOOD")
    add_alert(session_factory, instrument_id, "5")
    add_alert(session_factory, instrument_id, "6")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    first = await check_alerts_once(session_factory, quotes, settings, clock)
    assert first.fired == 2
    assert len(sent) == 2
    assert len(unsealed) == 2

    # A run that fires nothing, with nothing waiting, has no use for an address.
    second = await check_alerts_once(session_factory, quotes, settings, clock)
    assert second.fired == 0
    assert len(sent) == 2 and len(unsealed) == 2


class SecondProvider(FakeProvider):
    id = "second"
    display_name = "Second"


async def test_second_provider_quotes_when_the_first_is_down(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    with session_factory.begin() as session:
        session.add(InstrumentSymbol(instrument_id=instrument_id, provider="second", symbol="GD"))
    add_alert(session_factory, instrument_id, "5")
    second = SecondProvider(clock)
    second.set_quote("GD", Decimal("10"), "EUR")
    fake_provider.set_quote("GOOD", Decimal("11"), "EUR")
    fake_provider.fail_all(ProviderUnavailable("down"))
    quotes = service_over(session_factory, settings, clock, fake_provider, second)

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=1, failures=0)
    title, body, _url = phone.sent[0]
    assert title == "GOOD plc reached €10.00"
    assert "Price from Second at" in body and "Fake" not in body
    assert messages(caplog, logging.WARNING) == []


async def test_an_outage_of_every_provider_names_them_all_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    with session_factory.begin() as session:
        session.add(InstrumentSymbol(instrument_id=instrument_id, provider="second", symbol="GD"))
    add_alert(session_factory, instrument_id, "5")
    add_alert(session_factory, add_instrument(session_factory, "ELSE"), "5")
    second = SecondProvider(clock)
    fake_provider.fail_all(ProviderUnavailable("down"))
    second.fail_all(ProviderUnavailable("down"))
    quotes = service_over(session_factory, settings, clock, fake_provider, second)
    failure_log = FailureLog()

    for _ in range(2):
        result = await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )
        assert result == CheckResult(checked=0, fired=0, failures=2)

    (warning,) = messages(caplog, logging.WARNING)
    assert warning.startswith("Prices from Fake, Second: none to be had (ProviderUnavailable)")
    # One line for the outage, and none for each symbol it took with it.
    assert "Price of" not in caplog.text


async def test_an_outage_does_not_forget_what_was_known_about_a_symbol(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GONE.L"), "5")
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "500")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    fake_provider.fail("GONE.L", SymbolNotSupported("GONE.L"))
    failure_log = FailureLog()

    async def check() -> list[str]:
        caplog.clear()
        with caplog.at_level(logging.INFO):
            await check_alerts_once(
                session_factory, quotes, settings, clock, [phone], failure_log=failure_log
            )
        return [r.getMessage() for r in caplog.records if r.name == "stocker.scheduler.jobs"]

    assert len(await check()) == 1  # the unknown symbol
    fake_provider.fail_all(ProviderUnavailable("down"))
    (outage,) = await check()
    assert outage.startswith("Prices from Fake: none to be had")
    fake_provider.fail_all(None)
    # The provider is back, which is news; that the symbol is still unknown is not.
    assert await check() == ["Prices from Fake: working again"]


async def test_a_bug_while_prices_are_fetched_does_not_get_out_of_the_check(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    second = add_alert(session_factory, add_instrument(session_factory, "ELSE"), "5")
    add_alert(session_factory, add_instrument(session_factory, None), "5")

    class Broken(FakeProvider):
        broken = True

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            if self.broken:
                # Not a ProviderError: a fault in the provider's own code.
                raise KeyError(f"no field for {SECRET_ADDRESS}")
            return await super().get_quotes(requests)

    provider = Broken(clock)
    provider.set_quote("GOOD", Decimal("10"), "EUR")
    provider.set_quote("ELSE", Decimal("10"), "EUR")
    quotes = service_over(session_factory, settings, clock, provider)
    failure_log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )

    with caplog.at_level(logging.INFO):
        # Every active alert counts as not checked, the one without a symbol among them.
        assert await check() == CheckResult(checked=0, fired=0, failures=3)
        assert await check() == CheckResult(checked=0, fired=0, failures=3)
    assert status_of(session_factory, first) == "active"
    assert phone.sent == []
    (warning,) = [m for m in messages(caplog, logging.WARNING) if "Alert " not in m]
    assert "Fetching prices" in warning and "KeyError" in warning
    # Only the class of the error: its text could hold anything.
    assert "quiet-topic" not in caplog.text

    provider.broken = False
    caplog.clear()
    with caplog.at_level(logging.INFO):
        assert await check() == CheckResult(checked=2, fired=2, failures=1)
    assert status_of(session_factory, second) == "fired"
    assert "Fetching prices: working again" in messages(caplog, logging.INFO)


async def test_no_provider_in_use_at_all_is_said_of_each_alert(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    quotes = service_over(session_factory, settings, clock)

    result = await check_alerts_once(session_factory, quotes, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=1)
    (warning,) = messages(caplog, logging.WARNING)
    assert warning == (
        f"Alert {alert_id}: not checked, no provider in use has a symbol for its stock"
    )


async def test_a_whole_back_off_is_one_warning_and_one_recovery(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    quotes: QuoteService,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GOOD"), "500")
    add_alert(session_factory, add_instrument(session_factory, "ELSE"), "500")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    fake_provider.set_quote("ELSE", Decimal("10"), "EUR")
    failure_log = FailureLog()
    step = timedelta(seconds=settings.backoff_initial_seconds // 3)

    async def check() -> CheckResult:
        result = await check_alerts_once(
            session_factory, quotes, settings, clock, [phone], failure_log=failure_log
        )
        clock.moment += step
        return result

    with caplog.at_level(logging.INFO):
        fake_provider.fail_all(RateLimited("fake"))
        # The refusal, two runs while the provider is left alone, the refusal when the
        # block ends, and the runs of the longer block that follows.
        for _ in range(8):
            assert await check() == CheckResult(checked=0, fired=0, failures=2)
        assert len(fake_provider.calls) == 2  # asked again once, and refused again

        (warning,) = messages(caplog, logging.WARNING)
        assert warning.startswith("Prices from Fake: none to be had (RateLimited)")
        assert messages(caplog, logging.INFO) == []

        fake_provider.fail_all(None)
        clock.moment += timedelta(seconds=settings.backoff_max_seconds)
        assert await check() == CheckResult(checked=2, fired=0, failures=0)
        assert await check() == CheckResult(checked=2, fired=0, failures=0)

    assert len(messages(caplog, logging.WARNING)) == 1
    assert messages(caplog, logging.INFO) == ["Prices from Fake: working again"]


# --- the split guard: a split-day drop fires nothing (design 13, step 4) -------------------

# The day a made-up 3 for 1 split takes effect, and a week before, when the alert was typed.
SPLIT_DAY = datetime(2026, 3, 10, 15, 0, tzinfo=UTC)
TYPED = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)
LOCALE = "en_GB"
THREE_FOR_ONE = Split(ex_date=date(2026, 3, 10), ratio_from=1, ratio_to=3, source="fake")


class SplittingProvider(RecordingProvider):
    """A fake whose splits, or splits and dividends, can be made to fail on their own."""

    def __init__(self, clock: FixedClock) -> None:
        super().__init__(clock)
        self.splits_error: ProviderError | None = None
        self.dividends_error: ProviderError | None = None

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        if self.splits_error is not None:
            self.calls.append(("get_splits", (symbol, since)))
            raise self.splits_error
        return await super().get_splits(symbol, since)

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        if self.dividends_error is not None:
            self.calls.append(("get_dividends", (symbol, since)))
            raise self.dividends_error
        return await super().get_dividends(symbol, since)

    def asked_for_splits(self) -> int:
        return sum(method == "get_splits" for method, _args in self.calls)


@pytest.fixture
def split_day(clock: FixedClock) -> FixedClock:
    clock.moment = SPLIT_DAY
    return clock


@pytest.fixture
def stock(split_day: FixedClock) -> SplittingProvider:
    """The provider on the split day: it reports the split, and no price yet."""
    provider = SplittingProvider(split_day)
    provider.set_splits("ZZZT", [THREE_FOR_ONE])
    return provider


@pytest.fixture
def stock_quotes(
    session_factory: sessionmaker[Session],
    settings: Settings,
    split_day: FixedClock,
    stock: SplittingProvider,
) -> QuoteService:
    return service_over(session_factory, settings, split_day, stock)


@pytest.fixture
def guard(
    session_factory: sessionmaker[Session],
    settings: Settings,
    split_day: FixedClock,
    stock: SplittingProvider,
) -> SplitGuard:
    return guard_over(session_factory, settings, split_day, stock)


def job_messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    """What the alert job itself logged at ``level``, without what the services said."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == level and record.name == "stocker.scheduler.jobs"
    ]


def target_of(
    session_factory: sessionmaker[Session], alert_id: int
) -> tuple[Decimal, Decimal, str]:
    """The alert's target now, the one typed, and its status."""
    with session_factory() as session:
        alert = session.get_one(Alert, alert_id)
        return alert.threshold, alert.original_threshold, alert.status


def typed_before_the_split(
    session_factory: sessionmaker[Session],
    threshold: str = "300",
    direction: Literal["rises_to", "falls_to"] = "falls_to",
    instrument_id: int | None = None,
) -> int:
    """An alert typed a week before the split, while the stock stood near 900."""
    if instrument_id is None:
        instrument_id = add_instrument(session_factory, "ZZZT")
    return add_alert(session_factory, instrument_id, threshold, direction, created=TYPED)


async def test_a_split_day_drop_does_not_fire_a_falls_to_alert(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    # A third of yesterday's 885: the previous close is still on the old share basis.
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "active")
    assert phone.sent == []
    # Nothing fired. What the log holds is the notice that the split moved the target.
    (notice,) = log_rows(session_factory)
    assert (notice.cause, notice.channel, notice.alert_id) == (SPLIT_CAUSE, "in_app", None)
    assert notice.body.endswith("1 alert target was moved.")


async def test_a_split_announced_for_tomorrow_moves_no_target_and_fires_nothing_today(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    # The day before: the source already lists the split, and the price is the old one.
    split_day.moment = SPLIT_DAY - timedelta(days=1)
    alert_id = typed_before_the_split(session_factory, "900", "rises_to")
    stock.set_quote("ZZZT", Decimal("885"), "EUR", prev_close=Decimal("880"))

    # The splits are fetched by the daily job, and nothing of tomorrow's is taken in.
    with session_factory() as session:
        (instrument_id,) = session.scalars(select(Instrument.id))
        ref = jobs.instrument_refs(session, [instrument_id])[instrument_id]
    assert await guard.check(ref) == "checked"
    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    # A target of 300 would be met by 885. It is still 900.
    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert target_of(session_factory, alert_id) == (Decimal("900"), Decimal("900"), "active")
    assert phone.sent == [] and log_rows(session_factory) == []


async def test_it_does_not_fire_either_when_the_previous_close_is_already_on_the_new_basis(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    # No large move to be seen: the splits are fetched on the first fire of the day all the same.
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("298"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "active")
    assert phone.sent == []


async def test_after_the_rescale_it_fires_at_the_new_target(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory)

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory, stock_quotes, settings, split_day, [phone], guard=guard
        )

    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    assert (await check()).fired == 0

    split_day.moment += timedelta(hours=1)
    stock.set_quote("ZZZT", Decimal("99"), "EUR", prev_close=Decimal("885"))
    assert await check() == CheckResult(checked=1, fired=1, failures=0)
    assert await check() == CheckResult(checked=0, fired=0, failures=0)

    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "fired")
    assert [body for _title, body, _url in phone.sent] == [
        "ZZZT fell to €99.00, at or below your target of €100.00. "
        "Price from Fake at 10 Mar 2026, 16:00 UTC."
    ]


async def test_a_rises_to_alert_is_rescaled_and_still_fires_if_still_met(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory, direction="rises_to")
    stock.set_quote("ZZZT", Decimal("310"), "EUR", prev_close=Decimal("885"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "fired")
    # Judged against the target after the split, and says so.
    assert "rose to €310.00, at or above your target of €100.00" in phone.sent[0][1]


async def test_when_the_splits_cannot_be_fetched_the_alert_is_held_and_tried_again(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    stock.splits_error = ProviderUnavailable("down")
    failure_log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory,
            stock_quotes,
            settings,
            split_day,
            [phone],
            failure_log=failure_log,
            guard=guard,
        )

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        assert await check() == CheckResult(checked=0, fired=0, failures=1)
        assert await check() == CheckResult(checked=0, fired=0, failures=1)
        assert target_of(session_factory, alert_id) == (Decimal("300"), Decimal("300"), "active")
        assert phone.sent == []

        # The provider answers again: the alert is judged then, against the new target.
        stock.splits_error = None
        assert await check() == CheckResult(checked=1, fired=0, failures=0)

    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "active")
    assert phone.sent == []
    held = f"Alert {alert_id}: held back, the splits of ZZZT could not be checked"
    assert job_messages(caplog, logging.WARNING) == [held]
    assert job_messages(caplog, logging.INFO) == [f"Alert {alert_id}: working again"]


async def test_a_whole_provider_failure_while_the_splits_are_fetched_holds_the_alert(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    typed_before_the_split(session_factory)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    # Neither the splits nor the dividends: the sync raises.
    stock.splits_error = RateLimited("slow down")
    stock.dividends_error = RateLimited("slow down")

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=0, fired=0, failures=1)
    assert phone.sent == []


@pytest.mark.parametrize("error", [SymbolNotSupported("ZZZT"), CapabilityNotSupported("splits")])
@pytest.mark.parametrize("dividends_too", [False, True])
async def test_a_stock_no_provider_has_splits_for_still_fires(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
    error: ProviderError,
    dividends_too: bool,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    first = typed_before_the_split(session_factory, instrument_id=instrument_id)
    second = typed_before_the_split(session_factory, "310", instrument_id=instrument_id)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("298"))
    stock.splits_error = error
    if dividends_too:
        stock.dividends_error = error

    with caplog.at_level(logging.WARNING, logger="stocker.scheduler.jobs"):
        result = await check_alerts_once(
            session_factory, stock_quotes, settings, split_day, [phone], guard=guard
        )

    # Nobody can say whether it split, now or later: the price alone decides.
    assert result == CheckResult(checked=2, fired=2, failures=0)
    assert status_of(session_factory, first) == status_of(session_factory, second) == "fired"
    assert len(phone.sent) == 2
    # Said once for the stock, not once for each alert on it.
    assert job_messages(caplog, logging.WARNING) == [
        "Splits of ZZZT: cannot be checked by any provider in use; alerts fire on price alone"
    ]
    assert stock.asked_for_splits() == 1


async def test_a_stock_whose_splits_cannot_be_known_is_said_once_while_it_lasts(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    typed_before_the_split(session_factory, instrument_id=instrument_id)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("298"))
    stock.splits_error = SymbolNotSupported("ZZZT")
    failure_log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            session_factory,
            stock_quotes,
            settings,
            split_day,
            [phone],
            failure_log=failure_log,
            guard=guard,
        )

    # One that is never due keeps the stock watched from run to run.
    add_alert(session_factory, instrument_id, "10000", created=TYPED)

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        assert (await check()).fired == 1
        assert await check() == CheckResult(checked=1, fired=0, failures=0)
        # Another alert on the same stock, due two runs later.
        typed_before_the_split(session_factory, "310", instrument_id=instrument_id)
        assert (await check()).fired == 1
        # A provider that has its splits after all, and reports none: that is said too.
        stock.splits_error = None
        stock.set_splits("ZZZT", [])
        typed_before_the_split(session_factory, "99", instrument_id=instrument_id)
        stock.set_quote("ZZZT", Decimal("98"), "EUR", prev_close=Decimal("99"))
        assert (await check()).fired == 1

    assert job_messages(caplog, logging.WARNING) == [
        "Splits of ZZZT: cannot be checked by any provider in use; alerts fire on price alone"
    ]
    assert job_messages(caplog, logging.INFO) == ["Splits of ZZZT: working again"]


async def test_the_guard_asks_once_for_a_stock_with_several_alerts(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    for threshold in ("300", "310", "320"):
        typed_before_the_split(session_factory, threshold, instrument_id=instrument_id)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=3, fired=0, failures=0)
    assert stock.asked_for_splits() == 1


async def test_the_guard_asks_once_for_a_stock_whose_splits_cannot_be_fetched(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    for threshold in ("300", "310", "320"):
        typed_before_the_split(session_factory, threshold, instrument_id=instrument_id)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    stock.splits_error = ProviderUnavailable("down")

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    # Every alert on it is held, on the one answer.
    assert result == CheckResult(checked=0, fired=0, failures=3)
    assert stock.asked_for_splits() == 1
    assert phone.sent == []


async def test_an_alert_that_is_not_due_costs_no_sync(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory, "200")
    # Never synced, and a move of two thirds: but nothing is about to fire.
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert stock.asked_for_splits() == 0
    assert target_of(session_factory, alert_id)[0] == Decimal("200")


async def test_a_price_too_old_to_act_on_costs_no_sync(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    typed_before_the_split(session_factory)
    stock.set_quote(
        "ZZZT",
        Decimal("99"),
        "EUR",
        as_of=SPLIT_DAY - timedelta(minutes=61),
        prev_close=Decimal("885"),
    )

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert stock.asked_for_splits() == 0
    assert phone.sent == []


async def test_a_coin_that_halves_fires_without_a_sync(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    coin = add_instrument(session_factory, "ZZZC-EUR", kind="crypto")
    alert_id = add_alert(session_factory, coin, "60", "falls_to", created=TYPED)
    stock.set_quote("ZZZC-EUR", Decimal("50"), "EUR", prev_close=Decimal("100"))

    result = await check_alerts_once(
        session_factory, stock_quotes, settings, split_day, [phone], guard=guard
    )

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert status_of(session_factory, alert_id) == "fired"
    assert stock.asked_for_splits() == 0


async def test_without_a_guard_the_job_is_as_it_was(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    result = await check_alerts_once(session_factory, stock_quotes, settings, split_day, [phone])

    # Nothing asks about splits, and the drop of the split day fires on the price alone.
    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert target_of(session_factory, alert_id) == (Decimal("300"), Decimal("300"), "fired")
    assert stock.asked_for_splits() == 0


class MeddlingGuard(SplitGuard):
    """A guard during whose check something happens to the alert, as a user might do it."""

    def __init__(self, guard: SplitGuard, meanwhile: Callable[[], None]) -> None:
        self._guard = guard
        self._meanwhile = meanwhile

    def wanted(self, ref: InstrumentRef, quote: Quote, *, rearming: bool = False) -> bool:
        return self._guard.wanted(ref, quote, rearming=rearming)

    async def check(self, ref: InstrumentRef) -> SplitCheck:
        self._meanwhile()
        return await self._guard.check(ref)

    def run_over(self, asked: Collection[int], priced: Collection[int]) -> None:
        self._guard.run_over(asked, priced)


@pytest.mark.parametrize("meanwhile", ["paused", "deleted"])
async def test_an_alert_paused_or_deleted_while_the_splits_were_fetched_is_not_fired(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
    meanwhile: str,
) -> None:
    alert_id = typed_before_the_split(session_factory, "900")
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    def change() -> None:
        with session_factory.begin() as session:
            alert = session.get_one(Alert, alert_id)
            if meanwhile == "paused":
                alert.status = "paused"
            else:
                session.delete(alert)

    result = await check_alerts_once(
        session_factory,
        stock_quotes,
        settings,
        split_day,
        [phone],
        guard=MeddlingGuard(guard, change),
    )

    # 295 is below even the rescaled 300: only the change keeps it from firing.
    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert phone.sent == []
    # Nothing fired. A paused alert's target was moved by the split, and that is said;
    # a deleted alert has no target to move.
    said = [row.cause for row in log_rows(session_factory)]
    assert said == ([SPLIT_CAUSE] if meanwhile == "paused" else [])


async def test_a_price_that_grew_too_old_while_the_splits_were_fetched_fires_nothing(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = typed_before_the_split(session_factory, "900")
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))

    def a_long_wait() -> None:
        split_day.moment += timedelta(minutes=61)

    result = await check_alerts_once(
        session_factory,
        stock_quotes,
        settings,
        split_day,
        [phone],
        guard=MeddlingGuard(guard, a_long_wait),
    )

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"
    assert phone.sent == []


async def test_a_fault_in_the_guard_does_not_stop_the_other_alerts(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    stock_quotes: QuoteService,
    guard: SplitGuard,
    settings: Settings,
    split_day: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = typed_before_the_split(session_factory, "900")
    other = add_alert(
        session_factory, add_instrument(session_factory, "ZZZU"), "50", "falls_to", created=TYPED
    )
    stock.set_quote("ZZZT", Decimal("295"), "EUR", prev_close=Decimal("885"))
    stock.set_quote("ZZZU", Decimal("40"), "EUR", prev_close=Decimal("41"))
    calls = 0

    def fault() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("a secret the log must not repeat")

    with caplog.at_level(logging.WARNING, logger="stocker.scheduler.jobs"):
        result = await check_alerts_once(
            session_factory,
            stock_quotes,
            settings,
            split_day,
            [phone],
            guard=MeddlingGuard(guard, fault),
        )

    assert result == CheckResult(checked=1, fired=1, failures=1)
    assert status_of(session_factory, broken) == "active"
    assert status_of(session_factory, other) == "fired"
    assert job_messages(caplog, logging.WARNING) == [
        f"Alert {broken}: could not be checked (RuntimeError)"
    ]


# --- the check in full: session prices, arming again, every kind (plan 5, task 8) -----------

# Wednesday 4 March 2026: New York (XNYS) trades 14:30-21:00 UTC.
DAY_BEFORE = datetime(2026, 3, 3, 16, 0, tzinfo=UTC)
SPLIT_ON_THE_DAY = Split(ex_date=date(2026, 3, 4), ratio_from=1, ratio_to=3, source="fake")


def at(clock_time: str, day: str = "2026-03-04") -> datetime:
    return datetime.fromisoformat(f"{day} {clock_time}").replace(tzinfo=UTC)


class AskedCalendars(CalendarService):
    """The real calendars, remembering what they were asked, and failing for ``broken``."""

    def __init__(self, exchanges: ExchangeTable, settings: Settings, clock: FixedClock) -> None:
        super().__init__(exchanges, settings.data_dir, clock)
        self.asked: list[tuple[str | None, datetime]] = []
        self.broken: str | None = None

    def trading_of(self, kind: InstrumentKind, mic: str | None, at: datetime) -> Trading | None:
        self.asked.append((mic, at))
        if mic is not None and mic == self.broken:
            raise ValueError("a secret the log must not repeat")
        return super().trading_of(kind, mic, at)


@dataclasses.dataclass
class Market:
    """The check as the scheduler runs it: real calendars, a fake clock, one fake source."""

    session_factory: sessionmaker[Session]
    settings: Settings
    clock: FixedClock
    provider: SplittingProvider
    quotes: QuoteService
    calendars: AskedCalendars
    exchanges: ExchangeTable
    phone: FakeNotifier
    guard: SplitGuard
    # Works out the targets that follow a cost, from what the tests have bought.
    follow: FollowTargets

    def stock(
        self,
        symbol: str,
        mic: str | None = "XNYS",
        kind: InstrumentKind = "share",
        currency: str = "USD",
    ) -> int:
        return add_instrument(self.session_factory, symbol, currency, kind=kind, mic=mic)

    def alert(self, instrument_id: int, threshold: str, **fields: Any) -> int:
        """An alert typed the day before, on a price unless ``fields`` say otherwise."""
        values: dict[str, Any] = {
            "direction": "rises_to",
            "created_at": DAY_BEFORE,
            "target_typed_at": DAY_BEFORE,
        } | fields
        with self.session_factory.begin() as session:
            alert = Alert(
                user_id=1,
                instrument_id=instrument_id,
                threshold=Decimal(threshold),
                original_threshold=Decimal(threshold),
                **values,
            )
            session.add(alert)
            session.flush()
            return alert.id

    def price(
        self,
        symbol: str,
        price: str,
        prev: str | None = None,
        as_of: datetime | None = None,
        currency: str = "USD",
    ) -> None:
        """The source's price for ``symbol``, stamped now unless ``as_of`` says when."""
        self.provider.set_quote(
            symbol,
            Decimal(price),
            currency,
            as_of=as_of,
            prev_close=None if prev is None else Decimal(prev),
        )

    async def check(
        self,
        *,
        guarded: bool = False,
        follow: FollowTargets | None = None,
        failure_log: FailureLog | None = None,
    ) -> CheckResult:
        return await check_alerts_once(
            self.session_factory,
            self.quotes,
            self.settings,
            self.clock,
            [self.phone],
            failure_log=failure_log,
            guard=self.guard if guarded else None,
            calendars=self.calendars,
            exchanges=self.exchanges,
            follow=follow,
        )

    async def check_at(
        self,
        clock_time: str,
        symbol: str,
        price: str,
        prev: str | None = None,
        currency: str = "USD",
        **how: Any,
    ) -> CheckResult:
        """Move the clock, let the source stamp ``price`` then, and check, ``how`` as
        ``check`` takes it."""
        self.clock.moment = at(clock_time)
        self.price(symbol, price, prev, currency=currency)
        return await self.check(**how)

    def alert_row(self, alert_id: int) -> Alert:
        with self.session_factory() as session:
            return session.get_one(Alert, alert_id)

    def causes(self) -> list[str]:
        return [row.cause for row in log_rows(self.session_factory) if row.channel == "in_app"]

    def bodies(self) -> list[str]:
        return [body for _title, body, _url in self.phone.sent]


@pytest.fixture
def market(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> Market:
    provider = SplittingProvider(clock)
    exchanges = load_exchange_table(settings.data_dir)
    quotes = service_over(session_factory, settings, clock, provider)
    router, _registry = router_over(settings, clock, provider)
    holdings = HoldingsService(
        session_factory,
        quotes,
        FxService(router, session_factory, settings, clock),
        daily_over(session_factory, settings, clock, provider).dividends,
        clock,
        exchanges=exchanges,
    )
    return Market(
        session_factory=session_factory,
        settings=settings,
        clock=clock,
        provider=provider,
        quotes=quotes,
        calendars=AskedCalendars(exchanges, settings, clock),
        exchanges=exchanges,
        phone=phone,
        guard=guard_over(session_factory, settings, clock, provider),
        follow=FollowTargets(session_factory, holdings),
    )


async def test_a_price_stamped_now_before_the_open_fires_nothing(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # Review Focus 1: the source stamps its price "now", a minute before New York opens.
    alert_id = market.alert(market.stock("ZZZN"), "400")

    with caplog.at_level(logging.DEBUG, logger="stocker.scheduler.jobs"):
        result = await market.check_at("14:29", "ZZZN", "412", prev="395")

    assert result == CheckResult(checked=0, fired=0, failures=0, closed=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == [] and log_rows(market.session_factory) == []
    # Closed is not a failure, and nothing is said of it.
    assert job_messages(caplog, logging.WARNING) == []


@pytest.mark.parametrize("guarded", [False, True])
async def test_the_same_price_two_minutes_later_fires_as_an_open_past_the_target(
    market: Market, guarded: bool
) -> None:
    # G24. With the guard as well: it runs for the first alert of a day, and the alert
    # is judged again after it with what is known of the session (ruling 88).
    alert_id = market.alert(market.stock("ZZZN"), "400")
    assert (await market.check_at("14:29", "ZZZN", "412", prev="395")).closed == 1

    market.clock.moment = at("14:31")
    market.price("ZZZN", "412", prev="395")
    result = await market.check(guarded=guarded)

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert market.alert_row(alert_id).status == "fired"
    assert market.causes() == ["opened_past"]
    assert market.bodies() == [
        "ZZZN opened at US$412.00, past your US$400.00 target. "
        "Price from Fake at 4 Mar 2026, 14:31 UTC."
    ]


@pytest.mark.parametrize("clock_time,prev", [("14:45", "395"), ("14:31", "401")])
async def test_a_target_met_later_or_already_at_the_close_was_not_opened_past(
    market: Market, clock_time: str, prev: str
) -> None:
    # G25: fifteen minutes after the open, or a previous close that had met the target.
    market.alert(market.stock("ZZZN"), "400")

    result = await market.check_at(clock_time, "ZZZN", "412", prev=prev)

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert market.causes() == ["target_reached"]
    assert market.bodies()[0].startswith("ZZZN rose to US$412.00, at or above your target of")


@pytest.mark.parametrize(
    "now,as_of,expected",
    [
        # Ruling 101: the closing price, stamped five minutes after the close.
        ("21:08", "21:05:00", CheckResult(checked=1, fired=1, failures=0)),
        # G26: ten minutes after the close is the last of it.
        ("21:11", "21:10:00", CheckResult(checked=1, fired=1, failures=0)),
        ("21:12", "21:10:01", CheckResult(checked=0, fired=0, failures=0, closed=1)),
        # And the first of it is the open, to the second.
        ("14:30", "14:29:59", CheckResult(checked=0, fired=0, failures=0, closed=1)),
        ("14:30", "14:30:00", CheckResult(checked=1, fired=1, failures=0)),
    ],
)
async def test_a_closing_price_that_arrives_late_still_fires(
    market: Market, now: str, as_of: str, expected: CheckResult
) -> None:
    market.alert(market.stock("ZZZN"), "400")
    market.clock.moment = at(now)
    market.price("ZZZN", "412", prev="395", as_of=at(as_of))

    assert await market.check() == expected


async def test_a_holiday_fires_nothing_and_logs_nothing(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # Good Friday: New York does not trade, at an hour when it otherwise would.
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.clock.moment = at("15:00", day="2026-04-03")
    market.price("ZZZN", "412", prev="395")

    with caplog.at_level(logging.DEBUG, logger="stocker.scheduler.jobs"):
        first = await market.check()
        second = await market.check()

    assert first == second == CheckResult(checked=0, fired=0, failures=0, closed=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == [] and log_rows(market.session_factory) == []
    assert job_messages(caplog, logging.WARNING) == []
    assert job_messages(caplog, logging.INFO) == []


async def test_a_day_stocker_itself_closes_waits_as_any_holiday_does(market: Market) -> None:
    # Epiphany, a Wednesday: Bucharest is closed, though the library has it trading, at
    # an hour (12:00 there) when it otherwise would.
    alert_id = market.alert(market.stock("ZZZB", mic="XBSE", currency="RON"), "400")
    market.clock.moment = at("10:00", day="2027-01-06")
    market.price("ZZZB", "412", prev="395", currency="RON")

    assert await market.check() == CheckResult(checked=0, fired=0, failures=0, closed=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == [] and log_rows(market.session_factory) == []


async def test_a_single_day_stocker_itself_closes_waits_as_any_holiday_does(
    market: Market,
) -> None:
    # 16 December 2026, a Wednesday: Bangkok is closed for the SET's special holiday,
    # though the library has it trading, at an hour (11:00 there) when it otherwise would.
    alert_id = market.alert(market.stock("ZZZK", mic="XBKK", currency="THB"), "400")
    market.clock.moment = at("04:00", day="2026-12-16")
    market.price("ZZZK", "412", prev="395", currency="THB")

    assert await market.check() == CheckResult(checked=0, fired=0, failures=0, closed=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == [] and log_rows(market.session_factory) == []

    # The day after, at the same hour, it is judged and fires.
    market.clock.moment = at("04:00", day="2026-12-17")
    market.price("ZZZK", "412", prev="395", currency="THB")

    assert await market.check() == CheckResult(checked=1, fired=1, failures=0)


async def test_an_exchange_of_unknown_hours_is_judged_on_any_fresh_price(market: Market) -> None:
    # No exchange in the table has this code: nothing says when it trades.
    market.alert(market.stock("ZZZX", mic="XZZZ"), "400")

    result = await market.check_at("03:00", "ZZZX", "412", prev="395")

    assert result == CheckResult(checked=1, fired=1, failures=0)
    # And it never "opened at": nobody knows when it opened.
    assert market.causes() == ["target_reached"]


async def test_a_coin_is_judged_around_the_clock(market: Market) -> None:
    # Sunday, three in the morning. The exchange code a coin comes with is not asked about.
    market.alert(market.stock("ZZZC-USD", mic="XNYS", kind="crypto"), "400")
    market.clock.moment = at("03:00", day="2026-03-08")
    market.price("ZZZC-USD", "412", prev="395")

    assert await market.check() == CheckResult(checked=1, fired=1, failures=0)
    assert market.causes() == ["target_reached"]


async def test_a_fund_priced_after_the_close_is_judged_on_any_fresh_price(market: Market) -> None:
    # Ruling 93: a fund's one price of the day is made after its exchange has closed.
    market.alert(market.stock("ZZZF", kind="fund"), "400")

    result = await market.check_at("22:30", "ZZZF", "412", prev="395")

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert market.causes() == ["target_reached"]


async def test_the_exchange_is_asked_about_once_for_a_stock_and_not_at_all_for_an_old_price(
    market: Market,
) -> None:
    # Ruling 102.
    fresh = market.stock("ZZZN")
    market.alert(fresh, "400")
    market.alert(fresh, "500")
    market.alert(market.stock("ZZZO"), "400")
    market.clock.moment = at("15:00")
    market.price("ZZZN", "412")
    # Older than the calendar reaches back: asking about it would raise.
    long_ago = datetime(2025, 6, 2, 15, 0, tzinfo=UTC)
    market.price("ZZZO", "412", as_of=long_ago)

    result = await market.check()

    # The old price fires nothing, and is not a failure: it is as it was before the gate.
    assert result == CheckResult(checked=3, fired=1, failures=0)
    assert market.calendars.asked == [("XNYS", at("15:00"))]


async def test_an_exchange_that_cannot_be_asked_about_does_not_stop_the_rest(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    broken = market.alert(market.stock("ZZZE", mic="XETR", currency="EUR"), "70")
    other = market.alert(market.stock("ZZZN"), "400")
    market.calendars.broken = "XETR"
    market.clock.moment = at("15:00")
    market.price("ZZZE", "76", currency="EUR")
    market.price("ZZZN", "412")
    log = FailureLog()

    async def check() -> CheckResult:
        return await check_alerts_once(
            market.session_factory,
            market.quotes,
            market.settings,
            market.clock,
            [market.phone],
            failure_log=log,
            calendars=market.calendars,
            exchanges=market.exchanges,
        )

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        first = await check()
        second = await check()
        market.calendars.broken = None
        third = await check()

    assert first == CheckResult(checked=1, fired=1, failures=1)
    assert second == CheckResult(checked=0, fired=0, failures=1)
    assert third == CheckResult(checked=1, fired=1, failures=0)
    assert market.alert_row(other).status == "fired"
    assert market.alert_row(broken).status == "fired"
    # Said once while it lasts, by the class of the error alone, and once when it is over.
    assert job_messages(caplog, logging.WARNING) == [
        "Trading hours of ZZZE: could not be asked about, its alerts were not checked (ValueError)"
    ]
    assert job_messages(caplog, logging.INFO) == ["Trading hours of ZZZE: working again"]


async def test_keep_alerting_fires_twice_in_the_golden_day(market: Market) -> None:
    # G7: rises to 400, margin 2% (armed again at or below 392.00), cooldown 60 minutes.
    alert_id = market.alert(market.stock("ZZZN"), "400", after_fire="keep")
    runs = [
        ("14:45", "401"),  # fires
        ("14:47", "395"),  # not back across: 395 is above 392
        ("14:49", "405"),  # waiting
        ("14:51", "391.99"),  # armed again
        ("14:53", "402"),  # 8 minutes since it fired: the cooldown has not passed
        ("15:45", "402"),  # 60 minutes: fires
    ]

    results = [await market.check_at(when, "ZZZN", price, prev="399") for when, price in runs]

    assert [result.fired for result in results] == [1, 0, 0, 0, 0, 1]
    assert [result.armed for result in results] == [0, 0, 0, 1, 0, 0]
    # Every run looked at it, and none failed.
    assert [(result.checked, result.failures) for result in results] == [(1, 0)] * 6
    assert market.causes() == ["target_reached", "target_reached"]
    assert [body.split(",")[0] for body in market.bodies()] == [
        "ZZZN rose to US$401.00",
        "ZZZN rose to US$402.00",
    ]
    alert = market.alert_row(alert_id)
    assert (alert.status, alert.armed, alert.last_fired_at) == ("active", False, at("15:45"))


async def test_an_alert_that_waits_and_is_spent_by_firing_is_armed_again_too(
    market: Market,
) -> None:
    # Ruling R-T4a: an alert changed from keeping on to firing once, while it waited.
    # Only a price back across its target arms it, and then it fires once.
    alert_id = market.alert(
        market.stock("ZZZN"), "400", after_fire="spend", armed=False, last_fired_at=DAY_BEFORE
    )

    waiting = await market.check_at("14:45", "ZZZN", "405", prev="399")
    back = await market.check_at("14:47", "ZZZN", "392", prev="399")
    met = await market.check_at("14:49", "ZZZN", "400", prev="399")
    after = await market.check_at("14:51", "ZZZN", "410", prev="399")

    assert waiting == CheckResult(checked=1, fired=0, failures=0)
    assert back == CheckResult(checked=1, fired=0, failures=0, armed=1)
    assert met == CheckResult(checked=1, fired=1, failures=0)
    assert after == CheckResult(checked=0, fired=0, failures=0)
    assert market.alert_row(alert_id).status == "fired"


async def test_keep_alerting_arms_again_through_the_guard_when_nothing_split(
    market: Market,
) -> None:
    # G7 again, with the guard asked before every firing and every arming: the source
    # reports no split, and the day goes as it does without one.
    alert_id = market.alert(market.stock("ZZZN"), "400", after_fire="keep")
    runs = [
        ("14:45", "401"),
        ("14:47", "395"),
        ("14:49", "405"),
        ("14:51", "391.99"),
        ("14:53", "402"),
        ("15:45", "402"),
    ]

    results = []
    for when, price in runs:
        market.clock.moment = at(when)
        market.price("ZZZN", price, prev="399")
        results.append(await market.check(guarded=True))

    assert [result.fired for result in results] == [1, 0, 0, 0, 0, 1]
    assert [result.armed for result in results] == [0, 0, 0, 1, 0, 0]
    assert [(result.checked, result.failures) for result in results] == [(1, 0)] * 6
    alert = market.alert_row(alert_id)
    assert (alert.status, alert.armed, alert.threshold) == ("active", False, Decimal("400"))


@pytest.mark.parametrize("after_fire", ["keep", "spend"])
async def test_a_split_days_price_does_not_arm_a_waiting_alert(
    market: Market, after_fire: str
) -> None:
    # Rises to 400, fired before the split and waiting. A 3-for-1 takes effect and is
    # not stored yet: 135 is 405 on the old basis, not a price back across the target.
    alert_id = market.alert(
        market.stock("ZZZS"), "400", after_fire=after_fire, armed=False, last_fired_at=DAY_BEFORE
    )
    market.provider.set_splits("ZZZS", [SPLIT_ON_THE_DAY])
    market.clock.moment = at("15:00")
    market.price("ZZZS", "135", prev="405")

    result = await market.check(guarded=True)

    # The guard stored the split, the target was scaled, and the alert still waits.
    assert market.provider.asked_for_splits() == 1
    assert result == CheckResult(checked=1, fired=0, failures=0)
    alert = market.alert_row(alert_id)
    assert (alert.threshold, alert.armed, alert.status) == (Decimal("133.333333"), False, "active")
    # It waits at the next run as well, and nothing fires.
    assert await market.check(guarded=True) == CheckResult(checked=1, fired=0, failures=0)
    assert market.alert_row(alert_id).armed is False
    assert market.phone.sent == []

    # A price back across the scaled target, 2% below 133.33, arms it.
    market.price("ZZZS", "130", prev="405")
    assert (await market.check(guarded=True)).armed == 1
    assert market.alert_row(alert_id).armed is True


async def test_a_waiting_alert_is_not_armed_while_the_splits_cannot_be_fetched(
    market: Market,
) -> None:
    alert_id = market.alert(
        market.stock("ZZZS"), "400", after_fire="keep", armed=False, last_fired_at=DAY_BEFORE
    )
    market.provider.splits_error = ProviderUnavailable("no answer")
    market.clock.moment = at("15:00")
    market.price("ZZZS", "135", prev="405")

    held = await market.check(guarded=True)

    assert held == CheckResult(checked=0, fired=0, failures=1)
    assert market.alert_row(alert_id).armed is False


async def test_a_paused_alert_fires_once_resumed(market: Market) -> None:
    alert_id = market.alert(market.stock("ZZZN"), "400", status="paused")

    paused = await market.check_at("14:45", "ZZZN", "412", prev="399")
    assert paused == CheckResult(checked=0, fired=0, failures=0)
    assert market.provider.batches == []  # its stock is not even asked about

    with market.session_factory.begin() as session:
        set_status(session, alert_id, "resume")
    resumed = await market.check_at("14:47", "ZZZN", "412", prev="399")
    again = await market.check_at("14:49", "ZZZN", "412", prev="399")

    assert resumed == CheckResult(checked=1, fired=1, failures=0)
    assert again == CheckResult(checked=0, fired=0, failures=0)
    assert len(market.phone.sent) == 1


async def test_a_spent_alert_is_not_read_again(market: Market) -> None:
    market.alert(market.stock("ZZZN"), "400")

    assert (await market.check_at("14:45", "ZZZN", "412", prev="399")).fired == 1
    asked = len(market.provider.batches)
    second = await market.check_at("14:47", "ZZZN", "415", prev="399")

    assert second == CheckResult(checked=0, fired=0, failures=0)
    assert len(market.provider.batches) == asked  # no price asked for its stock
    assert len(market.phone.sent) == 1


def moves_in_a_day(market: Market, instrument_id: int, percent: str = "5", **fields: Any) -> int:
    return market.alert(instrument_id, percent, kind="pct_day", direction="moves", **fields)


async def test_a_days_move_fires_at_its_threshold(market: Market) -> None:
    alert_id = moves_in_a_day(market, market.stock("ZZZD"))

    # G2: 1.8% of 5%.
    small = await market.check_at("15:00", "ZZZD", "101.80", prev="100.00")
    assert small == CheckResult(checked=1, fired=0, failures=0)
    assert market.alert_row(alert_id).status == "active"

    # G14: down 5.1%.
    fired = await market.check_at("15:02", "ZZZD", "94.90", prev="100.00")
    assert fired == CheckResult(checked=1, fired=1, failures=0)
    assert market.causes() == ["moved_in_a_day"]
    assert market.bodies() == [
        "ZZZD is down 5.1% today, at US$94.90. Your alert is for a move of 5% in a day. "
        "Price from Fake at 4 Mar 2026, 15:02 UTC."
    ]
    (entry, _sent) = log_rows(market.session_factory)
    assert entry.target is None  # the number of a day's move is no price


async def test_a_days_move_of_exactly_its_threshold_fires(market: Market) -> None:
    moves_in_a_day(market, market.stock("ZZZD"))

    result = await market.check_at("15:00", "ZZZD", "95.00", prev="100.00")  # G14: exactly -5%

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert market.bodies()[0].startswith("ZZZD is down 5% today, at US$95.00.")


async def test_a_days_move_with_nothing_to_measure_from_fires_nothing(market: Market) -> None:
    # Review Focus 4: no previous close, or one of nothing.
    alert_id = moves_in_a_day(market, market.stock("ZZZD"))

    none = await market.check_at("15:00", "ZZZD", "94.90")
    zero = await market.check_at("15:02", "ZZZD", "94.90", prev="0")

    assert none == zero == CheckResult(checked=1, fired=0, failures=0)
    assert market.alert_row(alert_id).status == "active"


async def test_a_days_move_that_keeps_alerting_fires_once_a_day(market: Market) -> None:
    alert_id = moves_in_a_day(market, market.stock("ZZZD"), after_fire="keep", cooldown_minutes=0)

    first = await market.check_at("15:00", "ZZZD", "94", prev="100")
    same_day = await market.check_at("20:00", "ZZZD", "90", prev="100")
    market.clock.moment = at("14:40", day="2026-03-05")
    market.price("ZZZD", "84", prev="90")
    armed = await market.check()
    next_day = await market.check()

    assert (first.fired, same_day.fired, armed.fired, next_day.fired) == (1, 0, 0, 1)
    assert (first.armed, same_day.armed, armed.armed, next_day.armed) == (0, 0, 1, 0)
    assert market.alert_row(alert_id).status == "active"


NEXT_DAY = "2026-03-05"


async def test_a_coins_move_told_just_before_midnight_fires_once_and_the_new_day_once(
    market: Market,
) -> None:
    # T8a-m2. A coin's day is the day in UTC.
    coin = market.stock("ZZZC", mic=None, kind="crypto")
    alert_id = moves_in_a_day(market, coin, after_fire="keep", cooldown_minutes=0)
    stamped = at("23:59:50")

    market.clock.moment = at("23:59:55")
    market.price("ZZZC", "94", prev="100", as_of=stamped)
    told = await market.check()
    # The same price, seen again once the day has turned: it is still the 4th's.
    market.clock.moment = at("00:00:10", day=NEXT_DAY)
    same_price = await market.check()
    # The first price of the 5th, from the 4th's close of 94.
    market.clock.moment = at("00:00:30", day=NEXT_DAY)
    market.price("ZZZC", "88", prev="94")
    armed = await market.check()
    new_day = await market.check()
    market.clock.moment = at("12:00", day=NEXT_DAY)
    market.price("ZZZC", "80", prev="94")
    later = await market.check()

    checks = (told, same_price, armed, new_day, later)
    assert [check.fired for check in checks] == [1, 0, 0, 1, 0]
    assert [check.armed for check in checks] == [0, 0, 1, 0, 0]
    assert market.causes() == ["moved_in_a_day", "moved_in_a_day"]
    assert market.alert_row(alert_id).last_fired_at == at("00:00:30", day=NEXT_DAY)


async def test_a_coins_move_told_just_after_midnight_does_not_cost_the_new_day(
    market: Market,
) -> None:
    # T8a-m2: the price is from ten seconds before midnight UTC and is first judged ten
    # seconds after it. The firing is of the 4th, so the 5th still has its own.
    coin = market.stock("ZZZC", mic=None, kind="crypto")
    alert_id = moves_in_a_day(market, coin, after_fire="keep", cooldown_minutes=0)
    stamped = at("23:59:50")

    market.clock.moment = at("00:00:10", day=NEXT_DAY)
    market.price("ZZZC", "94", prev="100", as_of=stamped)
    told = await market.check()
    assert market.alert_row(alert_id).last_fired_at == stamped
    same_price = await market.check()
    market.clock.moment = at("00:00:30", day=NEXT_DAY)
    market.price("ZZZC", "88", prev="94")
    armed = await market.check()
    new_day = await market.check()
    market.clock.moment = at("12:00", day=NEXT_DAY)
    market.price("ZZZC", "80", prev="94")
    later = await market.check()

    checks = (told, same_price, armed, new_day, later)
    assert [check.fired for check in checks] == [1, 0, 0, 1, 0]
    assert [check.armed for check in checks] == [0, 0, 1, 0, 0]
    assert market.causes() == ["moved_in_a_day", "moved_in_a_day"]
    (first, _first_sent, _second, _second_sent) = log_rows(market.session_factory)
    # The notification itself is of the moment it was written.
    assert first.sent_at == at("00:00:10", day=NEXT_DAY)


async def test_the_cooldown_of_a_move_told_after_midnight_counts_from_its_notification(
    market: Market,
) -> None:
    # G3 review M1: the price is from 23:01 and is first judged at 00:00:59. The firing
    # is the 4th's, but the notification went out at 00:00:59, and the 60 minutes of the
    # cooldown count from then: not from 23:01, which would let a second one out at 00:02.
    coin = market.stock("ZZZC", mic=None, kind="crypto")
    alert_id = moves_in_a_day(market, coin, after_fire="keep", cooldown_minutes=60)
    stamped = at("23:01")

    market.clock.moment = at("00:00:59", day=NEXT_DAY)
    market.price("ZZZC", "94", prev="100", as_of=stamped)
    told = await market.check()
    assert market.alert_row(alert_id).last_fired_at == stamped
    # The first price of the 5th, and the source still gives the close of the 3rd.
    market.clock.moment = at("00:01:30", day=NEXT_DAY)
    market.price("ZZZC", "94", prev="100")
    armed = await market.check()
    market.clock.moment = at("00:02", day=NEXT_DAY)
    market.price("ZZZC", "94", prev="100")
    a_minute_on = await market.check()
    market.clock.moment = at("01:00:30", day=NEXT_DAY)
    market.price("ZZZC", "88", prev="94")
    inside = await market.check()
    # 60 minutes after the notification: the 5th's own move, from the 4th's close.
    market.clock.moment = at("01:01", day=NEXT_DAY)
    market.price("ZZZC", "88", prev="94")
    new_day = await market.check()
    market.clock.moment = at("12:00", day=NEXT_DAY)
    market.price("ZZZC", "80", prev="94")
    later = await market.check()
    # And the day after that it is armed and fires again.
    market.clock.moment = at("09:00", day="2026-03-06")
    market.price("ZZZC", "70", prev="80")
    armed_again = await market.check()
    third_day = await market.check()

    checks = (told, armed, a_minute_on, inside, new_day, later, armed_again, third_day)
    assert [check.fired for check in checks] == [1, 0, 0, 0, 1, 0, 0, 1]
    assert [check.armed for check in checks] == [0, 1, 0, 0, 0, 0, 1, 0]
    sent = [row.sent_at for row in log_rows(market.session_factory) if row.channel == "in_app"]
    assert sent == [
        at("00:00:59", day=NEXT_DAY),
        at("01:01", day=NEXT_DAY),
        at("09:00", day="2026-03-06"),
    ]


@pytest.mark.parametrize(
    "prev,price,fired,sentence",
    [
        # G11: as the source gives it, -65.33%; from a third of 300, 4%.
        ("300", "104", 0, None),
        # G12: -64.67% and 6%: the smaller reading is the move.
        ("300", "106", 1, "ZZZD is up 6% today, at US$106.00."),
        # G13: the source's previous close is on the new basis already: 6% and 218%.
        ("100", "106", 1, "ZZZD is up 6% today, at US$106.00."),
    ],
)
async def test_a_days_move_on_a_split_day(
    market: Market, prev: str, price: str, fired: int, sentence: str | None
) -> None:
    instrument_id = market.stock("ZZZD")
    alert_id = moves_in_a_day(market, instrument_id)
    market.provider.set_splits("ZZZD", [SPLIT_ON_THE_DAY])
    # The day's sync has stored the split: the guard has nothing left to ask.
    market.clock.moment = at("14:58")
    with market.session_factory() as session:
        ref = jobs.instrument_refs(session, [instrument_id])[instrument_id]
    assert await market.guard.check(ref) == "checked"
    asked = market.provider.asked_for_splits()

    market.clock.moment = at("15:00")
    market.price("ZZZD", price, prev=prev)
    result = await market.check(guarded=True)

    assert result == CheckResult(checked=1, fired=fired, failures=0)
    assert market.provider.asked_for_splits() == asked
    assert market.alert_row(alert_id).status == ("fired" if fired else "active")
    # The percentage is no price: the split leaves it as it was typed.
    assert market.alert_row(alert_id).threshold == Decimal(5)
    if sentence is not None:
        assert market.bodies()[0].startswith(sentence)


@pytest.mark.parametrize("prev,price,fired", [("300", "104", 0), ("300", "106", 1)])
async def test_a_days_move_on_a_split_not_yet_stored_waits_for_the_guard(
    market: Market, prev: str, price: str, fired: int
) -> None:
    # Ruling 86. Nothing is stored of the split: 104 against 300 reads as down 65.33%.
    alert_id = moves_in_a_day(market, market.stock("ZZZD"))
    market.provider.set_splits("ZZZD", [SPLIT_ON_THE_DAY])
    market.clock.moment = at("15:00")
    market.price("ZZZD", price, prev=prev)

    result = await market.check(guarded=True)

    # The guard fetched and stored it, and the move was judged again with it.
    assert market.provider.asked_for_splits() == 1
    assert result == CheckResult(checked=1, fired=fired, failures=0)
    assert market.alert_row(alert_id).status == ("fired" if fired else "active")
    assert [body.split(",")[0] for body in market.bodies()] == ["ZZZD is up 6% today"] * fired


async def test_a_days_move_is_held_while_the_splits_cannot_be_fetched(market: Market) -> None:
    # As an alert on a price is: counted as not checked, and tried again by the next run.
    alert_id = moves_in_a_day(market, market.stock("ZZZD"))
    market.provider.splits_error = ProviderUnavailable("no answer")
    market.clock.moment = at("15:00")
    market.price("ZZZD", "104", prev="300")

    held = await market.check(guarded=True)

    assert held == CheckResult(checked=0, fired=0, failures=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == []

    # The source answers, and reports no split: the move is what it looks like.
    market.provider.splits_error = None
    assert await market.check(guarded=True) == CheckResult(checked=1, fired=1, failures=0)
    assert market.bodies()[0].startswith("ZZZD is down 65.33% today, at US$104.00.")


async def test_a_split_day_scales_the_target_before_it_is_judged(market: Market) -> None:
    # G10: falls to 300, typed on 3 March; 3-for-1 on 4 March; previous close 330.
    alert_id = market.alert(market.stock("ZZZS"), "300", direction="falls_to")
    market.provider.set_splits("ZZZS", [SPLIT_ON_THE_DAY])

    market.clock.moment = at("14:31")
    market.price("ZZZS", "110", prev="330")
    first = await market.check(guarded=True)
    alert = market.alert_row(alert_id)
    assert first == CheckResult(checked=1, fired=0, failures=0)
    assert (alert.threshold, alert.original_threshold, alert.status) == (
        Decimal("100"),
        Decimal("300"),
        "active",
    )
    assert market.phone.sent == []

    market.clock.moment = at("14:33")
    market.price("ZZZS", "99", prev="330")
    second = await market.check(guarded=True)

    assert second == CheckResult(checked=1, fired=1, failures=0)
    # One firing, at 99, against 100. Not "opened at", though it is the session's first
    # minutes: on the day of a split the previous close may be on the old basis.
    assert market.causes()[-1] == "target_reached"
    assert market.bodies() == [
        "ZZZS fell to US$99.00, at or below your target of US$100.00. "
        "Price from Fake at 4 Mar 2026, 14:33 UTC."
    ]


def follows_cost(market: Market, instrument_id: int, target: str, **fields: Any) -> int:
    """An alert 20% above the cost of what is held, its target worked out as ``target``."""
    return market.alert(instrument_id, target, kind="pct_cost", follow_pct=Decimal(20), **fields)


async def test_a_followed_cost_fires_at_the_target_stored_for_it(market: Market) -> None:
    # G15: 20% above a cost of 50.
    alert_id = follows_cost(market, market.stock("ZZZE", mic="XETR", currency="EUR"), "60")

    below = await market.check_at("15:00", "ZZZE", "59.99", prev="58", currency="EUR")
    met = await market.check_at("15:02", "ZZZE", "60", prev="58", currency="EUR")

    assert below == CheckResult(checked=1, fired=0, failures=0)
    assert met == CheckResult(checked=1, fired=1, failures=0)
    assert market.alert_row(alert_id).status == "fired"
    assert market.bodies()[0].startswith(
        "ZZZE rose to €60.00, at or above €60.00, which is 20% above your cost."
    )


async def test_nothing_held_is_waiting_not_failing(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # Review Focus 3: the old target of 60 is still stored, and 61 would meet it.
    alert_id = follows_cost(
        market, market.stock("ZZZE", mic="XETR", currency="EUR"), "60", target_known=False
    )

    with caplog.at_level(logging.DEBUG, logger="stocker.scheduler.jobs"):
        result = await market.check_at("15:00", "ZZZE", "61", prev="58", currency="EUR")

    assert result == CheckResult(checked=0, fired=0, failures=0, waiting=1)
    assert market.alert_row(alert_id).status == "active"
    assert market.phone.sent == [] and log_rows(market.session_factory) == []
    assert job_messages(caplog, logging.WARNING) == []


def bought(
    market: Market, instrument_id: int, quantity: str, price: str, portfolio_id: int | None = None
) -> int:
    """A buy on 2 February, in the portfolio given or in a new one. The portfolio's id.

    Stored and nothing more: no target is worked out again for it, as if that had failed.
    """
    with market.session_factory.begin() as session:
        if portfolio_id is None:
            portfolio_id = create_portfolio(session, "Broker A", now=DAY_BEFORE).id
        add_trade(
            session,
            NewTrade(
                portfolio_id=portfolio_id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=date(2026, 2, 2),
                quantity=Decimal(quantity),
                price=Decimal(price),
            ),
            now=DAY_BEFORE,
            locale=LOCALE,
        )
        return portfolio_id


async def test_a_followed_cost_is_worked_out_before_it_is_judged(market: Market) -> None:
    # G15: 20 bought at 50, and 20% above that is 60. G16: 20 more at 70 make it 72, and
    # nothing has worked the target out again since.
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    broker = bought(market, instrument_id, "20", "50")
    alert_id = follows_cost(market, instrument_id, "60")
    bought(market, instrument_id, "20", "70", broker)

    # 61 would meet the old 60.
    first = await market.check_at(
        "15:00", "ZZZE", "61", prev="58", currency="EUR", follow=market.follow
    )

    assert first == CheckResult(checked=1, fired=0, failures=0)
    assert market.alert_row(alert_id).threshold == Decimal("72")
    assert market.phone.sent == []

    second = await market.check_at(
        "15:02", "ZZZE", "72.50", prev="58", currency="EUR", follow=market.follow
    )

    assert second == CheckResult(checked=1, fired=1, failures=0)
    assert market.bodies()[0].startswith(
        "ZZZE rose to €72.50, at or above €72.00, which is 20% above your cost."
    )
    # Working a cost out asks no source for a price: one request for each check.
    assert len(market.provider.batches) == 2


async def test_a_cost_that_is_no_longer_there_stops_its_alert_before_it_is_judged(
    market: Market,
) -> None:
    # The target of 60 is stored as known, and nothing is held: the check finds that out.
    alert_id = follows_cost(market, market.stock("ZZZE", mic="XETR", currency="EUR"), "60")

    result = await market.check_at(
        "15:00", "ZZZE", "61", prev="58", currency="EUR", follow=market.follow
    )

    assert result == CheckResult(checked=0, fired=0, failures=0, waiting=1)
    assert market.alert_row(alert_id).target_known is False
    assert market.phone.sent == []


async def test_a_followed_cost_is_worked_out_again_after_the_guard_stores_a_split(
    market: Market,
) -> None:
    # Ruling 87. 40 bought at 60: 10% below the cost is 54. A 3-for-1 split takes effect
    # today and is not stored yet, and the price is a third of what it was.
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, instrument_id, "40", "60")
    alert_id = market.alert(
        instrument_id, "54", direction="falls_to", kind="pct_cost", follow_pct=Decimal(10)
    )
    market.provider.set_splits("ZZZE", [SPLIT_ON_THE_DAY])
    market.clock.moment = at("15:00")
    market.price("ZZZE", "20", prev="60", currency="EUR")

    result = await market.check(guarded=True, follow=market.follow)

    # 20 is at or below 54. The guard stored the split, the 120 shares cost 20 each, and
    # 20 is not at or below 18.
    assert market.provider.asked_for_splits() == 1
    assert result == CheckResult(checked=1, fired=0, failures=0)
    alert = market.alert_row(alert_id)
    assert (alert.threshold, alert.status) == (Decimal("18"), "active")
    assert "target_reached" not in market.causes()


async def test_a_split_does_not_fire_a_followed_alert_that_waits_a_second_time(
    market: Market,
) -> None:
    # Ruling R-F1. 20 bought at 50: 20% above the cost is 60 (G15). The alert keeps
    # alerting, fires at 61 and waits. A 2-for-1 split takes effect, the 40 shares cost
    # 25 each and the target is 30. A price of 30.50 is the 61 of before the split: it
    # is not a second firing, however long ago the first one was.
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, instrument_id, "20", "50")
    alert_id = follows_cost(market, instrument_id, "60", after_fire="keep", cooldown_minutes=1)

    async def check_at(when: str, price: str, prev: str) -> CheckResult:
        return await market.check_at(
            when, "ZZZE", price, prev=prev, currency="EUR", guarded=True, follow=market.follow
        )

    assert (await check_at("10:00", "61", "58")).fired == 1
    assert market.alert_row(alert_id).armed is False

    market.provider.set_splits(
        "ZZZE", [Split(ex_date=date(2026, 3, 4), ratio_from=1, ratio_to=2, source="fake")]
    )
    halved = await check_at("15:10", "30.50", "61")
    again = await check_at("15:12", "30.50", "61")

    assert (halved.fired, again.fired) == (0, 0)
    alert = market.alert_row(alert_id)
    assert (alert.threshold, alert.armed, alert.status) == (Decimal("30"), False, "active")
    assert market.causes().count("target_reached") == 1

    # Back across the new target by the margin: at or below 30 x 0.98 = 29.40.
    assert (await check_at("15:14", "29.41", "61")).armed == 0
    assert (await check_at("15:16", "29.40", "61")).armed == 1
    assert market.alert_row(alert_id).armed is True
    assert (await check_at("15:18", "30.50", "61")).fired == 1
    assert market.causes().count("target_reached") == 2


class BreakableFollow(FollowTargets):
    """The real working out of costs, which fails when told to and remembers what it was asked."""

    def __init__(self, market: Market) -> None:
        self._real = market.follow
        self.broken_for: set[int | None] = set()
        self.asked: list[int | None] = []

    async def refresh(self, instrument_id: int | None = None) -> int:
        self.asked.append(instrument_id)
        if instrument_id in self.broken_for:
            raise RuntimeError("a secret the log must not repeat")
        return await self._real.refresh(instrument_id)


async def test_costs_that_cannot_be_worked_out_stop_the_alerts_that_follow_one(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # Ruling 105: the stored 60 is not trusted, though 61 would meet it.
    followed = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, followed, "20", "50")
    following = follows_cost(market, followed, "60")
    typed = market.alert(market.stock("ZZZF", mic="XETR", currency="EUR"), "100")
    follow = BreakableFollow(market)
    follow.broken_for = {None}
    failure_log = FailureLog()

    async def check() -> CheckResult:
        market.price("ZZZE", "61", prev="58", currency="EUR")
        return await market.check(follow=follow, failure_log=failure_log)

    market.clock.moment = at("15:00")
    market.price("ZZZF", "101", prev="99", currency="EUR")
    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        # The alert on a typed price is none the worse for it.
        assert await check() == CheckResult(checked=1, fired=1, failures=1)
        assert market.alert_row(following).status == "active"
        assert await check() == CheckResult(checked=0, fired=0, failures=1)

        follow.broken_for = set()
        assert await check() == CheckResult(checked=1, fired=1, failures=0)

    assert market.alert_row(typed).status == "fired"
    assert market.alert_row(following).status == "fired"
    assert job_messages(caplog, logging.WARNING) == [
        "Followed costs: could not be worked out, the alerts that follow one were not "
        "checked (RuntimeError)"
    ]
    assert job_messages(caplog, logging.INFO) == ["Followed costs: working again"]


async def test_a_cost_that_cannot_be_worked_out_after_a_split_stops_its_alert(
    market: Market,
) -> None:
    # As ruling 87's case, but the cost cannot be worked out again once the split is
    # stored: 54 is on the old share basis, and nothing fires on it.
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, instrument_id, "40", "60")
    following = market.alert(
        instrument_id, "54", direction="falls_to", kind="pct_cost", follow_pct=Decimal(10)
    )
    # Typed on the day itself, so that the split leaves it alone: it is met.
    typed = market.alert(instrument_id, "25", direction="falls_to", target_typed_at=at("09:00"))
    market.provider.set_splits("ZZZE", [SPLIT_ON_THE_DAY])
    follow = BreakableFollow(market)
    follow.broken_for = {instrument_id}
    market.clock.moment = at("15:00")
    market.price("ZZZE", "20", prev="60", currency="EUR")

    result = await market.check(guarded=True, follow=follow)

    assert follow.asked[0] is None and instrument_id in follow.asked
    assert result == CheckResult(checked=1, fired=1, failures=1)
    assert market.alert_row(following).status == "active"
    assert market.alert_row(typed).status == "fired"


async def test_the_guard_gives_up_after_an_hour(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # G28: first held at 14:40. At 15:38, 58 minutes on, still held; at 15:40 it fires.
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")
    failure_log = FailureLog()
    moment = at("14:40")

    with caplog.at_level(logging.WARNING, logger="stocker.scheduler.jobs"):
        while moment <= at("15:38"):
            market.clock.moment = moment
            market.price("ZZZN", "412", prev="395")
            held = await market.check(guarded=True, failure_log=failure_log)
            assert held == CheckResult(checked=0, fired=0, failures=1), moment
            moment += timedelta(minutes=2)
        assert market.phone.sent == [] and market.alert_row(alert_id).status == "active"

        market.clock.moment = at("15:40")
        market.price("ZZZN", "412", prev="395")
        result = await market.check(guarded=True, failure_log=failure_log)

    assert result == CheckResult(checked=1, fired=1, failures=0)
    assert market.alert_row(alert_id).status == "fired"
    assert market.bodies() == [
        "ZZZN rose to US$412.00, at or above your target of US$400.00. "
        "Price from Fake at 4 Mar 2026, 15:40 UTC. "
        "Its splits could not be checked first, so a split may be behind this."
    ]
    # Asked at every run, the last one too.
    assert market.provider.asked_for_splits() == 31
    assert job_messages(caplog, logging.WARNING) == [
        f"Alert {alert_id}: held back, the splits of ZZZN could not be checked",
        "Splits of ZZZN: could not be fetched for as long as an alert waits for them; "
        "alerts fire without that check, and none is armed again",
    ]


HELD = CheckResult(checked=0, fired=0, failures=1)


async def held_at_every_run(
    check: Callable[[str], Any], first: str, last: str, expected: CheckResult = HELD
) -> None:
    """Check every two minutes from ``first`` to ``last``, held back each time."""
    moment = at(first)
    while moment <= at(last):
        assert await check(f"{moment:%H:%M}") == expected, moment
        moment += timedelta(minutes=2)


async def test_the_guard_starts_counting_again_after_an_answer(market: Market) -> None:
    # Two alerts on one stock that is far from its previous close all day.
    stock = market.stock("ZZZN")
    first = market.alert(stock, "400")
    second = market.alert(stock, "420")
    market.provider.splits_error = ProviderUnavailable("no answer")
    price = "412"

    async def check(clock_time: str) -> CheckResult:
        return await market.check_at(clock_time, "ZZZN", price, prev="200", guarded=True)

    # The first is held, the second is not due.
    assert await check("14:40") == CheckResult(checked=1, fired=0, failures=1)
    # The source answers: no split. The first fires, with nothing more to say.
    market.provider.splits_error = None
    market.provider.set_splits("ZZZN", [])
    assert await check("14:42") == CheckResult(checked=2, fired=1, failures=0)
    assert market.alert_row(first).status == "fired"
    assert "could not be checked" not in market.bodies()[0]

    # Past the half hour the splits are good for, the source is away again, and the
    # second is due: held from now, not from 14:40.
    market.provider.splits_error = ProviderUnavailable("no answer")
    price = "425"
    await held_at_every_run(check, "15:20", "16:18")
    assert await check("16:20") == CheckResult(checked=1, fired=1, failures=0)
    assert market.alert_row(second).status == "fired"
    assert market.bodies()[1].endswith(
        "Its splits could not be checked first, so a split may be behind this."
    )


async def test_a_run_in_which_the_alert_was_not_due_starts_the_count_again(
    market: Market,
) -> None:
    # Ruling 106: the hour is one of being held at every run that had a price.
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")
    price = "412"

    async def check(clock_time: str) -> CheckResult:
        return await market.check_at(clock_time, "ZZZN", price, prev="395", guarded=True)

    assert await check("14:40") == HELD
    # Below the target: nothing is due, and nothing is asked about the splits.
    price = "399"
    assert await check("14:42") == CheckResult(checked=1, fired=0, failures=0)
    price = "412"
    # An hour after the first time is not yet one after the second.
    await held_at_every_run(check, "14:44", "15:42")
    assert market.alert_row(alert_id).status == "active"
    assert await check("15:44") == CheckResult(checked=1, fired=1, failures=0)


async def test_runs_without_a_price_do_not_start_the_count_again(market: Market) -> None:
    # R-T8b. A source that refuses the splits is left alone for a while, and then has
    # no price either: every other run cannot judge the alert, and asks nothing.
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")
    moment = at("14:40")
    while moment < at("15:40"):
        assert await market.check_at(f"{moment:%H:%M}", "ZZZN", "412", "395", guarded=True) == HELD
        market.clock.moment = moment + timedelta(minutes=2)
        market.provider.fail("ZZZN", ProviderUnavailable("left alone"))
        assert await market.check(guarded=True) == HELD
        moment += timedelta(minutes=4)
    assert market.alert_row(alert_id).status == "active"

    fired = await market.check_at("15:40", "ZZZN", "412", "395", guarded=True)

    assert fired == CheckResult(checked=1, fired=1, failures=0)
    assert market.bodies()[0].endswith(
        "Its splits could not be checked first, so a split may be behind this."
    )


async def test_a_run_in_which_no_price_could_be_fetched_at_all_does_not_start_it_again(
    market: Market,
) -> None:
    market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")

    async def check(clock_time: str) -> CheckResult:
        return await market.check_at(clock_time, "ZZZN", "412", prev="395", guarded=True)

    await held_at_every_run(check, "14:40", "15:08")
    market.provider.fail_all(RuntimeError("not a provider's answer"))  # type: ignore[arg-type]
    assert await check("15:10") == HELD
    market.provider.fail_all(None)
    await held_at_every_run(check, "15:12", "15:38")
    assert await check("15:40") == CheckResult(checked=1, fired=1, failures=0)


async def test_a_night_without_prices_does_not_let_the_morning_alert_through(
    market: Market,
) -> None:
    # R-T8b. Held until the close; the prices of the night are old ones, so no run
    # clears the count. The first hold of the next morning starts the hour again.
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")

    async def check(clock_time: str) -> CheckResult:
        return await market.check_at(clock_time, "ZZZN", "412", prev="395", guarded=True)

    await held_at_every_run(check, "20:30", "20:58")
    # The close, still the price at one in the morning: too old to judge anything on.
    market.clock.moment = at("01:00", "2026-03-05")
    market.price("ZZZN", "412", prev="395", as_of=at("21:00"))
    assert await market.check(guarded=True) == CheckResult(checked=1, fired=0, failures=0)

    market.clock.moment = at("14:40", "2026-03-05")
    market.price("ZZZN", "412", prev="395")
    assert await market.check(guarded=True) == HELD
    assert market.alert_row(alert_id).status == "active"


async def test_a_fault_in_the_guard_leaves_the_count_as_it_was(market: Market) -> None:
    alert_id = market.alert(market.stock("ZZZN"), "400")
    market.provider.splits_error = ProviderUnavailable("no answer")
    faulty = False

    def fault() -> None:
        if faulty:
            raise RuntimeError("no provider's answer")

    guard = MeddlingGuard(market.guard, fault)

    async def check(clock_time: str) -> CheckResult:
        market.clock.moment = at(clock_time)
        market.price("ZZZN", "412", prev="395")
        return await check_alerts_once(
            market.session_factory,
            market.quotes,
            market.settings,
            market.clock,
            [market.phone],
            guard=guard,
            calendars=market.calendars,
            exchanges=market.exchanges,
        )

    await held_at_every_run(check, "14:40", "15:08")
    faulty = True
    assert await check("15:10") == HELD
    faulty = False
    await held_at_every_run(check, "15:12", "15:38")
    assert market.alert_row(alert_id).status == "active"
    assert await check("15:40") == CheckResult(checked=1, fired=1, failures=0)


async def test_a_days_move_fires_unchecked_once_the_guard_has_given_up(market: Market) -> None:
    # Ruling 86: the same for every kind.
    moves_in_a_day(market, market.stock("ZZZD"))
    market.provider.splits_error = ProviderUnavailable("no answer")

    async def check(clock_time: str) -> CheckResult:
        return await market.check_at(clock_time, "ZZZD", "94.90", prev="100", guarded=True)

    await held_at_every_run(check, "15:00", "15:58")
    assert await check("16:00") == CheckResult(checked=1, fired=1, failures=0)
    assert market.bodies() == [
        "ZZZD is down 5.1% today, at US$94.90. Your alert is for a move of 5% in a day. "
        "Price from Fake at 4 Mar 2026, 16:00 UTC. "
        "Its splits could not be checked first, so a split may be behind this."
    ]


async def test_a_fire_is_sent_in_the_same_run_and_a_failed_send_is_left_for_the_next(
    market: Market,
) -> None:
    market.alert(market.stock("ZZZN"), "400")
    refusing = FakeNotifier(channel="desk", fail_with=DeliveryError("refused"))
    desk = FakeNotifier(channel="desk")

    async def check(clock_time: str, to_the_desk: FakeNotifier) -> CheckResult:
        market.clock.moment = at(clock_time)
        market.price("ZZZN", "412", prev="395")
        return await check_alerts_once(
            market.session_factory,
            market.quotes,
            market.settings,
            market.clock,
            [market.phone, to_the_desk],
            calendars=market.calendars,
            exchanges=market.exchanges,
        )

    assert await check("14:45", refusing) == CheckResult(checked=1, fired=1, failures=0)
    # The phone has it before the run is over; the desk refused it.
    assert [title for title, _body, _url in market.phone.sent] == ["ZZZN plc reached US$412.00"]
    rows = log_rows(market.session_factory)
    assert [(row.channel, row.delivered) for row in rows] == [
        ("in_app", True),
        ("phone", True),
        ("desk", False),
    ]

    # The next run fires nothing, and sends what is still waiting: once, to the desk alone.
    assert await check("14:47", desk) == CheckResult(checked=0, fired=0, failures=0)
    assert [title for title, _body, _url in desk.sent] == ["ZZZN plc reached US$412.00"]
    assert len(market.phone.sent) == 1
    assert all(row.delivered for row in log_rows(market.session_factory))


# --- the daily job: splits and dividends, then price history -------------------------------


@dataclasses.dataclass(frozen=True)
class Daily:
    """The services the daily job goes through, over the test's providers."""

    history: HistoryService
    splits: SplitsService
    dividends: DividendService


def daily_over(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: FixedClock,
    *providers: FakeProvider,
    storage: Storage = "permanent",
) -> Daily:
    router, registry = router_over(settings, clock, *providers, storage=storage)
    exchanges = load_exchange_table(settings.data_dir)
    history = HistoryService(router, session_factory, registry, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock)
    fx = FxService(router, session_factory, settings, clock)
    return Daily(
        history=history,
        splits=SplitsService(session_factory, actions, history, exchanges, settings, clock),
        dividends=DividendService(
            session_factory, actions, history, fx, clock, exchanges=exchanges
        ),
    )


@pytest.fixture
def daily(
    session_factory: sessionmaker[Session],
    settings: Settings,
    split_day: FixedClock,
    stock: SplittingProvider,
) -> Daily:
    return daily_over(session_factory, settings, split_day, stock)


def hold(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    quantity: str = "10",
    portfolio: str = "Broker A",
    day: date = date(2026, 2, 2),
) -> None:
    """A buy of the instrument in a new portfolio of that name."""
    with session_factory.begin() as session:
        portfolio_id = create_portfolio(session, portfolio, now=TYPED).id
        add_trade(
            session,
            NewTrade(
                portfolio_id=portfolio_id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=day,
                quantity=Decimal(quantity),
                price=Decimal("900"),
            ),
            now=TYPED,
            locale=LOCALE,
        )


def watch(session_factory: sessionmaker[Session], instrument_id: int) -> None:
    with session_factory.begin() as session:
        add_item(
            session, create_watchlist(session, "To watch", now=TYPED).id, instrument_id, now=TYPED
        )


def asked(provider: FakeProvider, method: str) -> list[object]:
    """The symbol of each call of ``method`` made to the provider, in order."""
    return [args[0] for called, args in provider.calls if called == method]


def daily_bars(first_day: int, closes: list[str]) -> tuple[Bar, ...]:
    """A daily bar for each of ``closes``, on the days of March 2026 from ``first_day`` on."""
    return tuple(
        Bar(
            ts=datetime(2026, 3, first_day + index, tzinfo=UTC),
            open=Decimal(close),
            high=Decimal(close),
            low=Decimal(close),
            close=Decimal(close),
            volume=1000,
        )
        for index, close in enumerate(closes)
    )


def daily_series(symbol: str, bars: tuple[Bar, ...], adjusted_through: date) -> BarSeries:
    return BarSeries(
        symbol=symbol,
        interval="1d",
        currency="EUR",
        bars=bars,
        adjusted_through=adjusted_through,
        source="fake",
    )


def with_history(provider: FakeProvider, symbol: str, closes: list[str] | None = None) -> None:
    """Make the provider serve a few daily bars of ``symbol``, the last of them yesterday's."""
    closes = closes or ["10", "11", "12"]
    bars = daily_bars(SPLIT_DAY.day - len(closes), closes)
    provider.set_history(symbol, daily_series(symbol, bars, SPLIT_DAY.date()))


def stored_closes(
    session_factory: sessionmaker[Session], instrument_id: int
) -> list[tuple[date, Decimal]]:
    with session_factory() as session:
        rows = session.scalars(
            select(PriceBar)
            .where(PriceBar.instrument_id == instrument_id, PriceBar.interval == "1d")
            .order_by(PriceBar.ts)
        )
        return [(row.ts.date(), row.close) for row in rows]


def stored_entries(session_factory: sessionmaker[Session]) -> list[DividendEntry]:
    with session_factory() as session:
        return entries(session)


async def test_the_sync_asks_about_what_is_held_watched_or_alerted_and_nothing_else(
    session_factory: sessionmaker[Session], stock: SplittingProvider, daily: Daily
) -> None:
    for symbol in ("ZZZA", "ZZZB", "ZZZC", "ZZZD"):
        stock.set_splits(symbol, [])
    hold(session_factory, add_instrument(session_factory, "ZZZA"))
    watch(session_factory, add_instrument(session_factory, "ZZZB"))
    add_alert(session_factory, add_instrument(session_factory, "ZZZC"), "50", status="fired")
    add_instrument(session_factory, "ZZZD")

    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert result == ActionsResult(
        instruments=3,
        new_splits=0,
        new_dividends=0,
        alerts_rescaled=0,
        entries_changed=0,
        skipped=0,
        failures=0,
    )
    # One at a time, in the order they were stored, and each asked both questions once.
    assert asked(stock, "get_splits") == ["ZZZA", "ZZZB", "ZZZC"]
    assert asked(stock, "get_dividends") == ["ZZZA", "ZZZB", "ZZZC"]


async def test_the_daily_sync_works_out_a_followed_cost_again_after_a_new_split(
    market: Market,
) -> None:
    # 20 bought at 50: 20% above the cost is 60 (G15). The daily sync stores a 2-for-1
    # split: the 40 shares cost 25 each, and the target is 30 before any check runs.
    market.clock.moment = at("15:00")
    daily = daily_over(market.session_factory, market.settings, market.clock, market.provider)
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, instrument_id, "20", "50")
    alert_id = follows_cost(market, instrument_id, "60")
    market.provider.set_splits(
        "ZZZE", [Split(ex_date=date(2026, 3, 4), ratio_from=1, ratio_to=2, source="fake")]
    )

    result = await sync_actions_once(
        market.session_factory, daily.splits, daily.dividends, follow=market.follow
    )

    assert (result.new_splits, result.failures) == (1, 0)
    assert market.alert_row(alert_id).threshold == Decimal("30")


async def test_a_followed_cost_that_cannot_be_worked_out_does_not_fail_the_daily_sync(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    market.clock.moment = at("15:00")
    daily = daily_over(market.session_factory, market.settings, market.clock, market.provider)
    instrument_id = market.stock("ZZZE", mic="XETR", currency="EUR")
    bought(market, instrument_id, "20", "50")
    alert_id = follows_cost(market, instrument_id, "60")
    market.provider.set_splits(
        "ZZZE", [Split(ex_date=date(2026, 3, 4), ratio_from=1, ratio_to=2, source="fake")]
    )
    follow = BreakableFollow(market)
    follow.broken_for = {instrument_id}

    with caplog.at_level(logging.WARNING, logger="stocker.scheduler.jobs"):
        result = await sync_actions_once(
            market.session_factory, daily.splits, daily.dividends, follow=follow
        )

    # The split is stored and the sync is a sync: the next check works the cost out.
    assert (result.new_splits, result.failures) == (1, 0)
    assert market.alert_row(alert_id).threshold == Decimal("60")
    assert "a secret the log must not repeat" not in caplog.text
    assert "RuntimeError" in caplog.text


async def test_a_coin_and_an_index_are_not_asked_for_splits(
    session_factory: sessionmaker[Session], stock: SplittingProvider, daily: Daily
) -> None:
    for symbol in ("ZZZA", "ZZZ-COIN", "^ZZZI", "ZZZEUR=X"):
        stock.set_splits(symbol, [])
    watch(session_factory, add_instrument(session_factory, "ZZZ-COIN", kind="crypto"))
    add_alert(session_factory, add_instrument(session_factory, "^ZZZI", kind="index"), "50")
    add_alert(session_factory, add_instrument(session_factory, "ZZZEUR=X", kind="fx"), "50")
    add_alert(session_factory, add_instrument(session_factory, "ZZZA", kind="etf"), "50")

    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert (result.instruments, result.failures) == (1, 0)
    assert asked(stock, "get_splits") == ["ZZZA"]
    assert asked(stock, "get_dividends") == ["ZZZA"]


async def test_a_new_split_rescales_the_alert_and_a_new_dividend_gets_its_estimate(
    session_factory: sessionmaker[Session], stock: SplittingProvider, daily: Daily
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    alert_id = typed_before_the_split(session_factory, instrument_id=instrument_id)
    hold(session_factory, instrument_id)
    # Paid five days before the split, on each of the ten shares as they were counted then.
    stock.set_dividends(
        "ZZZT",
        [Dividend(ex_date=date(2026, 3, 5), amount=Decimal("0.50"), currency="EUR", source="fake")],
    )

    assert await sync_actions_once(session_factory, daily.splits, daily.dividends) == ActionsResult(
        instruments=1,
        new_splits=1,
        new_dividends=1,
        alerts_rescaled=1,
        entries_changed=1,
        skipped=0,
        failures=0,
    )

    assert target_of(session_factory, alert_id) == (Decimal("100"), Decimal("300"), "active")
    (entry,) = stored_entries(session_factory)
    assert (entry.ex_date, entry.shares_held, entry.gross_total) == (
        date(2026, 3, 5),
        Decimal("10"),
        Decimal("5.00"),
    )

    # Nothing is new to the next run, and nothing is done twice.
    assert await sync_actions_once(session_factory, daily.splits, daily.dividends) == ActionsResult(
        instruments=1,
        new_splits=0,
        new_dividends=0,
        alerts_rescaled=0,
        entries_changed=0,
        skipped=0,
        failures=0,
    )


async def test_every_portfolio_that_held_gets_its_estimate(
    session_factory: sessionmaker[Session], stock: SplittingProvider, daily: Daily
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZD")
    hold(session_factory, instrument_id)
    hold(session_factory, instrument_id, "4", portfolio="Broker B")
    stock.set_dividends(
        "ZZZD",
        [Dividend(ex_date=date(2026, 3, 5), amount=Decimal("0.50"), currency="EUR", source="fake")],
    )

    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert (result.new_dividends, result.entries_changed, result.failures) == (1, 2, 0)
    assert [entry.gross_total for entry in stored_entries(session_factory)] == [
        Decimal("5.00"),
        Decimal("2.00"),
    ]


async def test_a_dividend_gets_its_estimate_on_the_run_after_its_ex_date_begins(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    hold(session_factory, add_instrument(session_factory, "ZZZD"))
    tomorrow = SPLIT_DAY.date() + timedelta(days=1)
    stock.set_dividends(
        "ZZZD", [Dividend(ex_date=tomorrow, amount=Decimal("0.50"), currency="EUR", source="fake")]
    )

    # Announced, and not begun: the shares may still be sold.
    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)
    assert (result.new_dividends, result.entries_changed) == (1, 0)
    assert stored_entries(session_factory) == []

    split_day.moment += timedelta(days=1)
    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)
    assert (result.new_dividends, result.entries_changed, result.failures) == (0, 1, 0)
    assert [entry.ex_date for entry in stored_entries(session_factory)] == [tomorrow]


async def test_one_stock_that_cannot_be_asked_does_not_stop_the_next(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZA"), "50")
    alert_id = typed_before_the_split(session_factory)
    stock.set_splits("ZZZA", [])
    stock.fail("ZZZA", ProviderUnavailable("a secret the log must not repeat"))

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert result == ActionsResult(
        instruments=2,
        new_splits=1,
        new_dividends=0,
        alerts_rescaled=1,
        entries_changed=0,
        skipped=0,
        failures=1,
    )
    assert target_of(session_factory, alert_id)[0] == Decimal("100")
    assert job_messages(caplog, logging.WARNING) == [
        "Splits and dividends of ZZZA: could not be fetched (ProviderUnavailable)"
    ]


async def test_a_lasting_failure_is_logged_once_and_its_end_once(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    typed_before_the_split(session_factory)
    failure_log = FailureLog()

    async def sync() -> ActionsResult:
        return await sync_actions_once(
            session_factory, daily.splits, daily.dividends, failure_log=failure_log
        )

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        stock.splits_error = stock.dividends_error = ProviderUnavailable("down")
        for _ in range(3):
            assert (await sync()).failures == 1
        stock.splits_error = stock.dividends_error = None
        for _ in range(2):
            assert (await sync()).failures == 0

    assert job_messages(caplog, logging.WARNING) == [
        "Splits and dividends of ZZZT: could not be fetched (ProviderUnavailable)"
    ]
    assert job_messages(caplog, logging.INFO) == ["Splits and dividends of ZZZT: working again"]


async def test_dividends_that_cannot_be_fetched_are_a_failure_though_the_splits_were(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    stock.dividends_error = ProviderUnavailable("down")

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    # "Not known" is not "none": the split is applied, and the stock still counts as failed.
    assert (result.new_splits, result.alerts_rescaled, result.failures) == (1, 1, 1)
    assert target_of(session_factory, alert_id)[0] == Decimal("100")
    assert job_messages(caplog, logging.WARNING) == [
        "Splits and dividends of ZZZT: the dividends could not be fetched (ProviderUnavailable)"
    ]


@pytest.mark.parametrize("error", [SymbolNotSupported("ZZZT"), CapabilityNotSupported("splits")])
async def test_a_stock_no_provider_has_splits_or_dividends_for_is_skipped_not_failed(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
    error: ProviderError,
) -> None:
    typed_before_the_split(session_factory)
    stock.splits_error = stock.dividends_error = error
    failure_log = FailureLog()

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        for _ in range(2):
            result = await sync_actions_once(
                session_factory, daily.splits, daily.dividends, failure_log=failure_log
            )
            # Asked about, and nothing to try again later: waiting changes nothing.
            assert (result.instruments, result.skipped, result.failures) == (1, 1, 0)

    assert job_messages(caplog, logging.WARNING) == [
        "Splits and dividends of ZZZT: not to be had from any provider in use; skipped"
    ]


@pytest.mark.parametrize("error", [SymbolNotSupported("ZZZT"), CapabilityNotSupported("dividends")])
async def test_a_stock_whose_dividends_alone_cannot_be_known_is_synced(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
    error: ProviderError,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    stock.dividends_error = error

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert result == ActionsResult(
        instruments=1,
        new_splits=1,
        new_dividends=0,
        alerts_rescaled=1,
        entries_changed=0,
        skipped=0,
        failures=0,
    )
    assert target_of(session_factory, alert_id)[0] == Decimal("100")
    assert job_messages(caplog, logging.WARNING) == []


async def test_a_stock_whose_splits_alone_cannot_be_known_is_synced(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
) -> None:
    hold(session_factory, add_instrument(session_factory, "ZZZT"))
    stock.splits_error = SymbolNotSupported("ZZZT")
    stock.set_dividends(
        "ZZZT",
        [Dividend(ex_date=date(2026, 3, 5), amount=Decimal("0.50"), currency="EUR", source="fake")],
    )

    result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert (result.new_dividends, result.entries_changed) == (1, 1)
    assert (result.skipped, result.failures) == (0, 0)


async def test_a_fault_in_the_sync_of_one_stock_does_not_get_out(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = add_instrument(session_factory, "ZZZA")
    add_alert(session_factory, broken, "50")
    typed_before_the_split(session_factory)
    stock.set_splits("ZZZA", [])
    sync = daily.splits.sync

    async def faulty(ref: InstrumentRef) -> SplitSync:
        if ref.instrument_id == broken:
            raise RuntimeError("a secret the log must not repeat")
        return await sync(ref)

    monkeypatch.setattr(daily.splits, "sync", faulty)
    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await sync_actions_once(session_factory, daily.splits, daily.dividends)

    assert (result.instruments, result.new_splits, result.failures) == (2, 1, 1)
    assert job_messages(caplog, logging.WARNING) == [
        "Splits and dividends of ZZZA: could not be fetched (RuntimeError)"
    ]


async def test_a_stock_nobody_follows_any_more_is_forgotten_by_the_failure_log(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = typed_before_the_split(session_factory)
    failure_log = FailureLog()
    stock.splits_error = stock.dividends_error = ProviderUnavailable("down")

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        await sync_actions_once(
            session_factory, daily.splits, daily.dividends, failure_log=failure_log
        )
        with session_factory.begin() as session:
            session.delete(session.get_one(Alert, alert_id))
        result = await sync_actions_once(
            session_factory, daily.splits, daily.dividends, failure_log=failure_log
        )

    assert result.instruments == 0
    # Nothing says it works again: nobody asked.
    assert job_messages(caplog, logging.INFO) == []


async def test_backfill_stores_daily_history_for_every_followed_instrument(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    share = add_instrument(session_factory, "ZZZA")
    coin = add_instrument(session_factory, "ZZZ-COIN", kind="crypto")
    nobodys = add_instrument(session_factory, "ZZZD")
    add_alert(session_factory, share, "50")
    watch(session_factory, coin)
    for symbol in ("ZZZA", "ZZZ-COIN", "ZZZD"):
        with_history(stock, symbol)

    result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=2, skipped=0, failures=0)
    assert [close for _day, close in stored_closes(session_factory, share)] == [10, 11, 12]
    assert [close for _day, close in stored_closes(session_factory, coin)] == [10, 11, 12]
    assert stored_closes(session_factory, nobodys) == []
    # Everything there is, one instrument at a time.
    assert [args for method, args in stock.calls if method == "get_history"] == [
        ("ZZZA", "1d", DAILY_START, SPLIT_DAY),
        ("ZZZ-COIN", "1d", DAILY_START, SPLIT_DAY),
    ]


async def test_backfill_twice_asks_once(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZA"), "50")
    with_history(stock, "ZZZA")

    first = await backfill_history_once(session_factory, daily.history, split_day)
    second = await backfill_history_once(session_factory, daily.history, split_day)

    assert first == second == BackfillResult(instruments=1, skipped=0, failures=0)
    assert asked(stock, "get_history") == ["ZZZA"]


async def test_backfill_adds_the_new_days_to_what_is_stored(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZA")
    add_alert(session_factory, instrument_id, "50")
    with_history(stock, "ZZZA")
    await backfill_history_once(session_factory, daily.history, split_day)

    split_day.moment += timedelta(days=1)
    newer = daily_bars(SPLIT_DAY.day - 2, ["11", "12", "13"])
    stock.set_history("ZZZA", daily_series("ZZZA", newer, SPLIT_DAY.date()))
    result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=1, skipped=0, failures=0)
    assert [close for _day, close in stored_closes(session_factory, instrument_id)] == [
        10,
        11,
        12,
        13,
    ]
    # Asked from the last stored bar on, not for everything again.
    assert [args[2] for method, args in stock.calls if method == "get_history"] == [
        DAILY_START,
        datetime(2026, 3, 9, tzinfo=UTC),
    ]


async def test_history_that_may_not_be_kept_is_skipped_not_failed(
    session_factory: sessionmaker[Session],
    settings: Settings,
    stock: SplittingProvider,
    split_day: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZA")
    add_alert(session_factory, instrument_id, "50")
    with_history(stock, "ZZZA")
    history = daily_over(session_factory, settings, split_day, stock, storage="cache_24h").history

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await backfill_history_once(session_factory, history, split_day)

    assert result == BackfillResult(instruments=0, skipped=1, failures=0)
    assert stored_closes(session_factory, instrument_id) == []
    assert job_messages(caplog, logging.WARNING) == []


async def test_an_instrument_no_provider_in_use_has_a_symbol_for_is_skipped_unasked(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZA", provider="elsewhere"), "50")
    add_alert(session_factory, add_instrument(session_factory, None), "50")

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=0, skipped=2, failures=0)
    assert stock.calls == []
    assert job_messages(caplog, logging.WARNING) == []


async def test_a_symbol_the_provider_turns_down_when_asked_is_a_failure_not_a_skip(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The provider has a symbol for it, and says it knows no such symbol: try later.
    add_alert(session_factory, add_instrument(session_factory, "ZZZA"), "50")

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=0, skipped=0, failures=1)
    assert job_messages(caplog, logging.WARNING) == [
        "Price history of ZZZA: not available (SymbolNotSupported)"
    ]


async def test_an_instrument_with_no_bars_to_be_had_is_not_counted_as_stored(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZA"), "50")
    stock.set_history("ZZZA", daily_series("ZZZA", (), SPLIT_DAY.date()))

    result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=0, skipped=1, failures=0)


async def test_one_history_that_cannot_be_fetched_does_not_stop_the_next_and_is_logged_once(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZA"), "50")
    other = add_instrument(session_factory, "ZZZB")
    add_alert(session_factory, other, "50")
    with_history(stock, "ZZZA")
    with_history(stock, "ZZZB")
    failure_log = FailureLog()

    async def backfill() -> BackfillResult:
        return await backfill_history_once(
            session_factory, daily.history, split_day, failure_log=failure_log
        )

    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        stock.fail("ZZZA", ProviderUnavailable("a secret the log must not repeat"))
        for _ in range(3):
            assert await backfill() == BackfillResult(instruments=1, skipped=0, failures=1)
        assert [close for _day, close in stored_closes(session_factory, other)] == [10, 11, 12]
        # A new price for it ends the failure the fake was told to make.
        stock.set_quote("ZZZA", Decimal("12"), "EUR")
        assert await backfill() == BackfillResult(instruments=2, skipped=0, failures=0)

    assert job_messages(caplog, logging.WARNING) == [
        "Price history of ZZZA: not available (ProviderUnavailable)"
    ]
    assert job_messages(caplog, logging.INFO) == ["Price history of ZZZA: working again"]


async def test_a_stored_history_that_cannot_be_brought_up_to_date_is_a_failure(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZA")
    add_alert(session_factory, instrument_id, "50")
    with_history(stock, "ZZZA")
    failure_log = FailureLog()

    async def backfill() -> BackfillResult:
        return await backfill_history_once(
            session_factory, daily.history, split_day, failure_log=failure_log
        )

    assert await backfill() == BackfillResult(instruments=1, skipped=0, failures=0)
    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        split_day.moment += timedelta(days=1)
        stock.fail_all(RateLimited("slow down"))
        # What is stored stays, and is not called up to date.
        assert await backfill() == BackfillResult(instruments=0, skipped=0, failures=1)
        assert len(stored_closes(session_factory, instrument_id)) == 3
        split_day.moment += timedelta(days=1)
        stock.fail_all(None)
        assert await backfill() == BackfillResult(instruments=1, skipped=0, failures=0)

    assert job_messages(caplog, logging.WARNING) == [
        "Price history of ZZZA: could not be brought up to date (RateLimited)"
    ]
    assert job_messages(caplog, logging.INFO) == ["Price history of ZZZA: working again"]


async def test_a_fault_in_the_history_of_one_instrument_does_not_get_out(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    broken = add_instrument(session_factory, "ZZZA")
    add_alert(session_factory, broken, "50")
    add_alert(session_factory, add_instrument(session_factory, "ZZZB"), "50")
    with_history(stock, "ZZZA")
    with_history(stock, "ZZZB")
    get = daily.history.get

    async def faulty(
        ref: InstrumentRef, interval: Interval, start: datetime, end: datetime
    ) -> list[Bar]:
        if ref.instrument_id == broken:
            raise RuntimeError("a secret the log must not repeat")
        return await get(ref, interval, start, end)

    monkeypatch.setattr(daily.history, "get", faulty)
    with caplog.at_level(logging.INFO, logger="stocker.scheduler.jobs"):
        result = await backfill_history_once(session_factory, daily.history, split_day)

    assert result == BackfillResult(instruments=1, skipped=0, failures=1)
    assert job_messages(caplog, logging.WARNING) == [
        "Price history of ZZZA: not available (RuntimeError)"
    ]


async def test_after_a_split_three_days_old_the_series_is_fetched_whole_again(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    instrument_id = add_instrument(session_factory, "ZZZT")
    add_alert(session_factory, instrument_id, "300", created=TYPED)
    split_day.moment = SPLIT_DAY + timedelta(days=3)
    today = split_day.moment.date()
    # The split of three days ago is stored, and the provider's older prices are not
    # yet adjusted for it. It still has a bar it will later drop.
    old = daily_bars(5, ["900", "903", "906", "909", "912", "305", "306", "307"])
    stock.set_history("ZZZT", daily_series("ZZZT", old, date(2026, 3, 9)))
    await sync_actions_once(session_factory, daily.splits, daily.dividends)
    await backfill_history_once(session_factory, daily.history, split_day)
    assert [close for _day, close in stored_closes(session_factory, instrument_id)][:2] == [
        900,
        903,
    ]

    # Later the same day the provider has adjusted everything: every close a third.
    new = daily_bars(6, ["301", "302", "303", "304", "305", "306", "307"])
    stock.set_history("ZZZT", daily_series("ZZZT", new, today))
    stock.calls.clear()
    synced = await sync_actions_once(session_factory, daily.splits, daily.dividends)
    filled = await backfill_history_once(session_factory, daily.history, split_day)

    # Nothing was new to the sync: the split being recent is what discards the series.
    assert (synced.new_splits, synced.failures) == (0, 0)
    assert filled == BackfillResult(instruments=1, skipped=0, failures=0)
    assert [args for method, args in stock.calls if method == "get_history"] == [
        ("ZZZT", "1d", DAILY_START, split_day.moment)
    ]
    # The provider's whole series took the place of what was stored: no old bar survives.
    assert stored_closes(session_factory, instrument_id) == [
        (date(2026, 3, 6 + index), Decimal(300 + index + 1)) for index in range(7)
    ]


# --- the daily job as a whole: both steps, and when it last ran ----------------------------


async def test_a_daily_run_is_on_record_from_its_start_to_its_end(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZT"), "300", created=TYPED)
    with_history(stock, "ZZZT")
    assert daily_runs(session_factory) == DailyRuns(started=None, completed=None)
    refresh = daily.dividends.refresh
    during: list[DailyRuns] = []

    async def slow(ref: InstrumentRef, portfolio_id: int | None = None) -> RefreshResult:
        during.append(daily_runs(session_factory))
        split_day.moment += timedelta(minutes=7)
        return await refresh(ref, portfolio_id)

    monkeypatch.setattr(daily.dividends, "refresh", slow)
    actions, filled = await run_daily_once(
        session_factory, daily.splits, daily.dividends, daily.history, split_day
    )

    assert (actions.new_splits, actions.failures) == (1, 0)
    assert filled == BackfillResult(instruments=1, skipped=0, failures=0)
    # The splits before the history, and the start on record before anything is asked.
    assert asked(stock, "get_splits") + asked(stock, "get_history") == ["ZZZT", "ZZZT"]
    assert during == [DailyRuns(started=SPLIT_DAY, completed=None)]
    assert daily_runs(session_factory) == DailyRuns(
        started=SPLIT_DAY, completed=SPLIT_DAY + timedelta(minutes=7)
    )


async def test_a_daily_run_in_which_everything_failed_still_ran_to_its_end(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZT"), "300", created=TYPED)
    stock.fail_all(ProviderUnavailable("down"))

    actions, filled = await run_daily_once(
        session_factory, daily.splits, daily.dividends, daily.history, split_day
    )

    assert (actions.failures, filled.failures) == (1, 1)
    assert daily_runs(session_factory) == DailyRuns(started=SPLIT_DAY, completed=SPLIT_DAY)


async def test_a_daily_run_that_is_cut_short_has_no_end_on_record(
    session_factory: sessionmaker[Session],
    stock: SplittingProvider,
    split_day: FixedClock,
    daily: Daily,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "ZZZT"), "300", created=TYPED)
    await run_daily_once(session_factory, daily.splits, daily.dividends, daily.history, split_day)
    earlier = SPLIT_DAY

    async def stopped(ref: InstrumentRef) -> SplitSync:
        # The app is shut down in the middle of the run.
        raise asyncio.CancelledError

    split_day.moment += timedelta(hours=30)
    monkeypatch.setattr(daily.splits, "sync", stopped)
    with pytest.raises(asyncio.CancelledError):
        await run_daily_once(
            session_factory, daily.splits, daily.dividends, daily.history, split_day
        )

    assert daily_runs(session_factory) == DailyRuns(
        started=earlier + timedelta(hours=30), completed=earlier
    )


def test_what_is_stored_of_a_run_and_is_no_time_reads_as_no_run(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        session.add(Setting(user_id=1, key=jobs.DAILY_STARTED_KEY, value="yesterday"))
        session.add(Setting(user_id=1, key=jobs.DAILY_COMPLETED_KEY, value="2026-03-10T15:00:00"))

    # Not a time, and a time without a zone: neither says when.
    assert daily_runs(session_factory) == DailyRuns(started=None, completed=None)


# --- a re-arm fetches the splits first (plan 6, task 15: R-F3, golden number H20) -----------


async def fired_at_300_and_waiting(market: Market) -> int:
    """H20 as far as 14:40: ZZZS rises to 300 and keeps alerting, with a margin of 2%.

    It fires at 14:40, which fetches the splits: none. Then the source reports a
    3-for-1 that takes effect today.
    """
    alert_id = market.alert(
        market.stock("ZZZS"), "300", after_fire="keep", rearm_margin_pct=Decimal("2")
    )
    fired = await market.check_at("14:40", "ZZZS", "300", prev="295", guarded=True)
    assert fired == CheckResult(checked=1, fired=1, failures=0)
    assert market.provider.asked_for_splits() == 1
    assert market.guard._splits.synced_at(market.alert_row(alert_id).instrument_id) == at("14:40")
    market.provider.set_splits("ZZZS", [SPLIT_ON_THE_DAY])
    return alert_id


async def test_a_waiting_alert_is_not_armed_again_by_a_price_on_the_old_share_basis(
    market: Market,
) -> None:
    # H20. On the old basis it is armed again at or below 300 x 0.98 = 294, and 99 is.
    # Ten minutes after a clean fetch nothing was asked before a re-arm, and it was armed.
    alert_id = await fired_at_300_and_waiting(market)

    result = await market.check_at("14:50", "ZZZS", "99", prev="295", guarded=True)

    # The splits were fetched first: the target is 300 / 3 = 100, armed again at or
    # below 98, and 99 is above that.
    assert market.provider.asked_for_splits() == 2
    assert result == CheckResult(checked=1, fired=0, failures=0)
    alert = market.alert_row(alert_id)
    assert (alert.threshold, alert.armed, alert.status) == (Decimal("100"), False, "active")
    assert len(market.phone.sent) == 1


async def test_it_is_armed_again_once_the_price_is_back_across_the_new_target(
    market: Market,
) -> None:
    alert_id = await fired_at_300_and_waiting(market)
    await market.check_at("14:50", "ZZZS", "99", prev="295", guarded=True)

    above = await market.check_at("14:52", "ZZZS", "98.01", prev="295", guarded=True)
    back = await market.check_at("14:54", "ZZZS", "97.99", prev="295", guarded=True)

    assert (above.armed, back.armed) == (0, 1)
    assert market.alert_row(alert_id).armed is True
    # One fire for one crossing: it fires next when the price rises to the new target.
    under = await market.check_at("15:40", "ZZZS", "99.99", prev="98", guarded=True)
    met = await market.check_at("15:42", "ZZZS", "100", prev="98", guarded=True)
    assert (under.fired, met.fired) == (0, 1)
    first, second = market.bodies()
    assert first.startswith("ZZZS opened at US$300.00, past your US$300.00 target.")
    assert second.startswith("ZZZS rose to US$100.00, at or above your target of US$100.00.")


async def test_a_re_arm_fetches_the_splits_once_a_check_not_once_an_alert(
    market: Market,
) -> None:
    stock = market.stock("ZZZS")
    first = market.alert(stock, "300", after_fire="keep")
    second = market.alert(stock, "310", after_fire="keep")
    fired = await market.check_at("14:40", "ZZZS", "311", prev="295", guarded=True)
    assert fired.fired == 2 and market.provider.asked_for_splits() == 1

    # Both are back across: 290 is below 294 and below 303.80.
    result = await market.check_at("14:50", "ZZZS", "290", prev="295", guarded=True)

    assert result == CheckResult(checked=2, fired=0, failures=0, armed=2)
    assert market.provider.asked_for_splits() == 2
    assert market.alert_row(first).armed and market.alert_row(second).armed
    # Armed, they wait for nothing: the next checks ask for no splits.
    await market.check_at("14:52", "ZZZS", "290", prev="295", guarded=True)
    assert market.provider.asked_for_splits() == 2


async def test_a_fire_inside_the_thirty_minutes_still_asks_for_nothing(market: Market) -> None:
    stock = market.stock("ZZZS")
    market.alert(stock, "300")
    market.alert(stock, "320")
    first = await market.check_at("14:40", "ZZZS", "301", prev="295", guarded=True)
    assert first.fired == 1 and market.provider.asked_for_splits() == 1

    second = await market.check_at("14:50", "ZZZS", "321", prev="295", guarded=True)

    assert second.fired == 1
    assert market.provider.asked_for_splits() == 1


async def test_a_re_arm_whose_splits_cannot_be_checked_waits_even_after_the_hour(
    market: Market, caplog: pytest.LogCaptureFixture
) -> None:
    # Ruling 148: a fire that was held for the hour fires and says so. A re-arm does
    # not go by the price alone: armed wrongly, the alert fires a second time.
    alert_id = market.alert(
        market.stock("ZZZN"), "400", after_fire="keep", armed=False, last_fired_at=DAY_BEFORE
    )
    market.provider.splits_error = ProviderUnavailable("no answer")
    failure_log = FailureLog()

    async def check(when: str) -> CheckResult:
        # 390 is back across: at or below 392.
        return await market.check_at(
            when, "ZZZN", "390", prev="395", guarded=True, failure_log=failure_log
        )

    with caplog.at_level(logging.WARNING, logger="stocker.scheduler.jobs"):
        # First held at 14:40: the hour is over at 15:40, and it is held after it too.
        await held_at_every_run(check, "14:40", "16:00")
    assert market.alert_row(alert_id).armed is False
    # Asked once at every run, and no more.
    assert market.provider.asked_for_splits() == 41
    assert job_messages(caplog, logging.WARNING) == [
        f"Alert {alert_id}: held back, the splits of ZZZN could not be checked",
        "Splits of ZZZN: could not be fetched for as long as an alert waits for them; "
        "alerts fire without that check, and none is armed again",
    ]

    # Once the splits are answered, the price arms it.
    market.provider.splits_error = None
    assert await check("16:02") == CheckResult(checked=1, fired=0, failures=0, armed=1)
    assert market.alert_row(alert_id).armed is True
    assert market.phone.sent == []


async def test_a_coin_is_armed_again_with_nothing_fetched(market: Market) -> None:
    alert_id = market.alert(
        market.stock("ZZZC", mic=None, kind="crypto"),
        "400",
        after_fire="keep",
        armed=False,
        last_fired_at=DAY_BEFORE,
    )

    result = await market.check_at("14:50", "ZZZC", "390", prev="395", guarded=True)

    assert result == CheckResult(checked=1, fired=0, failures=0, armed=1)
    assert market.alert_row(alert_id).armed is True
    assert market.provider.asked_for_splits() == 0
    assert not any(method == "get_dividends" for method, _args in market.provider.calls)
