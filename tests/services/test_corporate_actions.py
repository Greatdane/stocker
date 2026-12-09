"""Stored splits and dividends: what a sync adds, and what it never touches.

Every provider here is a ``FakeProvider`` under a made-up id, and every symbol, split
and dividend is made up.
"""

import asyncio
import logging
import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import (
    MAIN,
    NOON,
    SECOND,
    SYMBOL,
    Breakable,
    ManualClock,
    bar,
    day,
    named,
    series,
    stored_ref,
    wired,
)

from stocker.config import Settings
from stocker.db.models import (
    CorporateAction,
    CorporateActionStatus,
    Instrument,
    PriceBar,
    PriceSeries,
)
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import Dividend, Split
from stocker.providers.router import InstrumentRef
from stocker.services import corporate_actions
from stocker.services.corporate_actions import (
    SAME_SPLIT_DAYS,
    CorporateActionsService,
    SyncResult,
    applying_splits,
    split_on,
    unannounced_splits,
)
from stocker.services.history import HistoryService

SPLIT = Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source=MAIN)
DIVIDEND = Dividend(ex_date=date(2026, 3, 5), amount=Decimal("0.24"), currency="EUR", source=MAIN)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    return named(MAIN, clock)


@pytest.fixture
def history(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> HistoryService:
    router, registry = wired(settings, clock, [fake])
    return HistoryService(router, session_factory, registry, settings, clock)


@pytest.fixture
def actions(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
) -> CorporateActionsService:
    router, _registry = wired(settings, clock, [fake])
    return CorporateActionsService(router, session_factory, history, clock)


@pytest.fixture
def ref(session_factory: sessionmaker[Session]) -> InstrumentRef:
    return stored_ref(session_factory)


def rows(session_factory: sessionmaker[Session]) -> list[Any]:
    """Every stored action, as plain values."""
    with session_factory() as session:
        return list(
            session.execute(
                select(CorporateAction.__table__).order_by(
                    CorporateAction.instrument_id, CorporateAction.type, CorporateAction.ex_date
                )
            ).all()
        )


def test_the_splits_of_a_day_are_one_number_and_none_is_none() -> None:
    day = date(2026, 3, 4)

    def of(ex_date: date, ratio_from: int, ratio_to: int) -> Split:
        return Split(ex_date=ex_date, ratio_from=ratio_from, ratio_to=ratio_to, source="fake")

    assert split_on([], day) is None
    assert split_on([of(date(2026, 3, 3), 1, 2)], day) is None
    assert split_on([of(date(2026, 3, 3), 1, 2), of(day, 1, 3)], day) == Fraction(1, 3)
    # Ten for one, a consolidation; and two on one day are multiplied.
    assert split_on([of(day, 10, 1)], day) == Fraction(10)
    assert split_on([of(day, 1, 3), of(day, 1, 2)], day) == Fraction(1, 6)


def add_split(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    status: CorporateActionStatus,
    *,
    ex_date: date = SPLIT.ex_date,
    ratio_from: int = 1,
    ratio_to: int = 3,
    source: str = MAIN,
) -> None:
    with session_factory.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=ex_date,
                ratio_from=ratio_from,
                ratio_to=ratio_to,
                source=source,
                status=status,
                detected_at=NOON,
            )
        )


def add_dividend(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    status: CorporateActionStatus,
    amount: str,
) -> None:
    with session_factory.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="dividend",
                ex_date=DIVIDEND.ex_date,
                amount=Decimal(amount),
                currency="EUR",
                source=MAIN,
                status=status,
                detected_at=NOON,
            )
        )


async def store_history(history: HistoryService, fake: Breakable, ref: InstrumentRef) -> None:
    symbol = ref.symbols[MAIN]
    fake.set_history(
        symbol,
        series(
            [bar(day(11), "74.2"), bar(day(12), "75.0")],
            adjusted_through=NOON.date(),
            symbol=symbol,
        ),
    )
    assert await history.refresh(ref, "1d") == 2


def history_rows(session_factory: sessionmaker[Session], instrument_id: int) -> tuple[int, int]:
    """How many bars and how many series are stored for the instrument."""
    with session_factory() as session:
        bars = session.scalars(select(PriceBar).where(PriceBar.instrument_id == instrument_id))
        kept = session.scalars(
            select(PriceSeries).where(PriceSeries.instrument_id == instrument_id)
        )
        return len(bars.all()), len(kept.all())


# --- what a sync adds -------------------------------------------------------------------


async def test_sync_stores_new_actions_once(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])

    assert await actions.sync(ref) == SyncResult(new_splits=(SPLIT,), new_dividends=1)
    stored = rows(session_factory)
    clock.advance(days=1)
    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    # The second sync wrote nothing: not a row more, and not a value changed.
    assert rows(session_factory) == stored

    dividend, split = stored
    assert (split.type, split.ex_date, split.ratio_from, split.ratio_to) == (
        "split",
        SPLIT.ex_date,
        1,
        3,
    )
    # A split is its two ratios and nothing else.
    assert (split.amount, split.currency) == (None, None)
    assert (split.source, split.status, split.detected_at) == (MAIN, "applied", NOON)
    assert (dividend.type, dividend.ex_date, dividend.amount, dividend.currency) == (
        "dividend",
        DIVIDEND.ex_date,
        Decimal("0.24"),
        "EUR",
    )
    assert (dividend.ratio_from, dividend.ratio_to) == (None, None)
    assert (dividend.source, dividend.status, dividend.detected_at) == (MAIN, "applied", NOON)

    assert actions.splits(ref.instrument_id) == [SPLIT]
    assert actions.dividends(ref.instrument_id) == [DIVIDEND]
    # Everything the provider has is asked for, each time.
    assert [call for call in fake.calls if call[0] == "get_splits"] == [
        ("get_splits", (SYMBOL, None))
    ] * 2


async def test_only_the_actions_that_are_new_are_added(
    actions: CorporateActionsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    await actions.sync(ref)

    later_split = Split(ex_date=date(2026, 3, 10), ratio_from=10, ratio_to=1, source=MAIN)
    later_dividend = Dividend(
        ex_date=date(2026, 3, 11), amount=Decimal("0.31"), currency="EUR", source=MAIN
    )
    # Given newest first: what is stored comes back oldest first all the same.
    fake.set_splits(SYMBOL, [later_split, SPLIT])
    fake.set_dividends(SYMBOL, [later_dividend, DIVIDEND])

    assert await actions.sync(ref) == SyncResult(new_splits=(later_split,), new_dividends=1)
    assert actions.splits(ref.instrument_id) == [SPLIT, later_split]
    assert actions.dividends(ref.instrument_id) == [DIVIDEND, later_dividend]


async def test_an_action_the_provider_no_longer_reports_is_kept(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    await actions.sync(ref)
    stored = rows(session_factory)

    fake.set_splits(SYMBOL, [])
    fake.set_dividends(SYMBOL, [])
    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    assert rows(session_factory) == stored


async def test_actions_of_one_instrument_are_not_those_of_another(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    other = stored_ref(session_factory, symbol="ZZZU")
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_splits("ZZZU", [SPLIT])
    await actions.sync(ref)

    # The same day and ratio, but another instrument: new for that one.
    assert (await actions.sync(other)).new_splits == (SPLIT,)
    assert actions.splits(other.instrument_id) == [SPLIT]
    assert actions.dividends(other.instrument_id) == []


async def test_a_split_and_a_dividend_on_one_day_are_both_stored(
    actions: CorporateActionsService, fake: Breakable, ref: InstrumentRef
) -> None:
    same_day = DIVIDEND.model_copy(update={"ex_date": SPLIT.ex_date})
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [same_day])
    assert await actions.sync(ref) == SyncResult(new_splits=(SPLIT,), new_dividends=1)


async def test_an_action_given_twice_is_stored_once(
    actions: CorporateActionsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.set_splits(SYMBOL, [SPLIT, SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND, DIVIDEND])
    assert await actions.sync(ref) == SyncResult(new_splits=(SPLIT,), new_dividends=1)


async def test_a_split_that_is_no_ratio_is_left_out_and_said(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    caplog: pytest.LogCaptureFixture,
) -> None:
    nonsense = Split(ex_date=date(2026, 3, 10), ratio_from=0, ratio_to=2, source=MAIN)
    fake.set_splits(SYMBOL, [nonsense, SPLIT])
    fake.set_dividends(SYMBOL, [])
    with caplog.at_level(logging.WARNING, logger="stocker.services.corporate_actions"):
        assert await actions.sync(ref) == SyncResult(new_splits=(SPLIT,), new_dividends=0)
    assert len(caplog.records) == 1
    assert actions.splits(ref.instrument_id) == [SPLIT]


async def test_an_instrument_that_is_not_stored_has_no_stored_actions(
    actions: CorporateActionsService, fake: Breakable
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    with pytest.raises(ValueError, match="not stored"):
        await actions.sync(InstrumentRef(0, "share", None, {MAIN: SYMBOL}))
    assert fake.calls == []


# --- a new split and the stored history --------------------------------------------------


async def test_a_new_split_discards_stored_history(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    other = stored_ref(session_factory, symbol="ZZZU")
    await store_history(history, fake, ref)
    await store_history(history, fake, other)
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])

    await actions.sync(ref)

    assert history_rows(session_factory, ref.instrument_id) == (0, 0)
    assert history.adjusted_through(ref.instrument_id, "1d") is None
    # Nobody else's history is touched.
    assert history_rows(session_factory, other.instrument_id) == (2, 1)


async def test_a_sync_that_finds_no_new_split_keeps_stored_history(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)
    await store_history(history, fake, ref)

    # The same split again, and a dividend that is new: neither changes a price.
    fake.set_dividends(SYMBOL, [DIVIDEND])
    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=1)
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)


async def test_history_that_could_not_be_discarded_leaves_the_split_new(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Were the split stored first, no later sync would know the old bars had to go."""
    await store_history(history, fake, ref)
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])

    async def failing(_instrument_id: int) -> None:
        raise OSError("made-up failure: the disk is full")

    with monkeypatch.context() as patched:
        patched.setattr(history, "discard", failing)
        with pytest.raises(OSError, match="made-up failure"):
            await actions.sync(ref)
    assert rows(session_factory) == []
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)

    assert (await actions.sync(ref)).new_splits == (SPLIT,)
    assert history_rows(session_factory, ref.instrument_id) == (0, 0)


# --- what the user decided is never touched ----------------------------------------------


async def test_an_ignored_split_is_not_resurrected_or_changed(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
) -> None:
    add_split(session_factory, ref.instrument_id, "ignored")
    stored = rows(session_factory)
    await store_history(history, fake, ref)
    # The provider reports it still, and by now with another ratio.
    fake.set_splits(SYMBOL, [SPLIT.model_copy(update={"ratio_to": 4})])
    fake.set_dividends(SYMBOL, [])

    clock.advance(days=1)
    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)

    assert rows(session_factory) == stored
    assert stored[0].status == "ignored"
    # It does not apply, so it is not among the splits, and no history was thrown away for it.
    assert actions.splits(ref.instrument_id) == []
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)


async def test_a_split_entered_by_hand_is_kept_as_entered(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    add_split(session_factory, ref.instrument_id, "manual", ratio_to=2, source="made_up_user")
    stored = rows(session_factory)
    await store_history(history, fake, ref)
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])

    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    assert rows(session_factory) == stored
    assert actions.splits(ref.instrument_id) == [
        Split(ex_date=SPLIT.ex_date, ratio_from=1, ratio_to=2, source="made_up_user")
    ]
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)


async def test_a_stored_split_the_provider_now_reports_differently_is_left_and_said(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Holdings and alerts were scaled by the stored ratio: it is not changed under them."""
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)
    stored = rows(session_factory)
    await store_history(history, fake, ref)

    fake.set_splits(SYMBOL, [SPLIT.model_copy(update={"ratio_to": 4})])
    with caplog.at_level(logging.WARNING, logger="stocker.services.corporate_actions"):
        assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
        assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)

    assert rows(session_factory) == stored
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)
    # Said once, not at every sync from now on.
    assert len(caplog.records) == 1


@pytest.mark.parametrize("status", ["ignored", "manual"])
async def test_a_dividend_the_user_decided_about_is_not_changed(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    status: CorporateActionStatus,
) -> None:
    add_dividend(session_factory, ref.instrument_id, status, "0.30")
    stored = rows(session_factory)
    fake.set_splits(SYMBOL, [])
    fake.set_dividends(SYMBOL, [DIVIDEND])

    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    assert rows(session_factory) == stored
    listed = actions.dividends(ref.instrument_id)
    assert [d.amount for d in listed] == ([] if status == "ignored" else [Decimal("0.30")])


async def test_a_dividend_its_own_provider_corrects_is_corrected_and_said(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """On the day of a split a provider may be a fetch late in taking it into account."""
    fake.set_splits(SYMBOL, [])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    await actions.sync(ref)

    clock.advance(days=1)
    corrected = DIVIDEND.model_copy(update={"amount": Decimal("0.08")})
    fake.set_dividends(SYMBOL, [corrected])
    with caplog.at_level(logging.INFO, logger="stocker.services.corporate_actions"):
        # Corrected, not new.
        assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)

    assert actions.dividends(ref.instrument_id) == [corrected]
    (row,) = rows(session_factory)
    # Still the one row, found when it was first found.
    assert (row.amount, row.source, row.status, row.detected_at) == (
        Decimal("0.08"),
        MAIN,
        "applied",
        NOON,
    )
    (record,) = caplog.records
    line = record.getMessage()
    assert record.levelno == logging.INFO
    assert str(ref.instrument_id) in line and str(DIVIDEND.ex_date) in line and MAIN in line
    assert "0.08" not in line and "0.24" not in line

    # The same answer again: nothing is written and nothing is said.
    caplog.clear()
    stored = rows(session_factory)
    with caplog.at_level(logging.INFO, logger="stocker.services.corporate_actions"):
        assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    assert rows(session_factory) == stored
    assert caplog.records == []


async def test_a_dividend_in_another_currency_from_its_own_provider_is_corrected(
    actions: CorporateActionsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.set_splits(SYMBOL, [])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    await actions.sync(ref)

    corrected = DIVIDEND.model_copy(update={"currency": "CHF"})
    fake.set_dividends(SYMBOL, [corrected])
    await actions.sync(ref)
    assert actions.dividends(ref.instrument_id) == [corrected]


async def test_another_providers_idea_of_a_dividend_changes_nothing(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    caplog: pytest.LogCaptureFixture,
) -> None:
    second = named(SECOND, clock)
    router, _registry = wired(settings, clock, [fake, second])
    actions = CorporateActionsService(router, session_factory, history, clock)
    ref = stored_ref(session_factory, providers=(MAIN, SECOND))
    fake.set_splits(SYMBOL, [])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    await actions.sync(ref)
    stored = rows(session_factory)

    # The first provider is down, and the second rounds and counts in its own way.
    fake.broken["get_dividends"] = ProviderUnavailable("made-up outage")
    second.set_dividends(
        SYMBOL,
        [Dividend(ex_date=DIVIDEND.ex_date, amount=Decimal("0.08"), currency="CHF", source=SECOND)],
    )
    with caplog.at_level(logging.INFO, logger="stocker.services.corporate_actions"):
        assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=0)
    assert rows(session_factory) == stored
    assert actions.dividends(ref.instrument_id) == [DIVIDEND]
    assert caplog.records == []


# --- a split is not stored before its day --------------------------------------------------

# The day after the clock's noon of 12 March 2026.
TOMORROW = Split(ex_date=date(2026, 3, 13), ratio_from=1, ratio_to=3, source=MAIN)


def split_dates(session_factory: sessionmaker[Session]) -> list[tuple[date, str, str]]:
    """Each stored split as its ex-date, its source and its status, oldest first."""
    with session_factory() as session:
        return [
            (row.ex_date, row.source, row.status)
            for row in session.scalars(
                select(CorporateAction)
                .where(CorporateAction.type == "split")
                .order_by(CorporateAction.ex_date)
            )
        ]


async def test_a_split_that_has_not_happened_yet_is_not_stored_until_its_day(
    actions: CorporateActionsService,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT, TOMORROW])
    fake.set_dividends(SYMBOL, [])
    discards: list[int] = []
    discard = history.discard

    async def counting(instrument_id: int) -> None:
        discards.append(instrument_id)
        await discard(instrument_id)

    monkeypatch.setattr(history, "discard", counting)

    assert (await actions.sync(ref)).new_splits == (SPLIT,)
    assert actions.splits(ref.instrument_id) == [SPLIT]
    # Asked again the same day: it is not new yet, and no history is discarded for it.
    assert (await actions.sync(ref)).new_splits == ()
    assert len(discards) == 1

    clock.advance(days=1)
    assert (await actions.sync(ref)).new_splits == (TOMORROW,)
    assert actions.splits(ref.instrument_id) == [SPLIT, TOMORROW]
    assert len(discards) == 2
    assert (await actions.sync(ref)).new_splits == ()


async def test_the_day_of_a_split_is_the_day_at_its_exchange(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
) -> None:
    router, _registry = wired(settings, clock, [fake])
    actions = CorporateActionsService(
        router, session_factory, history, clock, exchanges=load_exchange_table(settings.data_dir)
    )
    with session_factory.begin() as session:
        session.get_one(Instrument, ref.instrument_id).mic = "XNYS"
    new_york = InstrumentRef(ref.instrument_id, ref.kind, "XNYS", ref.symbols)
    fake.set_splits(SYMBOL, [TOMORROW])
    fake.set_dividends(SYMBOL, [])

    # 03:00 UTC on the 13th is still the 12th in New York.
    clock.moment = datetime(2026, 3, 13, 3, 0, tzinfo=UTC)
    assert (await actions.sync(new_york)).new_splits == ()
    assert rows(session_factory) == []

    # Half past midnight in New York.
    clock.moment = datetime(2026, 3, 13, 4, 30, tzinfo=UTC)
    assert (await actions.sync(new_york)).new_splits == (TOMORROW,)


# --- one split under two dates -------------------------------------------------------------

A_DAY_LATER = Split(
    ex_date=SPLIT.ex_date + timedelta(days=1), ratio_from=1, ratio_to=3, source=MAIN
)


@pytest.mark.parametrize("status", ["applied", "ignored", "manual"])
async def test_a_split_its_source_moves_by_a_day_is_stored_once(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    status: CorporateActionStatus,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)
    with session_factory.begin() as session:
        # What the user made of it since: left alone, ignored, or restored.
        session.scalars(select(CorporateAction)).one().status = status

    # The source has thought again about the date.
    fake.set_splits(SYMBOL, [A_DAY_LATER])
    assert (await actions.sync(ref)).new_splits == ()
    assert split_dates(session_factory) == [(SPLIT.ex_date, MAIN, status)]


async def test_a_split_another_source_dates_a_day_later_is_stored_once(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
) -> None:
    second = named(SECOND, clock)
    router, _registry = wired(settings, clock, [fake, second])
    actions = CorporateActionsService(router, session_factory, history, clock)
    ref = stored_ref(session_factory, providers=(MAIN, SECOND))
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)

    # The first source is down, and the second gives the split another date.
    fake.broken["get_splits"] = ProviderUnavailable("made-up outage")
    second.set_splits(
        SYMBOL, [Split(ex_date=A_DAY_LATER.ex_date, ratio_from=1, ratio_to=3, source=SECOND)]
    )
    assert (await actions.sync(ref)).new_splits == ()
    assert split_dates(session_factory) == [(SPLIT.ex_date, MAIN, "applied")]


async def test_two_splits_of_one_ratio_more_than_a_week_apart_are_both_stored(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)
    later = Split(
        ex_date=SPLIT.ex_date + timedelta(days=SAME_SPLIT_DAYS + 1),
        ratio_from=1,
        ratio_to=3,
        source=MAIN,
    )
    # Another ratio is another split, however close.
    other = Split(ex_date=A_DAY_LATER.ex_date, ratio_from=1, ratio_to=2, source=MAIN)
    fake.set_splits(SYMBOL, [SPLIT, other, later])
    assert (await actions.sync(ref)).new_splits == (other, later)
    assert len(split_dates(session_factory)) == 3


async def test_one_answer_that_lists_a_split_under_two_dates_stores_it_once(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    two_days_later = Split(
        ex_date=SPLIT.ex_date + timedelta(days=2), ratio_from=1, ratio_to=3, source=MAIN
    )
    fake.set_splits(SYMBOL, [two_days_later, SPLIT])
    fake.set_dividends(SYMBOL, [])
    # The earlier of the two is the one kept.
    assert (await actions.sync(ref)).new_splits == (SPLIT,)
    assert split_dates(session_factory) == [(SPLIT.ex_date, MAIN, "applied")]
    assert (await actions.sync(ref)).new_splits == ()


async def test_a_split_the_user_corrected_is_still_the_one_its_source_means(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    await actions.sync(ref)
    with session_factory.begin() as session:
        # As `stocker split correct` leaves it: the user's ratio, the source's name.
        row = session.scalars(select(CorporateAction)).one()
        row.ratio_to, row.status = 2, "manual"

    # The source still says 3 for 1, and now a day later: no ratio of its own to match.
    fake.set_splits(SYMBOL, [A_DAY_LATER])
    assert (await actions.sync(ref)).new_splits == ()
    assert actions.splits(ref.instrument_id) == [
        Split(ex_date=SPLIT.ex_date, ratio_from=1, ratio_to=2, source=MAIN)
    ]
    assert len(split_dates(session_factory)) == 1


# --- a split that has not begun does not apply ---------------------------------------------


def test_a_stored_split_applies_from_its_ex_date_on(
    session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    """A row an older version stored before its day: it counts for nothing until then."""
    add_split(session_factory, ref.instrument_id, "applied")
    add_split(session_factory, ref.instrument_id, "applied", ex_date=TOMORROW.ex_date)
    with session_factory() as session:
        today = NOON.date()
        assert applying_splits(session, ref.instrument_id, today) == [SPLIT]
        assert applying_splits(session, ref.instrument_id, TOMORROW.ex_date) == [SPLIT, TOMORROW]
        assert applying_splits(session, ref.instrument_id, SPLIT.ex_date) == [SPLIT]
        assert applying_splits(session, ref.instrument_id, date(2022, 8, 24)) == []


def test_the_splits_still_to_announce_are_those_that_apply_today_and_were_never_looked_at(
    session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    earlier, ignored, looked_at = date(2020, 8, 31), date(2021, 5, 3), date(2014, 6, 9)
    add_split(session_factory, ref.instrument_id, "applied")
    add_split(session_factory, ref.instrument_id, "manual", ex_date=earlier, ratio_to=4)
    add_split(session_factory, ref.instrument_id, "ignored", ex_date=ignored)
    add_split(session_factory, ref.instrument_id, "applied", ex_date=looked_at, ratio_to=7)
    add_split(session_factory, ref.instrument_id, "applied", ex_date=TOMORROW.ex_date)
    # A dividend has no notice: its row is never among them.
    add_dividend(session_factory, ref.instrument_id, "applied", "0.24")
    with session_factory.begin() as session:
        row = session.scalars(
            select(CorporateAction).where(CorporateAction.ex_date == looked_at)
        ).one()
        row.announced_at = NOON

    def waiting(today: date) -> list[tuple[str, date]]:
        with session_factory() as session:
            found = unannounced_splits(session, ref.instrument_id, today)
            return [(row.type, row.ex_date) for row in found]

    # Oldest first; not the ignored one, the one looked at, or the one of tomorrow.
    assert waiting(NOON.date()) == [("split", earlier), ("split", SPLIT.ex_date)]
    assert waiting(TOMORROW.ex_date)[-1] == ("split", TOMORROW.ex_date)
    assert waiting(date(2020, 8, 30)) == []
    other = stored_ref(session_factory, "ZZZU")
    with session_factory() as session:
        assert unannounced_splits(session, other.instrument_id, NOON.date()) == []


async def test_a_sync_stores_a_split_as_not_yet_announced(
    actions: CorporateActionsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    await actions.sync(ref)
    with session_factory() as session:
        (found,) = unannounced_splits(session, ref.instrument_id, NOON.date())
        assert (found.ex_date, found.announced_at) == (SPLIT.ex_date, None)


def test_the_splits_of_the_service_are_those_that_have_begun_at_the_exchange(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
) -> None:
    router, _registry = wired(settings, clock, [fake])
    actions = CorporateActionsService(
        router, session_factory, history, clock, exchanges=load_exchange_table(settings.data_dir)
    )
    with session_factory.begin() as session:
        session.get_one(Instrument, ref.instrument_id).mic = "XNYS"
    add_split(session_factory, ref.instrument_id, "applied", ex_date=TOMORROW.ex_date)

    # 03:00 UTC on the 13th is still the 12th in New York.
    clock.moment = datetime(2026, 3, 13, 3, 0, tzinfo=UTC)
    assert actions.splits(ref.instrument_id) == []
    clock.moment = datetime(2026, 3, 13, 4, 30, tzinfo=UTC)
    assert actions.splits(ref.instrument_id) == [TOMORROW]


# --- two syncs at once ---------------------------------------------------------------------


async def test_two_syncs_at_once_store_a_split_once(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [])
    stored_when_asked: list[int] = []
    get_splits = fake.get_splits

    async def counting(symbol: str, since: date | None = None) -> list[Split]:
        stored_when_asked.append(len(rows(session_factory)))
        return await get_splits(symbol, since)

    monkeypatch.setattr(fake, "get_splits", counting)

    first, second = await asyncio.gather(actions.sync(ref), actions.sync(ref))

    assert first == SyncResult(new_splits=(SPLIT,), new_dividends=0)
    assert second == SyncResult(new_splits=(), new_dividends=0)
    assert len(rows(session_factory)) == 1
    # The second did not so much as ask until the first had stored what it found.
    assert stored_when_asked == [0, 1]


def test_a_second_process_storing_a_split_finds_the_one_the_first_stored(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two processes, a running stocker and ``stocker sync`` beside it, share no lock but
    the database's. The first holds it from before it reads until it has stored, so the
    second reads only what the first left, and stores nothing a second time."""
    router, _registry = wired(settings, clock, [fake])
    services = {
        name: CorporateActionsService(router, session_factory, history, clock)
        for name in ("first", "second")
    }
    read = corporate_actions._stored
    first_has_read, second_has_read = threading.Event(), threading.Event()

    def stored(session: Session, instrument_id: int) -> Any:
        found = read(session, instrument_id)
        if threading.current_thread().name == "first":
            first_has_read.set()
            # Time for the second to read too, were nothing to stop it.
            second_has_read.wait(timeout=0.5)
        else:
            second_has_read.set()
        return found

    monkeypatch.setattr(corporate_actions, "_stored", stored)
    outcome: dict[str, Any] = {}

    def store(name: str) -> None:
        try:
            outcome[name] = services[name]._store(ref.instrument_id, [SPLIT], [DIVIDEND], NOON)
        except Exception as error:
            outcome[name] = type(error).__name__

    threads = [threading.Thread(target=store, args=(name,), name=name) for name in services]
    threads[0].start()
    assert first_has_read.wait(timeout=5)
    threads[1].start()
    for thread in threads:
        thread.join(timeout=10)

    assert outcome == {"first": ((SPLIT,), 1), "second": ((), 0)}
    assert len(rows(session_factory)) == 2


async def test_syncs_of_two_instruments_do_not_wait_for_each_other(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = stored_ref(session_factory, symbol="ZZZU")
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_splits("ZZZU", [SPLIT])
    stored_when_asked: list[int] = []
    get_splits = fake.get_splits

    async def counting(symbol: str, since: date | None = None) -> list[Split]:
        stored_when_asked.append(len(rows(session_factory)))
        return await get_splits(symbol, since)

    monkeypatch.setattr(fake, "get_splits", counting)

    first, second = await asyncio.gather(actions.sync(ref), actions.sync(other))
    assert first.new_splits == second.new_splits == (SPLIT,)
    # Both had asked before either had stored anything.
    assert stored_when_asked == [0, 0]


# --- a provider that cannot answer -------------------------------------------------------


async def test_splits_survive_a_dividend_outage(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    outage = ProviderUnavailable("made-up outage")
    fake.broken["get_dividends"] = outage

    with caplog.at_level(logging.WARNING, logger="stocker.services.corporate_actions"):
        result = await actions.sync(ref)
    assert (result.new_splits, result.new_dividends) == ((SPLIT,), 0)
    # The caller can tell "no dividends" from "could not ask".
    assert result.splits_error is None
    assert result.dividends_error is outage
    assert actions.splits(ref.instrument_id) == [SPLIT]
    assert actions.dividends(ref.instrument_id) == []
    assert "ProviderUnavailable" in caplog.text and "made-up outage" not in caplog.text

    # When the provider answers again, the dividend is still new.
    del fake.broken["get_dividends"]
    assert await actions.sync(ref) == SyncResult(new_splits=(), new_dividends=1)


async def test_dividends_survive_a_split_outage(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    await store_history(history, fake, ref)
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    outage = ProviderUnavailable("made-up outage")
    fake.broken["get_splits"] = outage

    result = await actions.sync(ref)
    assert (result.new_splits, result.new_dividends) == ((), 1)
    assert result.splits_error is outage
    assert result.dividends_error is None
    assert actions.dividends(ref.instrument_id) == [DIVIDEND]
    # Not knowing the splits is no reason to throw the history away.
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)


@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailable("made-up outage"),
        RateLimited("made-up refusal"),
        SymbolNotSupported("made-up refusal of the symbol"),
    ],
)
async def test_when_neither_can_be_had_the_first_error_is_raised(
    actions: CorporateActionsService,
    history: HistoryService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
    error: ProviderError,
) -> None:
    await store_history(history, fake, ref)
    add_split(session_factory, ref.instrument_id, "applied")
    stored = rows(session_factory)
    fake.broken["get_splits"] = error
    fake.broken["get_dividends"] = ProviderUnavailable("made-up second outage")

    with pytest.raises(type(error)) as raised:
        await actions.sync(ref)
    assert raised.value is error
    # Nothing is written, and nothing is taken to mean "it has no splits".
    assert rows(session_factory) == stored
    assert history_rows(session_factory, ref.instrument_id) == (2, 1)
    assert actions.splits(ref.instrument_id) == [SPLIT]


async def test_an_instrument_no_provider_holds_raises_and_stores_nothing(
    actions: CorporateActionsService, session_factory: sessionmaker[Session]
) -> None:
    ref = stored_ref(session_factory, providers=("made_up_absent",))
    with pytest.raises(SymbolNotSupported):
        await actions.sync(ref)
    assert rows(session_factory) == []


async def test_a_refusal_of_the_one_keeps_the_other_from_being_asked(
    actions: CorporateActionsService,
    fake: Breakable,
    ref: InstrumentRef,
    session_factory: sessionmaker[Session],
) -> None:
    """A provider that refuses is left alone at once, so neither answer is to be had."""
    fake.set_splits(SYMBOL, [SPLIT])
    fake.set_dividends(SYMBOL, [DIVIDEND])
    refusal = RateLimited("made-up refusal")
    fake.broken["get_splits"] = refusal

    with pytest.raises(RateLimited) as raised:
        await actions.sync(ref)
    assert raised.value is refusal
    assert [method for method, _ in fake.calls] == ["get_splits"]
    assert rows(session_factory) == []
