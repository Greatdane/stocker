"""The composition root: what ``build_data_layer`` puts together from the settings.

The providers that stand in for real ones here are ``FakeProvider``s in made-up modules.
"""

import asyncio
import gc
import logging
import sys
import threading
import types
import warnings
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from stocker import datalayer
from stocker.config import Settings
from stocker.datalayer import build_data_layer
from stocker.db.models import Instrument
from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import QuoteRequest
from stocker.providers.fake import FakeProvider, fake_spec
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderContext, ProviderSpec, load_registry
from stocker.providers.router import InstrumentRef
from stocker.services.provider_config import (
    api_key_variable,
    read_health,
    save_chain,
    set_api_key,
    set_enabled,
    set_limits,
)

NOON = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
DEMO_SYMBOLS = ["DEMO.A", "DEMO.B", "DEMO-USD"]
OPEN = "made_up_open"
KEYED = "made_up_keyed"
MODULES = ("made_up_open_module", "made_up_keyed_module")


class FixedClock:
    def __init__(self) -> None:
        self.moment = NOON

    def now(self) -> datetime:
        return self.moment


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def real(settings: Settings) -> Settings:
    """Settings that ask for the real providers."""
    return settings.model_copy(update={"provider": "yfinance"})


@pytest.fixture
def contexts(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[ProviderContext]]:
    """Two made-up provider modules, one of which needs a key.

    Returns every context each was built from, by provider id.
    """
    built: dict[str, list[ProviderContext]] = {OPEN: [], KEYED: []}
    monkeypatch.delenv(api_key_variable(KEYED), raising=False)

    def module(name: str, provider_id: str, needs_key: bool) -> None:
        class MadeUp(FakeProvider):
            id = provider_id
            display_name = provider_id.replace("_", " ").title()
            requires_api_key = needs_key

        def factory(context: ProviderContext) -> FakeProvider:
            built[provider_id].append(context)
            provider = MadeUp(context.clock)
            provider.set_quote("ZZZT", Decimal("12.50"), "EUR")
            return provider

        made = types.ModuleType(name)
        made.SPEC = ProviderSpec(  # type: ignore[attr-defined]
            id=provider_id,
            display_name=MadeUp.display_name,
            requires_api_key=needs_key,
            capabilities=fake_spec(MadeUp()).capabilities,
            factory=factory,
            limits=Limits(per_minute=30, burst=10),
        )
        monkeypatch.setitem(sys.modules, name, made)

    module(MODULES[0], OPEN, False)
    module(MODULES[1], KEYED, True)
    return built


def chain_both(session_factory: sessionmaker[Session], settings: Settings) -> None:
    """Save the chain that asks the keyed provider first, then the open one, for quotes."""
    with session_factory.begin() as session:
        save_chain(session, load_registry(MODULES), "quote", [KEYED, OPEN])


async def test_fake_setting_builds_a_fake_only_layer(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    try:
        assert isinstance(data.fake, FakeProvider)
        assert data.router.usable("quote") == ("fake",)
        assert data.router.usable("fx_historical") == ("fake",)
        assert [spec.id for spec in data.registry.all()] == ["fake"]
        assert data.exchanges.get("XLON") is not None
        info = await data.router.describe("DEMO.A")
        assert (info.symbol, info.source) == ("DEMO.A", "fake")
        # It is the layer's own clock the fake tells the time by.
        data.fake.set_quote("AAA", Decimal("10"))
        assert data.fake._quotes["AAA"].as_of == NOON
    finally:
        await data.aclose()


async def test_fake_layer_knows_the_demo_stocks(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    fake = data.fake
    assert fake is not None
    batch = await fake.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=symbol) for n, symbol in enumerate(DEMO_SYMBOLS)]
    )
    assert batch.failures == {}
    described = [await fake.describe(symbol) for symbol in DEMO_SYMBOLS]
    for n, info in enumerate(described):
        quote = batch.quotes[n]
        assert quote.price > 0 and isinstance(quote.price, Decimal)
        assert quote.currency == info.currency
        assert quote.as_of == NOON
        assert info.symbol == DEMO_SYMBOLS[n]
        # Nobody should take these for real companies or real prices.
        assert "made-up" in info.name.lower()
    assert [info.kind for info in described] == ["share", "share", "crypto"]
    assert len({info.currency for info in described}) == 3
    await data.aclose()


async def test_the_layer_gives_exchange_rates_that_carry_their_date(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    try:
        live = await data.fx.live("EUR", "GBP")
        assert (live.rate, live.rate_date, live.live, live.source) == (
            Decimal("0.85"),
            NOON.date(),
            True,
            "fake",
        )
        # The demo's rate for a day is dated the day before, and says so.
        on = NOON.date() - timedelta(days=5)
        past = await data.fx.historical("EUR", "GBP", on)
        assert (past.rate, past.rate_date, past.live) == (
            Decimal("0.85"),
            on - timedelta(days=1),
            False,
        )
        with session_factory() as session:
            stored = session.execute(
                text("SELECT kind, on_date, rate_date FROM fx_rates ORDER BY kind")
            ).all()
        assert [tuple(row) for row in stored] == [
            ("daily", on.isoformat(), (on - timedelta(days=1)).isoformat()),
            ("live", NOON.date().isoformat(), NOON.date().isoformat()),
        ]
    finally:
        await data.aclose()


async def test_the_layers_split_guard_syncs_through_the_layers_splits(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    try:
        with session_factory.begin() as session:
            instrument = Instrument(
                kind="share",
                ticker="DEMO.A",
                name="Made-up plc",
                quote_currency="GBP",
                quote_unit_scale=1,
                created_at=NOON,
            )
            session.add(instrument)
            session.flush()
            ref = InstrumentRef(instrument.id, "share", None, {"fake": "DEMO.A"})

        assert data.splits.synced_at(ref.instrument_id) is None
        assert await data.split_guard.check(ref) == "checked"
        assert data.splits.synced_at(ref.instrument_id) == clock.now()
        assert len(data.actions.splits(ref.instrument_id)) == 1
    finally:
        await data.aclose()


async def test_the_layer_keeps_history_and_actions_for_a_stored_instrument(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    try:
        with session_factory.begin() as session:
            instrument = Instrument(
                kind="share",
                ticker="DEMO.A",
                name="Made-up plc",
                quote_currency="GBP",
                quote_unit_scale=1,
                created_at=NOON,
            )
            session.add(instrument)
            session.flush()
            ref = InstrumentRef(instrument.id, "share", None, {"fake": "DEMO.A"})

        bars = await data.history.get(ref, "1d", NOON - timedelta(days=60), NOON)
        assert len(bars) == 30
        assert data.history.adjusted_through(ref.instrument_id, "1d") == NOON.date()

        # The two services are wired to each other: a new split empties the stored history.
        result = await data.actions.sync(ref)
        assert len(result.new_splits) == 1
        assert data.actions.splits(ref.instrument_id) == list(result.new_splits)
        assert data.history.adjusted_through(ref.instrument_id, "1d") is None
    finally:
        await data.aclose()


async def test_demo_prices_are_always_fresh(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    assert data.fake is not None
    clock.moment = datetime(2026, 3, 9, 8, 30, tzinfo=UTC)
    batch = await data.fake.get_quotes([QuoteRequest(instrument_id=1, symbol="DEMO.A")])
    # A price as old as the start of the process would soon be too old to act on.
    assert batch.quotes[1].as_of == clock.moment
    await data.aclose()


def _demo_ref(session_factory: sessionmaker[Session]) -> InstrumentRef:
    with session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker="DEMO.A",
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=NOON,
        )
        session.add(instrument)
        session.flush()
        return InstrumentRef(instrument.id, "share", None, {"fake": "DEMO.A"})


async def test_the_layer_keeps_market_value_and_price_to_earnings(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    try:
        ref = _demo_ref(session_factory)
        assert data.fundamentals.stored(ref.instrument_id) is None

        got = await data.fundamentals.refresh(ref)

        assert got is not None and got == data.fundamentals.stored(ref.instrument_id)
        assert (
            got.market_cap,
            got.market_cap_currency,
            got.trailing_pe,
            got.as_of,
            got.source,
        ) == (
            Decimal("38190000000"),
            "EUR",
            Decimal("32.31"),
            NOON,
            "fake",
        )
        # Its day is the setting's.
        assert settings.fundamentals_refresh_hours == 24
        clock.moment += timedelta(hours=24)
        assert not data.fundamentals.due(ref, got)
        clock.moment += timedelta(minutes=1)
        assert data.fundamentals.due(ref, got)
    finally:
        await data.aclose()


async def test_closing_the_layer_lets_a_fetch_begun_for_a_page_finish(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    ref = _demo_ref(session_factory)
    assert data.fake is not None

    assert data.fundamentals.refresh_soon(ref, None) is True
    # Nothing was waited for.
    assert data.fake.calls == [] and data.fundamentals.pending(ref.instrument_id)

    await data.aclose()

    assert not data.fundamentals.pending(ref.instrument_id)
    assert data.fake.calls == [("get_fundamentals", ("DEMO.A",))]
    assert data.fundamentals.stored(ref.instrument_id) is not None


async def test_what_is_begun_in_the_background_is_finished_before_the_layer_closes(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ruling 146c.
    data = build_data_layer(settings, clock, session_factory)
    done: list[str] = []
    go_on = asyncio.Event()

    async def slow() -> None:
        await go_on.wait()
        await asyncio.to_thread(done.append, "slow")

    async def begins_another() -> None:
        await go_on.wait()
        data.in_background(slow())

    async def fails() -> None:
        await go_on.wait()
        raise RuntimeError("made-up words that must not be logged")

    with caplog.at_level(logging.INFO, logger="stocker.datalayer"):
        data.in_background(slow())
        data.in_background(fails())
        data.in_background(begins_another())
        # Nothing was waited for, and nothing is dropped while it waits.
        gc.collect()
        await asyncio.sleep(0)
        assert done == [] and caplog.records == []

        go_on.set()
        await data.aclose()

    assert done == ["slow", "slow"]
    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    assert warning.getMessage() == "Something begun in the background did not finish (RuntimeError)"
    assert "made-up words" not in caplog.text


async def test_closing_the_layer_stops_what_is_slow_in_the_background(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Ruling 184: stopping stocker is not held up by a long row of exchange rates.
    monkeypatch.setattr(datalayer, "BACKGROUND_GRACE_SECONDS", 0.05)
    data = build_data_layer(settings, clock, session_factory)
    done: list[str] = []
    stopped: list[str] = []

    async def slow(name: str) -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            stopped.append(name)
            raise
        done.append(name)

    async def quick() -> None:
        await asyncio.sleep(0.001)
        done.append("quick")

    with caplog.at_level(logging.INFO, logger="stocker.datalayer"):
        data.in_background(slow("one"))
        data.in_background(slow("two"))
        data.in_background(quick())
        began = asyncio.get_running_loop().time()
        await data.aclose()
        took = asyncio.get_running_loop().time() - began

    assert took < 2
    assert done == ["quick"] and sorted(stopped) == ["one", "two"]
    # Said once, as news and not as an error, with no trace of where it was stopped.
    (said,) = caplog.records
    assert said.levelno == logging.INFO and said.exc_info is None
    assert said.getMessage().startswith("Stopped 2 things begun in the background")
    assert "Traceback" not in caplog.text


def test_the_grace_for_the_background_is_five_seconds() -> None:
    assert datalayer.BACKGROUND_GRACE_SECONDS == 5


def test_nothing_is_begun_in_the_background_where_no_loop_runs(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    ran: list[str] = []

    async def never() -> None:
        ran.append("ran")

    coroutine = never()
    with warnings.catch_warnings():
        # One left un-awaited warns when it is collected: that would fail here.
        warnings.simplefilter("error")
        with pytest.raises(RuntimeError):
            data.in_background(coroutine)
        # Closed: it cannot be run any more, and it never was.
        assert coroutine.cr_frame is None
        del coroutine
        gc.collect()
    assert ran == []
    asyncio.run(data.aclose())


async def test_a_layer_with_nothing_in_the_background_closes(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)

    async def quick() -> None:
        return None

    data.in_background(quick())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await data.aclose()


async def test_real_setting_builds_the_registered_providers(
    real: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(real, clock, session_factory)
    try:
        assert data.fake is None
        assert data.router.usable("quote") == ("yfinance",)
        assert data.router.usable("describe") == ("yfinance",)
        assert "yfinance" in [spec.id for spec in data.registry.all()]
        # Building it asked nobody anything, and did not even load the library.
        assert data.health.snapshot() == {}
    finally:
        await data.aclose()


async def test_real_setting_builds_yahoo_and_skips_keyless_keyed_providers(
    real: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    contexts: dict[str, list[ProviderContext]],
) -> None:
    chain_both(session_factory, real)
    async with httpx.AsyncClient() as http:
        data = build_data_layer(real, clock, session_factory, http=http, modules=MODULES)

        assert data.fake is None
        assert [spec.id for spec in data.registry.all()] == [OPEN, KEYED]
        assert data.router.usable("quote") == (OPEN,)
        assert contexts[KEYED] == []
        (context,) = contexts[OPEN]
        assert context.http is http and context.api_key is None
        assert context.clock is clock and context.exchanges is data.exchanges
        assert context.settings is real

        batch = await data.quotes.get([InstrumentRef(-1, "share", None, {OPEN: "ZZZT"})])
        assert batch.quotes[-1].source == OPEN
        await data.aclose()
        # The client was the caller's, and is still open.
        assert not http.is_closed


async def test_a_key_in_the_environment_or_saved_builds_the_keyed_provider(
    real: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    contexts: dict[str, list[ProviderContext]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chain_both(session_factory, real)
    monkeypatch.setenv(api_key_variable(KEYED), "madeupmadeup1234")
    data = build_data_layer(real, clock, session_factory, modules=MODULES)
    assert data.router.usable("quote") == (KEYED, OPEN)
    assert contexts[KEYED][0].api_key == "madeupmadeup1234"

    # reload: what is saved now is what is in use from now on.
    with session_factory.begin() as session:
        set_api_key(session, real, KEYED, "madeupmadeup5678", NOON)
        set_enabled(session, data.registry, OPEN, False, NOON)
    await data.reload()
    assert data.router.usable("quote") == (KEYED,)
    assert contexts[KEYED][-1].api_key == "madeupmadeup5678"
    await data.aclose()


async def test_the_limiter_is_set_from_the_saved_limits_and_the_settings(
    real: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    contexts: dict[str, list[ProviderContext]],
) -> None:
    real = real.model_copy(update={"backoff_initial_seconds": 7})
    data = build_data_layer(real, clock, session_factory, modules=MODULES)
    with session_factory.begin() as session:
        set_limits(session, data.registry, OPEN, per_minute=1, burst=1, now=NOON)
    await data.reload()

    throttle = contexts[OPEN][-1].throttle
    await throttle()
    # One a minute, one at a time: the second would wait longer than a request may.
    with pytest.raises(RateLimited):
        await throttle()
    assert data.limiter.refused(OPEN) == NOON + timedelta(seconds=7)
    await data.aclose()


async def test_the_router_batches_by_the_setting(
    real: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    contexts: dict[str, list[ProviderContext]],
) -> None:
    real = real.model_copy(update={"quote_batch_size": 2})
    chain_both(session_factory, real)
    data = build_data_layer(real, clock, session_factory, modules=MODULES)
    refs = [InstrumentRef(-n, "share", None, {OPEN: "ZZZT"}) for n in range(1, 6)]
    await data.quotes.get(refs)
    provider = data.router._config.providers[OPEN]
    assert isinstance(provider, FakeProvider)
    assert [len(args) for _method, args in provider.calls] == [2, 2, 1]
    await data.aclose()


async def test_health_changes_are_written_and_logged_once(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    fake = data.fake
    assert fake is not None
    ref = InstrumentRef(-1, "share", None, {"fake": "DEMO.A"})

    with caplog.at_level(logging.INFO, logger="stocker.datalayer"):
        fake.fail_all(ProviderUnavailable("down, says madeupmadeup5678"))
        for _ in range(5):
            await data.quotes.get([ref])
        (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert "Fake is failing" in warning.getMessage()
        assert "ProviderUnavailable" in warning.getMessage()
        assert [r for r in caplog.records if r.levelno == logging.INFO] == []

        await data.aclose()  # lets the write finish
        with session_factory() as session:
            stored = read_health(session)["fake"]
        assert (stored.state, stored.last_error) == ("failing", "ProviderUnavailable")

        caplog.clear()
        fake.fail_all(None)
        for _ in range(3):
            await data.quotes.get([ref])
        (recovered,) = caplog.records
        assert recovered.levelno == logging.INFO
        assert recovered.getMessage() == "Fake is answering again"

        await data.aclose()
        with session_factory() as session:
            stored = read_health(session)["fake"]
        assert (stored.state, stored.consecutive_failures) == ("ok", 0)
        assert stored.last_success_at == NOON
    # Only the class of an error is ever logged or stored.
    assert "madeupmadeup5678" not in caplog.text


async def test_a_refusal_is_logged_once_with_the_time_the_provider_is_left_alone_until(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    assert data.fake is not None
    ref = InstrumentRef(-1, "share", None, {"fake": "DEMO.A"})
    data.fake.fail_all(RateLimited("fake"))

    for _ in range(3):
        await data.quotes.get([ref])

    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    until = NOON + timedelta(seconds=settings.backoff_initial_seconds)
    assert "Fake refused a request" in warning and str(until) in warning
    assert len(data.fake.calls) == 1  # left alone after the first
    await data.aclose()
    with session_factory() as session:
        stored = read_health(session)["fake"]
    assert (stored.state, stored.blocked_until) == ("backing_off", until)


async def test_a_health_write_that_fails_is_logged_and_stops_nothing(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    assert data.fake is not None
    with session_factory.begin() as session:
        session.execute(text("DROP TABLE provider_health"))
    data.fake.fail_all(RateLimited("fake"))

    batch = await data.quotes.get([InstrumentRef(-1, "share", None, {"fake": "DEMO.A"})])
    await data.aclose()

    assert isinstance(batch.failures[-1], RateLimited)
    assert data.health.get("fake").state == "backing_off"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "The health of fake could not be saved (OperationalError)" in warnings


async def test_health_is_written_off_the_event_loop(
    settings: Settings,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    wrote_on: list[int] = []
    real_write = datalayer.write_health

    def write_health(session: Session, provider_id: str, health: object) -> None:
        wrote_on.append(threading.get_ident())
        real_write(session, provider_id, health)  # type: ignore[arg-type]

    monkeypatch.setattr(datalayer, "write_health", write_health)
    data = build_data_layer(settings, clock, session_factory)
    data.health.failure("fake", RateLimited("fake"), NOON + timedelta(seconds=60))
    await data.aclose()
    assert len(wrote_on) == 1 and wrote_on[0] != loop_thread


def test_a_health_change_with_no_loop_running_is_written_on_the_spot(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    data.health.failure("fake", RateLimited("fake"), NOON + timedelta(seconds=60))
    with session_factory() as session:
        assert read_health(session)["fake"].state == "backing_off"


async def test_an_unknown_symbol_changes_nobodys_health(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    data = build_data_layer(settings, clock, session_factory)
    batch = await data.quotes.get([InstrumentRef(-1, "share", None, {"fake": "ZZZN"})])
    await data.aclose()
    assert isinstance(batch.failures[-1], SymbolNotSupported)
    with session_factory() as session:
        assert read_health(session) == {}


async def test_building_a_layer_writes_nothing(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock, tmp_path: Path
) -> None:
    with session_factory() as session:
        before = session.execute(text("PRAGMA data_version")).scalar_one()
        data = build_data_layer(settings, clock, session_factory)
        await data.aclose()
        assert session.execute(text("PRAGMA data_version")).scalar_one() == before


async def test_the_layer_has_the_one_that_works_out_followed_targets(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    from stocker.services.alert_targets import FollowTargets

    data = build_data_layer(settings, clock, session_factory)
    assert isinstance(data.follow_targets, FollowTargets)
    # It reads what the layer's own holdings say: with no alert stored, nothing changes.
    assert await data.follow_targets.refresh() == 0
    assert await data.follow_targets.target_for(1, None, "rises_to", Decimal("20")) is None
    await data.aclose()


async def test_the_layer_sends_what_is_waiting_through_the_saved_notifiers(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    from stocker.db.models import NotificationLog
    from stocker.db.models import Notifier as NotifierRow
    from stocker.db.session import ensure_local_user
    from stocker.secrets import seal
    from stocker.services.outbox import Sent, deliver_due_once

    address = "https://ha.example/api/webhook/s3cr3t-token"
    with session_factory.begin() as session:
        ensure_local_user(session)
        saved = NotifierRow(
            user_id=1, kind="webhook", name="house", address_sealed=seal(address, settings)
        )
        session.add(saved)
        session.flush()
        session.add(
            NotificationLog(
                sent_at=NOON,
                cause="target_reached",
                channel="house",
                notifier_id=saved.id,
                title="A title",
                body="A body",
                delivered=False,
                attempts=0,
                next_attempt_at=NOON,
                payload={"event": "alert"},
            )
        )
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    # Over the layer's own client.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        data = build_data_layer(settings, clock, session_factory, http=http)
        sent = await deliver_due_once(session_factory, settings, clock, resolve=data.notifier_for)
        await data.aclose()
    assert sent == Sent(delivered=1, failed=0, given_up=0)
    assert [str(request.url) for request in seen] == [address]


async def test_the_layer_builds_a_notifier_for_an_address_not_yet_saved(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> None:
    from stocker.providers.notify.apprise_notifier import AppriseNotifier

    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        data = build_data_layer(settings, clock, session_factory, http=http)
        phone = data.build_notifier("apprise", "phone", "ntfy://ntfy.example/quiet-topic")
        assert isinstance(phone, AppriseNotifier) and phone.channel == "phone"
        hook = data.build_notifier("webhook", "house", "https://ha.example/hook")
        await hook.send("A title", "A body", url="/stocks/1")
        await data.aclose()
    assert [str(request.url) for request in seen] == ["https://ha.example/hook"]
