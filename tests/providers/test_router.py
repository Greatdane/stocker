"""The router: who is asked for what, in which order, and what happens when one fails.

Every provider here is a ``FakeProvider`` under a made-up id, in a made-up registry, so
no real provider's spec or default chain can change what these tests see.
"""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import get_args

import pytest

from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    Fundamentals,
    FxRate,
    InstrumentKind,
    Interval,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.base import Provider
from stocker.providers.fake import FakeProvider
from stocker.providers.health import HealthBoard
from stocker.providers.ratelimit import Limits, LocallyThrottled, RateLimiter
from stocker.providers.registry import ProviderSpec, Registry, UnknownProvider
from stocker.providers.router import InstrumentRef, ProviderRouter, nobody_to_ask
from stocker.services.provider_config import Chains

START = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
INITIAL = timedelta(seconds=60)
MAXIMUM = timedelta(seconds=3600)
CEILING = timedelta(hours=24)

A = "made_up_a"
B = "made_up_b"
C = "made_up_c"
# Registered, but never built: it stands for a provider whose key was never given.
KEYLESS = "made_up_keyless"
# In a chain, but in no registry: a default chain may name a provider not there yet.
UNREGISTERED = "made_up_unregistered"

# Made up, like everything else here.
MIC = "XZZA"
ALL: frozenset[Capability] = frozenset(get_args(Capability))
BATCH = 50


class ManualClock:
    def __init__(self) -> None:
        self.moment = START

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


def named(provider_id: str, clock: ManualClock) -> FakeProvider:
    """A fake that calls itself ``provider_id``, so its answers name it as their source."""

    class Named(FakeProvider):
        id = provider_id
        display_name = f"Made-up {provider_id[-1].upper()}"

    return Named(clock)


def spec(provider: Provider, capabilities: frozenset[Capability] = ALL) -> ProviderSpec:
    return ProviderSpec(
        id=provider.id,
        display_name=provider.display_name,
        requires_api_key=provider.requires_api_key,
        capabilities=capabilities,
        factory=lambda _context: provider,
        limits=Limits(per_minute=600, burst=100),
    )


def chains(
    *default: str,
    per_exchange: Mapping[str, Mapping[Capability, tuple[str, ...]]] | None = None,
    per_kind: Mapping[InstrumentKind, Mapping[Capability, tuple[str, ...]]] | None = None,
) -> Chains:
    """Chains that ask ``default`` for everything, unless an exchange or kind says otherwise."""
    return Chains(
        default=dict.fromkeys(ALL, default),
        per_exchange=per_exchange or {},
        per_kind=per_kind or {},
    )


def ref(
    instrument_id: int,
    kind: InstrumentKind = "share",
    mic: str | None = None,
    **symbols: str,
) -> InstrumentRef:
    """``ref(1, a="A1", b="B1")``: instrument 1, which A calls A1 and B calls B1."""
    return InstrumentRef(
        instrument_id, kind, mic, {f"made_up_{name}": symbol for name, symbol in symbols.items()}
    )


def quote_calls(provider: FakeProvider) -> list[tuple[object, ...]]:
    """The symbols of each ``get_quotes`` call the provider received, in order."""
    return [args for method, args in provider.calls if method == "get_quotes"]


def series(symbol: str, source: str, interval: Interval = "1d") -> BarSeries:
    price = Decimal("12.5")
    bar = Bar(ts=START, open=price, high=price, low=price, close=price, volume=10)
    return BarSeries(
        symbol=symbol,
        interval=interval,
        currency="USD",
        bars=(bar,),
        adjusted_through=START.date(),
        source=source,
    )


def info(symbol: str, source: str | None) -> SymbolInfo:
    return SymbolInfo(
        symbol=symbol,
        name="Made-up Company",
        kind="share",
        currency="USD",
        unit_scale=1,
        exchange_code=None,
        base_asset=None,
        source=source,
    )


def hit(symbol: str, source: str) -> SearchHit:
    return SearchHit(
        symbol=symbol,
        name="Made-up Company",
        kind="share",
        exchange_code=None,
        exchange_name=None,
        source=source,
    )


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def a(clock: ManualClock) -> FakeProvider:
    return named(A, clock)


@pytest.fixture
def b(clock: ManualClock) -> FakeProvider:
    return named(B, clock)


@pytest.fixture
def c(clock: ManualClock) -> FakeProvider:
    return named(C, clock)


@pytest.fixture
def providers(a: FakeProvider, b: FakeProvider, c: FakeProvider) -> dict[str, Provider]:
    return {A: a, B: b, C: c}


@pytest.fixture
def registry(clock: ManualClock, providers: dict[str, Provider]) -> Registry:
    return Registry([*(spec(p) for p in providers.values()), spec(named(KEYLESS, clock))])


@pytest.fixture
def limiter(clock: ManualClock) -> RateLimiter:
    return RateLimiter(clock, backoff_initial=INITIAL, backoff_max=MAXIMUM, backoff_ceiling=CEILING)


@pytest.fixture
def health(clock: ManualClock) -> HealthBoard:
    return HealthBoard(clock)


@pytest.fixture
def router(
    providers: dict[str, Provider], registry: Registry, limiter: RateLimiter, health: HealthBoard
) -> ProviderRouter:
    """Asks A, then B, for everything. C is built but in no chain."""
    return ProviderRouter(providers, registry, chains(A, B), limiter, health, batch_size=BATCH)


# --- one walk down the chain -----------------------------------------------------------


async def test_first_provider_answers_and_the_second_is_never_asked(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.set_quote("A1", Decimal("10"))
    b.set_quote("B1", Decimal("11"))

    batch = await router.quotes([ref(1, a="A1", b="B1")])

    assert batch.quotes[1].price == Decimal("10")
    assert batch.quotes[1].source == A
    assert batch.failures == {}
    assert quote_calls(a) == [("A1",)]
    assert b.calls == []
    assert health.get(A).last_success_at == START


async def test_unavailable_provider_falls_through_and_is_marked(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(ProviderUnavailable("down"))
    b.set_quote("B1", Decimal("10"))

    batch = await router.quotes([ref(1, mic=MIC, a="A1", b="B1")])

    assert batch.quotes[1].source == B
    assert batch.failures == {}
    assert health.get(A).consecutive_failures == 1
    assert health.get(A).last_error == "ProviderUnavailable"
    assert health.get(B).consecutive_failures == 0


async def test_refused_key_falls_through_and_is_marked(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(AuthError("no"))
    b.set_quote("B1", Decimal("10"))

    batch = await router.quotes([ref(1, a="A1", b="B1")])

    assert batch.quotes[1].source == B
    assert health.get(A).consecutive_failures == 1
    assert health.get(A).last_error == "AuthError"


async def test_refused_provider_is_blocked_and_skipped_without_a_call(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    a.fail_all(RateLimited("a"))
    b.set_quote("B1", Decimal("10"))
    one = ref(1, a="A1", b="B1")
    first = await router.quotes([one])
    a.calls.clear()

    second = await router.quotes([one])

    assert a.calls == []
    assert health.get(A).state == "backing_off"
    assert health.get(A).blocked_until == limiter.blocked_until(A) == START + INITIAL
    assert first.quotes[1].source == second.quotes[1].source == B


async def test_a_provider_is_asked_again_once_its_block_has_passed(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, clock: ManualClock
) -> None:
    a.fail_all(RateLimited("a"))
    b.set_quote("B1", Decimal("10"))
    one = ref(1, a="A1", b="B1")
    await router.quotes([one])
    a.calls.clear()
    clock.advance(INITIAL.total_seconds())

    await router.quotes([one])

    assert quote_calls(a) == [("A1",)]


async def test_retry_after_from_the_provider_sets_the_block(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    a.fail_all(RateLimited("a", retry_after=timedelta(minutes=20)))

    await router.quotes([ref(1, a="A1")])

    assert limiter.blocked_until(A) == START + timedelta(minutes=20)
    assert health.get(A).blocked_until == START + timedelta(minutes=20)


async def test_retry_after_is_handed_to_the_limiter_as_the_provider_gave_it(
    router: ProviderRouter, a: FakeProvider, limiter: RateLimiter
) -> None:
    # Longer than the ceiling: the limiter cuts it down, which it can only do if the
    # router did not decide for it.
    a.fail_all(RateLimited("a", retry_after=CEILING * 3))

    await router.quotes([ref(1, a="A1")])

    assert limiter.blocked_until(A) == START + CEILING


async def test_an_answer_ends_the_doubling_of_the_back_off(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    class Moody(FakeProvider):
        id = A
        refusing = True

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            if self.refusing:
                raise RateLimited("a")
            return await super().get_quotes(requests)

    a = Moody(clock)
    a.set_quote("A1", Decimal("10"))
    router = ProviderRouter(
        {A: a, B: b, C: c}, registry, chains(A), limiter, health, batch_size=BATCH
    )
    one = ref(1, a="A1")
    await router.quotes([one])
    clock.advance(INITIAL.total_seconds())
    a.refusing = False
    assert (await router.quotes([one])).quotes[1].source == A
    assert health.get(A).state == "ok"
    a.refusing = True

    await router.quotes([one])

    # The first step again, not twice it.
    assert limiter.blocked_until(A) == clock.now() + INITIAL


async def test_a_request_the_limiter_held_back_moves_on_and_blames_nobody(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    # What a provider's throttle raises when the wait for its turn is too long.
    a.fail_all(LocallyThrottled("the next request is 40 seconds away"))
    b.set_quote("B1", Decimal("10"))

    batch = await router.quotes([ref(1, a="A1", b="B1")])

    assert batch.quotes[1].source == B
    assert limiter.blocked_until(A) is None
    assert A not in health.snapshot()


async def test_symbol_unknown_to_the_first_is_asked_of_the_second_and_blames_nobody(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    b.set_quote("B1", Decimal("10"))

    batch = await router.quotes([ref(1, a="A1", b="B1")])

    assert batch.quotes[1].source == B
    assert batch.failures == {}
    assert quote_calls(a) == [("A1",)]
    # No quote and an unknown symbol: A is neither praised nor blamed.
    assert A not in health.snapshot()


async def test_a_refusal_for_one_symbol_does_not_block_the_provider(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    a.set_quote("A1", Decimal("10"))
    a.fail("A2", RateLimited("A2"))
    b.set_quote("B2", Decimal("20"))

    batch = await router.quotes([ref(1, a="A1"), ref(2, a="A2", b="B2")])

    assert batch.quotes[1].source == A
    assert batch.quotes[2].source == B
    assert limiter.blocked_until(A) is None
    assert health.get(A).state == "ok"
    assert health.get(A).last_error is None


# What a returned answer with no quote in it says about the provider. (One with a quote
# is a success: ``test_a_refusal_for_one_symbol_does_not_block_the_provider``.)


async def test_an_answer_in_which_every_symbol_was_refused_is_one_refusal(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    # A provider that asks symbol by symbol reports a refusal this way.
    a.fail("A1", RateLimited("A1", retry_after=timedelta(minutes=5)))
    a.fail("A2", RateLimited("A2", retry_after=timedelta(minutes=20)))
    a.fail("A3", RateLimited("A3"))
    b.set_quote("B3", Decimal("30"))
    refs = [ref(1, a="A1"), ref(2, a="A2"), ref(3, a="A3", b="B3")]

    batch = await router.quotes(refs)

    assert isinstance(batch.failures[1], RateLimited)
    assert isinstance(batch.failures[2], RateLimited)
    assert batch.quotes[3].source == B
    # Blocked once, for the longest time any of them asked for, not once per symbol.
    assert limiter.blocked_until(A) == START + timedelta(minutes=20)
    assert health.get(A).state == "backing_off"
    assert health.get(A).blocked_until == START + timedelta(minutes=20)
    assert health.get(A).last_error == "RateLimited"

    a.calls.clear()
    await router.quotes(refs)
    assert a.calls == []


async def test_refusals_without_a_time_block_for_one_step_of_back_off(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    a.fail("A1", RateLimited("A1"))
    a.fail("A2", RateLimited("A2"))

    await router.quotes([ref(1, a="A1"), ref(2, a="A2")])

    assert limiter.blocked_until(A) == START + INITIAL
    assert health.get(A).state == "backing_off"


async def test_an_answer_in_which_every_symbol_failed_is_one_failure_of_the_provider(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    a.fail("A1", ProviderUnavailable("down"))
    a.fail("A2", AuthError("no"))

    batch = await router.quotes([ref(1, a="A1"), ref(2, a="A2")])

    # Each symbol keeps what was said about it.
    assert isinstance(batch.failures[1], ProviderUnavailable)
    assert isinstance(batch.failures[2], AuthError)
    assert health.get(A).consecutive_failures == 1
    assert health.get(A).last_error == "ProviderUnavailable"
    assert health.get(A).last_success_at is None
    assert limiter.blocked_until(A) is None


async def test_one_refusal_among_the_failures_of_every_symbol_blocks_the_provider(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    a.fail("A1", ProviderUnavailable("down"))
    a.fail("A2", RateLimited("A2", retry_after=timedelta(minutes=20)))

    await router.quotes([ref(1, a="A1"), ref(2, a="A2")])

    assert limiter.blocked_until(A) == START + timedelta(minutes=20)
    assert health.get(A).state == "backing_off"
    # A refusal is not counted towards failing, and nothing else was recorded.
    assert health.get(A).consecutive_failures == 0


async def test_a_provider_whose_every_symbol_failed_is_not_asked_for_its_other_slices(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    refs = []
    for number in range(1, 121):
        a.fail(f"A{number}", ProviderUnavailable("down"))
        refs.append(ref(number, a=f"A{number}", b=f"B{number}"))
    b.set_quote("B120", Decimal("120"))

    batch = await router.quotes(refs)

    assert len(quote_calls(a)) == 1
    assert health.get(A).consecutive_failures == 1
    assert batch.quotes[120].source == B
    # B does not know it, but the reason kept is the first one: A was down.
    assert isinstance(batch.failures[1], ProviderUnavailable)
    assert isinstance(batch.failures[119], ProviderUnavailable)
    assert len(batch.failures) == 119


async def test_an_answer_of_unknown_symbols_only_says_nothing_about_the_provider(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    refs = [ref(number, a=f"A{number}") for number in range(1, 121)]

    batch = await router.quotes(refs)

    assert all(isinstance(error, SymbolNotSupported) for error in batch.failures.values())
    assert len(batch.failures) == 120
    assert A not in health.snapshot()
    assert limiter.blocked_until(A) is None
    # Not passed over: every slice was asked.
    assert [len(symbols) for symbols in quote_calls(a)] == [50, 50, 20]


async def test_an_unknown_symbol_among_the_failures_keeps_them_from_counting(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    # No quote, but the provider did answer about A3, so it is not simply down.
    a.fail("A1", ProviderUnavailable("down"))
    a.fail("A2", RateLimited("A2"))
    refs = [ref(1, a="A1"), ref(2, a="A2"), ref(3, a="A3")]

    batch = await router.quotes(refs)

    assert isinstance(batch.failures[1], ProviderUnavailable)
    assert isinstance(batch.failures[2], RateLimited)
    assert isinstance(batch.failures[3], SymbolNotSupported)
    assert A not in health.snapshot()
    assert limiter.blocked_until(A) is None
    a.calls.clear()
    await router.quotes(refs)
    assert len(quote_calls(a)) == 1


async def test_requests_the_limiter_held_back_for_every_symbol_blame_nobody(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    a.fail("A1", LocallyThrottled("wait"))
    a.fail("A2", LocallyThrottled("wait"))
    b.set_quote("B2", Decimal("20"))

    batch = await router.quotes([ref(1, a="A1"), ref(2, a="A2", b="B2")])

    assert isinstance(batch.failures[1], LocallyThrottled)
    assert batch.quotes[2].source == B
    assert A not in health.snapshot()
    assert limiter.blocked_until(A) is None


async def test_an_empty_answer_is_one_failure_of_the_provider(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    class Silent(FakeProvider):
        id = A

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            return QuoteBatch(quotes={}, failures={})

    router = ProviderRouter(
        {A: Silent(clock), B: b, C: c}, registry, chains(A), limiter, health, batch_size=BATCH
    )

    batch = await router.quotes([ref(1, a="A1")])

    assert isinstance(batch.failures[1], ProviderUnavailable)
    assert health.get(A).consecutive_failures == 1


# --- which chain ---------------------------------------------------------------------


async def test_exchange_chain_decides_who_is_asked_first(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers,
        registry,
        chains(A, B, per_exchange={MIC: {"quote": (B, A)}}),
        limiter,
        health,
        batch_size=BATCH,
    )
    a.set_quote("A1", Decimal("10"))
    b.set_quote("B1", Decimal("11"))

    batch = await router.quotes([ref(1, mic=MIC, a="A1", b="B1")])

    assert router.usable("quote", mic=MIC) == (B, A)
    assert router.usable("quote") == (A, B)
    assert batch.quotes[1].source == B
    assert a.calls == []


async def test_kind_chain_applies_to_crypto(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    c: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers,
        registry,
        chains(A, B, per_kind={"crypto": {"quote": (C, A)}}),
        limiter,
        health,
        batch_size=BATCH,
    )
    a.set_quote("A1", Decimal("10"))
    c.set_quote("C1", Decimal("12"))

    batch = await router.quotes([ref(1, "crypto", a="A1", c="C1")])

    assert router.usable("quote", kind="crypto") == (C, A)
    assert router.usable("quote", kind="share") == (A, B)
    assert batch.quotes[1].source == C
    assert a.calls == []


async def test_mixed_batch_splits_by_chain_and_merges_the_answers(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers,
        registry,
        chains(A, B, per_exchange={MIC: {"quote": (B, A)}}, per_kind={"crypto": {"quote": (C,)}}),
        limiter,
        health,
        batch_size=BATCH,
    )
    for provider, letter in ((a, "A"), (b, "B"), (c, "C")):
        for number in (1, 2, 3, 4):
            provider.set_quote(f"{letter}{number}", Decimal(number))

    batch = await router.quotes(
        [
            ref(1, a="A1", b="B1"),
            ref(2, mic=MIC, a="A2", b="B2"),
            ref(3, "crypto", a="A3", c="C3"),
            ref(4, a="A4"),
        ]
    )

    assert {i: quote.source for i, quote in batch.quotes.items()} == {1: A, 2: B, 3: C, 4: A}
    assert batch.failures == {}
    assert quote_calls(a) == [("A1", "A4")]
    assert quote_calls(b) == [("B2",)]
    assert quote_calls(c) == [("C3",)]


async def test_provider_without_a_symbol_for_the_ref_is_passed_over(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    b.set_quote("B1", Decimal("10"))

    batch = await router.quotes([ref(1, b="B1")])

    assert batch.quotes[1].source == B
    assert a.calls == []
    assert A not in health.snapshot()


# --- batches -------------------------------------------------------------------------


async def test_batches_are_sliced(router: ProviderRouter, a: FakeProvider) -> None:
    refs = []
    for number in range(1, 121):
        a.set_quote(f"A{number}", Decimal(number))
        refs.append(ref(number, a=f"A{number}"))

    batch = await router.quotes(refs)

    assert [len(symbols) for symbols in quote_calls(a)] == [50, 50, 20]
    assert len(batch.quotes) == 120
    assert batch.quotes[120].price == Decimal(120)


async def test_duplicate_refs_are_asked_once(router: ProviderRouter, a: FakeProvider) -> None:
    a.set_quote("A1", Decimal("10"))

    batch = await router.quotes([ref(1, a="A1"), ref(1, a="A1"), ref(1, a="A1")])

    assert quote_calls(a) == [("A1",)]
    assert list(batch.quotes) == [1]


async def test_two_different_instruments_under_one_id_are_refused(
    router: ProviderRouter, a: FakeProvider
) -> None:
    a.set_quote("A1", Decimal("10"))
    a.set_quote("A2", Decimal("20"))

    with pytest.raises(ValueError, match="instrument id 7"):
        await router.quotes([ref(7, a="A1"), ref(7, a="A2")])

    assert a.calls == []


async def test_ids_of_unsaved_instruments_are_ids_like_any_other(
    router: ProviderRouter, a: FakeProvider
) -> None:
    # Zero and below mark an instrument that is not stored; each is still its own.
    for number, symbol in ((0, "A0"), (-1, "A1"), (-2, "A2")):
        a.set_quote(symbol, Decimal(10 - number))

    batch = await router.quotes([ref(0, a="A0"), ref(-1, a="A1"), ref(-2, a="A2")])

    assert {i: quote.price for i, quote in batch.quotes.items()} == {
        0: Decimal(10),
        -1: Decimal(11),
        -2: Decimal(12),
    }
    assert quote_calls(a) == [("A0", "A1", "A2")]


async def test_no_refs_ask_nobody(router: ProviderRouter, a: FakeProvider) -> None:
    assert await router.quotes([]) == QuoteBatch(quotes={}, failures={})
    assert a.calls == []


async def test_ref_without_any_usable_symbol_fails_alone(
    router: ProviderRouter, a: FakeProvider
) -> None:
    a.set_quote("A1", Decimal("10"))
    a.set_quote("A3", Decimal("30"))

    # C is built, but is in no chain: a symbol for it alone is no use.
    batch = await router.quotes([ref(1, a="A1"), ref(2, c="C2"), ref(3, a="A3"), ref(4)])

    assert set(batch.quotes) == {1, 3}
    assert set(batch.failures) == {2, 4}
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert isinstance(batch.failures[4], SymbolNotSupported)
    assert quote_calls(a) == [("A1", "A3")]


async def test_every_provider_down_fails_every_ref_and_raises_nothing(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(ProviderUnavailable("a is down"))
    b.fail_all(AuthError("b says no"))

    batch = await router.quotes([ref(1, a="A1", b="B1"), ref(2, a="A2"), ref(3, b="B3")])

    assert batch.quotes == {}
    # The failure kept is the first one met.
    assert isinstance(batch.failures[1], ProviderUnavailable)
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert isinstance(batch.failures[3], AuthError)
    assert health.get(A).consecutive_failures == 1
    assert health.get(B).consecutive_failures == 1


async def test_a_provider_that_is_down_is_asked_once_however_many_slices_it_had(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(ProviderUnavailable("down"))
    refs = []
    for number in range(1, 121):
        b.set_quote(f"B{number}", Decimal(number))
        refs.append(ref(number, a=f"A{number}", b=f"B{number}"))

    batch = await router.quotes(refs)

    assert len(quote_calls(a)) == 1
    assert health.get(A).consecutive_failures == 1
    assert [len(symbols) for symbols in quote_calls(b)] == [50, 50, 20]
    assert len(batch.quotes) == 120 and batch.failures == {}


async def test_a_refusal_in_one_slice_spares_the_provider_the_rest(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, limiter: RateLimiter
) -> None:
    a.fail_all(RateLimited("a"))
    refs = [ref(number, a=f"A{number}") for number in range(1, 121)]

    batch = await router.quotes(refs)

    assert len(quote_calls(a)) == 1
    assert len(batch.failures) == 120
    # Asked or not, the refusal is why none of them has a price.
    assert all(type(error) is RateLimited for error in batch.failures.values())
    # One refusal, one step of back-off.
    assert limiter.blocked_until(A) == START + INITIAL
    assert b.calls == []


async def test_a_ref_the_provider_left_out_of_its_answer_is_asked_of_the_next(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    class Forgetful(FakeProvider):
        id = A

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            return await super().get_quotes(requests[:1])

    a = Forgetful(clock)
    router = ProviderRouter(
        {A: a, B: b, C: c}, registry, chains(A, B), limiter, health, batch_size=BATCH
    )
    a.set_quote("A1", Decimal("10"))
    b.set_quote("B2", Decimal("20"))

    batch = await router.quotes([ref(1, a="A1"), ref(2, a="A2", b="B2"), ref(3, a="A3")])

    assert batch.quotes[1].source == A
    assert batch.quotes[2].source == B
    assert isinstance(batch.failures[3], ProviderUnavailable)


async def test_a_ref_whose_every_provider_is_blocked_fails_as_held_back(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    limiter.refused(A)
    limiter.refused(B, timedelta(minutes=20))
    b.set_quote("B3", Decimal("30"))

    batch = await router.quotes([ref(1, a="A1"), ref(2, a="A2", b="B2")])

    # A refusal still standing, not an outage: the same class as the refusal itself.
    for error in batch.failures.values():
        assert isinstance(error, LocallyThrottled)
        assert isinstance(error, RateLimited)
    assert set(batch.failures) == {1, 2}
    assert a.calls == [] and b.calls == []
    # Nothing was sent, so nothing is recorded and no block grows.
    assert health.snapshot() == {}
    assert limiter.blocked_until(A) == START + INITIAL
    assert limiter.blocked_until(B) == START + timedelta(minutes=20)


async def test_a_refusal_reads_the_same_on_the_check_that_met_it_and_on_those_after(
    router: ProviderRouter, a: FakeProvider, clock: ManualClock
) -> None:
    a.fail_all(RateLimited("a"))
    one = ref(1, a="A1")

    first = await router.quotes([one])
    clock.advance(10)
    later = await router.quotes([one])

    assert isinstance(first.failures[1], RateLimited)
    assert isinstance(later.failures[1], RateLimited)
    assert len(a.calls) == 1


async def test_an_error_met_outranks_a_block_passed_by(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, limiter: RateLimiter
) -> None:
    limiter.refused(A)
    b.fail_all(ProviderUnavailable("down"))

    batch = await router.quotes([ref(1, a="A1", b="B1")])

    assert isinstance(batch.failures[1], ProviderUnavailable)
    with pytest.raises(ProviderUnavailable):
        await router.history(ref(1, a="A1", b="B1"), "1d", START, START)


async def test_one_slice_answered_and_the_next_one_failing(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    down = ProviderUnavailable("down")

    class Fading(FakeProvider):
        id = A

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            if len(quote_calls(self)) == 1:
                self.calls.append(("get_quotes", tuple(r.symbol for r in requests)))
                raise down
            return await super().get_quotes(requests)

    a = Fading(clock)
    router = ProviderRouter(
        {A: a, B: b, C: c}, registry, chains(A, B), limiter, health, batch_size=BATCH
    )
    refs = []
    for number in range(1, 121):
        a.set_quote(f"A{number}", Decimal(number))
        # B has a symbol for part of the third slice only.
        symbols = {"a": f"A{number}", "b": f"B{number}"} if number > 110 else {"a": f"A{number}"}
        refs.append(ref(number, **symbols))
        b.set_quote(f"B{number}", Decimal(1000 + number))

    batch = await router.quotes(refs)

    # The first slice's quotes are kept.
    assert sorted(i for i, quote in batch.quotes.items() if quote.source == A) == list(range(1, 51))
    # A was not asked for the third slice; what B has a symbol for went to B.
    assert [len(symbols) for symbols in quote_calls(a)] == [50, 50]
    assert quote_calls(b) == [tuple(f"B{number}" for number in range(111, 121))]
    assert sorted(i for i, quote in batch.quotes.items() if quote.source == B) == list(
        range(111, 121)
    )
    # The rest of the second and third slices carry the error A raised.
    assert sorted(batch.failures) == list(range(51, 111))
    assert all(error is down for error in batch.failures.values())
    # A failure after the success.
    assert health.get(A).last_success_at == START
    assert health.get(A).last_failure_at == START
    assert health.get(A).consecutive_failures == 1
    assert health.get(A).last_error == "ProviderUnavailable"


# --- which providers can be asked at all ---------------------------------------------


async def test_provider_without_a_key_is_skipped_silently(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers, registry, chains(KEYLESS, A), limiter, health, batch_size=BATCH
    )
    a.set_quote("A1", Decimal("10"))

    batch = await router.quotes(
        [
            InstrumentRef(1, "share", None, {KEYLESS: "K1", A: "A1"}),
            InstrumentRef(2, "share", None, {KEYLESS: "K2"}),
        ]
    )

    assert router.usable("quote") == (A,)
    assert batch.quotes[1].source == A
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert KEYLESS not in health.snapshot()
    assert limiter.blocked_until(KEYLESS) is None


async def test_a_chain_may_name_a_provider_that_is_not_registered(
    providers: dict[str, Provider], registry: Registry, limiter: RateLimiter, health: HealthBoard
) -> None:
    router = ProviderRouter(
        providers, registry, chains(UNREGISTERED, A, A, B), limiter, health, batch_size=BATCH
    )

    assert router.usable("quote") == (A, B)


async def test_a_provider_whose_spec_lacks_the_capability_is_left_out(
    a: FakeProvider, b: FakeProvider, limiter: RateLimiter, health: HealthBoard
) -> None:
    registry = Registry([spec(a, frozenset({"quote"})), spec(b)])
    router = ProviderRouter({A: a, B: b}, registry, chains(A, B), limiter, health, batch_size=BATCH)
    b.set_history("B1", series("B1", B))

    answer = await router.history(ref(1, a="A1", b="B1"), "1d", START, START)

    assert router.usable("quote") == (A, B)
    assert router.usable("history_daily") == (B,)
    assert answer.source == B
    assert a.calls == []


async def test_probed_capabilities_narrow_the_chain(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers,
        registry,
        chains(A, B),
        limiter,
        health,
        batch_size=BATCH,
        probed={A: frozenset({"quote"})},
    )
    a.set_history("A1", series("A1", A))
    b.set_history("B1", series("B1", B))

    answer = await router.history(ref(1, a="A1", b="B1"), "1d", START, START)

    assert router.usable("history_daily") == (B,)
    assert router.usable("quote") == (A, B)
    assert answer.source == B
    assert a.calls == []


async def test_with_no_provider_in_use_nothing_can_be_had(
    registry: Registry, limiter: RateLimiter, health: HealthBoard
) -> None:
    router = ProviderRouter({}, registry, chains(A, B), limiter, health, batch_size=BATCH)

    batch = await router.quotes([ref(1, a="A1")])

    # Not "unknown symbol": nobody was there to know it.
    assert isinstance(batch.failures[1], ProviderUnavailable)
    with pytest.raises(ProviderUnavailable, match="no provider"):
        await router.history(ref(1, a="A1"), "1d", START, START)
    assert health.snapshot() == {}


async def test_the_error_for_nobody_in_use_can_be_told_from_a_provider_that_is_down(
    registry: Registry, limiter: RateLimiter, health: HealthBoard, a: FakeProvider
) -> None:
    nobody = ProviderRouter({}, registry, chains(A), limiter, health, batch_size=BATCH)
    with pytest.raises(ProviderUnavailable) as none_in_use:
        await nobody.splits(ref(1, a="A1"))
    assert nobody_to_ask(none_in_use.value)

    a.fail_all(ProviderUnavailable("down"))
    router = ProviderRouter({A: a}, registry, chains(A), limiter, health, batch_size=BATCH)
    with pytest.raises(ProviderUnavailable) as down:
        await router.splits(ref(1, a="A1"))
    assert not nobody_to_ask(down.value)
    assert not nobody_to_ask(SymbolNotSupported("A1"))


async def test_reconfigure_replaces_providers_chains_and_probed(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, c: FakeProvider
) -> None:
    c.set_quote("C1", Decimal("10"))

    router.reconfigure({B: b, C: c}, chains(A, C, B), {B: frozenset({"describe"})})

    assert router.usable("quote") == (C,)
    assert router.usable("describe") == (C, B)
    batch = await router.quotes([ref(1, a="A1", b="B1", c="C1")])
    assert batch.quotes[1].source == C
    assert a.calls == [] and b.calls == []

    router.reconfigure({B: b, C: c}, chains(A, C, B))

    assert router.usable("quote") == (C, B)


def test_a_provider_the_registry_does_not_know_is_refused(
    clock: ManualClock,
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
) -> None:
    stranger = {**providers, UNREGISTERED: named(UNREGISTERED, clock)}

    with pytest.raises(UnknownProvider):
        ProviderRouter(stranger, registry, chains(A), limiter, health, batch_size=BATCH)
    router = ProviderRouter(providers, registry, chains(A), limiter, health, batch_size=BATCH)
    with pytest.raises(UnknownProvider):
        router.reconfigure(stranger, chains(A))
    assert router.usable("quote") == (A,)


def test_the_batch_size_is_the_callers_to_give(
    providers: dict[str, Provider], registry: Registry, limiter: RateLimiter, health: HealthBoard
) -> None:
    with pytest.raises(TypeError):
        ProviderRouter(providers, registry, chains(A), limiter, health)  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="batch_size"):
        ProviderRouter(providers, registry, chains(A), limiter, health, batch_size=0)


def test_display_name_comes_from_the_registry(router: ProviderRouter) -> None:
    assert router.display_name(A) == "Made-up A"
    # Registered, though not in use: a stored price may still name it.
    assert router.display_name(KEYLESS) == "Made-up S"
    with pytest.raises(UnknownProvider):
        router.display_name(UNREGISTERED)


# --- everything but quotes -----------------------------------------------------------


async def test_exhausted_chain_raises_the_first_error(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    down = ProviderUnavailable("down")
    a.fail_all(down)

    with pytest.raises(ProviderUnavailable) as raised:
        await router.history(ref(1, a="A1", b="B1"), "1d", START, START)

    assert raised.value is down
    assert [method for method, _ in b.calls] == ["get_history"]
    assert health.get(A).consecutive_failures == 1
    assert health.get(B).last_error is None


async def test_unknown_symbol_everywhere_raises_symbol_not_supported(
    router: ProviderRouter,
) -> None:
    with pytest.raises(SymbolNotSupported):
        await router.history(ref(1, a="A1", b="B1"), "1d", START, START)


async def test_history_falls_through_and_passes_the_providers_own_symbol(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.fail_all(ProviderUnavailable("down"))
    b.set_history("B1", series("B1", B))
    end = START + timedelta(days=1)

    answer = await router.history(ref(1, a="A1", b="B1"), "1d", START, end)

    assert answer.source == B
    assert a.calls == [("get_history", ("A1", "1d", START, end))]
    assert b.calls == [("get_history", ("B1", "1d", START, end))]


async def test_intraday_history_has_its_own_chain(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
) -> None:
    daily_from_a = Chains(
        default={"history_daily": (A,), "history_intraday": (B,)}, per_exchange={}, per_kind={}
    )
    router = ProviderRouter(providers, registry, daily_from_a, limiter, health, batch_size=BATCH)
    one = ref(1, a="A1", b="B1")
    a.set_history("A1", series("A1", A))
    b.set_history("B1", series("B1", B, "30m"))
    b.set_history("B1", series("B1", B, "5m"))

    assert (await router.history(one, "1d", START, START)).source == A
    assert (await router.history(one, "30m", START, START)).source == B
    assert (await router.history(one, "5m", START, START)).source == B


async def test_history_follows_the_chain_of_the_refs_exchange(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
) -> None:
    router = ProviderRouter(
        providers,
        registry,
        chains(A, B, per_exchange={MIC: {"history_daily": (B, A)}}),
        limiter,
        health,
        batch_size=BATCH,
    )
    a.set_history("A1", series("A1", A))
    b.set_history("B1", series("B1", B))

    answer = await router.history(ref(1, mic=MIC, a="A1", b="B1"), "1d", START, START)

    assert answer.source == B
    assert a.calls == []


async def test_a_blocked_provider_is_skipped_for_history_too(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, limiter: RateLimiter
) -> None:
    limiter.refused(A)
    a.set_history("A1", series("A1", A))
    b.set_history("B1", series("B1", B))

    answer = await router.history(ref(1, a="A1", b="B1"), "1d", START, START)

    assert answer.source == B
    assert a.calls == []


async def test_a_held_back_request_is_the_error_when_nobody_else_answers(
    router: ProviderRouter, a: FakeProvider, health: HealthBoard, limiter: RateLimiter
) -> None:
    a.fail_all(LocallyThrottled("wait", retry_after=timedelta(seconds=40)))

    with pytest.raises(RateLimited) as raised:
        await router.history(ref(1, a="A1"), "1d", START, START)

    assert raised.value.retry_after == timedelta(seconds=40)
    assert limiter.blocked_until(A) is None
    assert health.snapshot() == {}


async def test_splits_and_dividends_walk_the_chain(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    split = Split(ex_date=date(2025, 6, 2), ratio_from=1, ratio_to=2, source=B)
    old = Dividend(ex_date=date(2024, 5, 1), amount=Decimal("0.4"), currency="USD", source=B)
    new = Dividend(ex_date=date(2025, 5, 1), amount=Decimal("0.5"), currency="USD", source=B)
    a.fail_all(RateLimited("a"))
    b.set_splits("B1", [split])
    b.set_dividends("B1", [old, new])
    one = ref(1, a="A1", b="B1")

    assert await router.splits(one) == [split]
    assert await router.dividends(one, since=date(2025, 1, 1)) == [new]

    # The refusal blocked A, so the second question never reached it.
    assert [method for method, _ in a.calls] == ["get_splits"]
    assert b.calls == [("get_splits", ("B1", None)), ("get_dividends", ("B1", date(2025, 1, 1)))]
    assert health.get(A).state == "backing_off"


async def test_fundamentals_go_to_the_first_provider_in_the_chain_that_declares_them(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.set_fundamentals(
        "A1", market_cap=Decimal("38190000000"), currency="EUR", trailing_pe=Decimal("32.31")
    )
    b.set_fundamentals("B1", market_cap=None, currency=None, trailing_pe=Decimal("9"))
    one = ref(1, a="A1", b="B1")

    assert await router.fundamentals(one) == Fundamentals(
        market_cap=Decimal("38190000000"),
        market_cap_currency="EUR",
        trailing_pe=Decimal("32.31"),
        as_of=START,
        source=A,
    )
    assert a.calls == [("get_fundamentals", ("A1",))] and b.calls == []
    assert health.get(A).state == "ok"

    # A refusal hands the question to the next, as it does for a split.
    a.fail_all(RateLimited("a"))
    assert (await router.fundamentals(one)).source == B
    assert b.calls == [("get_fundamentals", ("B1",))]


async def test_a_provider_that_does_not_declare_fundamentals_is_never_asked(
    clock: ManualClock, limiter: RateLimiter, health: HealthBoard, a: FakeProvider, b: FakeProvider
) -> None:
    everything_else = ALL - {"fundamentals"}
    a.set_fundamentals("A1", market_cap=None, currency=None, trailing_pe=Decimal("7"))
    b.set_fundamentals("B1", market_cap=None, currency=None, trailing_pe=Decimal("9"))
    registry = Registry([spec(a, everything_else), spec(b)])
    router = ProviderRouter({A: a, B: b}, registry, chains(A, B), limiter, health, batch_size=BATCH)

    assert (await router.fundamentals(ref(1, a="A1", b="B1"))).trailing_pe == Decimal("9")
    assert a.calls == []

    # With nobody left that declares them, nobody is asked and nothing is made up.
    nobody = Registry([spec(a, everything_else), spec(b, everything_else)])
    router = ProviderRouter({A: a, B: b}, nobody, chains(A, B), limiter, health, batch_size=BATCH)
    with pytest.raises(ProviderUnavailable):
        await router.fundamentals(ref(1, a="A1", b="B1"))
    assert a.calls == [] and len(b.calls) == 1


async def test_fundamentals_of_a_ref_nobody_has_a_symbol_for(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    for one in (ref(1), ref(2, c="C2")):
        with pytest.raises(SymbolNotSupported):
            await router.fundamentals(one)
    assert a.calls == [] and b.calls == []


async def test_a_capability_the_key_turns_out_not_to_have_moves_on_and_blames_nobody(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(CapabilityNotSupported("not on this plan"))
    b.set_splits("B1", [])

    assert await router.splits(ref(1, a="A1", b="B1")) == []
    assert A not in health.snapshot()


async def test_a_bug_in_a_provider_is_not_swallowed(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    class Buggy(FakeProvider):
        id = A

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
            raise KeyError("a bug")

        async def describe(self, symbol: str) -> SymbolInfo:
            raise KeyError("a bug")

    router = ProviderRouter(
        {A: Buggy(clock), B: b, C: c}, registry, chains(A, B), limiter, health, batch_size=BATCH
    )
    b.set_quote("B1", Decimal("10"))

    with pytest.raises(KeyError):
        await router.quotes([ref(1, a="A1", b="B1")])
    with pytest.raises(KeyError):
        await router.describe("A1")
    assert b.calls == []
    assert health.snapshot() == {}


async def test_fx_live_asks_the_next_provider_only_for_what_is_missing(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.set_rate("GBP", "USD", Decimal("1.25"))
    b.set_rate("GBP", "USD", Decimal("9.99"))
    b.set_rate("GBP", "EUR", Decimal("1.15"))

    rates = await router.fx_live("GBP", ["USD", "EUR", "JPY", "USD"])

    assert a.calls == [("get_rates", ("GBP", "USD", "EUR", "JPY"))]
    assert b.calls == [("get_rates", ("GBP", "EUR", "JPY"))]
    assert set(rates) == {"USD", "EUR"}
    assert (rates["USD"].rate, rates["USD"].source) == (Decimal("1.25"), A)
    assert (rates["EUR"].rate, rates["EUR"].source) == (Decimal("1.15"), B)


async def test_fx_live_stops_asking_when_nothing_is_missing(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.set_rate("GBP", "USD", Decimal("1.25"))

    assert set(await router.fx_live("GBP", ["USD"])) == {"USD"}
    assert b.calls == []
    assert await router.fx_live("GBP", []) == {}
    assert len(a.calls) == 1


async def test_fx_live_with_every_provider_down_finds_nothing_and_raises_nothing(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    a.fail_all(ProviderUnavailable("down"))
    b.fail_all(RateLimited("b"))

    assert await router.fx_live("GBP", ["USD"]) == {}
    assert health.get(A).consecutive_failures == 1
    assert health.get(B).state == "backing_off"


async def test_fx_live_ignores_a_rate_nobody_asked_for(
    clock: ManualClock,
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    class Generous(FakeProvider):
        id = A

        async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
            return await super().get_rates(base, [*quotes, "CHF"])

    a = Generous(clock)
    a.set_rate("GBP", "USD", Decimal("1.25"))
    a.set_rate("GBP", "CHF", Decimal("1.10"))
    router = ProviderRouter(
        {A: a, B: b, C: c}, registry, chains(A), limiter, health, batch_size=BATCH
    )

    assert set(await router.fx_live("GBP", ["USD"])) == {"USD"}


async def test_fx_historical_walks_the_chain(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    on = date(2026, 2, 27)
    b.set_historical_rate("GBP", "USD", on, Decimal("1.25"))

    rate = await router.fx_historical("GBP", "USD", on)

    assert (rate.rate, rate.rate_date, rate.source, rate.live) == (Decimal("1.25"), on, B, False)
    assert a.calls == [("get_historical", ("GBP", "USD", on))]
    with pytest.raises(SymbolNotSupported):
        await router.fx_historical("GBP", "EUR", on)


async def test_fx_historical_accept_callback_moves_on_to_the_next_provider(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, c: FakeProvider, health: HealthBoard
) -> None:
    on = date(2026, 2, 28)
    a.set_historical_rate("GBP", "USD", on, Decimal("1.20"), rate_date=date(2026, 2, 1))
    b.set_historical_rate("GBP", "USD", on, Decimal("1.25"), rate_date=date(2026, 2, 27))
    c.set_historical_rate("GBP", "USD", on, Decimal("1.30"))
    seen: list[str] = []

    def near_the_day(rate: FxRate) -> bool:
        seen.append(rate.source)
        return on - rate.rate_date <= timedelta(days=7)

    rate = await router.fx_historical("GBP", "USD", on, accept=near_the_day)

    assert (rate.rate, rate.rate_date, rate.source) == (Decimal("1.25"), date(2026, 2, 27), B)
    assert seen == [A, B]
    assert c.calls == []
    # A answered: an answer that is of no use here is no failure of the provider.
    assert health.get(A).state == "ok"
    assert health.get(A).consecutive_failures == 0


async def test_fx_historical_with_every_answer_turned_down_is_unsupported(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    on = date(2026, 2, 28)
    a.set_historical_rate("GBP", "USD", on, Decimal("1.20"))
    b.fail_all(ProviderUnavailable("down"))

    with pytest.raises(SymbolNotSupported):
        await router.fx_historical("GBP", "USD", on, accept=lambda _rate: False)


async def test_fx_live_accept_callback_leaves_a_quote_for_the_next_provider(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.set_rate("GBP", "USD", Decimal("1.20"), rate_date=date(2026, 2, 1), live=False)
    a.set_rate("GBP", "EUR", Decimal("1.15"))
    b.set_rate("GBP", "USD", Decimal("1.25"))

    rates = await router.fx_live(
        "GBP", ["USD", "EUR"], accept=lambda rate: rate.rate_date >= date(2026, 3, 1)
    )

    assert b.calls == [("get_rates", ("GBP", "USD"))]
    assert {quote: (rate.rate, rate.source) for quote, rate in rates.items()} == {
        "USD": (Decimal("1.25"), B),
        "EUR": (Decimal("1.15"), A),
    }


async def test_describe_names_its_source(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.set_info("ZZZT", info("ZZZT", None))
    b.set_info("ZZZP", info("ZZZP", "made_up_elsewhere"))

    assert (await router.describe("ZZZT")).source == A
    # What the provider said itself is kept.
    assert (await router.describe("ZZZP")).source == "made_up_elsewhere"
    with pytest.raises(SymbolNotSupported):
        await router.describe("ZZZQ")


async def test_describe_by_one_provider_asks_only_that_one(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, c: FakeProvider, limiter: RateLimiter
) -> None:
    a.set_info("ZZZT", info("ZZZT", None))
    b.set_info("ZZZT", info("ZZZT", None))
    c.set_info("ZZZT", info("ZZZT", None))

    assert (await router.describe("ZZZT", B)).source == B
    assert a.calls == []
    # C is in no chain, but it is in use and can describe.
    assert (await router.describe("ZZZT", C)).source == C
    with pytest.raises(SymbolNotSupported):
        await router.describe("ZZZQ", B)
    assert a.calls == []

    # One that is not in use, or is being left alone, is not asked, and nobody stands in.
    with pytest.raises(ProviderUnavailable, match="no provider"):
        await router.describe("ZZZT", KEYLESS)
    with pytest.raises(ProviderUnavailable, match="no provider"):
        await router.describe("ZZZT", UNREGISTERED)
    limiter.refused(B)
    b.calls.clear()
    with pytest.raises(LocallyThrottled):
        await router.describe("ZZZT", B)
    assert a.calls == [] and b.calls == []


async def test_search_returns_the_first_non_empty_answer(
    providers: dict[str, Provider],
    registry: Registry,
    limiter: RateLimiter,
    health: HealthBoard,
    a: FakeProvider,
    b: FakeProvider,
    c: FakeProvider,
) -> None:
    router = ProviderRouter(providers, registry, chains(A, B, C), limiter, health, batch_size=BATCH)
    b.set_search("zzz", [hit("ZZZT", B), hit("ZZZP", B)])
    c.set_search("zzz", [hit("ZZZC", C)])

    hits = await router.search("zzz", limit=1)

    # Not merged: B's answer alone, cut to the limit by B.
    assert hits == [hit("ZZZT", B)]
    assert a.calls == [("search", ("zzz", 1))]
    assert c.calls == []


async def test_search_that_finds_nothing_anywhere_is_empty(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, health: HealthBoard
) -> None:
    assert await router.search("zzz") == []
    assert a.calls == [("search", ("zzz", 10))]

    # One of them answered, so nothing found is the answer.
    a.fail_all(ProviderUnavailable("down"))
    assert await router.search("zzz") == []
    assert health.get(A).consecutive_failures == 1


async def test_search_with_nobody_answering_raises_the_first_error(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    a.fail_all(AuthError("no"))
    b.fail_all(ProviderUnavailable("down"))

    with pytest.raises(AuthError):
        await router.search("zzz")


def test_a_ref_cannot_be_changed_through_the_mapping_it_was_made_from() -> None:
    symbols = {A: "A1"}
    one = InstrumentRef(1, "share", None, symbols)

    symbols[B] = "B1"

    assert dict(one.symbols) == {A: "A1"}
    assert one == InstrumentRef(1, "share", None, {A: "A1"})


def test_provider_error_is_the_root_of_what_the_router_handles() -> None:
    # The router's promise is about ``ProviderError``; these must stay inside it.
    for error in (RateLimited, LocallyThrottled, AuthError, SymbolNotSupported):
        assert issubclass(error, ProviderError)


# --- nobody could be asked, and why --------------------------------------------------


async def test_every_walk_says_held_back_when_blocks_alone_kept_it_from_asking(
    router: ProviderRouter,
    a: FakeProvider,
    b: FakeProvider,
    health: HealthBoard,
    limiter: RateLimiter,
) -> None:
    limiter.refused(A)
    limiter.refused(B)
    one = ref(1, a="A1", b="B1")
    on = date(2026, 2, 27)

    with pytest.raises(LocallyThrottled):
        await router.describe("ZZZT")
    with pytest.raises(LocallyThrottled):
        await router.search("zzz")
    with pytest.raises(LocallyThrottled):
        await router.history(one, "1d", START, START)
    with pytest.raises(LocallyThrottled):
        await router.splits(one)
    with pytest.raises(LocallyThrottled):
        await router.dividends(one)
    with pytest.raises(LocallyThrottled):
        await router.fx_historical("GBP", "USD", on)

    assert a.calls == [] and b.calls == []
    assert health.snapshot() == {}
    assert limiter.blocked_until(A) == limiter.blocked_until(B) == START + INITIAL


async def test_fx_live_with_every_provider_blocked_finds_nothing_and_raises_nothing(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, limiter: RateLimiter
) -> None:
    limiter.refused(A)
    limiter.refused(B)

    assert await router.fx_live("GBP", ["USD"]) == {}
    assert a.calls == [] and b.calls == []


async def test_search_with_one_provider_blocked_and_one_finding_nothing_is_empty(
    router: ProviderRouter, limiter: RateLimiter
) -> None:
    limiter.refused(A)

    assert await router.search("zzz") == []


async def test_no_provider_in_use_stays_no_provider_for_every_walk(
    registry: Registry, limiter: RateLimiter, health: HealthBoard
) -> None:
    router = ProviderRouter({}, registry, chains(A, B), limiter, health, batch_size=BATCH)
    # A block on a provider that is not in use changes nothing.
    limiter.refused(A)
    one = ref(1, a="A1")

    for walk in (
        router.describe("ZZZT"),
        router.search("zzz"),
        router.history(one, "1d", START, START),
        router.splits(one),
        router.dividends(one),
        router.fx_historical("GBP", "USD", date(2026, 2, 27)),
    ):
        with pytest.raises(ProviderUnavailable, match="no provider"):
            await walk
    assert isinstance((await router.quotes([one])).failures[1], ProviderUnavailable)


async def test_history_splits_and_dividends_of_a_ref_nobody_has_a_symbol_for(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider, limiter: RateLimiter
) -> None:
    # C is in use, but in no chain: as for quotes, a symbol for it alone is no use.
    for one in (ref(1), ref(2, c="C2")):
        with pytest.raises(SymbolNotSupported):
            await router.history(one, "1d", START, START)
        with pytest.raises(SymbolNotSupported):
            await router.history(one, "5m", START, START)
        with pytest.raises(SymbolNotSupported):
            await router.splits(one)
        with pytest.raises(SymbolNotSupported):
            await router.dividends(one)
    assert a.calls == [] and b.calls == []

    # It is about the ref, whatever state the providers are in.
    limiter.refused(A)
    limiter.refused(B)
    with pytest.raises(SymbolNotSupported):
        await router.splits(ref(1))


async def test_fx_live_tells_who_could_not_answer_from_who_has_no_such_pair(
    router: ProviderRouter, a: FakeProvider, b: FakeProvider
) -> None:
    failures: list[ProviderError] = []
    assert await router.fx_live("GBP", ["JPY"], failures=failures) == {}
    # Both answered, without the pair.
    assert failures == []

    b.fail_all(ProviderUnavailable("down"))
    assert await router.fx_live("GBP", ["JPY"], failures=failures) == {}
    assert [type(error) for error in failures] == [ProviderUnavailable]

    failures.clear()
    b.fail_all(SymbolNotSupported("no such pair"))
    a.fail_all(RateLimited("made-up refusal"))
    await router.fx_live("GBP", ["JPY"], failures=failures)
    assert [type(error) for error in failures] == [RateLimited]
    # Left alone after the refusal: still no answer about the pair.
    failures.clear()
    await router.fx_live("GBP", ["JPY"], failures=failures)
    assert [type(error) for error in failures] == [LocallyThrottled]
