"""The rate book: every rate a set of figures needs, fetched once, and why one is missing.

The provider is a ``FakeProvider`` under a made-up id, and every rate is made up.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from stored_data import MAIN, Breakable, ManualClock, named, wired

from stocker.config import Settings
from stocker.db.models import FxRateRow
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.gains import Rate
from stocker.domain.types import FxRate
from stocker.services.fx import FutureDay, FxService
from stocker.services.ratebook import RateBook

D = Decimal
# A day long past: its rates are final.
DAY = date(2024, 1, 10)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> Breakable:
    fake = named(MAIN, clock)
    # It knows dollars to euros, and nothing the other way round.
    fake.set_historical_rate("USD", "EUR", DAY, D("0.90"))
    fake.set_rate("USD", "EUR", D("0.92"))
    return fake


@pytest.fixture
def fx(
    session_factory: sessionmaker[Session], settings: Settings, clock: ManualClock, fake: Breakable
) -> FxService:
    router, _registry = wired(settings, clock, [fake])
    return FxService(router, session_factory, settings, clock)


@pytest.fixture
def book(fx: FxService) -> RateBook:
    return RateBook(fx)


class _Refusing:
    """An exchange-rate service that raises one error for everything it is asked."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def live(self, base: str, quote: str) -> FxRate:
        raise self._error

    async def historical(self, base: str, quote: str, on: date) -> FxRate:
        raise self._error

    def is_final(self, on: date) -> bool:
        return True


async def test_each_rate_is_asked_for_once(book: RateBook, fake: Breakable) -> None:
    needed = [("USD", "EUR", DAY), ("USD", "EUR", None), ("USD", "EUR", DAY)]
    await book.load(needed)
    await book.load(needed)
    assert sorted(fake.calls, key=repr) == [
        ("get_historical", ("USD", "EUR", DAY)),
        ("get_rates", ("USD", "EUR")),
    ]
    assert book.historical("USD", "EUR", DAY) == Rate(D("0.90"), DAY)
    assert book.live("USD", "EUR") == Rate(D("0.92"), fake._today(), live=True)


async def test_a_rate_for_today_is_provisional_and_one_for_last_week_is_not(
    book: RateBook,
    fake: Breakable,
    clock: ManualClock,
    fx: FxService,
    session_factory: sessionmaker[Session],
) -> None:
    today = clock.now().date()
    yesterday, last_week = today - timedelta(days=1), today - timedelta(days=7)
    for day in (today, yesterday, last_week):
        fake.set_historical_rate("USD", "EUR", day, D("0.91"))
    await book.load([("USD", "EUR", day) for day in (today, yesterday, last_week)])
    assert not fx.is_final(today) and not fx.is_final(yesterday) and fx.is_final(last_week)
    assert book.historical("USD", "EUR", today) == Rate(D("0.91"), today, provisional=True)
    assert book.historical("USD", "EUR", yesterday) == Rate(D("0.91"), yesterday, provisional=True)
    assert book.historical("USD", "EUR", last_week) == Rate(D("0.91"), last_week)
    # A rate that is not final is stored nowhere, by the book or for it.
    with session_factory() as session:
        stored = session.scalars(select(FxRateRow).where(FxRateRow.kind == "daily")).all()
        assert [row.on_date for row in stored] == [last_week]


async def test_a_rate_carries_the_day_it_is_really_from(book: RateBook, fake: Breakable) -> None:
    saturday, friday = date(2024, 1, 13), date(2024, 1, 12)
    fake.set_historical_rate("USD", "EUR", saturday, D("0.93"), rate_date=friday)
    await book.load([("USD", "EUR", saturday)])
    assert book.historical("USD", "EUR", saturday) == Rate(D("0.93"), friday)


async def test_a_pair_no_provider_carries_is_none_and_is_not_asked_the_other_way_round(
    book: RateBook, fake: Breakable
) -> None:
    # The fake knows only USD to EUR.
    await book.load([("EUR", "USD", DAY), ("EUR", "USD", None)])
    assert book.historical("EUR", "USD", DAY) is None
    assert book.why_missing("EUR", "USD", DAY) == "none"
    assert book.live("EUR", "USD") is None and book.why_missing("EUR", "USD", None) == "none"
    assert ("get_historical", ("USD", "EUR", DAY)) not in fake.calls
    assert ("get_rates", ("USD", "EUR")) not in fake.calls
    # No other pair was tried either: one question each, as it was needed.
    assert sorted(fake.calls, key=repr) == [
        ("get_historical", ("EUR", "USD", DAY)),
        ("get_rates", ("EUR", "USD")),
    ]


async def test_an_outage_is_later_not_none(book: RateBook, fake: Breakable) -> None:
    fake.fail_all(ProviderUnavailable("down"))
    await book.load([("USD", "EUR", DAY), ("USD", "EUR", None)])
    assert book.historical("USD", "EUR", DAY) is None and book.live("USD", "EUR") is None
    assert book.why_missing("USD", "EUR", DAY) == "later"
    assert book.why_missing("USD", "EUR", None) == "later"
    # It is not asked again by the same book, and what it said is not remembered as "none".
    asked = len(fake.calls)
    await book.load([("USD", "EUR", DAY)])
    assert len(fake.calls) == asked


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (SymbolNotSupported("x"), "none"),
        (CapabilityNotSupported("x"), "none"),
        (FutureDay("in the future"), "none"),
        (ProviderUnavailable("x"), "later"),
        (RateLimited("x"), "later"),
        (AuthError("x"), "later"),
        # Whatever else a provider may say is no proof that there is no rate.
        (ProviderError("x"), "later"),
    ],
)
async def test_what_each_refusal_settles_as(error: Exception, why: str) -> None:
    book = RateBook(_Refusing(error))  # type: ignore[arg-type]
    await book.load([("USD", "EUR", DAY), ("USD", "EUR", None)])
    assert book.historical("USD", "EUR", DAY) is None and book.live("USD", "EUR") is None
    assert book.why_missing("USD", "EUR", DAY) == why
    assert book.why_missing("USD", "EUR", None) == why


async def test_an_unexpected_value_error_is_not_read_as_no_rate() -> None:
    # Only a day that has not begun anywhere is "no rate". Any other ValueError is a
    # fault, and a fault read as "none" would leave a figure out and blame the sources.
    book = RateBook(_Refusing(ValueError("a fault of our own")))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="a fault of our own"):
        await book.load([("USD", "EUR", DAY)])
    assert not issubclass(ValueError, FutureDay) and issubclass(FutureDay, ValueError)


async def test_a_day_that_has_not_begun_anywhere_is_none(
    book: RateBook, clock: ManualClock
) -> None:
    ahead = clock.now().date() + timedelta(days=2)
    await book.load([("USD", "EUR", ahead)])
    assert book.historical("USD", "EUR", ahead) is None
    assert book.why_missing("USD", "EUR", ahead) == "none"


async def test_a_rate_that_was_never_loaded_reads_as_later(book: RateBook, fake: Breakable) -> None:
    assert book.historical("USD", "EUR", DAY) is None and book.live("USD", "EUR") is None
    assert book.why_missing("USD", "EUR", DAY) == "later"
    assert book.why_missing("USD", "EUR", None) == "later"
    assert fake.calls == []


async def test_a_daily_rate_standing_in_for_a_current_one_says_so(
    book: RateBook, fake: Breakable, clock: ManualClock
) -> None:
    published = clock.now().date() - timedelta(days=1)
    fake.set_rate("USD", "EUR", D("0.92"), rate_date=published, live=False)
    await book.load([("USD", "EUR", None)])
    rate = book.live("USD", "EUR")
    assert rate == Rate(D("0.92"), published, live=False)
    assert rate is not None and not rate.provisional
