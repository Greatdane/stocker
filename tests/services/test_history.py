"""Stored price history: what is fetched, what is kept, and what is never mixed.

Every provider here is a ``FakeProvider`` under a made-up id, and every symbol and
price is made up.
"""

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import (
    MAIN,
    NOON,
    SECOND,
    SHORT,
    SYMBOL,
    Breakable,
    ManualClock,
    bar,
    day,
    named,
    series,
    spec,
    stored_ref,
    wired,
)

from stocker.config import Settings
from stocker.db.models import Instrument, PriceBar, PriceSeries
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import Bar, Interval
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Registry, load_registry
from stocker.providers.router import InstrumentRef
from stocker.services.history import DAILY_START, HistoryService, NotStorable

TODAY = NOON.date()


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    return named(MAIN, clock)


def service(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    *providers: FakeProvider,
) -> HistoryService:
    router, registry = wired(settings, clock, providers)
    return HistoryService(router, session_factory, registry, settings, clock)


@pytest.fixture
def history(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> HistoryService:
    return service(session_factory, settings, clock, fake)


@pytest.fixture
def ref(session_factory: sessionmaker[Session]) -> InstrumentRef:
    return stored_ref(session_factory)


def history_calls(provider: FakeProvider) -> list[tuple[object, ...]]:
    return [args for method, args in provider.calls if method == "get_history"]


def stored_bars(
    session_factory: sessionmaker[Session], instrument_id: int, interval: Interval = "1d"
) -> list[Bar]:
    with session_factory() as session:
        rows = session.scalars(
            select(PriceBar)
            .where(PriceBar.instrument_id == instrument_id, PriceBar.interval == interval)
            .order_by(PriceBar.ts)
        )
        return [
            Bar(
                ts=row.ts,
                open=row.open,
                high=row.high,
                low=row.low,
                close=row.close,
                volume=row.volume,
            )
            for row in rows
        ]


def all_rows(session_factory: sessionmaker[Session]) -> tuple[list[Any], list[Any]]:
    """Every stored bar and every stored series, as plain values."""
    with session_factory() as session:
        bars = session.execute(
            select(PriceBar.__table__).order_by(
                PriceBar.instrument_id, PriceBar.interval, PriceBar.ts
            )
        ).all()
        kept = session.execute(
            select(PriceSeries.__table__).order_by(PriceSeries.instrument_id, PriceSeries.interval)
        ).all()
        return list(bars), list(kept)


def stored_series(
    session_factory: sessionmaker[Session], instrument_id: int, interval: Interval = "1d"
) -> PriceSeries | None:
    with session_factory() as session:
        return session.get(PriceSeries, (instrument_id, interval))


@contextmanager
def writes_fail(engine: Engine, table: str) -> Iterator[None]:
    """While this lasts, an insert into ``table`` fails as a full disk would make it."""

    def refuse(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.startswith(f"INSERT INTO {table}"):
            raise OSError("made-up failure: the disk is full")

    event.listen(engine, "before_cursor_execute", refuse)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", refuse)


async def everything(history: HistoryService, ref: InstrumentRef, clock: ManualClock) -> list[Bar]:
    return await history.get(ref, "1d", DAILY_START, clock.now())


# --- the first fetch, and answering from the table --------------------------------------


async def test_first_get_fetches_stores_and_records_adjusted_through(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    bars = [bar(day(10), "74.2"), bar(day(11), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))

    assert await everything(history, ref, clock) == bars
    # Everything there is: daily bars are asked for from the start of 1970.
    assert history_calls(fake) == [(SYMBOL, "1d", DAILY_START, NOON)]
    assert stored_bars(session_factory, ref.instrument_id) == bars
    kept = stored_series(session_factory, ref.instrument_id)
    assert kept is not None
    assert (kept.adjusted_through, kept.provider, kept.fetched_at) == (TODAY, MAIN, NOON)
    assert history.adjusted_through(ref.instrument_id, "1d") == TODAY


async def test_what_is_stored_can_be_read_without_asking_anybody(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    def kept(first: int, last: int) -> list[Bar]:
        return history.stored_bars(ref.instrument_id, "1d", day(first), day(last))

    bars = [bar(day(9), "73.1"), bar(day(10), "74.2"), bar(day(11), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))

    # Nothing is stored yet, and nothing is fetched to change that.
    assert kept(9, 11) == []
    assert history_calls(fake) == []

    await everything(history, ref, clock)
    asked = len(history_calls(fake))
    # Both ends are included, oldest first.
    assert kept(10, 11) == bars[1:]
    assert kept(9, 9) == bars[:1]
    assert history.stored_bars(ref.instrument_id, "5m", day(9), day(11)) == []
    # However old what is stored has grown, reading it asks nobody.
    clock.advance(days=3)
    assert kept(9, 11) == bars
    assert len(history_calls(fake)) == asked


async def test_when_a_series_was_last_answered_is_known_until_a_restart(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    assert history.answered_at(ref.instrument_id, "1d") is None
    fake.set_history(SYMBOL, series([bar(day(11), "75.0")], adjusted_through=TODAY))

    await everything(history, ref, clock)

    assert history.answered_at(ref.instrument_id, "1d") == NOON
    assert history.answered_at(ref.instrument_id, "5m") is None
    # Asked again within the recheck time: nobody is, and the time stands.
    clock.advance(minutes=5)
    await everything(history, ref, clock)
    assert history.answered_at(ref.instrument_id, "1d") == NOON


async def test_nothing_stored_means_no_adjusted_through(
    history: HistoryService, ref: InstrumentRef
) -> None:
    assert history.adjusted_through(ref.instrument_id, "1d") is None


async def test_second_get_reads_the_table_without_a_request(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    bars = [bar(day(10), "74.2"), bar(day(11), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    await everything(history, ref, clock)

    # Later the same day, long after any minimum time between requests has passed.
    clock.advance(minutes=300)
    fake.set_history(SYMBOL, series([bar(day(10), "1"), bar(day(11), "2")], adjusted_through=TODAY))
    assert await everything(history, ref, clock) == bars
    assert len(history_calls(fake)) == 1


async def test_get_answers_only_the_bars_between_start_and_end(
    history: HistoryService, fake: Breakable, ref: InstrumentRef
) -> None:
    bars = [bar(day(n), f"7{n - 8}.5") for n in (9, 10, 11, 12)]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))

    # Both ends are part of the answer, and it comes oldest first.
    assert await history.get(ref, "1d", day(10), day(11)) == bars[1:3]
    assert await history.get(ref, "1d", day(13), day(14)) == []
    assert await history.get(ref, "1d", day(11), day(10)) == []


async def test_prices_and_volumes_come_back_exactly_as_they_were_given(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    exact = Bar(
        ts=day(11),
        open=Decimal("0.1002604"),
        high=Decimal("12345678.9"),
        low=Decimal("0.0000001234567"),
        close=Decimal("75.40"),
        volume=None,
    )
    huge = bar(day(12), "75.0", volume=9_000_000_000_000)
    fake.set_history(SYMBOL, series([exact, huge], adjusted_through=TODAY))

    answered = await everything(history, ref, clock)
    assert answered == [exact, huge]
    assert str(answered[0].close) == "75.40"
    assert answered[0].volume is None


async def test_refresh_says_how_many_bars_are_stored(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=TODAY)
    )
    assert await history.refresh(ref, "1d") == 2

    clock.advance(days=1)
    fake.set_history(
        SYMBOL,
        series(
            [bar(day(11), "74.2"), bar(day(12), "75.4"), bar(day(13), "76.0")],
            adjusted_through=TODAY,
        ),
    )
    assert await history.refresh(ref, "1d") == 3


async def test_storing_the_same_answer_twice_changes_nothing(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=TODAY)
    )
    await history.refresh(ref, "1d")
    before = all_rows(session_factory)

    assert await history.refresh(ref, "1d") == 2
    assert await history.refresh(ref, "1d") == 2
    assert all_rows(session_factory) == before


async def test_two_requests_at_once_fetch_once(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))

    first, second = await asyncio.gather(
        everything(history, ref, clock), everything(history, ref, clock)
    )
    assert first == second == bars
    assert len(history_calls(fake)) == 1


async def test_an_instrument_that_is_not_stored_has_no_stored_history(
    history: HistoryService, fake: Breakable
) -> None:
    unsaved = InstrumentRef(-1, "share", None, {MAIN: SYMBOL})
    fake.set_history(SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY))

    with pytest.raises(ValueError, match="not stored"):
        await history.get(unsaved, "1d", DAILY_START, NOON)
    with pytest.raises(ValueError, match="not stored"):
        await history.refresh(unsaved, "1d")
    assert fake.calls == []


# --- adding newer bars ------------------------------------------------------------------


async def test_newer_bars_are_appended_and_the_last_one_replaced(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    # Day 1: the 12th is not over, and its bar says 75.0 so far.
    fake.set_history(
        SYMBOL,
        series([bar(day(11), "74.2"), bar(day(12), "75.0", open_="74.6")], adjusted_through=TODAY),
    )
    await everything(history, ref, clock)

    # Day 2: the 12th closed at 75.4, and the 13th has begun.
    clock.advance(days=1)
    fake.set_history(
        SYMBOL,
        series(
            [
                bar(day(11), "74.2"),
                bar(day(12), "75.4", open_="74.6"),
                bar(day(13), "76.1"),
            ],
            adjusted_through=clock.now().date(),
        ),
    )
    answered = await everything(history, ref, clock)

    assert [(b.ts, b.close) for b in answered] == [
        (day(11), Decimal("74.2")),
        (day(12), Decimal("75.4")),
        (day(13), Decimal("76.1")),
    ]
    assert stored_bars(session_factory, ref.instrument_id) == answered
    # Only from the last stored bar on was asked for.
    assert history_calls(fake)[1:] == [(SYMBOL, "1d", day(12), clock.now())]
    # The older bars were not adjusted again, so the series says what it said.
    assert history.adjusted_through(ref.instrument_id, "1d") == TODAY


async def test_a_daily_series_is_brought_up_to_date_once_a_day(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)
    clock.advance(days=1)
    await everything(history, ref, clock)
    assert len(history_calls(fake)) == 2

    # The newest bar is yesterday's and today's fetch was made: nothing more is asked.
    clock.advance(minutes=600)
    await everything(history, ref, clock)
    assert len(history_calls(fake)) == 2


async def test_a_series_with_no_new_bar_to_be_had_is_not_asked_for_at_every_look(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    """Over a weekend the newest bar is days old however often it is asked for."""
    history = service(
        session_factory, settings.model_copy(update={"history_recheck_minutes": 45}), clock, fake
    )
    fake.set_history(
        SYMBOL, series([bar(day(9), "74.2"), bar(day(10), "75.0")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)
    assert len(history_calls(fake)) == 1

    clock.advance(minutes=44)
    await everything(history, ref, clock)
    assert len(history_calls(fake)) == 1

    clock.advance(minutes=1)
    await everything(history, ref, clock)
    assert history_calls(fake)[1:] == [(SYMBOL, "1d", day(10), clock.now())]


async def test_a_series_just_within_the_refetch_age_is_added_to(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)

    clock.advance(days=7)
    fake.set_history(
        SYMBOL,
        series(
            [bar(day(11), "74.2"), bar(day(12), "75.0"), bar(day(19), "77.0")],
            adjusted_through=clock.now().date(),
        ),
    )
    answered = await everything(history, ref, clock)
    assert [b.ts for b in answered] == [day(11), day(12), day(19)]
    assert history_calls(fake)[1:] == [(SYMBOL, "1d", day(12), clock.now())]
    assert history.adjusted_through(ref.instrument_id, "1d") == TODAY


# --- never two adjustment bases in one series -------------------------------------------


async def test_a_series_older_than_the_refetch_age_is_replaced_whole(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "75.0"), bar(day(12), "75.4")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)

    # Eight days on, a 2-for-1 split has happened: the provider's every price is halved.
    clock.advance(days=8)
    fake.set_history(
        SYMBOL,
        series(
            [bar(day(11), "37.5", open_="37.0"), bar(day(12), "37.7", open_="37.2")],
            adjusted_through=clock.now().date(),
        ),
    )
    bars = await everything(history, ref, clock)

    # No bar from the old basis survives.
    assert {b.close for b in bars} == {Decimal("37.5"), Decimal("37.7")}
    assert stored_bars(session_factory, ref.instrument_id) == bars
    assert history.adjusted_through(ref.instrument_id, "1d") == clock.now().date()
    assert history_calls(fake)[1:] == [(SYMBOL, "1d", DAILY_START, clock.now())]
    kept = stored_series(session_factory, ref.instrument_id)
    assert kept is not None and kept.fetched_at == clock.now()


async def test_a_split_met_while_adding_bars_replaces_the_series_whole(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    """The bar that is fetched again no longer opens where it did: the basis has changed."""
    fake.set_history(
        SYMBOL,
        series([bar(day(11), "75.0"), bar(day(12), "75.4", open_="75.0")], adjusted_through=TODAY),
    )
    await everything(history, ref, clock)

    # The next day, well within the refetch age, every price is halved.
    clock.advance(days=1)
    halved = [
        bar(day(11), "37.5", open_="37.0"),
        bar(day(12), "37.7", open_="37.5"),
        bar(day(13), "38.0"),
    ]
    fake.set_history(SYMBOL, series(halved, adjusted_through=clock.now().date()))
    bars = await everything(history, ref, clock)

    assert bars == halved
    assert stored_bars(session_factory, ref.instrument_id) == halved
    assert history.adjusted_through(ref.instrument_id, "1d") == clock.now().date()
    # The newer bars were asked for, did not fit, and everything was fetched instead.
    assert history_calls(fake)[1:] == [
        (SYMBOL, "1d", day(12), clock.now()),
        (SYMBOL, "1d", DAILY_START, clock.now()),
    ]


async def test_newer_bars_that_do_not_start_at_the_last_stored_one_replace_the_series(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    """The provider dropped the day that was stored last: the day becomes a gap."""
    fake.set_history(
        SYMBOL, series([bar(day(11), "75.0"), bar(day(12), "75.4")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)

    clock.advance(days=1)
    # The first bar that comes opens where the last stored one did, but is not that bar.
    without_the_12th = [bar(day(11), "75.0"), bar(day(13), "76.0", open_="74.4")]
    fake.set_history(SYMBOL, series(without_the_12th, adjusted_through=clock.now().date()))

    assert await everything(history, ref, clock) == without_the_12th
    assert stored_bars(session_factory, ref.instrument_id) == without_the_12th
    assert len(history_calls(fake)) == 3


async def test_newer_bars_from_another_provider_replace_the_series(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    clock: ManualClock,
) -> None:
    second = named(SECOND, clock)
    history = service(session_factory, settings, clock, fake, second)
    ref = stored_ref(session_factory, providers=(MAIN, SECOND))
    fake.set_history(
        SYMBOL, series([bar(day(11), "75.0"), bar(day(12), "75.4")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)

    # The next day the first provider is down, and the second has its own idea of the prices.
    clock.advance(days=1)
    fake.fail_all(ProviderUnavailable("made-up outage"))
    others = [bar(day(11), "75.1"), bar(day(12), "75.4"), bar(day(13), "76.0")]
    second.set_history(SYMBOL, series(others, adjusted_through=clock.now().date(), source=SECOND))

    assert await everything(history, ref, clock) == others
    kept = stored_series(session_factory, ref.instrument_id)
    assert kept is not None
    assert (kept.provider, kept.adjusted_through) == (SECOND, clock.now().date())
    assert history_calls(second) == [
        (SYMBOL, "1d", day(12), clock.now()),
        (SYMBOL, "1d", DAILY_START, clock.now()),
    ]


async def test_a_skipped_day_stays_a_gap(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    bars = [bar(day(10), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))

    assert await everything(history, ref, clock) == bars
    assert [b.ts for b in stored_bars(session_factory, ref.instrument_id)] == [day(10), day(12)]


async def test_a_moment_given_twice_is_stored_once(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    """A provider that breaks its word about order and repeats does not break the table."""
    fake.set_history(
        SYMBOL,
        series(
            [bar(day(12), "75.0"), bar(day(11), "74.2"), bar(day(12), "75.4")],
            adjusted_through=TODAY,
        ),
    )
    answered = await everything(history, ref, clock)
    assert [(b.ts, b.close) for b in answered] == [
        (day(11), Decimal("74.2")),
        (day(12), Decimal("75.4")),
    ]


# --- a write that fails -----------------------------------------------------------------


@pytest.mark.parametrize("table", ["price_bars", "price_series"])
async def test_a_failed_replacement_leaves_the_old_series_intact(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    engine: Engine,
    clock: ManualClock,
    table: str,
) -> None:
    old = [bar(day(11), "75.0"), bar(day(12), "75.4")]
    fake.set_history(SYMBOL, series(old, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    clock.advance(days=8)
    halved = [bar(day(11), "37.5"), bar(day(12), "37.7"), bar(day(19), "38.0")]
    fake.set_history(SYMBOL, series(halved, adjusted_through=clock.now().date()))
    # The old bars are deleted first; the failure comes after that.
    with writes_fail(engine, table), pytest.raises(OSError, match="made-up failure"):
        await history.refresh(ref, "1d")

    assert all_rows(session_factory) == before
    assert stored_bars(session_factory, ref.instrument_id) == old
    assert history.adjusted_through(ref.instrument_id, "1d") == TODAY

    # Once writing works again, so does the replacement.
    assert await history.refresh(ref, "1d") == 3
    assert stored_bars(session_factory, ref.instrument_id) == halved


async def test_a_failed_addition_leaves_the_old_series_intact(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    engine: Engine,
    clock: ManualClock,
) -> None:
    old = [bar(day(11), "74.2"), bar(day(12), "75.0", open_="74.6")]
    fake.set_history(SYMBOL, series(old, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    clock.advance(days=1)
    fake.set_history(
        SYMBOL,
        series(
            [bar(day(11), "74.2"), bar(day(12), "75.4", open_="74.6"), bar(day(13), "76.1")],
            adjusted_through=TODAY,
        ),
    )
    # The last stored bar is deleted first, to be replaced; the failure comes after that.
    with writes_fail(engine, "price_bars"), pytest.raises(OSError, match="made-up failure"):
        await history.refresh(ref, "1d")

    assert all_rows(session_factory) == before


# --- a provider that cannot answer ------------------------------------------------------


async def test_provider_down_serves_what_is_stored(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    fake.fail_all(ProviderUnavailable("made-up outage"))
    with caplog.at_level(logging.WARNING, logger="stocker.services.history"):
        for _ in range(3):
            clock.advance(days=1)
            assert await everything(history, ref, clock) == bars
    assert len(history_calls(fake)) == 4
    assert all_rows(session_factory) == before

    # Said once, however long the outage lasts, and with no word of what the error held.
    assert len(caplog.records) == 1
    line = caplog.records[0].getMessage()
    assert "ProviderUnavailable" in line and "made-up outage" not in line

    # After an answer, a new outage is news again.
    fake.fail_all(None)
    clock.advance(days=1)
    await everything(history, ref, clock)
    fake.fail_all(ProviderUnavailable("made-up outage"))
    clock.advance(days=1)
    with caplog.at_level(logging.WARNING, logger="stocker.services.history"):
        await everything(history, ref, clock)
    assert len(caplog.records) == 2


async def test_a_refused_request_serves_what_is_stored_and_marks_nothing(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    clock.advance(days=9)
    fake.fail_all(RateLimited("made-up refusal"))
    assert await everything(history, ref, clock) == bars
    assert await everything(history, ref, clock) == bars
    assert all_rows(session_factory) == before


@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailable("made-up outage"),
        RateLimited("made-up refusal"),
        SymbolNotSupported("made-up refusal of the symbol"),
    ],
)
async def test_provider_down_with_nothing_stored_raises(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
    error: ProviderError,
) -> None:
    fake.set_history(SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY))
    fake.fail_all(error)

    with pytest.raises(type(error)):
        await everything(history, ref, clock)
    # Nothing says "this instrument has no history": there is simply nothing stored yet.
    assert all_rows(session_factory) == ([], [])

    # So the next look asks again, and gets what there is.
    fake.fail_all(None)
    clock.advance(days=1)
    assert [b.ts for b in await everything(history, ref, clock)] == [day(11)]


async def test_no_provider_holding_the_instrument_raises_and_stores_nothing(
    history: HistoryService,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    ref = stored_ref(session_factory, providers=("made_up_absent",))
    with pytest.raises(SymbolNotSupported):
        await everything(history, ref, clock)
    assert all_rows(session_factory) == ([], [])


# --- what may not be kept, and what is no answer ----------------------------------------


async def test_data_that_may_not_be_kept_is_refused(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> None:
    short = named(SHORT, clock)
    history = service(session_factory, settings, clock, short)
    ref = stored_ref(session_factory, providers=(SHORT,))
    short.set_history(SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY, source=SHORT))

    with pytest.raises(NotStorable):
        await history.get(ref, "1d", DAILY_START, NOON)
    with pytest.raises(NotStorable):
        await history.refresh(ref, "1d")
    assert all_rows(session_factory) == ([], [])


async def test_data_from_a_source_nobody_knows_is_refused(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY, source="made_up_unknown")
    )
    with pytest.raises(NotStorable):
        await history.refresh(ref, "1d")
    assert all_rows(session_factory) == ([], [])


async def test_data_that_may_not_be_kept_is_not_added_to_what_is_stored(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    clock: ManualClock,
) -> None:
    short = named(SHORT, clock)
    history = service(session_factory, settings, clock, fake, short)
    ref = stored_ref(session_factory, providers=(MAIN, SHORT))
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=TODAY)
    )
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    clock.advance(days=1)
    fake.fail_all(ProviderUnavailable("made-up outage"))
    short.set_history(
        SYMBOL,
        series([bar(day(12), "75.0"), bar(day(13), "76.0")], adjusted_through=TODAY, source=SHORT),
    )
    with pytest.raises(NotStorable):
        await history.refresh(ref, "1d")
    assert all_rows(session_factory) == before


async def test_an_answer_that_may_not_be_kept_serves_what_is_stored(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    short = named(SHORT, clock)
    history = service(session_factory, settings, clock, fake, short)
    ref = stored_ref(session_factory, providers=(MAIN, SHORT))
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)

    fake.fail_all(ProviderUnavailable("made-up outage"))
    short.set_history(
        SYMBOL,
        series([bar(day(12), "75.0"), bar(day(13), "76.0")], adjusted_through=TODAY, source=SHORT),
    )
    with caplog.at_level(logging.WARNING, logger="stocker.services.history"):
        for _ in range(2):
            clock.advance(days=1)
            assert await everything(history, ref, clock) == bars
    assert len(history_calls(short)) == 2
    assert all_rows(session_factory) == before
    assert len(caplog.records) == 1
    assert "NotStorable" in caplog.records[0].getMessage()


async def test_an_empty_answer_does_not_erase_stored_bars(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    await everything(history, ref, clock)
    before = all_rows(session_factory)
    fake.set_history(SYMBOL, series([], adjusted_through=TODAY))

    # While newer bars are asked for.
    clock.advance(days=1)
    assert await history.refresh(ref, "1d") == 2
    assert await everything(history, ref, clock) == bars
    # And when the whole series is asked for again.
    clock.advance(days=8)
    assert await history.refresh(ref, "1d") == 2
    assert await everything(history, ref, clock) == bars
    assert all_rows(session_factory) == before
    assert history_calls(fake)[-1] == (SYMBOL, "1d", DAILY_START, clock.now())


async def test_an_empty_answer_with_nothing_stored_stores_nothing(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    fake.set_history(SYMBOL, series([], adjusted_through=TODAY))

    assert await everything(history, ref, clock) == []
    assert await history.refresh(ref, "1d") == 0
    assert all_rows(session_factory) == ([], [])
    assert history.adjusted_through(ref.instrument_id, "1d") is None

    assert len(history_calls(fake)) == 2


# --- nothing stored, and nothing to be had by asking again at once ------------------------


def nothing_to_be_had(outcome: str, clock: ManualClock) -> tuple[Breakable, type[Exception] | None]:
    """A provider of which a first fetch comes to ``outcome``, and what ``get`` then raises."""
    if outcome == "no bars":
        provider = named(MAIN, clock)
        provider.set_history(SYMBOL, series([], adjusted_through=TODAY))
        return provider, None
    if outcome == "unknown symbol":
        return named(MAIN, clock), SymbolNotSupported
    provider = named(SHORT, clock)
    provider.set_history(
        SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY, source=SHORT)
    )
    return provider, NotStorable


async def look(history: HistoryService, ref: InstrumentRef, raised: type[Exception] | None) -> None:
    if raised is None:
        assert await history.get(ref, "1d", DAILY_START, NOON + timedelta(days=9)) == []
    else:
        with pytest.raises(raised):
            await history.get(ref, "1d", DAILY_START, NOON + timedelta(days=9))


@pytest.mark.parametrize("outcome", ["no bars", "unknown symbol", "may not be kept"])
async def test_a_first_fetch_that_came_to_nothing_is_not_made_again_at_every_look(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    outcome: str,
) -> None:
    provider, raised = nothing_to_be_had(outcome, clock)
    settings = settings.model_copy(update={"history_recheck_minutes": 45})
    history = service(session_factory, settings, clock, provider)
    ref = stored_ref(session_factory, providers=(provider.id,))

    await look(history, ref, raised)
    assert len(history_calls(provider)) == 1
    # Within the time the settings give, the same comes again and nobody is asked.
    clock.advance(minutes=44)
    await look(history, ref, raised)
    await look(history, ref, raised)
    assert len(history_calls(provider)) == 1

    # Once that time has passed it is asked again.
    clock.advance(minutes=1)
    await look(history, ref, raised)
    assert len(history_calls(provider)) == 2

    # It was kept in memory only: after a restart it is asked again at once.
    restarted = service(session_factory, settings, clock, provider)
    await look(restarted, ref, raised)
    assert len(history_calls(provider)) == 3
    assert all_rows(session_factory) == ([], [])


async def test_what_came_to_nothing_at_one_interval_says_nothing_of_another(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(SYMBOL, series([], adjusted_through=TODAY))
    assert await everything(history, ref, clock) == []

    bars = [bar(NOON, "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY, interval="5m"))
    assert await history.get(ref, "5m", DAILY_START, NOON) == bars


async def test_what_came_to_nothing_is_forgotten_once_there_are_bars(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(SYMBOL, series([], adjusted_through=TODAY))
    assert await everything(history, ref, clock) == []

    # Asked for outright, and this time there is an answer.
    bars = [bar(day(11), "74.2"), bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    assert await history.refresh(ref, "1d") == 2
    assert await everything(history, ref, clock) == bars


async def test_a_discard_forgets_that_a_fetch_came_to_nothing(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(SYMBOL, series([], adjusted_through=TODAY))
    assert await everything(history, ref, clock) == []

    await history.discard(ref.instrument_id)
    bars = [bar(day(12), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY))
    assert await everything(history, ref, clock) == bars


async def test_an_outage_with_nothing_stored_is_asked_about_again_at_the_next_look(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(SYMBOL, series([bar(day(12), "75.0")], adjusted_through=TODAY))
    fake.fail_all(ProviderUnavailable("made-up outage"))
    for _ in range(3):
        with pytest.raises(ProviderUnavailable):
            await everything(history, ref, clock)
    assert len(history_calls(fake)) == 3

    fake.fail_all(None)
    assert len(await everything(history, ref, clock)) == 1


async def test_a_refusal_with_nothing_stored_is_paced_by_the_limiter_alone(
    history: HistoryService, fake: Breakable, ref: InstrumentRef, clock: ManualClock
) -> None:
    fake.set_history(SYMBOL, series([bar(day(12), "75.0")], adjusted_through=TODAY))
    fake.fail_all(RateLimited("made-up refusal"))
    with pytest.raises(RateLimited):
        await everything(history, ref, clock)
    # While the provider is left alone the request is held back, and nobody is asked.
    with pytest.raises(RateLimited):
        await everything(history, ref, clock)
    assert len(history_calls(fake)) == 1

    # The limiter lets it through again long before the recheck time has passed.
    fake.fail_all(None)
    clock.advance(minutes=2)
    assert len(await everything(history, ref, clock)) == 1
    assert len(history_calls(fake)) == 2


# --- bars within the day ----------------------------------------------------------------


def minutes_before_noon(minutes: float) -> datetime:
    return NOON - timedelta(minutes=minutes)


async def test_intraday_bars_are_fetched_for_the_days_the_settings_say(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    history = service(
        session_factory, settings.model_copy(update={"history_intraday_days": 4}), clock, fake
    )
    bars = [bar(minutes_before_noon(10), "74.2"), bar(minutes_before_noon(5), "75.0")]
    fake.set_history(SYMBOL, series(bars, adjusted_through=TODAY, interval="5m"))

    assert await history.get(ref, "5m", DAILY_START, NOON) == bars
    assert history_calls(fake) == [(SYMBOL, "5m", NOON - timedelta(days=4), NOON)]
    assert stored_bars(session_factory, ref.instrument_id, "5m") == bars
    # Each interval is a series of its own.
    assert stored_bars(session_factory, ref.instrument_id, "1d") == []
    assert history.adjusted_through(ref.instrument_id, "5m") == TODAY
    assert history.adjusted_through(ref.instrument_id, "1d") is None


async def test_intraday_bars_are_brought_up_to_date_when_the_newest_is_too_old(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    history = service(
        session_factory, settings.model_copy(update={"history_recheck_minutes": 20}), clock, fake
    )
    first = [bar(minutes_before_noon(5), "74.2"), bar(NOON, "75.0", open_="74.2")]
    fake.set_history(SYMBOL, series(first, adjusted_through=TODAY, interval="5m"))
    await history.get(ref, "5m", DAILY_START, NOON)

    clock.advance(minutes=20)
    await history.get(ref, "5m", DAILY_START, clock.now())
    assert len(history_calls(fake)) == 1

    clock.advance(minutes=1)
    newer = [*first[:1], bar(NOON, "75.3", open_="74.2"), bar(NOON + timedelta(minutes=20), "76")]
    fake.set_history(SYMBOL, series(newer, adjusted_through=TODAY, interval="5m"))
    assert await history.get(ref, "5m", DAILY_START, clock.now()) == newer
    assert history_calls(fake)[1:] == [(SYMBOL, "5m", NOON, clock.now())]


async def test_intraday_bars_older_than_the_settings_keep_are_dropped_as_newer_ones_arrive(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    history = service(
        session_factory, settings.model_copy(update={"history_intraday_days": 3}), clock, fake
    )
    old = bar(NOON - timedelta(days=2, hours=1), "73.0")
    last = bar(NOON, "75.0")
    fake.set_history(SYMBOL, series([old, last], adjusted_through=TODAY, interval="30m"))
    assert await history.refresh(ref, "30m") == 2

    clock.advance(days=1)
    new = bar(clock.now(), "76.0")
    fake.set_history(SYMBOL, series([old, last, new], adjusted_through=TODAY, interval="30m"))
    assert await history.refresh(ref, "30m") == 2
    assert stored_bars(session_factory, ref.instrument_id, "30m") == [last, new]


async def test_daily_bars_are_kept_however_old(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    history = service(
        session_factory, settings.model_copy(update={"history_intraday_days": 1}), clock, fake
    )
    ancient = bar(datetime(1999, 1, 4, tzinfo=NOON.tzinfo), "3.5")
    fake.set_history(SYMBOL, series([ancient, bar(day(12), "75.0")], adjusted_through=TODAY))
    await history.refresh(ref, "1d")
    clock.advance(days=1)
    assert await history.refresh(ref, "1d") == 2


# --- discarding -------------------------------------------------------------------------


async def test_discard_forgets_every_series_of_the_instrument_and_no_other(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    other = stored_ref(session_factory, symbol="ZZZU")
    for symbol in (SYMBOL, "ZZZU"):
        fake.set_history(
            symbol, series([bar(day(12), "75.0")], adjusted_through=TODAY, symbol=symbol)
        )
        fake.set_history(
            symbol,
            series([bar(NOON, "75.0")], adjusted_through=TODAY, interval="5m", symbol=symbol),
        )
    for one in (ref, other):
        await history.refresh(one, "1d")
        await history.refresh(one, "5m")

    await history.discard(ref.instrument_id)

    bars, kept = all_rows(session_factory)
    assert {row.instrument_id for row in bars} == {other.instrument_id}
    assert {(row.instrument_id, row.interval) for row in kept} == {
        (other.instrument_id, "1d"),
        (other.instrument_id, "5m"),
    }
    assert history.adjusted_through(ref.instrument_id, "1d") is None

    # The next look fetches everything again, at once.
    asked = len(history_calls(fake))
    await everything(history, ref, clock)
    assert history_calls(fake)[asked:] == [(SYMBOL, "1d", DAILY_START, NOON)]

    # Discarding what is not there is not an error.
    await history.discard(ref.instrument_id)
    await history.discard(987_654)


async def test_bars_go_when_their_instrument_goes(
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_history(SYMBOL, series([bar(day(12), "75.0")], adjusted_through=TODAY))
    await history.refresh(ref, "1d")
    with session_factory.begin() as session:
        session.delete(session.get_one(Instrument, ref.instrument_id))
    assert all_rows(session_factory) == ([], [])


async def test_coingecko_bars_are_never_stored(
    session_factory: sessionmaker[Session],
    settings: Settings,
    fake: Breakable,
    clock: ManualClock,
    ref: InstrumentRef,
) -> None:
    # With the real registry: CoinGecko's own spec is what says its data may not be kept.
    registry = Registry([*load_registry().all(), spec(fake)])
    assert not {"history_daily", "history_intraday"} & registry.get("coingecko").capabilities
    router, _ = wired(settings, clock, [fake])
    history = HistoryService(router, session_factory, registry, settings, clock)
    # However bars of CoinGecko's came to be answered, they are refused.
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2")], adjusted_through=TODAY, source="coingecko")
    )
    with pytest.raises(NotStorable):
        await history.refresh(ref, "1d")
    with pytest.raises(NotStorable):
        await history.get(ref, "1d", DAILY_START, NOON)
    assert all_rows(session_factory) == ([], [])
