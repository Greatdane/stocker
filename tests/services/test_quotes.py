"""The quote service: what is fetched, what is answered from memory, and what is kept.

Every provider here is a ``FakeProvider`` under a made-up id, and every symbol and
price is made up.
"""

import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, get_args

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Instrument, InstrumentSymbol, QuoteCache
from stocker.domain.errors import ProviderUnavailable, SymbolNotSupported
from stocker.domain.types import Capability
from stocker.providers.fake import FakeProvider
from stocker.providers.health import HealthBoard
from stocker.providers.ratelimit import Limits, RateLimiter
from stocker.providers.registry import Credit, ProviderSpec, Registry, load_registry
from stocker.providers.router import InstrumentRef, ProviderRouter
from stocker.services.provider_config import Chains
from stocker.services.quotes import QuoteService

START = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
ALL: frozenset[Capability] = frozenset(get_args(Capability))
MAIN = "made_up_main"
# Its terms let its quotes be kept for a day at most.
SHORT = "made_up_short"
# It asks not to be asked for the same quote more than once in five minutes.
SLOW = "made_up_slow"
SLOW_SECONDS = 300


class ManualClock:
    def __init__(self) -> None:
        self.moment = START

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


def named(provider_id: str, clock: ManualClock) -> FakeProvider:
    class Named(FakeProvider):
        id = provider_id
        display_name = provider_id.replace("_", " ").title()

    return Named(clock)


def spec(
    provider: FakeProvider,
    storage: Literal["permanent", "cache_24h"] = "permanent",
    quote_cache_seconds: int | None = None,
) -> ProviderSpec:
    return ProviderSpec(
        id=provider.id,
        display_name=provider.display_name,
        requires_api_key=False,
        capabilities=ALL,
        factory=lambda _context: provider,
        limits=Limits(per_minute=600, burst=100),
        storage=storage,
        quote_cache_seconds=quote_cache_seconds,
    )


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def fake(clock: ManualClock) -> FakeProvider:
    return named(MAIN, clock)


@pytest.fixture
def short(clock: ManualClock) -> FakeProvider:
    return named(SHORT, clock)


@pytest.fixture
def slow(clock: ManualClock) -> FakeProvider:
    return named(SLOW, clock)


@pytest.fixture
def cache_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"quote_cache_seconds": 60})


@pytest.fixture
def quotes(
    session_factory: sessionmaker[Session],
    cache_settings: Settings,
    clock: ManualClock,
    fake: FakeProvider,
    short: FakeProvider,
    slow: FakeProvider,
) -> QuoteService:
    """A service over three providers. Which one a ref is asked of is the ref's own doing:
    each is asked only for the instruments it has a symbol for."""
    registry = Registry(
        [spec(fake), spec(short, storage="cache_24h"), spec(slow, quote_cache_seconds=SLOW_SECONDS)]
    )
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=cache_settings.backoff_initial_seconds),
        backoff_max=timedelta(seconds=cache_settings.backoff_max_seconds),
        backoff_ceiling=timedelta(hours=cache_settings.backoff_ceiling_hours),
    )
    router = ProviderRouter(
        {provider.id: provider for provider in (fake, short, slow)},
        registry,
        Chains(default=dict.fromkeys(ALL, (MAIN, SHORT, SLOW)), per_exchange={}, per_kind={}),
        limiter,
        HealthBoard(clock),
        batch_size=cache_settings.quote_batch_size,
    )
    return QuoteService(router, session_factory, registry, cache_settings, clock)


def stored_ref(
    session_factory: sessionmaker[Session], provider_id: str, symbol: str
) -> InstrumentRef:
    """A ref for an instrument that is stored, known to ``provider_id`` as ``symbol``."""
    with session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker=symbol,
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=START,
        )
        session.add(instrument)
        session.flush()
        session.add(
            InstrumentSymbol(instrument_id=instrument.id, provider=provider_id, symbol=symbol)
        )
        return InstrumentRef(instrument.id, "share", None, {provider_id: symbol})


def quote_calls(provider: FakeProvider) -> list[tuple[object, ...]]:
    return [args for method, args in provider.calls if method == "get_quotes"]


def cached(session_factory: sessionmaker[Session]) -> list[QuoteCache]:
    with session_factory() as session:
        return list(session.scalars(select(QuoteCache).order_by(QuoteCache.instrument_id)))


async def test_fresh_quote_is_not_fetched_again(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")

    first = await quotes.get([ref])
    clock.advance(59)
    fake.set_quote("ZZZT", Decimal("13.00"), "EUR")
    second = await quotes.get([ref])
    assert len(fake.calls) == 1
    assert second.quotes[ref.instrument_id] == first.quotes[ref.instrument_id]
    assert second.failures == {}

    clock.advance(2)
    third = await quotes.get([ref])
    assert len(fake.calls) == 2
    assert third.quotes[ref.instrument_id].price == Decimal("13.00")


async def test_a_quote_exactly_as_old_as_the_cache_age_is_fetched_again(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    await quotes.get([ref])
    clock.advance(60)
    await quotes.get([ref])
    assert len(fake.calls) == 2


async def test_max_age_zero_always_fetches(
    quotes: QuoteService, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    for _ in range(3):
        await quotes.get([ref], max_age=timedelta(0))
    assert len(fake.calls) == 3


async def test_a_cache_age_of_zero_in_the_settings_always_fetches(
    quotes: QuoteService,
    fake: FakeProvider,
    cache_settings: Settings,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    quotes._settings = cache_settings.model_copy(update={"quote_cache_seconds": 0})
    for _ in range(3):
        await quotes.get([ref])
    assert len(fake.calls) == 3


async def test_a_given_max_age_outranks_the_cache_age(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    await quotes.get([ref])
    clock.advance(600)
    await quotes.get([ref], max_age=timedelta(seconds=601))
    assert len(fake.calls) == 1
    await quotes.get([ref], max_age=timedelta(seconds=600))
    assert len(fake.calls) == 2


async def test_only_what_is_not_fresh_is_asked_for_in_one_call(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    first = stored_ref(session_factory, MAIN, "ZZZA")
    second = stored_ref(session_factory, MAIN, "ZZZB")
    third = stored_ref(session_factory, MAIN, "ZZZC")
    for symbol in ("ZZZA", "ZZZB", "ZZZC"):
        fake.set_quote(symbol, Decimal("12.50"), "EUR")
    await quotes.get([first])
    clock.advance(30)

    batch = await quotes.get([first, second, third])

    assert quote_calls(fake) == [("ZZZA",), ("ZZZB", "ZZZC")]
    assert set(batch.quotes) == {first.instrument_id, second.instrument_id, third.instrument_id}
    assert batch.failures == {}


async def test_nothing_asked_for_asks_nobody(quotes: QuoteService, fake: FakeProvider) -> None:
    batch = await quotes.get([])
    assert (batch.quotes, batch.failures) == ({}, {})
    assert fake.calls == []


async def test_fetched_quotes_reach_the_table(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    as_of = START - timedelta(minutes=5)
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR", as_of=as_of, prev_close=Decimal("12.10"))

    await quotes.get([ref])

    (row,) = cached(session_factory)
    assert (row.instrument_id, row.price, row.currency) == (
        ref.instrument_id,
        Decimal("12.50"),
        "EUR",
    )
    assert (row.prev_close, row.provider) == (Decimal("12.10"), MAIN)
    assert (row.as_of, row.fetched_at) == (as_of, START)

    # A later quote takes the earlier one's place.
    clock.advance(61)
    fake.set_quote("ZZZT", Decimal("12.80"), "EUR")
    await quotes.get([ref])
    (row,) = cached(session_factory)
    assert (row.price, row.prev_close) == (Decimal("12.80"), None)
    assert row.as_of == row.fetched_at == START + timedelta(seconds=61)


async def test_a_failed_symbol_is_not_remembered(
    quotes: QuoteService, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    gone = stored_ref(session_factory, MAIN, "ZZZG")
    good = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    fake.fail("ZZZG", ProviderUnavailable("ZZZG"))

    for _ in range(2):
        batch = await quotes.get([gone, good])
        assert set(batch.quotes) == {good.instrument_id}
        assert isinstance(batch.failures[gone.instrument_id], ProviderUnavailable)

    assert quotes.remembered(gone.instrument_id) is None
    # Asked again the second time, while the quote that came is answered from memory.
    assert quote_calls(fake) == [("ZZZG", "ZZZT"), ("ZZZG",)]
    assert [row.instrument_id for row in cached(session_factory)] == [good.instrument_id]


async def test_an_unknown_symbol_fails_and_is_asked_again(
    quotes: QuoteService, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZN")
    for _ in range(2):
        batch = await quotes.get([ref])
        assert isinstance(batch.failures[ref.instrument_id], SymbolNotSupported)
    assert len(fake.calls) == 2


async def test_an_instrument_that_is_not_saved_is_never_remembered_or_written(
    quotes: QuoteService, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    fake.set_quote("ZZZA", Decimal("12.50"), "EUR")
    fake.set_quote("ZZZB", Decimal("99"), "EUR")
    for instrument_id in (0, -1):
        first = await quotes.get([InstrumentRef(instrument_id, "share", None, {MAIN: "ZZZA"})])
        # The same id stands for another symbol in the next call, and gets its own price.
        second = await quotes.get([InstrumentRef(instrument_id, "share", None, {MAIN: "ZZZB"})])
        assert first.quotes[instrument_id].price == Decimal("12.50")
        assert second.quotes[instrument_id].price == Decimal("99")
        assert quotes.remembered(instrument_id) is None
    assert len(fake.calls) == 4
    assert cached(session_factory) == []


async def test_unsaved_instruments_in_one_call_each_get_their_own_price(
    quotes: QuoteService, fake: FakeProvider
) -> None:
    fake.set_quote("ZZZA", Decimal("12.50"), "EUR")
    fake.set_quote("ZZZB", Decimal("99"), "EUR")
    batch = await quotes.get(
        [
            InstrumentRef(-1, "share", None, {MAIN: "ZZZA"}),
            InstrumentRef(-2, "share", None, {MAIN: "ZZZB"}),
        ]
    )
    assert {i: q.price for i, q in batch.quotes.items()} == {
        -1: Decimal("12.50"),
        -2: Decimal("99"),
    }


async def test_a_24_hour_provider_is_forgotten_after_24_hours(
    quotes: QuoteService,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    await quotes.get([ref])

    clock.advance(24 * 3600)
    kept = quotes.remembered(ref.instrument_id)
    assert kept is not None and kept.price == Decimal("25000")
    assert await quotes.purge_expired() == 0
    assert len(cached(session_factory)) == 1

    clock.advance(1)
    assert quotes.remembered(ref.instrument_id) is None
    assert await quotes.purge_expired() == 1
    assert cached(session_factory) == []
    assert await quotes.purge_expired() == 0


async def test_a_24_hour_quote_past_its_time_is_never_answered_from_memory(
    quotes: QuoteService,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    await quotes.get([ref])
    clock.advance(24 * 3600 + 1)
    short.fail_all(ProviderUnavailable("down"))

    # However old a quote the caller would have settled for.
    batch = await quotes.get([ref], max_age=timedelta(days=7))

    assert batch.quotes == {}
    assert isinstance(batch.failures[ref.instrument_id], ProviderUnavailable)


async def test_purging_forgets_in_memory_too(
    quotes: QuoteService,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    await quotes.get([ref])
    clock.advance(24 * 3600 + 1)
    assert await quotes.purge_expired() == 1
    assert ref.instrument_id not in quotes._memory


async def test_a_permanent_provider_is_kept(
    quotes: QuoteService,
    fake: FakeProvider,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    kept = stored_ref(session_factory, MAIN, "ZZZT")
    gone = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    await quotes.get([kept, gone])

    clock.advance(48 * 3600)

    remembered = quotes.remembered(kept.instrument_id)
    assert remembered is not None and remembered.price == Decimal("12.50")
    # Only the other provider's row goes.
    assert await quotes.purge_expired() == 1
    assert [row.instrument_id for row in cached(session_factory)] == [kept.instrument_id]
    assert await quotes.purge_expired() == 0


async def test_storing_any_quote_deletes_what_may_not_be_kept_any_longer(
    quotes: QuoteService,
    fake: FakeProvider,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    """No scheduler and no purge at start-up: as when only the command line is ever run."""
    old_short = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    old_main = stored_ref(session_factory, MAIN, "ZZZT")
    fresh_short = stored_ref(session_factory, SHORT, "ZZY-EUR")
    later = stored_ref(session_factory, MAIN, "ZZZU")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    short.set_quote("ZZY-EUR", Decimal("1800"), "EUR")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    fake.set_quote("ZZZU", Decimal("7"), "EUR")
    await quotes.get([old_short, old_main])
    clock.advance(24 * 3600 - 60)
    await quotes.get([fresh_short])
    assert len(cached(session_factory)) == 3  # nothing is a day old yet

    clock.advance(61)
    await quotes.get([later])

    # The short-lived provider's old row is gone. Its fresh one stays, and so does the
    # row of the provider whose quotes may be kept, however old.
    assert [row.instrument_id for row in cached(session_factory)] == [
        old_main.instrument_id,
        fresh_short.instrument_id,
        later.instrument_id,
    ]
    assert await quotes.purge_expired() == 0


async def test_a_short_lived_row_exactly_a_day_old_is_still_kept_when_another_is_stored(
    quotes: QuoteService,
    fake: FakeProvider,
    short: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    old = stored_ref(session_factory, SHORT, "ZZZ-EUR")
    later = stored_ref(session_factory, MAIN, "ZZZT")
    short.set_quote("ZZZ-EUR", Decimal("25000"), "EUR")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    await quotes.get([old])

    clock.advance(24 * 3600)
    await quotes.get([later])

    assert len(cached(session_factory)) == 2


async def test_provider_cache_age_outranks_the_setting(
    quotes: QuoteService,
    slow: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, SLOW, "ZZZ-USD")
    slow.set_quote("ZZZ-USD", Decimal("25000"), "USD")
    await quotes.get([ref])
    clock.advance(120)
    await quotes.get([ref])
    assert len(slow.calls) == 1
    clock.advance(SLOW_SECONDS - 120)
    await quotes.get([ref])
    assert len(slow.calls) == 2


async def test_a_clock_set_back_does_not_keep_a_quote_fresh_for_ever(
    quotes: QuoteService,
    fake: FakeProvider,
    clock: ManualClock,
    session_factory: sessionmaker[Session],
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    await quotes.get([ref])
    clock.advance(-3600)
    await quotes.get([ref])
    assert len(fake.calls) == 2


async def test_a_failed_write_is_logged_and_the_quote_still_comes(
    quotes: QuoteService,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    ref = stored_ref(session_factory, MAIN, "ZZZT")
    fake.set_quote("ZZZT", Decimal("12.50"), "EUR")
    with session_factory.begin() as session:
        session.execute(text("DROP TABLE quotes_cache"))

    batch = await quotes.get([ref])

    assert batch.quotes[ref.instrument_id].price == Decimal("12.50")
    kept = quotes.remembered(ref.instrument_id)
    assert kept is not None and kept.price == Decimal("12.50")
    (warning,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "could not be saved" in warning and "OperationalError" in warning
    # Only the class of the error: its text repeats the statement.
    assert "quotes_cache" not in warning


async def test_source_name_is_the_providers_display_name(quotes: QuoteService) -> None:
    assert quotes.source_name(MAIN) == "Made Up Main"
    # A source nobody registered is shown as it calls itself, rather than not at all.
    assert quotes.source_name("made_up_stranger") == "made_up_stranger"


@pytest.mark.parametrize("where,shown", [("beside_prices", True), ("settings", False)])
async def test_price_credit_is_the_credit_a_source_asks_for_beside_its_prices(
    quotes: QuoteService, where: Literal["settings", "beside_prices"], shown: bool
) -> None:
    credit = Credit("Prices by Nobody", "https://example.invalid", where)
    specs = quotes._registry._specs
    specs[MAIN] = dataclasses.replace(specs[MAIN], credit=credit)

    assert quotes.price_credit(MAIN) == (credit if shown else None)
    # A source that asks for none, and one nobody registered.
    assert quotes.price_credit(SLOW) is None
    assert quotes.price_credit("made_up_stranger") is None


async def test_providers_for_names_who_can_be_asked_in_order(quotes: QuoteService) -> None:
    both = InstrumentRef(1, "share", None, {SLOW: "ZZZ-USD", MAIN: "ZZZT"})
    assert quotes.providers_for(both) == (MAIN, SLOW)
    assert quotes.providers_for(InstrumentRef(2, "share", None, {"made_up_stranger": "ZZZ"})) == ()
    assert quotes.providers_for(InstrumentRef(3, "share", None, {})) == ()


# --- CoinGecko's terms, with its real spec ------------------------------------------

COINGECKO = "coingecko"


def over_coingecko(
    session_factory: sessionmaker[Session], cache_settings: Settings, clock: ManualClock
) -> tuple[QuoteService, FakeProvider]:
    """A service whose registry is the real one, and a made-up provider standing where
    CoinGecko's does: what is kept, and for how long, is decided by CoinGecko's own spec."""
    registry = load_registry()
    coins = named(COINGECKO, clock)
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=cache_settings.backoff_initial_seconds),
        backoff_max=timedelta(seconds=cache_settings.backoff_max_seconds),
        backoff_ceiling=timedelta(hours=cache_settings.backoff_ceiling_hours),
    )
    router = ProviderRouter(
        {COINGECKO: coins},
        registry,
        Chains(default={"quote": (COINGECKO,)}, per_exchange={}, per_kind={}),
        limiter,
        HealthBoard(clock),
        batch_size=cache_settings.quote_batch_size,
    )
    return QuoteService(router, session_factory, registry, cache_settings, clock), coins


async def test_coingecko_quotes_are_gone_after_24_hours(
    session_factory: sessionmaker[Session], cache_settings: Settings, clock: ManualClock
) -> None:
    quotes, coins = over_coingecko(session_factory, cache_settings, clock)
    ref = stored_ref(session_factory, COINGECKO, "madeupcoin:eur")
    coins.set_quote("madeupcoin:eur", Decimal("25000"), "EUR")
    fetched = (await quotes.get([ref])).quotes[ref.instrument_id]
    assert fetched.source == COINGECKO
    assert [row.provider for row in cached(session_factory)] == [COINGECKO]

    clock.advance(24 * 3600)
    assert quotes.remembered(ref.instrument_id) is not None
    assert await quotes.purge_expired() == 0

    clock.advance(1)
    assert quotes.remembered(ref.instrument_id) is None
    assert await quotes.purge_expired() == 1
    assert cached(session_factory) == []


async def test_coingecko_is_asked_at_most_every_five_minutes(
    session_factory: sessionmaker[Session], cache_settings: Settings, clock: ManualClock
) -> None:
    # The setting says a quote is stale after a minute. CoinGecko's spec says five, and
    # whoever asks without an age of their own, as the alert job does, gets the spec's.
    assert cache_settings.quote_cache_seconds == 60
    quotes, coins = over_coingecko(session_factory, cache_settings, clock)
    ref = stored_ref(session_factory, COINGECKO, "madeupcoin:eur")
    coins.set_quote("madeupcoin:eur", Decimal("25000"), "EUR")
    for _ in range(5):  # at 0, 60, ... 240 seconds
        await quotes.get([ref])
        clock.advance(60)
    assert len(quote_calls(coins)) == 1
    await quotes.get([ref])  # at 300 seconds
    assert len(quote_calls(coins)) == 2
