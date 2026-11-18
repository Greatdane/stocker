"""Market value and price to earnings: asked for at most once a day, and what is kept.

Every provider here is a ``FakeProvider`` under a made-up id, and every symbol and
figure is made up.
"""

import asyncio
import logging
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import (
    MAIN,
    NOON,
    SECOND,
    SHORT,
    SYMBOL,
    Breakable,
    ManualClock,
    named,
    stored_ref,
    wired,
)
from test_history import writes_fail

from stocker.config import Settings
from stocker.db.models import FundamentalsRow, Instrument
from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import Fundamentals, InstrumentKind
from stocker.providers.fake import FakeProvider
from stocker.providers.router import InstrumentRef
from stocker.services.fundamentals import FUNDAMENTAL_KINDS, FundamentalsService

CAP = Decimal("38190000000")
PE = Decimal("32.31")


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    provider = named(MAIN, clock)
    tell(provider)
    return provider


def tell(
    provider: FakeProvider,
    symbol: str = SYMBOL,
    *,
    market_cap: Decimal | None = CAP,
    trailing_pe: Decimal | None = PE,
) -> None:
    provider.set_fundamentals(
        symbol,
        market_cap=market_cap,
        currency=None if market_cap is None else "EUR",
        trailing_pe=trailing_pe,
    )


def build(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    *providers: FakeProvider,
) -> FundamentalsService:
    router, registry = wired(settings, clock, providers)
    return FundamentalsService(router, session_factory, registry, settings, clock)


@pytest.fixture
def service(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> FundamentalsService:
    return build(session_factory, settings, clock, fake)


@pytest.fixture
def ref(session_factory: sessionmaker[Session]) -> InstrumentRef:
    return stored_ref(session_factory)


def count(provider: FakeProvider) -> int:
    return sum(1 for method, _ in provider.calls if method == "get_fundamentals")


def rows(session_factory: sessionmaker[Session]) -> list[FundamentalsRow]:
    with session_factory() as session:
        return list(
            session.scalars(select(FundamentalsRow).order_by(FundamentalsRow.instrument_id))
        )


def test_the_kinds_that_have_fundamentals() -> None:
    assert frozenset({"share", "etf", "fund", "crypto"}) == FUNDAMENTAL_KINDS


def test_the_refresh_setting_is_a_day_and_at_least_an_hour(settings: Settings) -> None:
    assert settings.fundamentals_refresh_hours == 24
    with pytest.raises(ValueError):
        Settings(fundamentals_refresh_hours=0)


async def test_the_first_refresh_asks_once_and_stores_with_its_date_and_source(
    service: FundamentalsService,
    session_factory: sessionmaker[Session],
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    assert service.stored(ref.instrument_id) is None

    got = await service.refresh(ref)

    assert got == Fundamentals(
        market_cap=CAP, market_cap_currency="EUR", trailing_pe=PE, as_of=NOON, source=MAIN
    )
    assert service.stored(ref.instrument_id) == got and count(fake) == 1
    assert fake.calls == [("get_fundamentals", (SYMBOL,))]
    (row,) = rows(session_factory)
    assert (row.instrument_id, row.provider, row.as_of, row.fetched_at) == (
        ref.instrument_id,
        MAIN,
        NOON,
        NOON,
    )
    assert (row.market_cap, row.market_cap_currency, row.trailing_pe) == (CAP, "EUR", PE)


async def test_within_a_day_nobody_is_asked_again(
    service: FundamentalsService,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    first = await service.refresh(ref)
    clock.advance(hours=23)
    tell(fake, market_cap=None, trailing_pe=Decimal("9.5"))
    assert await service.refresh(ref) == first
    assert count(fake) == 1

    clock.advance(hours=2)
    second = await service.refresh(ref)

    assert count(fake) == 2
    # The answer takes the whole place of the one before: no figure of the old one is left.
    assert second == Fundamentals(
        market_cap=None,
        market_cap_currency=None,
        trailing_pe=Decimal("9.5"),
        as_of=NOON + timedelta(hours=25),
        source=MAIN,
    )
    assert service.stored(ref.instrument_id) == second
    assert len(rows(session_factory)) == 1


async def test_how_long_a_day_is_comes_from_the_settings(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    service = build(
        session_factory, settings.model_copy(update={"fundamentals_refresh_hours": 2}), clock, fake
    )
    await service.refresh(ref)
    clock.advance(hours=2)
    await service.refresh(ref)
    assert count(fake) == 1
    clock.advance(minutes=1)
    await service.refresh(ref)
    assert count(fake) == 2


async def test_two_refreshes_at_once_ask_once(
    service: FundamentalsService, fake: Breakable, ref: InstrumentRef
) -> None:
    one, other = await asyncio.gather(service.refresh(ref), service.refresh(ref))

    assert count(fake) == 1
    assert one == other == service.stored(ref.instrument_id)
    assert one is not None


async def test_a_failure_keeps_what_was_stored_and_is_not_retried_at_once(
    service: FundamentalsService,
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = await service.refresh(ref)
    clock.advance(hours=25)
    fake.broken["get_fundamentals"] = ProviderUnavailable("made-up outage madeupmadeup1234")

    with caplog.at_level(logging.WARNING, logger="stocker.services.fundamentals"):
        assert await service.refresh(ref) == first
        assert await service.refresh(ref) == first
        assert count(fake) == 2
        # What is stored goes on being served, with the date it was true on.
        assert service.stored(ref.instrument_id) == first and first is not None
        assert first.as_of == NOON

        clock.advance(minutes=settings.history_recheck_minutes - 1)
        assert await service.refresh(ref) == first
        assert count(fake) == 2
        clock.advance(minutes=2)
        assert await service.refresh(ref) == first
        assert count(fake) == 3
    # A long outage is said once, by its class alone.
    (said,) = [r.getMessage() for r in caplog.records]
    assert "ProviderUnavailable" in said and "madeupmadeup1234" not in said

    del fake.broken["get_fundamentals"]
    clock.advance(minutes=settings.history_recheck_minutes + 1)
    again = await service.refresh(ref)
    assert again is not None and again.as_of == clock.now() and count(fake) == 4


@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailable("made-up outage"),
        RateLimited("made-up refusal"),
        SymbolNotSupported("made-up"),
    ],
)
async def test_a_failure_with_nothing_stored_is_nothing_and_is_never_raised(
    service: FundamentalsService,
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
    error: Exception,
) -> None:
    fake.broken["get_fundamentals"] = error  # type: ignore[assignment]

    assert await service.refresh(ref) is None
    assert await service.refresh(ref) is None
    assert count(fake) == 1
    assert rows(session_factory) == []
    assert not service.due(ref, None)
    assert service.refresh_soon(ref, None) is False
    await service.settle()

    clock.advance(minutes=settings.history_recheck_minutes + 1)
    assert service.due(ref, None)


async def test_an_answer_with_nothing_in_it_is_stored_so_it_is_not_asked_again(
    service: FundamentalsService, clock: ManualClock, fake: Breakable, ref: InstrumentRef
) -> None:
    tell(fake, market_cap=None, trailing_pe=None)

    got = await service.refresh(ref)

    assert got == Fundamentals(
        market_cap=None, market_cap_currency=None, trailing_pe=None, as_of=NOON, source=MAIN
    )
    clock.advance(hours=23)
    assert await service.refresh(ref) == got
    assert service.stored(ref.instrument_id) == got
    assert count(fake) == 1


@pytest.mark.parametrize("kind", ["index", "fx"])
async def test_an_index_and_a_currency_pair_are_never_asked_about(
    service: FundamentalsService, fake: Breakable, ref: InstrumentRef, kind: InstrumentKind
) -> None:
    other = InstrumentRef(ref.instrument_id, kind, None, ref.symbols)

    assert not service.due(other, None)
    assert await service.refresh(other) is None
    assert service.refresh_soon(other, None) is False
    await service.settle()
    assert fake.calls == []


@pytest.mark.parametrize("kind", sorted(FUNDAMENTAL_KINDS))
async def test_every_other_kind_is_asked_about(
    service: FundamentalsService, fake: Breakable, ref: InstrumentRef, kind: InstrumentKind
) -> None:
    other = InstrumentRef(ref.instrument_id, kind, None, ref.symbols)
    assert service.due(other, None)
    assert await service.refresh(other) is not None
    assert count(fake) == 1


async def test_with_no_provider_for_it_nothing_is_due_and_nothing_raises(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    nobody = build(session_factory, settings, clock)
    assert not nobody.due(ref, None)
    assert await nobody.refresh(ref) is None
    assert nobody.refresh_soon(ref, None) is False
    await nobody.settle()

    # A provider is in use, but it has no symbol for this instrument.
    somebody = build(session_factory, settings, clock, fake)
    unknown = InstrumentRef(ref.instrument_id, "share", None, {SECOND: SYMBOL})
    assert not somebody.due(unknown, None)
    assert await somebody.refresh(unknown) is None
    assert somebody.refresh_soon(unknown, None) is False
    await somebody.settle()
    assert fake.calls == []


async def test_an_instrument_that_is_not_stored_has_nothing_kept_for_it(
    service: FundamentalsService, fake: Breakable
) -> None:
    unsaved = InstrumentRef(0, "share", None, {MAIN: SYMBOL})

    assert not service.due(unsaved, None)
    assert await service.refresh(unsaved) is None
    assert fake.calls == []


async def test_a_row_from_a_source_that_may_be_kept_a_day_is_not_served_after_it(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> None:
    short = named(SHORT, clock)
    tell(short)
    # Asked every two days: only the source's terms can end this row after one.
    service = build(
        session_factory,
        settings.model_copy(update={"fundamentals_refresh_hours": 48}),
        clock,
        short,
    )
    ref = stored_ref(session_factory, providers=(SHORT,))
    got = await service.refresh(ref)
    assert got is not None and got.source == SHORT

    clock.advance(hours=24)
    assert service.stored(ref.instrument_id) == got
    assert not service.due(ref, service.stored(ref.instrument_id))

    clock.advance(minutes=1)
    assert service.stored(ref.instrument_id) is None
    assert service.due(ref, service.stored(ref.instrument_id))
    assert await service.refresh(ref) != got
    assert count(short) == 2
    (row,) = rows(session_factory)
    assert row.fetched_at == clock.now()


async def test_a_row_that_may_be_kept_is_served_however_old_it_is(
    service: FundamentalsService, clock: ManualClock, fake: Breakable, ref: InstrumentRef
) -> None:
    got = await service.refresh(ref)
    fake.broken["get_fundamentals"] = ProviderUnavailable("made-up outage")
    clock.advance(days=30)

    assert service.stored(ref.instrument_id) == got
    assert await service.refresh(ref) == got


async def test_rows_whose_time_is_up_are_deleted_by_the_purge_and_by_any_write(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> None:
    main, short = named(MAIN, clock), named(SHORT, clock)
    for symbol in ("ZZZA", "ZZZB", "ZZZC"):
        tell(main, symbol)
        tell(short, symbol)
    service = build(session_factory, settings, clock, short, main)
    kept = stored_ref(session_factory, "ZZZA", providers=(MAIN,))
    one = stored_ref(session_factory, "ZZZB", providers=(SHORT,))
    two = stored_ref(session_factory, "ZZZC", providers=(SHORT,))
    for ref in (kept, one, two):
        await service.refresh(ref)
    assert await service.purge_expired() == 0

    clock.advance(hours=24, minutes=1)
    # Nobody opens a page: the purge alone clears the table of what may not be kept.
    assert [row.instrument_id for row in rows(session_factory)] == [
        kept.instrument_id,
        one.instrument_id,
        two.instrument_id,
    ]
    assert await service.refresh(one) is not None
    # Writing one row deleted the other one whose time was up; the row that may be kept stays.
    assert [row.instrument_id for row in rows(session_factory)] == [
        kept.instrument_id,
        one.instrument_id,
    ]

    clock.advance(hours=24, minutes=1)
    assert await service.purge_expired() == 1
    assert [row.instrument_id for row in rows(session_factory)] == [kept.instrument_id]
    assert await service.purge_expired() == 0


async def test_refresh_soon_starts_one_task_and_says_whether_it_did(
    service: FundamentalsService, clock: ManualClock, fake: Breakable, ref: InstrumentRef
) -> None:
    assert service.pending(ref.instrument_id) is False

    assert service.refresh_soon(ref, None) is True
    # Nothing was waited for: the source has not been asked yet.
    assert fake.calls == [] and service.pending(ref.instrument_id) is True
    assert service.refresh_soon(ref, None) is False
    await service.settle()

    assert service.pending(ref.instrument_id) is False
    got = service.stored(ref.instrument_id)
    assert got is not None and got.market_cap == CAP and count(fake) == 1
    assert service.refresh_soon(ref, got) is False
    await service.settle()
    assert count(fake) == 1

    clock.advance(hours=25)
    assert service.refresh_soon(ref, got) is True
    await service.settle()
    assert count(fake) == 2


async def test_refresh_soon_goes_by_what_it_is_handed_and_by_nothing_it_remembers(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    first = build(session_factory, settings, clock, fake)
    got = await first.refresh(ref)
    assert got is not None

    # A service that has read nothing itself, handed what a caller read: nothing starts.
    restarted = build(session_factory, settings, clock, fake)
    assert restarted.refresh_soon(ref, got) is False
    assert restarted.pending(ref.instrument_id) is False

    # Reading the table tells it nothing either: only what it is handed counts.
    assert first.stored(ref.instrument_id) == got
    assert first.refresh_soon(ref, None) is True
    # Handed nothing where something is stored, the task looks before it asks.
    await first.settle()
    assert count(fake) == 1


async def test_a_failure_in_the_background_is_remembered_and_goes_no_further(
    service: FundamentalsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.broken["get_fundamentals"] = ProviderUnavailable("made-up outage")

    assert service.refresh_soon(ref, None) is True
    await service.settle()
    assert service.pending(ref.instrument_id) is False

    # Page view after page view within the window: the source is left alone.
    for _ in range(3):
        assert service.refresh_soon(ref, service.stored(ref.instrument_id)) is False
    await service.settle()
    assert count(fake) == 1


async def test_a_mistake_in_the_background_is_logged_and_not_left_lying(
    service: FundamentalsService,
    fake: Breakable,
    ref: InstrumentRef,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake.broken["get_fundamentals"] = TypeError("madeupmadeup1234")  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING, logger="stocker.services.fundamentals"):
        assert service.refresh_soon(ref, None) is True
        await service.settle()

    (said,) = [r.getMessage() for r in caplog.records]
    assert "TypeError" in said and "madeupmadeup1234" not in said
    # Nor is it tried again at once.
    assert service.refresh_soon(ref, None) is False
    await service.settle()
    assert count(fake) == 1


async def test_an_answer_that_cannot_be_stored_is_not_asked_for_again_at_once(
    service: FundamentalsService,
    session_factory: sessionmaker[Session],
    engine: Engine,
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    with writes_fail(engine, "fundamentals"):
        with pytest.raises(OSError):
            await service.refresh(ref)
        # Page view after page view: the source has answered, and is left alone.
        assert service.refresh_soon(ref, service.stored(ref.instrument_id)) is False
        await service.settle()
        assert count(fake) == 1 and rows(session_factory) == []

    clock.advance(minutes=settings.history_recheck_minutes + 1)
    assert await service.refresh(ref) is not None
    assert count(fake) == 2


async def test_an_instrument_deleted_while_it_was_asked_about_stores_nothing(
    service: FundamentalsService,
    session_factory: sessionmaker[Session],
    fake: Breakable,
    ref: InstrumentRef,
) -> None:
    with session_factory.begin() as session:
        session.execute(delete(Instrument).where(Instrument.id == ref.instrument_id))

    assert await service.refresh(ref) is None
    assert rows(session_factory) == [] and count(fake) == 1


async def test_the_figures_go_with_their_instrument(
    service: FundamentalsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    await service.refresh(ref)
    with session_factory.begin() as session:
        session.execute(delete(Instrument).where(Instrument.id == ref.instrument_id))

    assert rows(session_factory) == [] and service.stored(ref.instrument_id) is None


def test_stored_never_asks_a_provider(
    service: FundamentalsService, fake: Breakable, ref: InstrumentRef
) -> None:
    assert service.stored(ref.instrument_id) is None
    assert service.stored(999) is None
    assert fake.calls == []


def test_the_service_remembers_nothing_of_what_it_read(service: FundamentalsService) -> None:
    assert not hasattr(service, "_seen")


async def test_settling_returns_when_a_fetch_has_just_finished(
    service: FundamentalsService, ref: InstrumentRef, monkeypatch: pytest.MonkeyPatch
) -> None:
    finished = asyncio.Event()
    real = service.refresh

    async def refresh(asked: InstrumentRef) -> Fundamentals | None:
        got = await real(asked)
        # Whoever waits for this is woken before the task's own end is seen to.
        finished.set()
        return got

    monkeypatch.setattr(service, "refresh", refresh)
    assert service.refresh_soon(ref, None) is True
    await finished.wait()
    # The fetch is over, and the service has not yet been told so.
    assert service.pending(ref.instrument_id) is True

    await service.settle()

    assert service.pending(ref.instrument_id) is False
