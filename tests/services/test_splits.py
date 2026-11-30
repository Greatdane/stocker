"""Splits: what one does to alert targets, to stored history and to holdings.

The provider is a ``FakeProvider`` under a made-up id. Every symbol, price and split
is made up, but for the dates and ratios of the two old splits of the golden cases,
which are public facts.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

import money_data
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import (
    MAIN,
    NOON,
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
    Alert,
    CorporateAction,
    Instrument,
    NotificationLog,
    NotifierKind,
    PriceBar,
    PriceSeries,
)
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    DeliveryError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import Quote, Split
from stocker.providers.base import Notifier
from stocker.providers.fake import FakeNotifier
from stocker.providers.router import InstrumentRef
from stocker.secrets import seal
from stocker.services import splits as splits_module
from stocker.services.alert_dispatch import IN_APP_CHANNEL, Channel
from stocker.services.corporate_actions import CorporateActionsService
from stocker.services.dividends import DividendService
from stocker.services.fx import FxService
from stocker.services.history import HistoryService
from stocker.services.holdings import HoldingsService
from stocker.services.outbox import Sent, deliver_due_once
from stocker.services.portfolios import find_portfolio
from stocker.services.quotes import QuoteService
from stocker.services.splits import (
    ALERT_PLACES,
    MANUAL,
    SPLIT_CAUSE,
    SPLIT_GUARD_MOVE,
    SPLIT_NOTICE_DAYS,
    SPLITTABLE,
    NearbySplit,
    SplitError,
    SplitGuard,
    SplitsService,
    SplitSync,
    rescale_alerts,
    stored_splits,
)

D = Decimal
NEW_YORK = ZoneInfo("America/New_York")
SPLIT = Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source=MAIN)
OLD_SPLITS = [
    Split(ex_date=date(2014, 6, 9), ratio_from=1, ratio_to=7, source=MAIN),
    Split(ex_date=date(2020, 8, 31), ratio_from=1, ratio_to=4, source=MAIN),
]
# The clock's day.
TODAY = NOON.date()
# Before SPLIT.
TYPED = datetime(2022, 8, 1, 12, 0, tzinfo=UTC)
# Ten days before the clock's noon of 12 March 2026.
A_MANUAL_DAY = date(2026, 3, 2)


def add_alert(
    session: Session,
    instrument_id: int,
    threshold: str,
    created: datetime = TYPED,
    status: Literal["active", "paused", "fired"] = "active",
) -> Alert:
    ensure_local_user(session)
    alert = Alert(
        user_id=1,
        instrument_id=instrument_id,
        direction="rises_to",
        threshold=D(threshold),
        original_threshold=D(threshold),
        status=status,
        created_at=created,
    )
    session.add(alert)
    session.flush()
    return alert


def stored_alert(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    threshold: str,
    created: datetime = TYPED,
) -> int:
    with session_factory.begin() as session:
        return add_alert(session, instrument_id, threshold, created).id


def target(
    session_factory: sessionmaker[Session], alert_id: int
) -> tuple[Decimal, Decimal, date | None]:
    """The alert's target now, the one typed, and the split it is adjusted through."""
    with session_factory() as session:
        alert = session.get_one(Alert, alert_id)
        return alert.threshold, alert.original_threshold, alert.split_adjusted_through


def store_split(
    session_factory: sessionmaker[Session], instrument_id: int, split: Split = SPLIT
) -> None:
    """The split's row and nothing else, as if the app had stopped before the rest."""
    with session_factory.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=split.ex_date,
                ratio_from=split.ratio_from,
                ratio_to=split.ratio_to,
                source=split.source,
                status="applied",
                detected_at=NOON,
            )
        )


def split_rows(
    session_factory: sessionmaker[Session], instrument_id: int
) -> list[tuple[date, int | None, int | None, str, str]]:
    with session_factory() as session:
        return [
            (row.ex_date, row.ratio_from, row.ratio_to, row.source, row.status)
            for row in session.scalars(
                select(CorporateAction)
                .where(
                    CorporateAction.instrument_id == instrument_id,
                    CorporateAction.type == "split",
                )
                .order_by(CorporateAction.ex_date)
            )
        ]


def history_rows(session_factory: sessionmaker[Session]) -> tuple[int, int]:
    """How many bars and how many series are stored."""
    with session_factory() as session:
        return (
            len(session.scalars(select(PriceBar)).all()),
            len(session.scalars(select(PriceSeries)).all()),
        )


async def store_history(history: HistoryService, fake: Breakable, ref: InstrumentRef) -> None:
    fake.set_history(
        SYMBOL, series([bar(day(11), "74.2"), bar(day(12), "75.0")], adjusted_through=NOON.date())
    )
    assert await history.refresh(ref, "1d") == 2


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    provider = named(MAIN, clock)
    # Known to the provider, with no split and no dividend, until a test says otherwise.
    provider.set_splits(SYMBOL, [])
    return provider


@pytest.fixture
def history(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> HistoryService:
    router, registry = wired(settings, clock, [fake])
    return HistoryService(router, session_factory, registry, settings, clock)


def build_service(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
) -> SplitsService:
    """A service of its own on the database, as a process that has just started has."""
    router, _registry = wired(settings, clock, [fake])
    actions = CorporateActionsService(router, session_factory, history, clock)
    return SplitsService(
        session_factory,
        actions,
        history,
        load_exchange_table(settings.data_dir),
        settings,
        clock,
    )


@pytest.fixture
def phone() -> FakeNotifier:
    return FakeNotifier(channel="phone")


SendDue = Callable[..., Awaitable[Sent]]


@pytest.fixture
def send_due(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> SendDue:
    """Sends what is waiting now through the notifiers it is given, each by its
    channel's name: a sync sends nothing itself."""

    async def send(*notifiers: Notifier) -> Sent:
        named = {notifier.channel: notifier for notifier in notifiers}
        return await deliver_due_once(
            session_factory, settings, clock, resolve=lambda due: named.get(due.channel)
        )

    return send


@pytest.fixture
def splits(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    phone: FakeNotifier,
) -> SplitsService:
    # The one place a notice is to be sent beside the app, until a test saves another.
    save_notifier(session_factory, settings, phone.channel, "ntfy://made-up-topic-name")
    return build_service(session_factory, settings, clock, fake, history)


@pytest.fixture
def holdings(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
) -> HoldingsService:
    router, registry = wired(settings, clock, [fake])
    quotes = QuoteService(router, session_factory, registry, settings, clock)
    fx = FxService(router, session_factory, settings, clock)
    actions = CorporateActionsService(router, session_factory, history, clock)
    dividends = DividendService(session_factory, actions, history, fx, clock)
    return HoldingsService(session_factory, quotes, fx, dividends, clock)


@pytest.fixture
def ref(session_factory: sessionmaker[Session]) -> InstrumentRef:
    return stored_ref(session_factory)


@pytest.fixture
def instrument(session: Session) -> Instrument:
    """A stored share, for the tests that need no service."""
    return money_data.instrument(session)


# --- rescaling alert targets --------------------------------------------------------------


def test_a_three_for_one_split_turns_900_into_300_and_keeps_the_original(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900")
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold, alert.split_adjusted_through) == (
        D("300"),
        D("900"),
        date(2022, 8, 25),
    )


def test_rescaling_twice_changes_nothing_the_second_time(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900")
    rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY)
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 0
    assert alert.threshold == D("300")
    # Nor after it was written and read back.
    session.flush()
    session.expire_all()
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 0
    assert (alert.threshold, alert.original_threshold) == (D("300"), D("900"))


def test_the_first_sync_of_an_old_stock_rescales_nothing_typed_since(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "300", datetime(2026, 11, 10, 9, 0, tzinfo=UTC))
    assert rescale_alerts(session, instrument.id, OLD_SPLITS, UTC, TODAY) == 0
    assert (alert.threshold, alert.split_adjusted_through) == (D("300"), None)


def test_only_the_splits_after_the_alert_was_typed_count(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "300", datetime(2026, 11, 10, 9, 0, tzinfo=UTC))
    recent = Split(ex_date=date(2026, 11, 16), ratio_from=1, ratio_to=2, source=MAIN)
    assert rescale_alerts(session, instrument.id, [*OLD_SPLITS, recent], UTC, recent.ex_date) == 1
    assert (alert.threshold, alert.original_threshold, alert.split_adjusted_through) == (
        D("150"),
        D("300"),
        date(2026, 11, 16),
    )


def test_an_alert_typed_on_the_ex_date_is_not_scaled(
    session: Session, instrument: Instrument
) -> None:
    # Typed against the new prices.
    alert = add_alert(session, instrument.id, "900", datetime(2022, 8, 25, 0, 0, tzinfo=UTC))
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 0
    assert (alert.threshold, alert.split_adjusted_through) == (D("900"), None)


def test_the_alerts_day_is_the_day_at_its_exchange(
    session: Session, instrument: Instrument
) -> None:
    split = Split(ex_date=date(2026, 11, 16), ratio_from=1, ratio_to=2, source=MAIN)
    # Half past midnight UTC on the 16th is still the 15th in New York.
    typed = datetime(2026, 11, 16, 0, 30, tzinfo=UTC)
    there = add_alert(session, instrument.id, "300", typed)
    assert rescale_alerts(session, instrument.id, [split], NEW_YORK, split.ex_date) == 1
    assert there.threshold == D("150")

    other = money_data.instrument(session, ticker="ZZZP")
    here = add_alert(session, other.id, "300", typed)
    assert rescale_alerts(session, other.id, [split], UTC, split.ex_date) == 0
    assert here.threshold == D("300")


def test_a_consolidation_multiplies(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument.id, "0.50")
    one_for_ten = Split(ex_date=date(2022, 8, 25), ratio_from=10, ratio_to=1, source=MAIN)
    assert rescale_alerts(session, instrument.id, [one_for_ten], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold) == (D("5"), D("0.50"))


def test_a_target_that_does_not_divide_evenly_is_kept_to_six_places(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "100")
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert alert.threshold == D("33.333333")
    assert D("0.000001") == ALERT_PLACES


def test_a_target_is_stored_without_zeros_it_was_not_typed_with(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900")
    rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY)
    assert str(alert.threshold) == "300"


def test_paused_and_fired_alerts_are_rescaled_too(session: Session, instrument: Instrument) -> None:
    alerts = [
        add_alert(session, instrument.id, "900", status=status)
        for status in ("active", "paused", "fired")
    ]
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 3
    assert [alert.threshold for alert in alerts] == [D("300")] * 3
    assert [alert.status for alert in alerts] == ["active", "paused", "fired"]


def test_a_later_split_scales_from_where_the_last_one_left_off(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900")
    later = Split(ex_date=date(2024, 6, 10), ratio_from=1, ratio_to=2, source=MAIN)
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert rescale_alerts(session, instrument.id, [SPLIT, later], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold, alert.split_adjusted_through) == (
        D("150"),
        D("900"),
        date(2024, 6, 10),
    )
    assert rescale_alerts(session, instrument.id, [SPLIT, later], UTC, TODAY) == 0


def test_two_splits_at_once_scale_by_both(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument.id, "900")
    later = Split(ex_date=date(2024, 6, 10), ratio_from=1, ratio_to=2, source=MAIN)
    assert rescale_alerts(session, instrument.id, [later, SPLIT], UTC, TODAY) == 1
    assert (alert.threshold, alert.split_adjusted_through) == (D("150"), date(2024, 6, 10))


def test_another_instruments_alerts_are_left_alone(
    session: Session, instrument: Instrument
) -> None:
    other = money_data.instrument(session, ticker="ZZZP")
    alert = add_alert(session, other.id, "900")
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 0
    assert alert.threshold == D("900")


def test_a_target_is_always_worked_out_from_the_one_typed(
    session: Session, instrument: Instrument
) -> None:
    # No command leaves an alert so, but whatever the target is, it is not what is scaled.
    alert = add_alert(session, instrument.id, "900")
    alert.threshold = D("123")
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold) == (D("300"), D("900"))


def test_a_split_that_no_longer_applies_no_longer_counts(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900")
    later = Split(ex_date=date(2024, 6, 10), ratio_from=1, ratio_to=2, source=MAIN)
    rescale_alerts(session, instrument.id, [SPLIT, later], UTC, TODAY)
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert (alert.threshold, alert.split_adjusted_through) == (D("300"), SPLIT.ex_date)
    assert rescale_alerts(session, instrument.id, [], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold, alert.split_adjusted_through) == (
        D("900"),
        D("900"),
        None,
    )
    assert rescale_alerts(session, instrument.id, [], UTC, TODAY) == 0


def test_a_split_behind_the_one_already_worked_in_is_not_missed(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900", datetime(2020, 3, 2, 12, 0, tzinfo=UTC))
    later = Split(ex_date=date(2024, 6, 10), ratio_from=1, ratio_to=2, source=MAIN)
    assert rescale_alerts(session, instrument.id, [later], UTC, TODAY) == 1
    assert rescale_alerts(session, instrument.id, [SPLIT, later], UTC, TODAY) == 1
    assert (alert.threshold, alert.split_adjusted_through) == (D("150"), date(2024, 6, 10))


def test_a_target_is_never_rounded_to_nothing(session: Session, instrument: Instrument) -> None:
    # 0.001 after 10,000 for 1 is 0.0000001: a target of zero would be met by any price.
    alert = add_alert(session, instrument.id, "0.001")
    huge = Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=10_000, source=MAIN)
    assert rescale_alerts(session, instrument.id, [huge], UTC, TODAY) == 1
    assert (alert.threshold, alert.original_threshold) == (D("0.000001"), D("0.001"))
    assert rescale_alerts(session, instrument.id, [huge], UTC, TODAY) == 0
    # Half a millionth rounds to nothing as well, and is kept above it too.
    other = add_alert(session, instrument.id, "0.005")
    rescale_alerts(session, instrument.id, [huge], UTC, TODAY)
    assert other.threshold == D("0.000001")


def test_a_split_that_has_not_begun_moves_no_target(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument.id, "900", LAST_MONTH)
    tomorrow = Split(ex_date=TODAY + timedelta(days=1), ratio_from=1, ratio_to=3, source=MAIN)
    assert rescale_alerts(session, instrument.id, [tomorrow], UTC, TODAY) == 0
    assert (alert.threshold, alert.split_adjusted_through) == (D("900"), None)
    assert rescale_alerts(session, instrument.id, [tomorrow], UTC, tomorrow.ex_date) == 1
    assert (alert.threshold, alert.split_adjusted_through) == (D("300"), tomorrow.ex_date)


def test_a_split_moves_only_a_price_that_was_typed(
    session: Session, instrument: Instrument
) -> None:
    price = add_alert(session, instrument.id, "900")
    day = add_alert(session, instrument.id, "5")
    day.kind, day.direction = "pct_day", "moves"
    cost = add_alert(session, instrument.id, "60")
    cost.kind, cost.follow_pct = "pct_cost", D(20)
    session.flush()
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert (price.threshold, price.split_adjusted_through) == (D("300"), SPLIT.ex_date)
    # 5 percent is not a price to divide by three, and the cost is followed elsewhere.
    for alert, as_it_was in ((day, D("5")), (cost, D("60"))):
        assert (alert.threshold, alert.original_threshold) == (as_it_was, as_it_was)
        assert alert.split_adjusted_through is None


def test_the_day_that_counts_is_the_day_the_target_was_typed_not_the_day_the_alert_was_made(
    session: Session, instrument: Instrument
) -> None:
    # Made before the split, its target typed again after it: against the new prices.
    edited = add_alert(session, instrument.id, "120")
    edited.target_typed_at = datetime(2022, 8, 26, 12, 0, tzinfo=UTC)
    # One stored without the day its target was typed takes the day it was made.
    as_made = add_alert(session, instrument.id, "900")
    assert as_made.target_typed_at == TYPED
    session.flush()
    assert rescale_alerts(session, instrument.id, [SPLIT], UTC, TODAY) == 1
    assert (edited.threshold, edited.split_adjusted_through) == (D("120"), None)
    assert (as_made.threshold, as_made.split_adjusted_through) == (D("300"), SPLIT.ex_date)


# --- a sync --------------------------------------------------------------------------------


async def test_sync_stores_the_split_rescales_and_discards_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    await store_history(history, fake, ref)
    fake.set_splits(SYMBOL, [SPLIT])

    synced = await splits.sync(ref)

    assert synced.result.new_splits == (SPLIT,)
    assert (synced.alerts_rescaled, synced.history_discarded) == (1, True)
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)
    assert history_rows(session_factory) == (0, 0)
    assert splits.synced_at(ref.instrument_id) == clock.now()


async def test_a_sync_is_not_one_until_the_targets_are_scaled_and_the_split_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The split guard goes by ``synced_at``: were it set while the targets are still
    # on the old share basis, a check running beside the sync would judge on them.
    stored_alert(session_factory, ref.instrument_id, "900")
    fake.set_splits(SYMBOL, [SPLIT])
    seen: dict[str, datetime | None] = {}
    rescale, write_notices = splits._rescale, splits._write_notices

    def rescaling(instrument_id: int) -> int:
        seen["rescale"] = splits.synced_at(instrument_id)
        return rescale(instrument_id)

    def announcing(instrument_id: int) -> int:
        seen["announce"] = splits.synced_at(instrument_id)
        return write_notices(instrument_id)

    monkeypatch.setattr(splits, "_rescale", rescaling)
    monkeypatch.setattr(splits, "_write_notices", announcing)

    await splits.sync(ref)

    assert seen == {"rescale": None, "announce": None}
    assert splits.synced_at(ref.instrument_id) == clock.now()


async def test_a_sync_whose_targets_could_not_be_scaled_is_not_a_sync(
    splits: SplitsService,
    fake: Breakable,
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])

    def failing(instrument_id: int) -> int:
        raise RuntimeError("the database is locked")

    monkeypatch.setattr(splits, "_rescale", failing)

    with pytest.raises(RuntimeError):
        await splits.sync(ref)

    # The guard asks again before any alert fires.
    assert splits.synced_at(ref.instrument_id) is None


async def test_a_second_sync_rescales_nothing_and_discards_nothing(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    fake.set_splits(SYMBOL, [SPLIT])
    await splits.sync(ref)
    await store_history(history, fake, ref)

    synced = await splits.sync(ref)

    assert synced.result.new_splits == ()
    assert (synced.alerts_rescaled, synced.history_discarded) == (0, False)
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)
    # The split is years old: what is stored is on the right basis, and stays.
    assert history_rows(session_factory) == (2, 1)


async def test_the_first_sync_of_an_old_stock_leaves_a_new_alert_as_typed(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    # Typed last week, at today's prices.
    alert_id = stored_alert(session_factory, ref.instrument_id, "300", NOON - timedelta(days=7))
    fake.set_splits(SYMBOL, OLD_SPLITS)

    synced = await splits.sync(ref)

    assert len(synced.result.new_splits) == 2 and synced.alerts_rescaled == 0
    assert target(session_factory, alert_id) == (D("300"), D("300"), None)


async def test_a_split_stored_without_its_rescale_is_caught_up_by_the_next_sync(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    store_split(session_factory, ref.instrument_id)
    # The provider reports the same split, so nothing is new to the sync.
    fake.set_splits(SYMBOL, [SPLIT])

    synced = await splits.sync(ref)

    assert synced.result.new_splits == ()
    assert synced.alerts_rescaled == 1
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)
    assert (await splits.sync(ref)).alerts_rescaled == 0


async def test_an_ignored_split_rescales_nothing(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    store_split(session_factory, ref.instrument_id)
    with session_factory.begin() as session:
        session.scalars(select(CorporateAction)).one().status = "ignored"
    fake.set_splits(SYMBOL, [SPLIT])

    assert (await splits.sync(ref)).alerts_rescaled == 0
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)


async def test_a_sync_whose_splits_could_not_be_fetched_is_not_a_sync(
    splits: SplitsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.broken["get_splits"] = ProviderUnavailable("down")

    synced = await splits.sync(ref)

    assert isinstance(synced.result.splits_error, ProviderUnavailable)
    assert splits.synced_at(ref.instrument_id) is None

    # And once they can be, it is.
    del fake.broken["get_splits"]
    await splits.sync(ref)
    assert splits.synced_at(ref.instrument_id) is not None


async def test_a_sync_that_could_ask_nothing_raises_and_is_not_a_sync(
    splits: SplitsService, fake: Breakable, ref: InstrumentRef
) -> None:
    fake.fail_all(ProviderUnavailable("down"))
    with pytest.raises(ProviderUnavailable):
        await splits.sync(ref)
    assert splits.synced_at(ref.instrument_id) is None


async def test_a_sync_whose_splits_failed_still_catches_up_from_what_is_stored(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    store_split(session_factory, ref.instrument_id)
    fake.broken["get_splits"] = ProviderUnavailable("down")

    assert (await splits.sync(ref)).alerts_rescaled == 1
    assert target(session_factory, alert_id)[0] == D("300")


async def test_history_is_discarded_each_time_for_seven_days_after_a_split(
    splits: SplitsService,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    settings: Settings,
) -> None:
    assert settings.history_refetch_days == 7
    recent = Split(ex_date=NOON.date() - timedelta(days=3), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, ref.instrument_id, recent)
    await store_history(history, fake, ref)

    assert await splits.refetch_recently_split(ref.instrument_id) is True
    assert history_rows(session_factory) == (0, 0)

    # The seventh day after the ex-date is the last.
    clock.advance(days=4)
    await store_history(history, fake, ref)
    assert await splits.refetch_recently_split(ref.instrument_id) is True
    clock.advance(days=1)
    await store_history(history, fake, ref)
    assert await splits.refetch_recently_split(ref.instrument_id) is False
    assert history_rows(session_factory) == (2, 1)


async def test_history_is_discarded_on_the_ex_date_itself_and_not_before_it(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    today = Split(ex_date=NOON.date(), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, ref.instrument_id, today)
    assert await splits.refetch_recently_split(ref.instrument_id) is True

    other = stored_ref(session_factory, "ZZZP")
    tomorrow = Split(ex_date=NOON.date() + timedelta(days=1), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, other.instrument_id, tomorrow)
    assert await splits.refetch_recently_split(other.instrument_id) is False


async def test_every_sync_in_the_week_after_a_split_discards_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    recent = Split(ex_date=NOON.date() - timedelta(days=3), ratio_from=1, ratio_to=2, source=MAIN)
    fake.set_splits(SYMBOL, [recent])
    await splits.sync(ref)
    # Fetched while the provider had only the newest day on the new basis.
    await store_history(history, fake, ref)

    synced = await splits.sync(ref)

    assert synced.result.new_splits == () and synced.history_discarded is True
    assert history_rows(session_factory) == (0, 0)


def count_discards(history: HistoryService, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Every instrument whose stored history is discarded from here on, in order."""
    discarded: list[int] = []
    real_discard = history.discard

    async def discard(instrument_id: int) -> None:
        discarded.append(instrument_id)
        await real_discard(instrument_id)

    monkeypatch.setattr(history, "discard", discard)
    return discarded


async def split_three_days_ago(
    history: HistoryService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> Split:
    """A stored split of three days ago, and a price history fetched since."""
    recent = Split(ex_date=NOON.date() - timedelta(days=3), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, ref.instrument_id, recent)
    await store_history(history, fake, ref)
    return recent


async def test_a_sync_whose_splits_failed_discards_no_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await split_three_days_ago(history, fake, session_factory, ref)
    discarded = count_discards(history, monkeypatch)
    fake.broken["get_splits"] = ProviderUnavailable("down")

    for _ in range(3):
        synced = await splits.sync(ref)
        # The dividends answered: the sync is one, with no answer about splits.
        assert isinstance(synced.result.splits_error, ProviderUnavailable)
        assert synced.result.dividends_error is None
        assert synced.history_discarded is False

    assert discarded == []
    assert history_rows(session_factory) == (2, 1)


async def test_the_next_sync_that_gets_an_answer_discards_it_once(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = await split_three_days_ago(history, fake, session_factory, ref)
    discarded = count_discards(history, monkeypatch)
    fake.broken["get_splits"] = ProviderUnavailable("down")
    for _ in range(3):
        await splits.sync(ref)
    assert discarded == []

    del fake.broken["get_splits"]
    fake.set_splits(SYMBOL, [recent])
    synced = await splits.sync(ref)

    assert synced.result.splits_error is None and synced.result.new_splits == ()
    assert synced.history_discarded is True
    assert discarded == [ref.instrument_id]
    assert history_rows(session_factory) == (0, 0)


async def test_a_sync_whose_splits_answered_and_dividends_failed_still_discards(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recent = await split_three_days_ago(history, fake, session_factory, ref)
    discarded = count_discards(history, monkeypatch)
    fake.set_splits(SYMBOL, [recent])
    fake.broken["get_dividends"] = ProviderUnavailable("down")

    synced = await splits.sync(ref)

    assert synced.result.splits_error is None
    assert isinstance(synced.result.dividends_error, ProviderUnavailable)
    assert synced.history_discarded is True
    assert discarded == [ref.instrument_id]
    assert history_rows(session_factory) == (0, 0)


async def test_asking_to_refetch_a_recent_split_by_itself_is_unchanged(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await split_three_days_ago(history, fake, session_factory, ref)
    discarded = count_discards(history, monkeypatch)
    fake.broken["get_splits"] = ProviderUnavailable("down")
    await splits.sync(ref)
    assert discarded == []

    # Asked for by itself it fetches nothing, so no answer about splits is wanted.
    assert await splits.refetch_recently_split(ref.instrument_id) is True
    assert discarded == [ref.instrument_id]
    assert history_rows(session_factory) == (0, 0)


async def test_an_ignored_split_discards_no_history(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    recent = Split(ex_date=NOON.date() - timedelta(days=3), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, ref.instrument_id, recent)
    with session_factory.begin() as session:
        session.scalars(select(CorporateAction)).one().status = "ignored"
    assert await splits.refetch_recently_split(ref.instrument_id) is False


# --- a split typed by hand ----------------------------------------------------------------


async def test_a_manual_split_discards_history_itself(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    await store_history(history, fake, ref)
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")

    # On a date no provider reports.
    assert await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3) == 1

    assert history_rows(session_factory) == (0, 0)
    assert split_rows(session_factory, ref.instrument_id) == [(A_MANUAL_DAY, 1, 3, MANUAL, MANUAL)]
    assert target(session_factory, alert_id) == (D("300"), D("900"), A_MANUAL_DAY)


async def test_a_manual_split_on_the_providers_own_date_is_never_new_to_a_sync_and_history_was_already_discarded(  # noqa: E501
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    await store_history(history, fake, ref)
    await splits.add_manual(ref.instrument_id, SPLIT.ex_date, 1, 3)
    assert history_rows(session_factory) == (0, 0)
    assert target(session_factory, alert_id)[0] == D("300")

    # Bars are fetched and stored again, and then the provider reports the same split.
    await store_history(history, fake, ref)
    fake.set_splits(SYMBOL, [SPLIT])
    synced = await splits.sync(ref)

    assert synced.result.new_splits == ()
    # Scaled once, by the manual split, and not again by the provider's.
    assert synced.alerts_rescaled == 0
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)
    # The row is still the user's.
    assert split_rows(session_factory, ref.instrument_id) == [(SPLIT.ex_date, 1, 3, MANUAL, MANUAL)]


async def test_ignore_correct_and_restore_each_discard_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    store_split(session_factory, ref.instrument_id)
    instrument_id = ref.instrument_id

    await store_history(history, fake, ref)
    await splits.correct(instrument_id, SPLIT.ex_date, 1, 4)
    assert history_rows(session_factory) == (0, 0)
    # The provider that first reported it stays named; the row is now the user's.
    assert split_rows(session_factory, instrument_id) == [(SPLIT.ex_date, 1, 4, MAIN, MANUAL)]

    await store_history(history, fake, ref)
    await splits.ignore(instrument_id, SPLIT.ex_date)
    assert history_rows(session_factory) == (0, 0)
    assert split_rows(session_factory, instrument_id) == [(SPLIT.ex_date, 1, 4, MAIN, "ignored")]

    await store_history(history, fake, ref)
    await splits.restore(instrument_id, SPLIT.ex_date)
    assert history_rows(session_factory) == (0, 0)
    assert split_rows(session_factory, instrument_id) == [(SPLIT.ex_date, 1, 4, MAIN, MANUAL)]


async def test_a_sync_never_changes_a_split_the_user_decided_about(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    fake.set_splits(SYMBOL, [SPLIT])
    await splits.sync(ref)
    await splits.correct(ref.instrument_id, SPLIT.ex_date, 1, 4)
    await splits.sync(ref)
    assert split_rows(session_factory, ref.instrument_id) == [(SPLIT.ex_date, 1, 4, MAIN, MANUAL)]
    await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    await splits.sync(ref)
    assert split_rows(session_factory, ref.instrument_id) == [
        (SPLIT.ex_date, 1, 4, MAIN, "ignored")
    ]


async def test_ignoring_or_correcting_a_split_works_the_alert_targets_out_again(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    assert await splits.add_manual(ref.instrument_id, SPLIT.ex_date, 1, 3) == 1
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)

    # Corrected: from what was typed and the new ratio, not from 300.
    assert await splits.correct(ref.instrument_id, SPLIT.ex_date, 1, 2) == 1
    assert target(session_factory, alert_id) == (D("450"), D("900"), SPLIT.ex_date)
    # Ignored: as typed, and adjusted through nothing.
    assert await splits.ignore(ref.instrument_id, SPLIT.ex_date) == 1
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)
    assert await splits.restore(ref.instrument_id, SPLIT.ex_date) == 1
    assert target(session_factory, alert_id) == (D("450"), D("900"), SPLIT.ex_date)
    # Ignored and restored again: scaled once, never twice.
    await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    await splits.restore(ref.instrument_id, SPLIT.ex_date)
    assert target(session_factory, alert_id) == (D("450"), D("900"), SPLIT.ex_date)


async def test_a_manual_split_dated_before_one_already_applied_is_not_missed(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    alert_id = stored_alert(
        session_factory, ref.instrument_id, "900", datetime(2020, 3, 2, 12, 0, tzinfo=UTC)
    )
    later = date(2024, 6, 10)
    await splits.add_manual(ref.instrument_id, later, 1, 2)
    assert target(session_factory, alert_id) == (D("450"), D("900"), later)

    # A split of 2022 that was missed, added after the one of 2024 was worked in.
    assert await splits.add_manual(ref.instrument_id, SPLIT.ex_date, 1, 3) == 1
    assert target(session_factory, alert_id) == (D("150"), D("900"), later)


async def test_an_older_split_a_provider_reports_late_is_not_missed(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(
        session_factory, ref.instrument_id, "900", datetime(2020, 3, 2, 12, 0, tzinfo=UTC)
    )
    later = Split(ex_date=date(2024, 6, 10), ratio_from=1, ratio_to=2, source=MAIN)
    fake.set_splits(SYMBOL, [later])
    assert (await splits.sync(ref)).alerts_rescaled == 1
    fake.set_splits(SYMBOL, [SPLIT, later])
    synced = await splits.sync(ref)
    assert synced.result.new_splits == (SPLIT,) and synced.alerts_rescaled == 1
    assert target(session_factory, alert_id) == (D("150"), D("900"), later.ex_date)
    assert (await splits.sync(ref)).alerts_rescaled == 0


async def test_nothing_is_written_when_the_history_cannot_be_discarded(
    splits: SplitsService,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    store_split(session_factory, ref.instrument_id)
    before = split_rows(session_factory, ref.instrument_id)

    async def broken(instrument_id: int) -> None:
        raise OSError("disk")

    with monkeypatch.context() as patched:
        patched.setattr(history, "discard", broken)
        with pytest.raises(OSError):
            await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 2)
        with pytest.raises(OSError):
            await splits.correct(ref.instrument_id, SPLIT.ex_date, 1, 4)
        with pytest.raises(OSError):
            await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    assert split_rows(session_factory, ref.instrument_id) == before
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)

    # The same request can be made again.
    await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    with monkeypatch.context() as patched:
        patched.setattr(history, "discard", broken)
        with pytest.raises(OSError):
            await splits.restore(ref.instrument_id, SPLIT.ex_date)
    assert split_rows(session_factory, ref.instrument_id)[0][4] == "ignored"
    assert await splits.restore(ref.instrument_id, SPLIT.ex_date) == 1


async def test_a_refused_change_discards_no_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    store_split(session_factory, ref.instrument_id)
    await store_history(history, fake, ref)
    with pytest.raises(SplitError):
        await splits.add_manual(ref.instrument_id, SPLIT.ex_date, 1, 2)
    with pytest.raises(SplitError):
        await splits.restore(ref.instrument_id, SPLIT.ex_date)
    with pytest.raises(SplitError):
        await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    with pytest.raises(SplitError):
        await splits.add_manual(ref.instrument_id, NOON.date() + timedelta(days=1), 1, 2)
    assert history_rows(session_factory) == (2, 1)


async def test_restoring_a_split_ignored_before_it_was_ever_applied_rescales(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    store_split(session_factory, ref.instrument_id)
    await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)
    assert await splits.restore(ref.instrument_id, SPLIT.ex_date) == 1
    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)


async def test_a_second_split_on_one_date_is_refused(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    with pytest.raises(SplitError) as refused:
        await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 2)
    assert "stocker" not in refused.value.message
    assert refused.value.hint is not None and "split correct" in refused.value.hint
    # An ignored one is still one stored on that date.
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    with pytest.raises(SplitError):
        await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 2)
    assert split_rows(session_factory, ref.instrument_id) == [
        (A_MANUAL_DAY, 1, 3, MANUAL, "ignored")
    ]


async def test_a_provider_split_days_off_a_manual_one_is_stored_ignored(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with session_factory.begin() as session:
        portfolio = money_data.portfolio(session)
        share = session.get_one(Instrument, ref.instrument_id)
        money_data.trade(session, portfolio, share, "buy", date(2026, 2, 2), 10, 50)
    alert_id = stored_alert(session_factory, ref.instrument_id, "900", NOON - timedelta(days=30))
    # Typed by hand on the day it was announced for, three days before it took effect.
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    reported = A_MANUAL_DAY + timedelta(days=3)
    # The same split written another way, and one of another ratio a day off the manual one.
    other = Split(ex_date=A_MANUAL_DAY - timedelta(days=1), ratio_from=1, ratio_to=2, source=MAIN)
    fake.set_splits(SYMBOL, [Split(ex_date=reported, ratio_from=2, ratio_to=6, source=MAIN), other])

    with caplog.at_level("WARNING", logger="stocker.services.corporate_actions"):
        synced = await splits.sync(ref)
        again = await splits.sync(ref)

    # Only the split that is another one counts as new, and it alone applies.
    assert synced.result.new_splits == (other,) and again.result.new_splits == ()
    assert split_rows(session_factory, ref.instrument_id) == [
        (other.ex_date, 1, 2, MAIN, "applied"),
        (A_MANUAL_DAY, 1, 3, MANUAL, MANUAL),
        (reported, 2, 6, MAIN, "ignored"),
    ]
    # Scaled once by the three-for-one, not twice: 10 x 2 x 3, and 900 / 2 / 3.
    (holding,) = (await holdings.summary("EUR")).holdings
    assert holding.quantity == 60
    assert target(session_factory, alert_id) == (D("150"), D("900"), A_MANUAL_DAY)
    said = [record for record in caplog.records if "ignored" in record.getMessage()]
    assert len(said) == 1 and str(reported) in said[0].getMessage()

    # It is the user's to restore, once told they are two splits, and a sync leaves it so.
    with pytest.raises(NearbySplit):
        await splits.restore(ref.instrument_id, reported)
    await splits.restore(ref.instrument_id, reported, two_splits=True)
    await splits.sync(ref)
    assert split_rows(session_factory, ref.instrument_id)[2] == (reported, 2, 6, MAIN, MANUAL)


async def test_a_provider_split_further_off_a_manual_one_or_of_an_ignored_one_applies(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    far = Split(ex_date=A_MANUAL_DAY - timedelta(days=8), ratio_from=1, ratio_to=3, source=MAIN)
    fake.set_splits(SYMBOL, [far])
    assert (await splits.sync(ref)).result.new_splits == (far,)
    # A manual split the user ignored doubles nothing.
    await splits.ignore(ref.instrument_id, far.ex_date)
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    near = Split(ex_date=A_MANUAL_DAY + timedelta(days=7), ratio_from=1, ratio_to=3, source=MAIN)
    fake.set_splits(SYMBOL, [far, near])
    assert (await splits.sync(ref)).result.new_splits == (near,)
    assert [row[4] for row in split_rows(session_factory, ref.instrument_id)] == [
        "ignored",
        "ignored",
        "applied",
    ]


async def test_a_manual_split_days_off_a_stored_one_is_refused(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    stored = Split(ex_date=A_MANUAL_DAY, ratio_from=1, ratio_to=3, source=MAIN)
    store_split(session_factory, ref.instrument_id, stored)
    await store_history(history, fake, ref)
    for days in (-7, -1, 1, 7):
        with pytest.raises(SplitError) as refused:
            # Six for two is three for one.
            await splits.add_manual(ref.instrument_id, A_MANUAL_DAY + timedelta(days=days), 2, 6)
        assert "2 Mar 2026" in refused.value.message
        assert "stocker" not in refused.value.message
        assert refused.value.hint is not None and "split correct" in refused.value.hint
        # Adding has no way to say they are two: it is not the refusal a page offers that for.
        assert not isinstance(refused.value, NearbySplit)
    # Nothing was written, and nothing discarded.
    assert split_rows(session_factory, ref.instrument_id) == [(A_MANUAL_DAY, 1, 3, MAIN, "applied")]
    assert history_rows(session_factory) == (2, 1)

    # Another ratio is another split, and so is the same one more than a week off.
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY + timedelta(days=1), 1, 2)
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY - timedelta(days=8), 1, 3)
    # One the user ignored is not counted, so its date can be put right by hand.
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY + timedelta(days=2), 1, 3)
    assert len(split_rows(session_factory, ref.instrument_id)) == 4


@pytest.mark.parametrize("ratio", [(0, 3), (1, 1), (1, 10_001), (10_001, 1), (-1, 2), (3, 3)])
async def test_a_ratio_that_is_no_split_is_refused(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    ratio: tuple[int, int],
) -> None:
    await store_history(history, fake, ref)
    with pytest.raises(SplitError):
        await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, *ratio)
    store_split(session_factory, ref.instrument_id)
    with pytest.raises(SplitError):
        await splits.correct(ref.instrument_id, SPLIT.ex_date, *ratio)
    # Nothing was written, and nothing discarded.
    assert split_rows(session_factory, ref.instrument_id) == [
        (SPLIT.ex_date, 1, 3, MAIN, "applied")
    ]
    assert history_rows(session_factory) == (2, 1)


async def test_the_largest_ratio_is_taken(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 10_000, 1)
    assert split_rows(session_factory, ref.instrument_id)[0][1:3] == (10_000, 1)


async def test_a_split_in_the_future_is_refused(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    with pytest.raises(SplitError) as refused:
        await splits.add_manual(ref.instrument_id, NOON.date() + timedelta(days=1), 1, 3)
    assert "future" in refused.value.message
    assert split_rows(session_factory, ref.instrument_id) == []
    # Today's is taken.
    await splits.add_manual(ref.instrument_id, NOON.date(), 1, 3)


async def test_a_split_that_is_not_stored_cannot_be_corrected_ignored_or_restored(
    splits: SplitsService, ref: InstrumentRef
) -> None:
    with pytest.raises(SplitError) as refused:
        await splits.correct(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    assert "stocker" not in refused.value.message
    assert refused.value.hint is not None and "split add" in refused.value.hint
    with pytest.raises(SplitError):
        await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    with pytest.raises(SplitError):
        await splits.restore(ref.instrument_id, A_MANUAL_DAY)


async def test_only_an_ignored_split_is_restored_and_only_once_ignored(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    store_split(session_factory, ref.instrument_id)
    with pytest.raises(SplitError):
        await splits.restore(ref.instrument_id, SPLIT.ex_date)
    assert split_rows(session_factory, ref.instrument_id)[0][4] == "applied"
    await splits.ignore(ref.instrument_id, SPLIT.ex_date)
    with pytest.raises(SplitError):
        await splits.ignore(ref.instrument_id, SPLIT.ex_date)


async def test_an_instrument_that_is_not_stored_or_cannot_split_is_refused(
    splits: SplitsService, session_factory: sessionmaker[Session]
) -> None:
    with pytest.raises(SplitError):
        await splits.add_manual(999, A_MANUAL_DAY, 1, 3)
    with session_factory.begin() as session:
        coin = money_data.instrument(session, kind="crypto", ticker="ZZZ-USD").id
    with pytest.raises(SplitError):
        await splits.add_manual(coin, A_MANUAL_DAY, 1, 3)
    assert split_rows(session_factory, coin) == []
    assert frozenset({"share", "etf", "fund"}) == SPLITTABLE


async def test_holdings_follow_a_manual_split_and_an_ignored_one(
    splits: SplitsService,
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    with session_factory.begin() as session:
        portfolio = money_data.portfolio(session)
        share = session.get_one(Instrument, ref.instrument_id)
        money_data.trade(session, portfolio, share, "buy", date(2026, 2, 2), 10, 50)

    async def held() -> Decimal:
        (holding,) = (await holdings.summary("EUR")).holdings
        return holding.quantity

    assert await held() == 10
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    assert await held() == 30
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    assert await held() == 10
    await splits.restore(ref.instrument_id, A_MANUAL_DAY)
    assert await held() == 30


# --- two splits of one ratio, close together ----------------------------------------------

# The day after A_MANUAL_DAY: where a source puts the split the user typed a day early.
REPORTED_DAY = A_MANUAL_DAY + timedelta(days=1)


def shown(session_factory: sessionmaker[Session], instrument_id: int) -> list[str]:
    with session_factory() as session:
        return [split.shown for split in stored_splits(session, instrument_id)]


def bought_ten(session_factory: sessionmaker[Session], ref: InstrumentRef) -> None:
    with session_factory.begin() as session:
        portfolio = money_data.portfolio(session)
        share = session.get_one(Instrument, ref.instrument_id)
        money_data.trade(session, portfolio, share, "buy", date(2026, 2, 2), 10, 50)


async def held(holdings: HoldingsService) -> Decimal:
    (holding,) = (await holdings.summary("EUR")).holdings
    return holding.quantity


async def typed_then_reported(splits: SplitsService, fake: Breakable, ref: InstrumentRef) -> None:
    """A 2-for-1 typed on A_MANUAL_DAY, then reported for the day after: stored ignored."""
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 2)
    fake.set_splits(SYMBOL, [Split(ex_date=REPORTED_DAY, ratio_from=1, ratio_to=2, source=MAIN)])
    await splits.sync(ref)


def store_ignored(
    session_factory: sessionmaker[Session], instrument_id: int, ex_date: date, ratio_to: int
) -> None:
    """A source's split of ``ratio_to`` for one that the user ignored."""
    with session_factory.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=ex_date,
                ratio_from=1,
                ratio_to=ratio_to,
                source=MAIN,
                status="ignored",
                detected_at=NOON,
            )
        )


async def test_restoring_an_ignored_source_split_beside_a_manual_one_is_refused(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    bought_ten(session_factory, ref)
    await typed_then_reported(splits, fake, ref)
    before = split_rows(session_factory, ref.instrument_id)

    with pytest.raises(NearbySplit) as caught:
        await splits.restore(ref.instrument_id, REPORTED_DAY)

    near = caught.value.near
    assert (near.ex_date, near.ratio_from, near.ratio_to) == (A_MANUAL_DAY, 1, 2)
    assert (near.source, near.shown, near.applies) == (MANUAL, "entered", True)
    assert caught.value.message == (
        f"A 2-for-1 split of {SYMBOL} already applies on 2 Mar 2026, within 7 "
        "days of this one. Two splits of one ratio that close together are usually one "
        "split under two dates, and it would be applied twice. If they really are two "
        "splits, say so and it will apply as well."
    )
    # What the command line adds, and a page leaves out.
    assert caught.value.hint is not None and "`--two-splits`" in caught.value.hint
    # Newest first; nothing changed.
    assert shown(session_factory, ref.instrument_id) == ["ignored", "entered"]
    assert split_rows(session_factory, ref.instrument_id) == before
    # 10 bought, doubled once.
    assert await held(holdings) == D("20")


async def test_ignore_manual_then_the_source_arrives_then_restore_manual_is_refused(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    bought_ten(session_factory, ref)
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 2)
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    # The typed one counts for nothing now, so the source's applies.
    fake.set_splits(SYMBOL, [Split(ex_date=REPORTED_DAY, ratio_from=1, ratio_to=2, source=MAIN)])
    await splits.sync(ref)
    assert shown(session_factory, ref.instrument_id) == ["applied", "ignored"]

    with pytest.raises(NearbySplit) as caught:
        await splits.restore(ref.instrument_id, A_MANUAL_DAY)

    assert caught.value.near.ex_date == REPORTED_DAY
    assert caught.value.near.shown == "applied"
    assert shown(session_factory, ref.instrument_id) == ["applied", "ignored"]
    assert await held(holdings) == D("20")


async def test_correcting_a_split_to_the_ratio_of_one_nearby_is_refused(
    splits: SplitsService,
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    bought_ten(session_factory, ref)
    first, second = A_MANUAL_DAY, A_MANUAL_DAY + timedelta(days=3)
    store_split(
        session_factory,
        ref.instrument_id,
        Split(ex_date=first, ratio_from=1, ratio_to=3, source=MAIN),
    )
    store_split(
        session_factory,
        ref.instrument_id,
        Split(ex_date=second, ratio_from=1, ratio_to=2, source=MAIN),
    )
    before = split_rows(session_factory, ref.instrument_id)

    with pytest.raises(NearbySplit) as caught:
        # Six for two is three for one.
        await splits.correct(ref.instrument_id, second, 2, 6)

    assert caught.value.near.ex_date == first
    assert "3-for-1 split" in caught.value.message and "2 Mar 2026" in caught.value.message
    assert split_rows(session_factory, ref.instrument_id) == before
    assert await held(holdings) == D("60")

    # Another ratio is another split, and the row itself is never its own twin.
    await splits.correct(ref.instrument_id, second, 1, 4)
    await splits.correct(ref.instrument_id, first, 1, 3)
    await splits.correct(ref.instrument_id, first, 2, 6)
    assert await held(holdings) == D("120")

    # Said to be two, both apply. Then it has that ratio already, and is not asked again.
    await splits.correct(ref.instrument_id, second, 1, 3, two_splits=True)
    assert await held(holdings) == D("90")
    await splits.correct(ref.instrument_id, second, 1, 3)
    await splits.correct(ref.instrument_id, second, 2, 6)
    assert await held(holdings) == D("90")


async def test_correcting_an_ignored_split_makes_it_apply_so_it_is_checked_too(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    twin = A_MANUAL_DAY + timedelta(days=3)
    store_split(
        session_factory,
        ref.instrument_id,
        Split(ex_date=A_MANUAL_DAY, ratio_from=1, ratio_to=3, source=MAIN),
    )
    store_ignored(session_factory, ref.instrument_id, twin, 3)

    # The ratio it already has, but it does not apply yet: correcting it makes it apply.
    with pytest.raises(NearbySplit):
        await splits.correct(ref.instrument_id, twin, 1, 3)
    assert shown(session_factory, ref.instrument_id) == ["ignored", "applied"]

    await splits.correct(ref.instrument_id, twin, 1, 3, two_splits=True)
    assert shown(session_factory, ref.instrument_id) == ["changed", "applied"]


async def test_saying_they_are_two_splits_applies_both(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    bought_ten(session_factory, ref)
    # Typed before both.
    alert_id = stored_alert(session_factory, ref.instrument_id, "100", NOON - timedelta(days=30))
    await typed_then_reported(splits, fake, ref)
    assert target(session_factory, alert_id)[0] == D("50")

    assert await splits.restore(ref.instrument_id, REPORTED_DAY, two_splits=True) == 1

    assert await held(holdings) == D("40")
    assert target(session_factory, alert_id) == (D("25"), D("100"), REPORTED_DAY)
    assert shown(session_factory, ref.instrument_id) == ["changed", "entered"]
    # It is the user's, and a sync leaves both applying.
    await splits.sync(ref)
    assert await held(holdings) == D("40")


async def test_a_refused_restore_discards_no_history(
    splits: SplitsService,
    fake: Breakable,
    history: HistoryService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    await typed_then_reported(splits, fake, ref)
    store_split(
        session_factory,
        ref.instrument_id,
        Split(ex_date=A_MANUAL_DAY - timedelta(days=3), ratio_from=1, ratio_to=3, source=MAIN),
    )
    await store_history(history, fake, ref)
    assert history_rows(session_factory) == (2, 1)

    with pytest.raises(NearbySplit):
        await splits.restore(ref.instrument_id, REPORTED_DAY)
    with pytest.raises(NearbySplit):
        await splits.correct(ref.instrument_id, A_MANUAL_DAY - timedelta(days=3), 1, 2)

    assert history_rows(session_factory) == (2, 1)
    # Said to be two, it is a change like any other: the bars are on the old basis.
    await splits.restore(ref.instrument_id, REPORTED_DAY, two_splits=True)
    assert history_rows(session_factory) == (0, 0)


async def test_restoring_beside_a_split_of_another_ratio_or_eight_days_off_goes_through(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    store_split(
        session_factory,
        ref.instrument_id,
        Split(ex_date=A_MANUAL_DAY, ratio_from=1, ratio_to=3, source=MAIN),
    )
    another_ratio = A_MANUAL_DAY + timedelta(days=1)
    eight_days_off = A_MANUAL_DAY - timedelta(days=8)
    seven_days_off = A_MANUAL_DAY + timedelta(days=7)
    store_ignored(session_factory, ref.instrument_id, another_ratio, 2)
    store_ignored(session_factory, ref.instrument_id, eight_days_off, 3)
    store_ignored(session_factory, ref.instrument_id, seven_days_off, 3)

    await splits.restore(ref.instrument_id, another_ratio)
    await splits.restore(ref.instrument_id, eight_days_off)
    # Seven days is still close.
    with pytest.raises(NearbySplit) as caught:
        await splits.restore(ref.instrument_id, seven_days_off)

    assert caught.value.near.ex_date == A_MANUAL_DAY
    assert shown(session_factory, ref.instrument_id) == [
        "ignored",
        "changed",
        "applied",
        "changed",
    ]


async def test_restoring_beside_an_ignored_twin_goes_through(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    store_ignored(session_factory, ref.instrument_id, A_MANUAL_DAY, 3)
    store_ignored(session_factory, ref.instrument_id, REPORTED_DAY, 3)

    # One the user ignored counts for nothing.
    await splits.restore(ref.instrument_id, REPORTED_DAY)
    assert shown(session_factory, ref.instrument_id) == ["changed", "ignored"]
    # The other would now be the second of two.
    with pytest.raises(NearbySplit) as caught:
        await splits.restore(ref.instrument_id, A_MANUAL_DAY)
    assert caught.value.near.ex_date == REPORTED_DAY


async def test_ignoring_one_of_two_close_splits_is_never_refused(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    for ex_date in (A_MANUAL_DAY, REPORTED_DAY):
        store_split(
            session_factory,
            ref.instrument_id,
            Split(ex_date=ex_date, ratio_from=1, ratio_to=3, source=MAIN),
        )
    await splits.ignore(ref.instrument_id, REPORTED_DAY)
    assert shown(session_factory, ref.instrument_id) == ["ignored", "applied"]


def test_stored_splits_lists_every_status_newest_first(
    session: Session, instrument: Instrument
) -> None:
    def store(ex_date: date, ratio_to: int, source: str, status: str) -> None:
        session.add(
            CorporateAction(
                instrument_id=instrument.id,
                type="split",
                ex_date=ex_date,
                ratio_from=1,
                ratio_to=ratio_to,
                source=source,
                status=status,
                detected_at=NOON,
            )
        )

    store(date(2024, 1, 15), 2, MANUAL, MANUAL)
    store(date(2026, 3, 5), 3, MAIN, "ignored")
    store(date(2025, 6, 2), 4, MAIN, "applied")
    store(date(2026, 3, 2), 5, MAIN, MANUAL)
    # A dividend is no split, and another instrument's split is not this one's.
    session.add(
        CorporateAction(
            instrument_id=instrument.id,
            type="dividend",
            ex_date=date(2025, 9, 1),
            amount=D("0.5"),
            currency="USD",
            source=MAIN,
            status="applied",
            detected_at=NOON,
        )
    )
    other = money_data.instrument(session, ticker="ZZZO")
    session.add(
        CorporateAction(
            instrument_id=other.id,
            type="split",
            ex_date=date(2025, 1, 6),
            ratio_from=1,
            ratio_to=2,
            source=MAIN,
            status="applied",
            detected_at=NOON,
        )
    )
    session.flush()

    listed = stored_splits(session, instrument.id)

    assert [(s.ex_date.isoformat(), s.shown, s.applies) for s in listed] == [
        ("2026-03-05", "ignored", False),
        ("2026-03-02", "changed", True),
        ("2025-06-02", "applied", True),
        ("2024-01-15", "entered", True),
    ]
    assert [(s.ratio_from, s.ratio_to, s.source) for s in listed] == [
        (1, 3, MAIN),
        (1, 5, MAIN),
        (1, 4, MAIN),
        (1, 2, MANUAL),
    ]


def test_a_split_the_user_typed_and_then_ignored_is_shown_as_ignored(
    session: Session, instrument: Instrument
) -> None:
    session.add(
        CorporateAction(
            instrument_id=instrument.id,
            type="split",
            ex_date=A_MANUAL_DAY,
            ratio_from=1,
            ratio_to=2,
            source=MANUAL,
            status="ignored",
            detected_at=NOON,
        )
    )
    session.flush()
    (only,) = stored_splits(session, instrument.id)
    assert (only.shown, only.applies, only.source) == ("ignored", False, MANUAL)


def test_a_refusal_keeps_its_command_line_apart_from_its_sentence() -> None:
    assert SplitError("A sentence.").hint is None
    assert SplitError("A sentence.", "A `command`.").hint == "A `command`."


# --- the notice of a split ----------------------------------------------------------------

# The day before the clock's noon of 12 March 2026.
EX_DATE = date(2026, 3, 11)
NEW_SPLIT = Split(ex_date=EX_DATE, ratio_from=1, ratio_to=3, source=MAIN)
LAST_MONTH = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)
TITLE = "Made-up plc split 3 for 1"
BODY = "ZZZT split 3 for 1 on 11 Mar 2026. Your 100 shares are now 300."


def buy(
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    quantity: int | str,
    on: date = date(2026, 1, 5),
    account: str = "Broker A",
) -> None:
    with session_factory.begin() as session:
        portfolio = find_portfolio(session, account) or money_data.portfolio(session, account)
        share = session.get_one(Instrument, ref.instrument_id)
        money_data.trade(session, portfolio, share, "buy", on, quantity, 50)


def log_rows(
    session_factory: sessionmaker[Session], channel: str | None = None
) -> list[NotificationLog]:
    """The notification log, oldest first: all of it, or what went to one channel."""
    with session_factory() as session:
        query = select(NotificationLog).order_by(NotificationLog.id)
        if channel is not None:
            query = query.where(NotificationLog.channel == channel)
        found = list(session.scalars(query))
        session.expunge_all()
        return found


def bodies(session_factory: sessionmaker[Session]) -> list[str]:
    return [row.body for row in log_rows(session_factory, IN_APP_CHANNEL)]


def test_a_notice_is_for_a_split_of_the_last_thirty_days() -> None:
    assert SPLIT_NOTICE_DAYS == 30


async def test_a_new_split_of_a_held_stock_is_announced_once(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    synced = await splits.sync(ref)

    assert synced.notices == 1
    (row,) = log_rows(session_factory, IN_APP_CHANNEL)
    assert row.title == TITLE
    assert row.body == (
        "ZZZT split 3 for 1 on 11 Mar 2026. Your 100 shares are now 300, "
        "and 1 alert target was moved."
    )
    assert (row.price, row.alert_id, row.read_at, row.channel) == (None, None, None, "in_app")
    assert (row.cause, row.delivered, row.error, row.sent_at) == (SPLIT_CAUSE, True, None, NOON)
    # Nothing is sent by the sync: the notice waits for whoever sends what is due.
    assert phone.sent == []
    (waiting,) = log_rows(session_factory, phone.channel)
    assert (waiting.delivered, waiting.attempts, waiting.next_attempt_at) == (False, 0, NOON)
    assert await send_due(phone) == Sent(delivered=1, failed=0, given_up=0)
    assert phone.sent == [(row.title, row.body, None)]
    (pushed,) = log_rows(session_factory, phone.channel)
    assert (pushed.title, pushed.body, pushed.cause) == (row.title, row.body, SPLIT_CAUSE)
    assert (pushed.price, pushed.alert_id, pushed.delivered, pushed.error) == (
        None,
        None,
        True,
        None,
    )

    again = await splits.sync(ref)
    assert again.notices == 0
    await send_due(phone)
    assert len(log_rows(session_factory, IN_APP_CHANNEL)) == 1 and len(phone.sent) == 1


async def test_the_first_sync_of_an_old_stock_announces_nothing_old(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    # Held and alerted on since before both: each split is new to this sync, and old.
    buy(session_factory, ref, 100, on=date(2019, 5, 6))
    stored_alert(session_factory, ref.instrument_id, "900", datetime(2019, 5, 6, 12, tzinfo=UTC))
    fake.set_splits(SYMBOL, [OLD_SPLITS[1], SPLIT])

    synced = await splits.sync(ref)

    assert len(synced.result.new_splits) == 2 and synced.alerts_rescaled == 1
    assert synced.notices == 0 and log_rows(session_factory) == []


async def test_the_first_sync_of_an_old_stock_pushes_nothing(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    buy(session_factory, ref, 100, on=date(2019, 5, 6))
    fake.set_splits(SYMBOL, [OLD_SPLITS[1], SPLIT])
    await splits.sync(ref)
    assert phone.sent == []


@pytest.mark.parametrize(("days_ago", "announced"), [(30, 1), (31, 0), (0, 1)])
async def test_a_split_is_announced_up_to_thirty_days_after_its_ex_date(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    days_ago: int,
    announced: int,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    ex_date = NOON.date() - timedelta(days=days_ago)
    fake.set_splits(SYMBOL, [Split(ex_date=ex_date, ratio_from=1, ratio_to=3, source=MAIN)])
    assert (await splits.sync(ref)).notices == announced
    await send_due(phone)
    assert len(phone.sent) == announced


async def test_the_thirty_days_are_days_at_the_instruments_exchange(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    with session_factory.begin() as session:
        session.get_one(Instrument, ref.instrument_id).mic = "XNYS"
    buy(session_factory, ref, 100)
    # 03:00 UTC on 11 April is still 10 April in New York: thirty days after the split.
    clock.moment = datetime(2026, 4, 11, 3, 0, tzinfo=UTC)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await splits.sync(on_exchange(ref, "XNYS"))).notices == 1


async def test_a_split_of_a_stock_only_watched_is_not_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    synced = await splits.sync(ref)
    assert synced.result.new_splits == (NEW_SPLIT,)
    assert synced.notices == 0 and log_rows(session_factory) == [] and phone.sent == []


async def test_what_was_sold_before_the_split_or_alerted_on_after_it_is_not_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    buy(session_factory, ref, 100)
    with session_factory.begin() as session:
        portfolio = find_portfolio(session, "Broker A")
        share = session.get_one(Instrument, ref.instrument_id)
        assert portfolio is not None
        money_data.trade(session, portfolio, share, "sell", date(2026, 2, 2), 100, 60)
    # Typed on the ex-date: against the new prices, so the split does not move it.
    stored_alert(session_factory, ref.instrument_id, "300", datetime(2026, 3, 11, 9, 0, tzinfo=UTC))
    # Bought on the ex-date: on the new basis already.
    buy(session_factory, ref, 30, on=EX_DATE)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await splits.sync(ref)).notices == 0
    assert log_rows(session_factory) == [] and phone.sent == []


async def test_shares_are_counted_across_portfolios_as_they_were_before_the_split(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    # 30 and 20, which an earlier 2-for-1 that is already stored made 60 and 40.
    buy(session_factory, ref, 30, on=date(2025, 3, 3))
    buy(session_factory, ref, 20, on=date(2025, 4, 1), account="Broker B")
    earlier = Split(ex_date=date(2025, 9, 1), ratio_from=1, ratio_to=2, source=MAIN)
    store_split(session_factory, ref.instrument_id, earlier)
    fake.set_splits(SYMBOL, [earlier, NEW_SPLIT])

    assert (await splits.sync(ref)).notices == 1
    assert bodies(session_factory) == [BODY]


async def test_a_consolidation_and_a_part_share_are_written_plainly(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    buy(session_factory, ref, 25)
    fake.set_splits(SYMBOL, [Split(ex_date=EX_DATE, ratio_from=10, ratio_to=1, source=MAIN)])
    await splits.sync(ref)
    (row,) = log_rows(session_factory, IN_APP_CHANNEL)
    assert row.title == "Made-up plc split 1 for 10"
    assert row.body == "ZZZT split 1 for 10 on 11 Mar 2026. Your 25 shares are now 2.5."


async def test_one_share_and_several_alerts_are_each_said_in_their_own_number(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    buy(session_factory, ref, 1)
    for target_typed in ("900", "600"):
        stored_alert(session_factory, ref.instrument_id, target_typed, LAST_MONTH)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    assert bodies(session_factory) == [
        "ZZZT split 3 for 1 on 11 Mar 2026. Your 1 share is now 3, and 2 alert targets were moved."
    ]


async def test_a_split_of_a_stock_with_an_alert_and_no_shares_says_only_the_alert(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    assert bodies(session_factory) == [
        "ZZZT split 3 for 1 on 11 Mar 2026. 1 alert target was moved."
    ]


async def test_a_notice_counts_only_the_targets_the_split_moved(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    with session_factory.begin() as session:
        # A percentage, which no split moves.
        day = add_alert(session, ref.instrument_id, "5", LAST_MONTH)
        day.kind, day.direction = "pct_day", "moves"
        # Made last month, its target typed again on the ex-date: against the new prices.
        edited = add_alert(session, ref.instrument_id, "120", LAST_MONTH)
        edited.target_typed_at = datetime(2026, 3, 11, 9, 0, tzinfo=UTC)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    assert bodies(session_factory) == [
        "ZZZT split 3 for 1 on 11 Mar 2026. 1 alert target was moved."
    ]


async def test_a_split_of_a_stock_with_only_a_percentage_alert_is_not_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    with session_factory.begin() as session:
        day = add_alert(session, ref.instrument_id, "5", LAST_MONTH)
        day.kind, day.direction = "pct_day", "moves"
        day_id = day.id
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await splits.sync(ref)).notices == 0
    assert log_rows(session_factory) == [] and phone.sent == []
    assert target(session_factory, day_id) == (D("5"), D("5"), None)


async def test_a_notice_that_cannot_be_written_does_not_fail_the_sync(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    buy(session_factory, ref, 100)
    alert_id = stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    def refuse(*_args: object) -> None:
        raise RuntimeError("the row with ZZZT in it")

    monkeypatch.setattr(splits, "_write_notices", refuse)
    with caplog.at_level(logging.WARNING, logger="stocker.services.splits"):
        synced = await splits.sync(ref)

    assert (synced.notices, synced.alerts_rescaled) == (0, 1)
    assert target(session_factory, alert_id)[0] == D("300")
    assert log_rows(session_factory) == [] and phone.sent == []
    # Only the class of the error: its text may repeat what it was working on.
    assert "RuntimeError" in caplog.text and "ZZZT" not in caplog.text


async def test_a_notice_whose_places_cannot_be_read_is_written_whole_by_the_next_sync(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The notice and the rows that wait for it are one write: neither without the other."""

    def refuse(*_args: object) -> list[Channel]:
        raise RuntimeError("ntfy://secret-topic")

    save_notifier(session_factory, settings, "phone", "ntfy://made-up-topic-name")
    service = build_service(session_factory, settings, clock, fake, history)
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    with monkeypatch.context() as patched:
        patched.setattr(splits_module, "saved_channels", refuse)
        with caplog.at_level(logging.WARNING, logger="stocker.services.splits"):
            synced = await service.sync(ref)
    assert synced.result.new_splits == (NEW_SPLIT,) and synced.notices == 0
    assert log_rows(session_factory) == []
    assert announced_at(session_factory, ref.instrument_id) == [None]
    assert "RuntimeError" in caplog.text and "secret-topic" not in caplog.text

    assert (await service.sync(ref)).notices == 1
    assert [row.channel for row in log_rows(session_factory)] == [IN_APP_CHANNEL, "phone"]
    assert bodies(session_factory) == [BODY]


async def test_one_split_is_pushed_once_across_restarts_and_resyncs(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    history: HistoryService,
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    await send_due(phone)
    await splits.sync(ref)
    # A restart: a new service, with nothing in memory.
    again = build_service(session_factory, settings, clock, fake, history)
    assert (await again.sync(ref)).notices == 0
    await again.ignore(ref.instrument_id, EX_DATE)
    await again.sync(ref)
    await again.restore(ref.instrument_id, EX_DATE)
    await again.sync(ref)
    await send_due(phone)

    assert len(phone.sent) == 1
    assert len(log_rows(session_factory, IN_APP_CHANNEL)) == 1
    assert len(log_rows(session_factory, phone.channel)) == 1


async def test_a_second_process_that_finds_the_notice_written_sends_nothing(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    buy(session_factory, ref, 100)
    # The other process wrote it, and has sent it or is about to.
    with session_factory.begin() as session:
        session.add(
            NotificationLog(
                alert_id=None,
                sent_at=NOON,
                cause=SPLIT_CAUSE,
                price=None,
                channel=IN_APP_CHANNEL,
                title=TITLE,
                body=BODY,
                delivered=True,
            )
        )
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    synced = await splits.sync(ref)

    # The split is new to this sync all the same.
    assert synced.result.new_splits == (NEW_SPLIT,)
    assert synced.notices == 0 and phone.sent == []
    assert len(log_rows(session_factory)) == 1


async def test_a_notice_already_sent_elsewhere_is_no_notice_in_the_app(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    """Only the row in the app stands for "announced": a row of a push does not."""
    buy(session_factory, ref, 100)
    with session_factory.begin() as session:
        session.add(
            NotificationLog(
                alert_id=None,
                sent_at=NOON,
                cause=SPLIT_CAUSE,
                price=None,
                channel="ntfy",
                title=TITLE,
                body=BODY,
                delivered=True,
            )
        )
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await splits.sync(ref)).notices == 1
    await send_due(phone)
    assert len(phone.sent) == 1


async def test_two_processes_syncing_at_once_announce_a_split_once(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    history: HistoryService,
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    # Each with locks of its own, as the running app and `stocker sync` beside it have.
    other = build_service(session_factory, settings, clock, fake, history)

    first, second = await asyncio.gather(splits.sync(ref), other.sync(ref))

    assert sorted([first.notices, second.notices]) == [0, 1]
    await send_due(phone)
    assert len(phone.sent) == 1
    assert len(log_rows(session_factory, IN_APP_CHANNEL)) == 1
    assert len(log_rows(session_factory, phone.channel)) == 1


async def test_a_push_that_fails_is_logged_as_an_alerts_is_and_the_others_still_go(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    address = "ntfy://made-up-topic-name"
    broken = FakeNotifier(
        channel="broken",
        address=address,
        fail_with=DeliveryError(f"could not reach {address}"),
    )
    save_notifier(session_factory, settings, broken.channel, address)
    save_notifier(session_factory, settings, phone.channel, "ntfy://another-made-up")
    service = build_service(session_factory, settings, clock, fake, history)
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    synced = await service.sync(ref)

    assert synced.notices == 1
    assert await send_due(broken, phone) == Sent(delivered=1, failed=1, given_up=0)
    (failed,) = log_rows(session_factory, broken.channel)
    (sent,) = log_rows(session_factory, phone.channel)
    assert (failed.delivered, sent.delivered) == (False, True)
    assert failed.error is not None and failed.error.startswith("DeliveryError")
    assert address not in failed.error and "made-up-topic-name" not in failed.error
    assert (failed.cause, failed.price, failed.alert_id) == (SPLIT_CAUSE, None, None)
    assert (failed.title, failed.body) == (TITLE, BODY)
    assert phone.sent == [(TITLE, BODY, None)]
    # No sync leaves it waiting a second time: the one row is what is tried again.
    assert (await service.sync(ref)).notices == 0
    assert len(log_rows(session_factory, broken.channel)) == 1


async def test_with_no_notifier_saved_the_notice_is_in_the_app_alone(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
) -> None:
    service = build_service(session_factory, settings, clock, fake, history)
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await service.sync(ref)).notices == 1
    assert [row.channel for row in log_rows(session_factory)] == [IN_APP_CHANNEL]


def save_notifier(
    session_factory: sessionmaker[Session],
    settings: Settings,
    name: str,
    address: str,
    kind: NotifierKind = "apprise",
    enabled: bool = True,
) -> int:
    with session_factory.begin() as session:
        ensure_local_user(session)
        saved = NotifierRow(
            user_id=1,
            kind=kind,
            name=name,
            address_sealed=seal(address, settings),
            enabled=enabled,
        )
        session.add(saved)
        session.flush()
        return saved.id


async def test_with_none_given_a_notice_waits_for_every_saved_notifier_that_is_switched_on(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    fake: Breakable,
    history: HistoryService,
    ref: InstrumentRef,
) -> None:
    phone_id = save_notifier(session_factory, settings, "phone", "ntfy://made-up-topic-name")
    save_notifier(session_factory, settings, "off", "ntfy://another-made-up", enabled=False)
    hook_id = save_notifier(
        session_factory, settings, "house", "https://ha.example/api/webhook/s3cr3t", "webhook"
    )
    service = build_service(session_factory, settings, clock, fake, history)
    # Nothing new, then an old split of a stock that is not held: nothing waits.
    await service.sync(ref)
    fake.set_splits(SYMBOL, [SPLIT])
    await service.sync(ref)
    assert log_rows(session_factory) == []

    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [SPLIT, NEW_SPLIT])
    assert (await service.sync(ref)).notices == 1

    in_app, phone, hook = log_rows(session_factory)
    assert (in_app.channel, phone.channel, hook.channel) == (IN_APP_CHANNEL, "phone", "house")
    assert (phone.notifier_id, hook.notifier_id) == (phone_id, hook_id)
    for waiting in (phone, hook):
        assert (waiting.title, waiting.body, waiting.cause) == (TITLE, BODY, SPLIT_CAUSE)
        assert (waiting.delivered, waiting.attempts, waiting.next_attempt_at) == (False, 0, NOON)
        assert (waiting.alert_id, waiting.price, waiting.error) == (None, None, None)
    # Only a webhook is sent more than the words.
    assert phone.payload is None
    assert hook.payload == {
        "event": "split",
        "cause": "split_applied",
        "stock": {"symbol": "ZZZT", "name": "Made-up plc", "currency": "EUR"},
        "alert": None,
        "target": None,
        "price": None,
        "time": NOON.isoformat(),
        "note": "",
        "link": f"/stocks/{ref.instrument_id}",
        "title": TITLE,
        "body": BODY,
    }


def announced_at(
    session_factory: sessionmaker[Session], instrument_id: int
) -> list[datetime | None]:
    """When each stored split of the instrument was announced or judged, oldest split first."""
    with session_factory() as session:
        return list(
            session.scalars(
                select(CorporateAction.announced_at)
                .where(
                    CorporateAction.instrument_id == instrument_id,
                    CorporateAction.type == "split",
                )
                .order_by(CorporateAction.ex_date)
            )
        )


async def test_a_sync_writes_the_notice_and_a_row_for_each_place_and_sends_nothing(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    save_notifier(
        session_factory, settings, "house", "https://ha.example/api/webhook/s3cr3t", "webhook"
    )
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    synced = await splits.sync(ref)

    assert synced.notices == 1
    in_app, to_phone, to_house = log_rows(session_factory)
    assert [row.channel for row in (in_app, to_phone, to_house)] == [
        IN_APP_CHANNEL,
        "phone",
        "house",
    ]
    assert (in_app.delivered, in_app.next_attempt_at) == (True, None)
    for row in (in_app, to_phone, to_house):
        # The stock it is about: what a push and the pages link to.
        assert (row.instrument_id, row.alert_id) == (ref.instrument_id, None)
        assert (row.title, row.body, row.cause, row.sent_at) == (TITLE, BODY, SPLIT_CAUSE, NOON)
    for waiting in (to_phone, to_house):
        assert (waiting.delivered, waiting.attempts, waiting.next_attempt_at) == (False, 0, NOON)
    assert to_phone.payload is None and to_house.payload is not None
    assert to_house.payload["link"] == f"/stocks/{ref.instrument_id}"
    assert announced_at(session_factory, ref.instrument_id) == [NOON]
    assert phone.sent == []


async def test_a_push_of_a_split_links_to_its_stock(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    at_home = settings.model_copy(update={"public_url": "https://stocker.example"})
    await deliver_due_once(session_factory, at_home, clock, resolve=lambda due: phone)
    assert phone.sent == [(TITLE, BODY, f"https://stocker.example/stocks/{ref.instrument_id}")]


async def test_a_slow_notifier_does_not_hold_up_a_sync(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    ref: InstrumentRef,
) -> None:
    """A sync asks no notifier anything, so one that never answers holds up none: not
    the sync that wrote the notice, and not one made while it is being sent."""
    asked = asyncio.Event()

    class NeverAnswers(FakeNotifier):
        async def send(
            self,
            title: str,
            body: str,
            *,
            url: str | None = None,
            payload: Mapping[str, Any] | None = None,
        ) -> None:
            asked.set()
            await asyncio.Event().wait()

    slow = NeverAnswers("phone")
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    first = await asyncio.wait_for(splits.sync(ref), timeout=5)

    assert first.notices == 1
    (waiting,) = log_rows(session_factory, "phone")
    assert (waiting.delivered, waiting.attempts) == (False, 0)

    sending = asyncio.create_task(
        deliver_due_once(session_factory, settings, clock, resolve=lambda due: slow)
    )
    try:
        await asyncio.wait_for(asked.wait(), timeout=5)
        today = Split(ex_date=TODAY, ratio_from=1, ratio_to=2, source=MAIN)
        fake.set_splits(SYMBOL, [NEW_SPLIT, today])
        second = await asyncio.wait_for(splits.sync(ref), timeout=5)
        assert second.notices == 1 and not sending.done()
    finally:
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


async def test_a_split_stored_without_its_notice_is_announced_by_the_next_sync(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    # The app stopped between storing the split and writing its notice.
    store_split(session_factory, ref.instrument_id, NEW_SPLIT)
    assert announced_at(session_factory, ref.instrument_id) == [None]
    fake.set_splits(SYMBOL, [NEW_SPLIT])

    synced = await splits.sync(ref)

    # Not new to this sync, and announced by it all the same.
    assert (synced.result.new_splits, synced.notices) == ((), 1)
    assert bodies(session_factory) == [BODY]
    assert announced_at(session_factory, ref.instrument_id) == [NOON]
    assert (await splits.sync(ref)).notices == 0
    await send_due(phone)
    assert phone.sent == [(TITLE, BODY, None)]
    assert len(log_rows(session_factory)) == 2


async def test_a_split_whose_source_could_not_be_asked_is_announced_from_what_is_stored(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    buy(session_factory, ref, 100)
    store_split(session_factory, ref.instrument_id, NEW_SPLIT)
    fake.broken["get_splits"] = ProviderUnavailable("down")
    synced = await splits.sync(ref)
    assert synced.result.splits_error is not None and synced.notices == 1
    assert bodies(session_factory) == [BODY]


async def test_a_split_that_changed_nothing_is_judged_once_and_never_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    assert (await splits.sync(ref)).notices == 0
    assert announced_at(session_factory, ref.instrument_id) == [NOON]
    assert log_rows(session_factory) == []

    # A trade from before the split, typed in afterwards: the page that took it said so.
    buy(session_factory, ref, 100)
    clock.advance(hours=1)
    assert (await splits.sync(ref)).notices == 0
    assert announced_at(session_factory, ref.instrument_id) == [NOON]
    assert log_rows(session_factory) == []


async def test_a_split_too_old_to_announce_is_judged_once(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    buy(session_factory, ref, 100, on=date(2019, 5, 6))
    fake.set_splits(SYMBOL, [OLD_SPLITS[1], SPLIT])
    assert (await splits.sync(ref)).notices == 0
    assert announced_at(session_factory, ref.instrument_id) == [NOON, NOON]


async def test_a_split_typed_by_hand_is_never_announced(
    splits: SplitsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    buy(session_factory, ref, 100)
    stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    assert announced_at(session_factory, ref.instrument_id) == [NOON]
    clock.advance(hours=1)
    assert (await splits.sync(ref)).notices == 0
    assert log_rows(session_factory) == []
    assert announced_at(session_factory, ref.instrument_id) == [NOON]


@pytest.mark.parametrize("change", ["correct", "ignore_and_restore"])
async def test_a_split_the_user_changes_before_its_notice_is_never_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    change: str,
) -> None:
    buy(session_factory, ref, 100)
    store_split(session_factory, ref.instrument_id, NEW_SPLIT)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    if change == "correct":
        await splits.correct(ref.instrument_id, EX_DATE, 1, 4)
        assert announced_at(session_factory, ref.instrument_id) == [NOON]
    else:
        await splits.ignore(ref.instrument_id, EX_DATE)
        assert announced_at(session_factory, ref.instrument_id) == [NOON]
        await splits.restore(ref.instrument_id, EX_DATE)
    assert (await splits.sync(ref)).notices == 0
    assert log_rows(session_factory) == []


async def test_a_change_by_the_user_keeps_the_time_a_split_was_announced(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    clock.advance(hours=1)
    await splits.correct(ref.instrument_id, EX_DATE, 1, 4)
    assert announced_at(session_factory, ref.instrument_id) == [NOON]


async def test_a_split_before_its_day_is_neither_announced_nor_judged(
    splits: SplitsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    buy(session_factory, ref, 100)
    # Stored by an older version, which stored a split before its day.
    tomorrow = Split(ex_date=date(2026, 3, 13), ratio_from=1, ratio_to=3, source=MAIN)
    store_split(session_factory, ref.instrument_id, tomorrow)

    assert (await splits.sync(ref)).notices == 0
    assert announced_at(session_factory, ref.instrument_id) == [None]
    assert log_rows(session_factory) == []

    clock.advance(days=1)
    assert (await splits.sync(ref)).notices == 1
    assert announced_at(session_factory, ref.instrument_id) == [NOON + timedelta(days=1)]
    assert bodies(session_factory) == [
        "ZZZT split 3 for 1 on 13 Mar 2026. Your 100 shares are now 300."
    ]


async def test_a_dividend_is_never_looked_at_for_a_notice(
    splits: SplitsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    buy(session_factory, ref, 100)
    with session_factory.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=ref.instrument_id,
                type="dividend",
                ex_date=EX_DATE,
                amount=D("0.5"),
                currency="EUR",
                source=MAIN,
                status="applied",
                detected_at=NOON,
            )
        )
    assert (await splits.sync(ref)).notices == 0
    with session_factory() as session:
        assert session.scalars(select(CorporateAction.announced_at)).all() == [None]
    assert log_rows(session_factory) == []


async def test_a_failed_push_of_a_split_is_tried_again(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    broken = FakeNotifier(channel="phone", fail_with=DeliveryError("made-up"))
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)

    assert await send_due(broken) == Sent(delivered=0, failed=1, given_up=0)
    (failed,) = log_rows(session_factory, "phone")
    assert (failed.delivered, failed.attempts) == (False, 1)
    assert failed.next_attempt_at == NOON + timedelta(minutes=1)
    # Not due yet, and no sync makes it so or writes it again.
    assert (await splits.sync(ref)).notices == 0
    assert await send_due(phone) == Sent(delivered=0, failed=0, given_up=0)

    clock.advance(minutes=1)
    assert await send_due(phone) == Sent(delivered=1, failed=0, given_up=0)
    (sent,) = log_rows(session_factory, "phone")
    assert (sent.delivered, sent.attempts, sent.next_attempt_at) == (True, 2, None)
    assert phone.sent == [(TITLE, BODY, None)]
    assert len(log_rows(session_factory, IN_APP_CHANNEL)) == 1


async def test_a_split_that_has_not_happened_yet_changes_nothing_until_its_day(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    alert_id = stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    tomorrow = Split(ex_date=date(2026, 3, 13), ratio_from=1, ratio_to=3, source=MAIN)
    fake.set_splits(SYMBOL, [tomorrow])

    early = await splits.sync(ref)

    assert (early.result.new_splits, early.alerts_rescaled, early.notices) == ((), 0, 0)
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)
    assert await held(holdings) == D("100")
    assert log_rows(session_factory) == [] and phone.sent == []

    clock.advance(days=1)
    on_the_day = await splits.sync(ref)

    assert (on_the_day.result.new_splits, on_the_day.alerts_rescaled) == ((tomorrow,), 1)
    assert on_the_day.notices == 1
    assert target(session_factory, alert_id) == (D("300"), D("900"), tomorrow.ex_date)
    assert await held(holdings) == D("300")
    assert bodies(session_factory) == [
        "ZZZT split 3 for 1 on 13 Mar 2026. Your 100 shares are now 300, "
        "and 1 alert target was moved."
    ]
    assert (await splits.sync(ref)).notices == 0
    await send_due(phone)
    assert len(phone.sent) == 1


async def test_a_future_split_an_older_version_stored_scales_nothing_before_its_day(
    splits: SplitsService,
    holdings: HoldingsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    clock: ManualClock,
) -> None:
    buy(session_factory, ref, 100)
    alert_id = stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    tomorrow = Split(ex_date=date(2026, 3, 13), ratio_from=1, ratio_to=3, source=MAIN)
    store_split(session_factory, ref.instrument_id, tomorrow)

    assert (await splits.sync(ref)).alerts_rescaled == 0
    assert target(session_factory, alert_id) == (D("900"), D("900"), None)
    assert await held(holdings) == D("100")

    clock.advance(days=1)
    assert await held(holdings) == D("300")
    assert (await splits.sync(ref)).alerts_rescaled == 1
    assert target(session_factory, alert_id) == (D("300"), D("900"), tomorrow.ex_date)


async def test_a_split_listed_twice_in_one_answer_scales_the_shares_once(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    two_days_before = Split(ex_date=date(2026, 3, 9), ratio_from=1, ratio_to=3, source=MAIN)
    fake.set_splits(SYMBOL, [two_days_before, NEW_SPLIT])

    synced = await splits.sync(ref)

    assert synced.result.new_splits == (two_days_before,)
    # Three times as many, not nine.
    assert await held(holdings) == D("300")
    await send_due(phone)
    assert synced.notices == 1 and len(phone.sent) == 1


async def test_a_corrected_split_reported_again_a_day_later_is_not_applied_twice(
    splits: SplitsService,
    holdings: HoldingsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    await splits.sync(ref)
    await splits.correct(ref.instrument_id, EX_DATE, 1, 2)
    assert await held(holdings) == D("200")

    # The source keeps its 3 for 1, and moves it to today.
    fake.set_splits(SYMBOL, [Split(ex_date=TODAY, ratio_from=1, ratio_to=3, source=MAIN)])
    synced = await splits.sync(ref)

    assert synced.result.new_splits == () and synced.notices == 0
    assert await held(holdings) == D("200")
    assert shown(session_factory, ref.instrument_id) == ["changed"]
    await send_due(phone)
    assert len(phone.sent) == 1


async def test_a_split_is_announced_before_its_history_is_fetched_again(
    splits: SplitsService,
    history: HistoryService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
    send_due: SendDue,
) -> None:
    """Were the app to stop after the split is stored, it is never new again: so the
    notice is written as soon as the targets are, and is left to be sent whatever
    comes after."""
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [NEW_SPLIT])
    discard = history.discard
    calls: list[int] = []

    async def failing_the_second_time(instrument_id: int) -> None:
        calls.append(instrument_id)
        if len(calls) == 2:
            raise RuntimeError("made-up")
        await discard(instrument_id)

    monkeypatch.setattr(history, "discard", failing_the_second_time)

    with pytest.raises(RuntimeError):
        await splits.sync(ref)

    assert bodies(session_factory) == [BODY]
    await send_due(phone)
    assert phone.sent == [(TITLE, BODY, None)]


def test_a_split_ignored_since_it_was_stored_is_not_announced(
    splits: SplitsService, session_factory: sessionmaker[Session], ref: InstrumentRef
) -> None:
    """Another process may ignore it between this one's storing it and its notice."""
    buy(session_factory, ref, 100)
    store_ignored(session_factory, ref.instrument_id, EX_DATE, 3)
    assert splits._write_notices(ref.instrument_id) == 0
    assert log_rows(session_factory) == []


async def test_a_split_the_user_types_or_changes_is_not_announced(
    splits: SplitsService,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
) -> None:
    buy(session_factory, ref, 100)
    stored_alert(session_factory, ref.instrument_id, "900", LAST_MONTH)
    await splits.add_manual(ref.instrument_id, A_MANUAL_DAY, 1, 3)
    await splits.correct(ref.instrument_id, A_MANUAL_DAY, 1, 4)
    await splits.ignore(ref.instrument_id, A_MANUAL_DAY)
    await splits.restore(ref.instrument_id, A_MANUAL_DAY)
    assert log_rows(session_factory) == [] and phone.sent == []


# --- the guard before an alert fires ------------------------------------------------------


@pytest.fixture
def guard(splits: SplitsService, settings: Settings, clock: ManualClock) -> SplitGuard:
    return SplitGuard(splits, load_exchange_table(settings.data_dir), settings, clock)


def quote(ref: InstrumentRef, price: str, prev_close: str | None = "100") -> Quote:
    return Quote(
        instrument_id=ref.instrument_id,
        price=D(price),
        currency="EUR",
        prev_close=None if prev_close is None else D(prev_close),
        as_of=NOON,
        market_state=None,
        source=MAIN,
    )


def on_exchange(ref: InstrumentRef, mic: str) -> InstrumentRef:
    return InstrumentRef(ref.instrument_id, ref.kind, mic, ref.symbols)


def test_the_guard_acts_on_a_move_of_more_than_forty_percent() -> None:
    assert D("0.40") == SPLIT_GUARD_MOVE


async def test_the_guard_wants_a_sync_on_the_first_fire_of_the_exchanges_day(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef
) -> None:
    new_york = on_exchange(ref, "XNYS")
    small = quote(ref, "101")
    # Never synced since the app started.
    assert guard.wanted(ref, small)
    assert guard.wanted(new_york, small)

    # Synced at half past seven in the evening of 11 March in New York.
    clock.moment = datetime(2026, 3, 11, 23, 30, tzinfo=UTC)
    assert await guard.check(ref) == "checked"
    assert not guard.wanted(ref, small)
    assert not guard.wanted(new_york, small)

    # Half past midnight UTC: a new day for a stock with no exchange, not yet in New York.
    clock.moment = datetime(2026, 3, 12, 0, 30, tzinfo=UTC)
    assert guard.wanted(ref, small)
    assert not guard.wanted(new_york, small)

    # Half past midnight in New York.
    clock.moment = datetime(2026, 3, 12, 4, 30, tzinfo=UTC)
    assert guard.wanted(new_york, small)


async def test_once_synced_today_a_small_move_needs_no_sync(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef
) -> None:
    await guard.check(ref)
    clock.advance(minutes=600)
    assert not guard.wanted(ref, quote(ref, "101"))
    assert not guard.wanted(ref, quote(ref, "70"))


async def test_a_move_past_forty_percent_wants_a_sync_again_after_the_wait(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef, settings: Settings
) -> None:
    assert settings.split_guard_minutes == 30
    await guard.check(ref)
    assert not guard.wanted(ref, quote(ref, "59"))

    clock.advance(minutes=30)
    assert not guard.wanted(ref, quote(ref, "59"))

    clock.advance(minutes=1)
    assert guard.wanted(ref, quote(ref, "59"))
    assert not guard.wanted(ref, quote(ref, "61"))
    # A consolidation moves the price the other way.
    assert guard.wanted(ref, quote(ref, "141"))
    assert not guard.wanted(ref, quote(ref, "139"))

    # And once synced again, not until the wait is over again.
    await guard.check(ref)
    assert not guard.wanted(ref, quote(ref, "59"))


async def test_the_wait_is_the_setting(
    splits: SplitsService, settings: Settings, clock: ManualClock, ref: InstrumentRef
) -> None:
    patient = SplitGuard(
        splits,
        load_exchange_table(settings.data_dir),
        settings.model_copy(update={"split_guard_minutes": 90}),
        clock,
    )
    await patient.check(ref)
    clock.advance(minutes=90)
    assert not patient.wanted(ref, quote(ref, "59"))
    clock.advance(minutes=1)
    assert patient.wanted(ref, quote(ref, "59"))


async def test_exactly_forty_percent_is_not_past_it(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef
) -> None:
    await guard.check(ref)
    clock.advance(minutes=31)
    assert not guard.wanted(ref, quote(ref, "60"))
    assert not guard.wanted(ref, quote(ref, "140"))
    assert guard.wanted(ref, quote(ref, "59.999999"))
    assert guard.wanted(ref, quote(ref, "140.000001"))


async def test_an_unknown_previous_close_counts_as_a_large_move(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef
) -> None:
    await guard.check(ref)
    assert not guard.wanted(ref, quote(ref, "100", None))
    clock.advance(minutes=31)
    assert guard.wanted(ref, quote(ref, "100", None))
    assert guard.wanted(ref, quote(ref, "100", "0"))
    assert guard.wanted(ref, quote(ref, "100", "-1"))


@pytest.mark.parametrize("kind", ["crypto", "index", "fx"])
def test_crypto_is_never_guarded(
    guard: SplitGuard, ref: InstrumentRef, kind: Literal["crypto", "index", "fx"]
) -> None:
    coin = InstrumentRef(ref.instrument_id, kind, None, ref.symbols)
    # Never synced, and halved.
    assert not guard.wanted(coin, quote(ref, "50"))
    assert not guard.wanted(coin, quote(ref, "50", None))
    assert set(SPLITTABLE) == {"share", "etf", "fund"}


async def test_a_check_syncs_the_splits_and_rescales(
    guard: SplitGuard,
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
) -> None:
    alert_id = stored_alert(session_factory, ref.instrument_id, "900")
    fake.set_splits(SYMBOL, [SPLIT])

    assert await guard.check(ref) == "checked"

    assert target(session_factory, alert_id) == (D("300"), D("900"), SPLIT.ex_date)
    assert splits.synced_at(ref.instrument_id) == NOON


@pytest.mark.parametrize(
    "error", [ProviderUnavailable("down"), RateLimited("slow down"), AuthError("no")]
)
@pytest.mark.parametrize("dividends_too", [False, True])
async def test_splits_that_could_not_be_fetched_are_tried_later(
    guard: SplitGuard,
    fake: Breakable,
    ref: InstrumentRef,
    error: ProviderError,
    dividends_too: bool,
) -> None:
    fake.broken["get_splits"] = error
    if dividends_too:
        # Neither question could be asked: the sync raises what the splits failed with.
        fake.broken["get_dividends"] = error

    assert await guard.check(ref) == "try_later"
    assert guard.wanted(ref, quote(ref, "101"))


@pytest.mark.parametrize("error", [SymbolNotSupported(SYMBOL), CapabilityNotSupported("splits")])
@pytest.mark.parametrize("dividends_too", [False, True])
async def test_splits_no_provider_has_cannot_be_known(
    guard: SplitGuard,
    fake: Breakable,
    ref: InstrumentRef,
    error: ProviderError,
    dividends_too: bool,
) -> None:
    fake.broken["get_splits"] = error
    if dividends_too:
        fake.broken["get_dividends"] = error

    assert await guard.check(ref) == "cannot_know"


async def test_with_no_provider_in_use_for_splits_they_cannot_be_known(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    history: HistoryService,
    ref: InstrumentRef,
) -> None:
    router, _registry = wired(settings, clock, [])
    exchanges = load_exchange_table(settings.data_dir)
    actions = CorporateActionsService(router, session_factory, history, clock)
    service = SplitsService(session_factory, actions, history, exchanges, settings, clock)

    assert await SplitGuard(service, exchanges, settings, clock).check(ref) == "cannot_know"


def minutes_later(clock: ManualClock, minutes: int) -> None:
    clock.moment = NOON + timedelta(minutes=minutes)


async def held_every_two_minutes(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef, first: int, last: int
) -> None:
    """Asked every two minutes from ``first`` to ``last`` minutes after noon, as the
    alert check asks, and held each time."""
    for minute in range(first, last + 1, 2):
        minutes_later(clock, minute)
        assert await guard.check(ref) == "try_later", minute
        guard.run_over([ref.instrument_id], [ref.instrument_id])


async def test_the_guard_gives_up_once_it_has_held_for_an_hour(
    guard: SplitGuard, fake: Breakable, clock: ManualClock, ref: InstrumentRef
) -> None:
    # G28, from noon: 58 minutes is held, 60 is not.
    fake.broken["get_splits"] = ProviderUnavailable("down")

    await held_every_two_minutes(guard, clock, ref, 0, 58)
    minutes_later(clock, 60)
    assert await guard.check(ref) == "gave_up"
    # And goes on giving up, for as long as it is asked and gets no answer.
    minutes_later(clock, 62)
    assert await guard.check(ref) == "gave_up"
    # It has not been answered: the splits are still wanted.
    assert guard.wanted(ref, quote(ref, "101"))


async def test_the_hour_is_the_settings_to_change(
    splits: SplitsService,
    fake: Breakable,
    clock: ManualClock,
    ref: InstrumentRef,
    settings: Settings,
) -> None:
    impatient = SplitGuard(
        splits,
        load_exchange_table(settings.data_dir),
        settings.model_copy(update={"split_guard_hold_minutes": 10}),
        clock,
    )
    fake.broken["get_splits"] = ProviderUnavailable("down")

    assert await impatient.check(ref) == "try_later"
    minutes_later(clock, 9)
    assert await impatient.check(ref) == "try_later"
    minutes_later(clock, 10)
    assert await impatient.check(ref) == "gave_up"


@pytest.mark.parametrize(
    "answer,error", [("checked", None), ("cannot_know", SymbolNotSupported(SYMBOL))]
)
async def test_an_answer_starts_the_hour_again(
    guard: SplitGuard,
    fake: Breakable,
    clock: ManualClock,
    ref: InstrumentRef,
    answer: str,
    error: ProviderError | None,
) -> None:
    down = ProviderUnavailable("down")
    fake.broken["get_splits"] = down
    await held_every_two_minutes(guard, clock, ref, 0, 28)

    minutes_later(clock, 30)
    if error is None:
        del fake.broken["get_splits"]
    else:
        fake.broken["get_splits"] = error
    assert await guard.check(ref) == answer

    # Down again two minutes later: an hour from then, not from noon.
    fake.broken["get_splits"] = down
    await held_every_two_minutes(guard, clock, ref, 32, 90)
    minutes_later(clock, 92)
    assert await guard.check(ref) == "gave_up"


async def test_a_run_with_a_price_that_did_not_ask_starts_the_hour_again(
    guard: SplitGuard, fake: Breakable, clock: ManualClock, ref: InstrumentRef
) -> None:
    # Ruling 106 as amended: the hour is one of being held at every run that could judge.
    fake.broken["get_splits"] = ProviderUnavailable("down")
    await held_every_two_minutes(guard, clock, ref, 0, 30)

    # A run in which the stock had a price and no alert on it was due.
    minutes_later(clock, 32)
    guard.run_over([], [ref.instrument_id])

    await held_every_two_minutes(guard, clock, ref, 34, 92)
    minutes_later(clock, 94)
    assert await guard.check(ref) == "gave_up"


async def test_a_run_without_a_price_leaves_the_hour_running(
    guard: SplitGuard, fake: Breakable, clock: ManualClock, ref: InstrumentRef
) -> None:
    # A source that refuses the splits is left alone, and then has no price either:
    # every other run asks nothing. That is no reason to start again.
    fake.broken["get_splits"] = ProviderUnavailable("down")
    for minute in range(0, 60, 4):
        minutes_later(clock, minute)
        assert await guard.check(ref) == "try_later", minute
        guard.run_over([ref.instrument_id], [ref.instrument_id])
        minutes_later(clock, minute + 2)
        guard.run_over([], [])

    minutes_later(clock, 60)
    assert await guard.check(ref) == "gave_up"


async def test_a_night_between_two_holds_starts_the_hour_again(
    guard: SplitGuard, fake: Breakable, clock: ManualClock, ref: InstrumentRef
) -> None:
    # Held until 16:59, and no price all night: no run cleared the count. Held again
    # at 09:30, sixteen and a half hours on, is the first minute of a new wait.
    fake.broken["get_splits"] = ProviderUnavailable("down")
    await held_every_two_minutes(guard, clock, ref, 241, 299)
    for minute in range(301, 1290, 60):
        minutes_later(clock, minute)
        guard.run_over([], [])

    minutes_later(clock, 1290)
    assert await guard.check(ref) == "try_later"
    await held_every_two_minutes(guard, clock, ref, 1292, 1348)
    minutes_later(clock, 1350)
    assert await guard.check(ref) == "gave_up"


async def test_the_gap_that_starts_the_hour_again_grows_with_the_time_between_checks(
    splits: SplitsService,
    fake: Breakable,
    clock: ManualClock,
    ref: InstrumentRef,
    settings: Settings,
) -> None:
    # Checked every ten minutes: half an hour without being held is the gap, not ten.
    slow = SplitGuard(
        splits,
        load_exchange_table(settings.data_dir),
        settings.model_copy(update={"alert_interval_seconds": 600}),
        clock,
    )
    fake.broken["get_splits"] = ProviderUnavailable("down")

    for minute in (0, 30, 60):
        minutes_later(clock, minute)
        assert await slow.check(ref) == ("gave_up" if minute == 60 else "try_later")
    minutes_later(clock, 91)
    assert await slow.check(ref) == "try_later"


async def test_a_fault_in_the_sync_leaves_the_hour_running(
    guard: SplitGuard,
    splits: SplitsService,
    fake: Breakable,
    clock: ManualClock,
    ref: InstrumentRef,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake.broken["get_splits"] = ProviderUnavailable("down")
    await held_every_two_minutes(guard, clock, ref, 0, 28)

    async def faulty(ref: InstrumentRef) -> SplitSync:
        raise RuntimeError("no provider's answer")

    minutes_later(clock, 30)
    with monkeypatch.context() as patched:
        patched.setattr(splits, "sync", faulty)
        with pytest.raises(RuntimeError):
            await guard.check(ref)
    # The run asked, and got no answer of either kind.
    guard.run_over([ref.instrument_id], [ref.instrument_id])

    await held_every_two_minutes(guard, clock, ref, 32, 58)
    minutes_later(clock, 60)
    assert await guard.check(ref) == "gave_up"


async def test_a_fault_that_is_no_providers_answer_gets_out_of_the_check(
    guard: SplitGuard, ref: InstrumentRef
) -> None:
    with pytest.raises(ValueError, match="stored instruments only"):
        await guard.check(InstrumentRef(0, "share", None, ref.symbols))


async def test_a_re_arm_wants_the_splits_whatever_the_thirty_minutes_say(
    guard: SplitGuard, clock: ManualClock, ref: InstrumentRef
) -> None:
    # R-F3: fetched a minute ago and a small move, which asks nothing before a fire.
    await guard.check(ref)
    clock.advance(minutes=1)
    small = quote(ref, "101")
    assert not guard.wanted(ref, small)
    assert not guard.wanted(ref, small, rearming=False)
    assert guard.wanted(ref, small, rearming=True)


@pytest.mark.parametrize("kind", ["crypto", "index", "fx"])
def test_a_re_arm_of_what_cannot_split_wants_nothing(
    guard: SplitGuard, ref: InstrumentRef, kind: Literal["crypto", "index", "fx"]
) -> None:
    coin = InstrumentRef(ref.instrument_id, kind, None, ref.symbols)
    assert not guard.wanted(coin, quote(ref, "50"), rearming=True)


# --- one split's notice at a time (plan 6, task 15: T9-m2, ruling 148) ---------------------

# Nine days before NEW_SPLIT: the 100 shares are 200 after it, and 600 after both.
EARLIER_SPLIT = Split(ex_date=date(2026, 3, 2), ratio_from=1, ratio_to=2, source=MAIN)
EARLIER_BODY = "ZZZT split 2 for 1 on 2 Mar 2026. Your 100 shares are now 200."
LATER_BODY = "ZZZT split 3 for 1 on 11 Mar 2026. Your 200 shares are now 600."


def judged_all_but(splits: SplitsService, ex_date: date) -> Callable[..., tuple[str, str]]:
    """The service's own wording of a notice, which raises for the split on ``ex_date``."""
    real = splits._notice

    def notice(instrument: Instrument, split: Split, *rest: Any) -> tuple[str, str]:
        if split.ex_date == ex_date:
            raise RuntimeError("the row with ZZZT in it")
        return real(instrument, split, *rest)

    return notice


async def test_one_split_that_cannot_be_judged_does_not_hold_back_another(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [EARLIER_SPLIT, NEW_SPLIT])
    monkeypatch.setattr(splits, "_notice", judged_all_but(splits, EARLIER_SPLIT.ex_date))

    with caplog.at_level(logging.WARNING, logger="stocker.services.splits"):
        synced = await splits.sync(ref)

    # The count is of the notices written.
    assert synced.notices == 1
    assert bodies(session_factory) == [LATER_BODY]
    assert [row.body for row in log_rows(session_factory, phone.channel)] == [LATER_BODY]
    assert announced_at(session_factory, ref.instrument_id) == [None, NOON]
    # Said once, by the class of the error alone: its text may repeat what it worked on.
    said = [record.getMessage() for record in caplog.records]
    assert said == [
        f"A split of instrument {ref.instrument_id} could not be announced (RuntimeError)"
    ]
    # The sync is one all the same: the targets are scaled by both splits.
    assert splits.synced_at(ref.instrument_id) == NOON


async def test_the_one_held_back_is_announced_by_a_later_sync(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    ref: InstrumentRef,
    phone: FakeNotifier,
    send_due: SendDue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [EARLIER_SPLIT, NEW_SPLIT])
    with monkeypatch.context() as patched:
        patched.setattr(splits, "_notice", judged_all_but(splits, EARLIER_SPLIT.ex_date))
        assert (await splits.sync(ref)).notices == 1
        # As long as it cannot be judged it is left, and the other is not written again.
        assert (await splits.sync(ref)).notices == 0
    assert bodies(session_factory) == [LATER_BODY]

    synced = await splits.sync(ref)

    assert synced.notices == 1
    assert bodies(session_factory) == [LATER_BODY, EARLIER_BODY]
    assert announced_at(session_factory, ref.instrument_id) == [NOON, NOON]
    assert (await splits.sync(ref)).notices == 0
    await send_due(phone)
    assert [body for _title, body, _url in phone.sent] == [LATER_BODY, EARLIER_BODY]
    assert len(log_rows(session_factory)) == 4


async def test_a_notice_that_fails_halfway_leaves_nothing_of_itself(
    splits: SplitsService,
    fake: Breakable,
    session_factory: sessionmaker[Session],
    settings: Settings,
    ref: InstrumentRef,
    phone: FakeNotifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ruling 148, on the real engine: a notice and its waiting rows are one unit."""
    save_notifier(
        session_factory, settings, "house", "https://ha.example/api/webhook/s3cr3t", "webhook"
    )
    buy(session_factory, ref, 100)
    fake.set_splits(SYMBOL, [EARLIER_SPLIT, NEW_SPLIT])
    real = splits_module.enqueue
    written: list[int] = []

    def enqueue_then_fail(session: Session, entry: NotificationLog, *rest: Any) -> int:
        """The entry and every waiting row are in the database, and then it fails."""
        added: int = real(session, entry, *rest)
        session.flush()
        if entry.body == EARLIER_BODY:
            written.append(len(session.scalars(select(NotificationLog)).all()))
            raise RuntimeError("after the rows were written")
        return added

    with monkeypatch.context() as patched:
        patched.setattr(splits_module, "enqueue", enqueue_then_fail)
        synced = await splits.sync(ref)

    # The entry, and a row for the phone and for the house, were there when it failed.
    assert written == [3]
    assert synced.notices == 1
    # Nothing of the first is left: no entry, no waiting row, and it is not judged.
    rows = log_rows(session_factory)
    assert [(row.channel, row.body) for row in rows] == [
        (IN_APP_CHANNEL, LATER_BODY),
        (phone.channel, LATER_BODY),
        ("house", LATER_BODY),
    ]
    assert announced_at(session_factory, ref.instrument_id) == [None, NOON]

    # The next sync writes it whole.
    assert (await splits.sync(ref)).notices == 1
    assert [(row.channel, row.body) for row in log_rows(session_factory)[3:]] == [
        (IN_APP_CHANNEL, EARLIER_BODY),
        (phone.channel, EARLIER_BODY),
        ("house", EARLIER_BODY),
    ]
    assert announced_at(session_factory, ref.instrument_id) == [NOON, NOON]
