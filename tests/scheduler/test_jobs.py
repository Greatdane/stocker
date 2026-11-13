import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, InstrumentSymbol, NotificationLog
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import (
    DeliveryError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import QuoteBatch, QuoteRequest
from stocker.providers.fake import FakeNotifier, FakeProvider
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.scheduler import jobs
from stocker.scheduler.jobs import CheckResult, FailureLog, check_alerts_once
from stocker.secrets import seal
from stocker.services.alert_dispatch import AlreadyFired, record_fire
from stocker.services.alert_eval import Fire

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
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
) -> int:
    with session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker=(symbol or "NONE").split(".")[0],
            name=f"{symbol} plc",
            quote_currency=currency,
            quote_unit_scale=1,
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
            created_at=NOW,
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
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "VOW3.DE"), "76.00")

    async def check() -> CheckResult:
        return await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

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


@pytest.mark.parametrize("threshold,fired", [("0.75", 0), ("0.74", 1)])
async def test_pence_quote_against_pound_target(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    threshold: str,
    fired: int,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "VOD.L", "GBP"), threshold)
    fake_provider.set_quote("VOD.L", Decimal("74.2"), "GBp")  # served as 0.742 GBP

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result.fired == fired
    assert len(phone.sent) == fired
    if fired:
        assert phone.sent[0][0] == "VOD.L plc reached £0.742"


async def test_falls_to_alert_fires_at_or_below_its_target(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    add_alert(session_factory, instrument_id, "62.00", direction="falls_to")
    fake_provider.set_quote("GOOD", Decimal("62.00"), "EUR")
    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])
    assert result.fired == 1
    assert "fell to €62.00, at or below your target of €62.00" in phone.sent[0][1]


async def test_one_bad_symbol_does_not_block_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    bad = add_alert(session_factory, add_instrument(session_factory, "BAD"), "5")
    good = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.fail("BAD", SymbolNotSupported("BAD"))
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert (result.fired, result.failures) == (1, 1)
    assert result.checked == 1
    assert status_of(session_factory, good) == "fired"
    assert status_of(session_factory, bad) == "active"


async def test_alert_without_a_symbol_for_this_provider_is_a_failure(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    no_symbol = add_alert(session_factory, add_instrument(session_factory, None), "5")
    elsewhere = add_alert(
        session_factory, add_instrument(session_factory, "OTHER", provider="yfinance"), "5"
    )
    fake_provider.set_quote("OTHER", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=2)
    assert fake_provider.batches == []  # nothing to ask for
    assert status_of(session_factory, no_symbol) == "active"
    assert status_of(session_factory, elsewhere) == "active"


async def test_provider_outage_fires_nothing(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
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

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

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
        first = await check_alerts_once(session_factory, fake_provider, settings, clock, [broken])
        second = await check_alerts_once(session_factory, fake_provider, settings, clock, [broken])

    assert (first.fired, second.fired) == (1, 0)
    assert status_of(session_factory, alert_id) == "fired"
    rows = log_rows(session_factory)
    assert [(row.channel, row.delivered) for row in rows] == [("in_app", True), ("phone", False)]
    assert rows[1].error is not None and "quiet-topic" not in rows[1].error
    assert "quiet-topic" not in caplog.text


async def test_same_symbol_requested_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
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

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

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
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    paused = add_alert(session_factory, instrument_id, "5", status="paused")
    add_alert(session_factory, instrument_id, "5", status="fired")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=0)
    assert fake_provider.batches == []
    assert status_of(session_factory, paused) == "paused"
    assert phone.sent == []


async def test_quote_too_old_to_act_on_does_not_fire(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR", as_of=NOW - timedelta(hours=3))

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"


async def test_notifiers_are_loaded_from_the_database_when_none_are_given(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[tuple[str, str | None, str]] = []

    async def record_send(
        self: AppriseNotifier, title: str, body: str, *, url: str | None = None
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
        result = await check_alerts_once(session_factory, fake_provider, settings, clock)

    assert result.fired == 1
    assert sent == [("phone", SECRET_ADDRESS, "GOOD plc reached €10.00")]
    assert [row.channel for row in log_rows(session_factory)] == ["in_app", "phone"]
    assert "quiet-topic" not in caplog.text


async def test_overlapping_runs_fire_an_alert_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, "GOOD"), "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    # Both runs read the alert as active before either has its quotes.
    results = await asyncio.gather(
        check_alerts_once(session_factory, fake_provider, settings, clock, [phone]),
        check_alerts_once(session_factory, fake_provider, settings, clock, [phone]),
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
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    alert_id = add_alert(
        session_factory, add_instrument(session_factory, "GOOD"), "5", after_fire="keep"
    )
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    first = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])
    second = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert (first.fired, second.fired) == (1, 0)
    assert len(phone.sent) == 1
    assert status_of(session_factory, alert_id) == "fired"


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

    result = await check_alerts_once(session_factory, provider, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=0, failures=0)
    assert status_of(session_factory, alert_id) == "active"
    assert phone.sent == []
    assert log_rows(session_factory) == []

    provider.set_quote("GOOD", Decimal("25"), "EUR")
    result = await check_alerts_once(session_factory, provider, settings, clock, [phone])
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
    assert status_of(session_factory, alert_id) == "fired"
    assert len(log_rows(session_factory)) == 1


def messages(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


async def test_alert_that_cannot_be_fired_does_not_stop_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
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
        result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result == CheckResult(checked=1, fired=1, failures=1)
    assert status_of(session_factory, broken) == "active"
    assert status_of(session_factory, sound) == "fired"
    assert len(phone.sent) == 1
    (warning,) = messages(caplog, logging.WARNING)
    assert f"Alert {broken}" in warning and "InvalidOperation" in warning
    # Only the class of the error is logged: its text could hold anything.
    assert "quiet-topic" not in caplog.text


async def test_alert_whose_delivery_raises_does_not_stop_the_rest(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    first = add_alert(session_factory, instrument_id, "5")
    second = add_alert(session_factory, instrument_id, "6")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")
    real_deliver = jobs.deliver

    async def deliver(session: Session, entry: NotificationLog, *args: object) -> None:
        if entry.alert_id == first:
            raise RuntimeError("delivery fell over")
        await real_deliver(session, entry, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(jobs, "deliver", deliver)

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert (result.fired, result.failures) == (1, 1)
    assert status_of(session_factory, second) == "fired"
    assert len(phone.sent) == 1


async def test_stored_target_too_long_to_be_a_price_does_not_block_a_later_alert(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
) -> None:
    instrument_id = add_instrument(session_factory, "GOOD")
    overlong = add_alert(session_factory, instrument_id, "9" * 35, direction="falls_to")
    later = add_alert(session_factory, instrument_id, "5")
    fake_provider.set_quote("GOOD", Decimal("10"), "EUR")

    result = await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])

    assert result.failures == 0
    assert status_of(session_factory, later) == "fired"
    assert status_of(session_factory, overlong) == "fired"
    assert [title for title, _body, _url in phone.sent] == ["GOOD plc reached €10.00"] * 2


async def test_failed_symbol_is_logged_once_until_something_changes(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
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
                session_factory, fake_provider, settings, clock, [phone], failure_log=failure_log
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
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_alert(session_factory, add_instrument(session_factory, "GONE.L"), "5")
    fake_provider.fail("GONE.L", SymbolNotSupported("GONE.L"))
    for _ in range(2):
        await check_alerts_once(session_factory, fake_provider, settings, clock, [phone])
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

    with caplog.at_level(logging.INFO):
        for provider in (down, down, up, up):
            await check_alerts_once(
                session_factory, provider, settings, clock, [phone], failure_log=failure_log
            )

    (warning,) = messages(caplog, logging.WARNING)
    assert "Fake" in warning and "ProviderUnavailable" in warning
    (recovered,) = messages(caplog, logging.INFO)
    assert "Fake" in recovered and "again" in recovered


async def test_alert_without_a_symbol_is_logged_once(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
    settings: Settings,
    clock: FixedClock,
    phone: FakeNotifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    alert_id = add_alert(session_factory, add_instrument(session_factory, None), "5")
    failure_log = FailureLog()
    for _ in range(2):
        await check_alerts_once(
            session_factory, fake_provider, settings, clock, [phone], failure_log=failure_log
        )
    (warning,) = messages(caplog, logging.WARNING)
    assert f"Alert {alert_id}" in warning and "symbol" in warning


async def test_failure_of_a_deleted_alert_is_forgotten_quietly(
    session_factory: sessionmaker[Session],
    fake_provider: RecordingProvider,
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
            session_factory, fake_provider, settings, clock, [phone], failure_log=failure_log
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
            session_factory, fake_provider, settings, clock, [phone], failure_log=failure_log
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

    result = await check_alerts_once(session_factory, SaysNothing(clock), settings, clock, [phone])

    assert result == CheckResult(checked=0, fired=0, failures=1)
    (warning,) = messages(caplog, logging.WARNING)
    assert "QUIET" in warning
