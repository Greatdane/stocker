"""Exchange rates: what is asked, what is kept, and the date each rate carries.

Every provider here is a ``FakeProvider`` under a made-up id, and every rate is made up.
The fakes are set to answer as the real sources were found to: a source that blends
many central banks dates a Saturday as that Saturday when one of them published, and
gives an earlier date only when none did.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import MAIN, SECOND, Breakable, ManualClock, named, wired

from stocker.config import Settings
from stocker.db.models import FxRateKind, FxRateRow
from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import FxRate
from stocker.providers.ratelimit import LocallyThrottled
from stocker.services.fx import FxService

# Noon on Friday 13 November 2026.
NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
TODAY = NOW.date()
FRIDAY = date(2026, 11, 6)
SATURDAY = date(2026, 11, 7)
RATE = Decimal("191.42")
OTHER = Decimal("190.1")


@pytest.fixture
def clock() -> ManualClock:
    clock = ManualClock()
    clock.moment = NOW
    return clock


@pytest.fixture
def a(clock: ManualClock) -> Breakable:
    return named(MAIN, clock)


@pytest.fixture
def b(clock: ManualClock) -> Breakable:
    return named(SECOND, clock)


def service(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    providers: list[Breakable],
) -> FxService:
    router, _registry = wired(settings, clock, providers)
    return FxService(router, session_factory, settings, clock)


@pytest.fixture
def fx(
    session_factory: sessionmaker[Session],
    settings: Settings,
    clock: ManualClock,
    a: Breakable,
    b: Breakable,
) -> FxService:
    return service(session_factory, settings, clock, [a, b])


def rows(session_factory: sessionmaker[Session]) -> list[Any]:
    """Every stored rate as (base, quote, kind, on_date, rate_date, rate, provider)."""
    with session_factory() as session:
        return [
            (r.base, r.quote, r.kind, r.on_date, r.rate_date, r.rate, r.provider)
            for r in session.scalars(select(FxRateRow).order_by(FxRateRow.id))
        ]


def add_row(
    session_factory: sessionmaker[Session],
    kind: FxRateKind,
    on: date,
    rate: Decimal,
    *,
    rate_date: date | None = None,
    base: str = "GBP",
    quote: str = "JPY",
) -> None:
    with session_factory.begin() as session:
        session.add(
            FxRateRow(
                base=base,
                quote=quote,
                kind=kind,
                on_date=on,
                rate_date=on if rate_date is None else rate_date,
                rate=rate,
                provider=SECOND,
                fetched_at=NOW - timedelta(days=30),
            )
        )


def seconds(clock: ManualClock, count: float) -> None:
    clock.moment += timedelta(seconds=count)


def down() -> ProviderUnavailable:
    return ProviderUnavailable("down")


# --- the same currency ----------------------------------------------------------------------


async def test_same_currency_is_one_without_asking(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    live = await fx.live("GBP", "GBP")
    many = await fx.live_many("GBP", ["GBP"])
    past = await fx.historical("GBP", "GBP", SATURDAY)

    assert (live.rate, live.rate_date, live.live, live.source) == (
        Decimal(1),
        TODAY,
        True,
        "identity",
    )
    assert many == {"GBP": live}
    assert (past.rate, past.rate_date, past.live, past.source) == (
        Decimal(1),
        SATURDAY,
        True,
        "identity",
    )
    assert a.calls == b.calls == []
    assert rows(session_factory) == []


# --- live -----------------------------------------------------------------------------------


async def test_live_rate_is_cached_for_fifteen_minutes(
    fx: FxService, a: Breakable, clock: ManualClock
) -> None:
    a.set_rate("GBP", "JPY", RATE)

    first = await fx.live("GBP", "JPY")
    seconds(clock, 899)
    assert await fx.live("GBP", "JPY") == first
    assert len(a.calls) == 1

    seconds(clock, 2)
    await fx.live("GBP", "JPY")
    assert len(a.calls) == 2


async def test_cache_age_comes_from_settings(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, a: Breakable
) -> None:
    fx = service(
        session_factory, settings.model_copy(update={"fx_live_cache_seconds": 0}), clock, [a]
    )
    a.set_rate("GBP", "JPY", RATE)

    await fx.live("GBP", "JPY")
    await fx.live("GBP", "JPY")

    assert len(a.calls) == 2


async def test_live_rate_is_stored_as_the_pairs_one_live_row(
    fx: FxService, a: Breakable, clock: ManualClock, session_factory: sessionmaker[Session]
) -> None:
    add_row(session_factory, "daily", FRIDAY, OTHER)
    add_row(session_factory, "live", FRIDAY, OTHER, base="EUR")
    a.set_rate("GBP", "JPY", RATE)
    await fx.live("GBP", "JPY")
    clock.advance(days=1)
    a.set_rate("GBP", "JPY", OTHER)

    await fx.live("GBP", "JPY")

    tomorrow = TODAY + timedelta(days=1)
    assert rows(session_factory) == [
        ("GBP", "JPY", "daily", FRIDAY, FRIDAY, OTHER, SECOND),
        ("EUR", "JPY", "live", FRIDAY, FRIDAY, OTHER, SECOND),
        ("GBP", "JPY", "live", tomorrow, tomorrow, OTHER, MAIN),
    ]


async def test_daily_source_standing_in_for_live_says_so(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.fail_all(down())
    b.set_rate("GBP", "JPY", RATE, rate_date=date(2026, 11, 12), live=False)

    rate = await fx.live("GBP", "JPY")

    assert (rate.live, rate.rate_date, rate.source) == (False, date(2026, 11, 12), SECOND)


async def test_a_live_answer_dated_too_long_ago_is_passed_over(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.set_rate("GBP", "JPY", OTHER, rate_date=TODAY - timedelta(days=8), live=False)
    b.set_rate("GBP", "JPY", RATE, rate_date=TODAY - timedelta(days=7), live=False)

    rate = await fx.live("GBP", "JPY")

    assert (rate.rate, rate.rate_date, rate.source) == (RATE, TODAY - timedelta(days=7), SECOND)


async def test_every_live_source_down_serves_the_last_stored_rate_marked_not_live(
    fx: FxService, a: Breakable, b: Breakable, clock: ManualClock
) -> None:
    a.set_rate("GBP", "JPY", RATE)
    first = await fx.live("GBP", "JPY")
    assert first.live is True
    clock.advance(days=2)
    a.fail_all(down())
    b.fail_all(RateLimited("refused"))

    rate = await fx.live("GBP", "JPY")

    assert (rate.rate, rate.rate_date, rate.live, rate.source, rate.fetched_at) == (
        RATE,
        TODAY,
        False,
        MAIN,
        NOW,
    )


async def test_a_stored_rate_served_in_an_outage_is_not_remembered_as_fetched(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    add_row(session_factory, "live", TODAY, OTHER)
    a.fail_all(down())
    b.fail_all(down())
    assert (await fx.live("GBP", "JPY")).rate == OTHER
    a.fail_all(None)
    a.set_rate("GBP", "JPY", RATE)

    rate = await fx.live("GBP", "JPY")

    assert (rate.rate, rate.live) == (RATE, True)


async def test_every_live_source_down_serves_the_newest_stored_rate_of_either_kind(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    add_row(session_factory, "live", TODAY - timedelta(days=5), OTHER)
    # Asked for a Saturday, answered with Friday's: it is Friday's rate.
    add_row(
        session_factory,
        "daily",
        TODAY - timedelta(days=2),
        RATE,
        rate_date=TODAY - timedelta(days=3),
    )
    add_row(session_factory, "daily", TODAY - timedelta(days=1), Decimal("3"), quote="USD")
    a.fail_all(down())
    b.fail_all(down())

    rate = await fx.live("GBP", "JPY")

    assert (rate.rate, rate.rate_date, rate.live, rate.source) == (
        RATE,
        TODAY - timedelta(days=3),
        False,
        SECOND,
    )


async def test_every_live_source_down_and_nothing_stored_raises(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.fail_all(down())
    b.fail_all(down())

    with pytest.raises(ProviderUnavailable):
        await fx.live("GBP", "JPY")
    assert await fx.live_many("GBP", ["JPY"]) == {}


async def test_a_stored_rate_from_too_long_ago_does_not_stand_in(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    add_row(session_factory, "live", TODAY - timedelta(days=8), RATE)
    a.fail_all(down())
    b.fail_all(down())

    with pytest.raises(ProviderUnavailable):
        await fx.live("GBP", "JPY")


async def test_how_long_a_rate_may_stand_in_comes_from_settings(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, a: Breakable
) -> None:
    fx = service(
        session_factory, settings.model_copy(update={"fx_max_rate_age_days": 10}), clock, [a]
    )
    add_row(session_factory, "live", TODAY - timedelta(days=10), RATE)
    a.fail_all(down())

    assert (await fx.live("GBP", "JPY")).rate_date == TODAY - timedelta(days=10)


async def test_live_many_asks_once_for_all(
    fx: FxService, a: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_rate("GBP", "JPY", RATE)
    a.set_rate("GBP", "USD", Decimal("1.31"))
    add_row(session_factory, "live", TODAY, Decimal("1.15"), quote="EUR")

    rates = await fx.live_many("GBP", ["JPY", "USD", "GBP", "EUR", "CHF", "JPY"])

    assert a.calls == [("get_rates", ("GBP", "JPY", "USD", "EUR", "CHF"))]
    assert {quote: (rate.rate, rate.live, rate.source) for quote, rate in rates.items()} == {
        "JPY": (RATE, True, MAIN),
        "USD": (Decimal("1.31"), True, MAIN),
        "GBP": (Decimal(1), True, "identity"),
        # No provider had it: the stored one, which is not live.
        "EUR": (Decimal("1.15"), False, SECOND),
    }


async def test_live_many_asks_only_for_what_is_not_fresh(fx: FxService, a: Breakable) -> None:
    a.set_rate("GBP", "JPY", RATE)
    a.set_rate("GBP", "USD", Decimal("1.31"))
    await fx.live("GBP", "JPY")

    rates = await fx.live_many("GBP", ["JPY", "USD"])

    assert a.calls[1:] == [("get_rates", ("GBP", "USD"))]
    assert set(rates) == {"JPY", "USD"}


async def test_two_live_requests_at_once_ask_once(fx: FxService, a: Breakable) -> None:
    a.set_rate("GBP", "JPY", RATE)

    first, second = await asyncio.gather(fx.live("GBP", "JPY"), fx.live("GBP", "JPY"))

    assert first == second
    assert len(a.calls) == 1


@pytest.mark.parametrize(("base", "quote"), [("GBP", "GBp"), ("GBp", "GBP"), ("GBP", "QQQ")])
async def test_what_is_not_a_currency_in_its_major_unit_is_refused_without_asking(
    fx: FxService, a: Breakable, base: str, quote: str
) -> None:
    with pytest.raises(SymbolNotSupported):
        await fx.live(base, quote)
    with pytest.raises(SymbolNotSupported):
        await fx.historical(base, quote, SATURDAY)
    assert a.calls == []


async def test_one_bad_code_does_not_cost_the_others_their_rate(
    fx: FxService, a: Breakable
) -> None:
    a.set_rate("GBP", "JPY", RATE)

    rates = await fx.live_many("GBP", ["JPY", "GBp", "QQQ"])

    assert set(rates) == {"JPY"}
    assert a.calls == [("get_rates", ("GBP", "JPY"))]


async def test_a_pair_is_asked_as_given_never_turned_round_or_put_together(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    for provider in (a, b):
        provider.set_rate("JPY", "GBP", Decimal("0.0052"))
        provider.set_rate("GBP", "USD", Decimal("1.31"))
        provider.set_rate("USD", "JPY", Decimal("146"))
        provider.set_historical_rate("JPY", "GBP", SATURDAY, Decimal("0.0052"))

    with pytest.raises(SymbolNotSupported):
        await fx.live("GBP", "JPY")
    with pytest.raises(SymbolNotSupported):
        await fx.historical("GBP", "JPY", SATURDAY)

    assert a.calls == b.calls
    assert a.calls == [
        ("get_rates", ("GBP", "JPY")),
        ("get_historical", ("GBP", "JPY", SATURDAY)),
    ]


# --- historical -----------------------------------------------------------------------------


async def test_saturday_gets_fridays_rate_and_says_friday(
    fx: FxService, a: Breakable, session: Session
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE, rate_date=FRIDAY)

    rate = await fx.historical("GBP", "JPY", SATURDAY)

    assert (rate.rate, rate.rate_date, rate.live) == (RATE, FRIDAY, False)
    row = session.scalars(select(FxRateRow)).one()
    assert (row.on_date, row.rate_date, row.kind, row.provider) == (
        SATURDAY,
        FRIDAY,
        "daily",
        MAIN,
    )


async def test_a_saturday_the_source_dates_as_saturday_says_saturday(
    fx: FxService, a: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE)

    rate = await fx.historical("GBP", "JPY", SATURDAY)

    assert (rate.rate_date, rate.live, rate.source) == (SATURDAY, False, MAIN)
    assert rows(session_factory) == [("GBP", "JPY", "daily", SATURDAY, SATURDAY, RATE, MAIN)]


async def test_first_source_down_the_seconds_rate_carries_its_own_date(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    # Christmas Day: the second source has the rate of the day before.
    holiday = date(2025, 12, 25)
    a.fail_all(down())
    b.set_historical_rate("GBP", "JPY", holiday, RATE, rate_date=date(2025, 12, 24))

    rate = await fx.historical("GBP", "JPY", holiday)

    assert (rate.rate, rate.rate_date, rate.live, rate.source) == (
        RATE,
        date(2025, 12, 24),
        False,
        SECOND,
    )


async def test_a_stored_historical_rate_is_never_fetched_again(
    fx: FxService,
    a: Breakable,
    b: Breakable,
    clock: ManualClock,
    settings: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE, rate_date=FRIDAY)
    first = await fx.historical("GBP", "JPY", SATURDAY)
    asked = list(a.calls)

    # The source has changed its mind, a year has passed and the process was restarted.
    a.set_historical_rate("GBP", "JPY", SATURDAY, OTHER)
    clock.advance(days=365)
    assert await fx.historical("GBP", "JPY", SATURDAY) == first
    restarted = service(session_factory, settings, clock, [a, b])
    assert await restarted.historical("GBP", "JPY", SATURDAY) == first
    a.fail_all(down())
    assert await fx.historical("GBP", "JPY", SATURDAY) == first

    assert a.calls == asked
    assert b.calls == []
    assert rows(session_factory) == [("GBP", "JPY", "daily", SATURDAY, FRIDAY, RATE, MAIN)]


async def test_a_rate_from_too_long_before_the_day_is_passed_over(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, OTHER, rate_date=SATURDAY - timedelta(days=8))
    b.set_historical_rate("GBP", "JPY", SATURDAY, RATE, rate_date=SATURDAY - timedelta(days=7))

    rate = await fx.historical("GBP", "JPY", SATURDAY)

    assert (rate.rate, rate.rate_date, rate.source) == (
        RATE,
        SATURDAY - timedelta(days=7),
        SECOND,
    )


async def test_a_rate_dated_after_the_day_is_passed_over(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, OTHER, rate_date=SATURDAY + timedelta(days=1))
    b.set_historical_rate("GBP", "JPY", SATURDAY, RATE)

    rate = await fx.historical("GBP", "JPY", SATURDAY)

    assert (rate.rate, rate.rate_date, rate.source) == (RATE, SATURDAY, SECOND)
    assert rows(session_factory) == [("GBP", "JPY", "daily", SATURDAY, SATURDAY, RATE, SECOND)]


async def test_no_source_with_a_rate_from_near_the_day_is_no_rate(
    fx: FxService, a: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, OTHER, rate_date=SATURDAY - timedelta(days=30))

    with pytest.raises(SymbolNotSupported):
        await fx.historical("GBP", "JPY", SATURDAY)
    assert rows(session_factory) == []


async def test_a_future_day_is_refused(fx: FxService, a: Breakable, clock: ManualClock) -> None:
    in_two_days = TODAY + timedelta(days=2)
    a.set_historical_rate("GBP", "JPY", in_two_days, RATE)

    with pytest.raises(ValueError, match="future"):
        await fx.historical("GBP", "JPY", in_two_days)
    with pytest.raises(ValueError, match="future"):
        await fx.historical("GBP", "GBP", in_two_days)
    assert a.calls == []


async def test_a_day_begun_somewhere_but_not_in_utc_is_answered_under_the_rates_true_date(
    fx: FxService, a: Breakable, clock: ManualClock, session_factory: sessionmaker[Session]
) -> None:
    # 21:30 UTC on Friday is 10:30 on Saturday in Auckland.
    clock.moment = datetime(2026, 11, 13, 21, 30, tzinfo=UTC)
    local_today = TODAY + timedelta(days=1)
    a.set_historical_rate("GBP", "JPY", local_today, RATE, rate_date=TODAY)

    rate = await fx.historical("GBP", "JPY", local_today)

    assert (rate.rate, rate.rate_date, rate.live, rate.source) == (RATE, TODAY, False, MAIN)
    assert rows(session_factory) == []
    with pytest.raises(ValueError, match="future"):
        await fx.historical("GBP", "JPY", TODAY + timedelta(days=2))


async def test_a_day_that_has_begun_nowhere_yet_is_refused(
    fx: FxService, a: Breakable, clock: ManualClock
) -> None:
    # 09:59 UTC is 23:59 of the same date at fourteen hours ahead: tomorrow is nowhere yet.
    clock.moment = datetime(2026, 11, 13, 9, 59, tzinfo=UTC)
    with pytest.raises(ValueError, match="future"):
        await fx.historical("GBP", "JPY", TODAY + timedelta(days=1))

    clock.moment = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
    a.set_historical_rate("GBP", "JPY", TODAY + timedelta(days=1), RATE, rate_date=TODAY)
    assert (await fx.historical("GBP", "JPY", TODAY + timedelta(days=1))).rate_date == TODAY


@pytest.mark.parametrize("days_ago", [0, 1])
async def test_a_rate_for_a_day_not_yet_final_is_given_but_not_stored(
    fx: FxService,
    a: Breakable,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
    days_ago: int,
) -> None:
    on = TODAY - timedelta(days=days_ago)
    a.set_historical_rate("GBP", "JPY", on, OTHER)

    first = await fx.historical("GBP", "JPY", on)
    assert (first.rate, first.rate_date, first.live) == (OTHER, on, False)
    assert rows(session_factory) == []

    # Not asked again at every look.
    seconds(clock, 899)
    assert await fx.historical("GBP", "JPY", on) == first
    assert len(a.calls) == 1

    # The source's figure for the day has moved on, and that is the one given now.
    a.set_historical_rate("GBP", "JPY", on, RATE)
    seconds(clock, 2)
    assert (await fx.historical("GBP", "JPY", on)).rate == RATE
    assert rows(session_factory) == []

    # Once the day is two days past, what the source says is kept for good.
    clock.advance(days=2)
    assert (await fx.historical("GBP", "JPY", on)).rate == RATE
    assert rows(session_factory) == [("GBP", "JPY", "daily", on, on, RATE, MAIN)]


async def test_how_long_until_a_day_is_final_comes_from_settings(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, a: Breakable
) -> None:
    fx = service(
        session_factory, settings.model_copy(update={"fx_final_after_days": 4}), clock, [a]
    )
    for days_ago in (3, 4):
        on = TODAY - timedelta(days=days_ago)
        a.set_historical_rate("GBP", "JPY", on, RATE)
        await fx.historical("GBP", "JPY", on)

    assert [row[3] for row in rows(session_factory)] == [TODAY - timedelta(days=4)]


async def test_an_outage_is_not_kept_as_no_rate(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE)
    a.fail_all(down())
    b.fail_all(down())

    with pytest.raises(ProviderUnavailable):
        await fx.historical("GBP", "JPY", SATURDAY)
    assert rows(session_factory) == []

    a.fail_all(None)
    assert (await fx.historical("GBP", "JPY", SATURDAY)).rate == RATE


async def test_sources_left_alone_after_a_refusal_say_so(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.fail_all(RateLimited("refused"))
    b.fail_all(RateLimited("refused"))
    with pytest.raises(RateLimited):
        await fx.historical("GBP", "JPY", SATURDAY)

    with pytest.raises(LocallyThrottled):
        await fx.historical("GBP", "JPY", SATURDAY)
    assert len(a.calls) == len(b.calls) == 1


async def test_two_requests_for_one_day_at_once_ask_once(
    fx: FxService, a: Breakable, session_factory: sessionmaker[Session]
) -> None:
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE)

    first, second = await asyncio.gather(
        fx.historical("GBP", "JPY", SATURDAY), fx.historical("GBP", "JPY", SATURDAY)
    )

    assert first == second
    assert len(a.calls) == 1
    assert len(rows(session_factory)) == 1


async def test_a_rate_for_a_past_day_is_never_called_live(
    fx: FxService, a: Breakable, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def says_live(base: str, quote: str, on: date) -> FxRate:
        return FxRate(
            base=base, quote=quote, rate=RATE, rate_date=on, live=True, source=MAIN, fetched_at=NOW
        )

    monkeypatch.setattr(a, "get_historical", says_live)

    assert (await fx.historical("GBP", "JPY", SATURDAY)).live is False
    assert (await fx.historical("GBP", "JPY", TODAY)).live is False


async def test_a_rate_is_a_decimal_from_end_to_end(fx: FxService, a: Breakable) -> None:
    a.set_rate("GBP", "JPY", RATE)
    a.set_historical_rate("GBP", "JPY", SATURDAY, RATE)

    live = await fx.live("GBP", "JPY")
    stored = await fx.historical("GBP", "JPY", SATURDAY)
    again = await fx.historical("GBP", "JPY", SATURDAY)

    for rate in (live, stored, again):
        assert isinstance(rate, FxRate)
        assert type(rate.rate) is Decimal
        assert rate.rate == RATE


# --- a pair nobody carries is not an outage --------------------------------------------------


async def test_a_pair_no_provider_carries_is_not_known_and_that_is_no_outage(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    a.set_rate("GBP", "USD", RATE)

    with pytest.raises(SymbolNotSupported):
        await fx.live("GBP", "JPY")
    # Both answered: they were asked, and neither has it.
    assert [call[0] for call in a.calls + b.calls] == ["get_rates", "get_rates"]
    assert await fx.live_many("GBP", ["JPY"]) == {}


async def test_a_pair_one_provider_lacks_while_the_other_is_down_is_an_outage(
    fx: FxService, a: Breakable, b: Breakable
) -> None:
    b.fail_all(down())
    with pytest.raises(ProviderUnavailable):
        await fx.live("GBP", "JPY")

    b.fail_all(None)
    a.fail_all(down())
    with pytest.raises(ProviderUnavailable):
        await fx.live("GBP", "JPY")


async def test_a_refusal_stays_a_refusal_when_no_rate_is_to_be_had(
    fx: FxService, a: Breakable, b: Breakable, clock: ManualClock
) -> None:
    a.fail_all(RateLimited("made-up refusal"))
    with pytest.raises(RateLimited):
        await fx.live("GBP", "JPY")
    # Now ``a`` is being left alone, which is no answer about the pair either.
    a.fail_all(None)
    with pytest.raises(RateLimited):
        await fx.live("GBP", "JPY")


async def test_a_stored_rate_still_stands_in_for_a_pair_nobody_answers_for(
    fx: FxService, a: Breakable, b: Breakable, session_factory: sessionmaker[Session]
) -> None:
    add_row(session_factory, "daily", FRIDAY, OTHER)
    rate = await fx.live("GBP", "JPY")
    assert (rate.rate, rate.live) == (OTHER, False)


async def test_no_provider_in_use_for_rates_is_an_outage(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock
) -> None:
    with pytest.raises(ProviderUnavailable):
        await service(session_factory, settings, clock, []).live("GBP", "JPY")


def test_a_day_is_final_once_it_is_far_enough_past(fx: FxService) -> None:
    assert not fx.is_final(TODAY + timedelta(days=1))
    assert not fx.is_final(TODAY)
    assert not fx.is_final(TODAY - timedelta(days=1))
    assert fx.is_final(TODAY - timedelta(days=2))
    assert fx.is_final(TODAY - timedelta(days=10))
