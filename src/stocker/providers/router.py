"""Who is asked for each price, bar, split, dividend and rate, and who is asked next.

For each capability there is a chain of providers (``Chains``). The router walks it:
a provider that is not in use, cannot do the thing, has no symbol for the instrument or
is being left alone after a refusal is passed over, and one that fails hands the request
to the next. What each provider did is reported to the rate limiter and the health board.

The router sends nothing itself and takes no tokens: each provider awaits its own
throttle before every request it sends.
"""

import logging
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched
from types import MappingProxyType
from typing import Any

from stocker.domain.errors import (
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import (
    BarSeries,
    Capability,
    Dividend,
    FxRate,
    InstrumentKind,
    Interval,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.base import METHOD_FOR, Provider
from stocker.providers.health import HealthBoard
from stocker.providers.ratelimit import LocallyThrottled, RateLimiter
from stocker.providers.registry import Registry
from stocker.services.provider_config import Chains

logger = logging.getLogger(__name__)

# Errors that say something about the request. A provider that raises one has answered.
_ABOUT_THE_REQUEST = (SymbolNotSupported, CapabilityNotSupported)


@dataclass(frozen=True)
class InstrumentRef:
    """One instrument, as the router needs it: where it trades and what each provider calls it.

    ``instrument_id`` only tells one instrument from another within a call. Zero and
    negative ids are ids like any other: none of them means "not saved" here.
    """

    instrument_id: int
    kind: InstrumentKind
    mic: str | None
    # Provider id → that provider's symbol.
    symbols: Mapping[str, str]

    def __post_init__(self) -> None:
        # A copy that cannot be changed, as the rest of the ref cannot.
        object.__setattr__(self, "symbols", MappingProxyType(dict(self.symbols)))


@dataclass(frozen=True)
class _Config:
    """What ``reconfigure`` replaces, in one piece, so a call under way keeps what it began with."""

    providers: Mapping[str, Provider]
    chains: Chains
    probed: Mapping[str, frozenset[Capability]]


def _no_provider() -> ProviderUnavailable:
    return ProviderUnavailable("no provider")


class ProviderRouter:
    """Carries out each request with the first provider in its chain that can.

    ``providers`` holds only the providers that were built: enabled, and holding a key if
    they need one. ``probed`` narrows a provider to the capabilities its key was found
    to have. Raises ``UnknownProvider`` if a provider is not in the registry.
    """

    def __init__(
        self,
        providers: Mapping[str, Provider],
        registry: Registry,
        chains: Chains,
        limiter: RateLimiter,
        health: HealthBoard,
        *,
        batch_size: int,
        probed: Mapping[str, frozenset[Capability]] | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be at least 1, not {batch_size}")
        self._registry = registry
        self._limiter = limiter
        self._health = health
        self._batch_size = batch_size
        self._config = self._checked(providers, chains, probed)

    def reconfigure(
        self,
        providers: Mapping[str, Provider],
        chains: Chains,
        probed: Mapping[str, frozenset[Capability]] | None = None,
    ) -> None:
        """Replace the providers in use, the chains and the probed capabilities.

        A call already under way finishes with what it started with. Raises
        ``UnknownProvider``, changing nothing, if a provider is not in the registry.
        """
        self._config = self._checked(providers, chains, probed)

    def _checked(
        self,
        providers: Mapping[str, Provider],
        chains: Chains,
        probed: Mapping[str, frozenset[Capability]] | None,
    ) -> _Config:
        for provider_id in providers:
            self._registry.get(provider_id)
        return _Config(
            providers=dict(providers),
            chains=chains,
            probed={} if probed is None else {k: frozenset(v) for k, v in probed.items()},
        )

    def display_name(self, provider_id: str) -> str:
        """The provider's name, for any registered provider, in use or not.

        Raises ``UnknownProvider`` for an id that is not registered.
        """
        return self._registry.get(provider_id).display_name

    def usable(
        self,
        capability: Capability,
        *,
        mic: str | None = None,
        kind: InstrumentKind | None = None,
    ) -> tuple[str, ...]:
        """The providers that can be asked for ``capability``, in the order to ask them.

        This is the chain for the exchange, else for the kind, else the default one,
        without the providers that are not in use or cannot do it.
        """
        return self._usable(self._config, capability, mic=mic, kind=kind)

    def _usable(
        self,
        config: _Config,
        capability: Capability,
        *,
        mic: str | None = None,
        kind: InstrumentKind | None = None,
    ) -> tuple[str, ...]:
        chain = config.chains.chain(capability, mic=mic, kind=kind)
        # ``fromkeys``: a provider named twice is asked once, where it first stands.
        return tuple(
            provider_id
            for provider_id in dict.fromkeys(chain)
            if self._can(config, provider_id, capability)
        )

    def _can(self, config: _Config, provider_id: str, capability: Capability) -> bool:
        # First, so that a chain may name a provider the registry does not have.
        if provider_id not in config.providers:
            return False
        if capability not in self._registry.get(provider_id).capabilities:
            return False
        probed = config.probed.get(provider_id)
        return probed is None or capability in probed

    def _blocked(self, provider_id: str) -> bool:
        """Whether the provider is being left alone after a refusal. The limiter owns the clock."""
        return self._limiter.blocked_until(provider_id) is not None

    # --- one request to one provider -------------------------------------------------

    async def _call(
        self, config: _Config, provider_id: str, capability: Capability, *args: object
    ) -> Any:
        """Ask one provider, and report it to the limiter and the board if it fails.

        Raises the provider's ``ProviderError`` once it is recorded. Only an error the
        call itself raised is recorded, here and nowhere else. Anything that is not a
        ``ProviderError`` is a bug and passes through untouched.
        """
        method = getattr(config.providers[provider_id], METHOD_FOR[capability])
        try:
            return await method(*args)
        except _ABOUT_THE_REQUEST:
            raise
        except LocallyThrottled:
            # The limiter held the request back: nothing was sent, so nobody refused.
            logger.debug("%s: %s held back by the rate limit", provider_id, capability)
            raise
        except RateLimited as error:
            # ``retry_after`` goes as the provider gave it: the limiter decides its worth.
            blocked_until = self._limiter.refused(provider_id, error.retry_after)
            self._health.failure(provider_id, error, blocked_until)
            logger.debug("%s refused %s for asking too often", provider_id, capability)
            raise
        except ProviderError as error:
            self._health.failure(provider_id, error)
            # The class only: a message may hold what must not be logged.
            logger.debug("%s failed %s: %s", provider_id, capability, type(error).__name__)
            raise

    def _answered(self, provider_id: str) -> None:
        self._limiter.succeeded(provider_id)
        self._health.success(provider_id)

    async def _ask(
        self, config: _Config, provider_id: str, capability: Capability, *args: object
    ) -> Any:
        """``_call``, for a capability where whatever the provider returns is a success.

        An unknown symbol or a missing capability is neither success nor failure: the
        provider may have said so without being asked anything.
        """
        answer = await self._call(config, provider_id, capability, *args)
        self._answered(provider_id)
        return answer

    async def _first(
        self,
        config: _Config,
        capability: Capability,
        candidates: Iterable[tuple[str, tuple[object, ...]]],
    ) -> tuple[str, Any]:
        """The first answer from ``candidates``, each a provider and what to call it with.

        Returns the provider's id with its answer. Raises the first error met, or
        ``ProviderUnavailable`` if no provider was asked.
        """
        first_error: ProviderError | None = None
        for provider_id, args in candidates:
            if self._blocked(provider_id):
                continue
            try:
                return provider_id, await self._ask(config, provider_id, capability, *args)
            except ProviderError as error:
                if first_error is None:
                    first_error = error
        raise first_error if first_error is not None else _no_provider()

    def _for_ref(
        self, config: _Config, capability: Capability, ref: InstrumentRef, *args: object
    ) -> list[tuple[str, tuple[object, ...]]]:
        """The ref's chain, each provider with its own symbol for the ref ahead of ``args``."""
        return [
            (provider_id, (ref.symbols[provider_id], *args))
            for provider_id in self._usable(config, capability, mic=ref.mic, kind=ref.kind)
            if ref.symbols.get(provider_id)
        ]

    # --- quotes ----------------------------------------------------------------------

    async def quotes(self, refs: list[InstrumentRef]) -> QuoteBatch:
        """A quote for each ref, from the first provider in the ref's chain that has one.

        Never raises a ``ProviderError``: each instrument ends in exactly one of
        ``quotes`` and ``failures``, with the first failure met for it. Refs with the
        same id are asked once. Raises ``ValueError`` if two refs with the same id are
        not the same instrument.
        """
        config = self._config
        wanted = _distinct(refs)
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        first_errors: dict[int, ProviderError] = {}
        # For each ref still without a quote: the providers left to ask, next one first.
        waiting: dict[int, deque[str]] = {}
        for ref in wanted.values():
            usable = self._usable(config, "quote", mic=ref.mic, kind=ref.kind)
            chain = deque(p for p in usable if ref.symbols.get(p))
            if chain:
                waiting[ref.instrument_id] = chain
            elif usable:
                failures[ref.instrument_id] = SymbolNotSupported(
                    f"no provider in use has a symbol for instrument {ref.instrument_id}"
                )
            else:
                failures[ref.instrument_id] = _no_provider()

        # Providers not to ask (again) in this call: left alone after a refusal, or failed.
        passed_over: set[str] = set()
        while waiting:
            groups: dict[str, list[InstrumentRef]] = {}
            for instrument_id, chain in list(waiting.items()):
                while chain and (chain[0] in passed_over or self._blocked(chain[0])):
                    passed_over.add(chain.popleft())
                if chain:
                    groups.setdefault(chain[0], []).append(wanted[instrument_id])
                else:
                    del waiting[instrument_id]
                    failures[instrument_id] = first_errors.get(instrument_id, _no_provider())
            for provider_id, group in groups.items():
                for some in batched(group, self._batch_size):
                    if provider_id in passed_over:
                        # An earlier slice failed. These are regrouped on the next round.
                        continue
                    try:
                        answers = await self._quote_slice(config, provider_id, some)
                    except ProviderError as error:
                        if not isinstance(error, SymbolNotSupported):
                            passed_over.add(provider_id)
                        answers = dict.fromkeys((ref.instrument_id for ref in some), error)
                    for instrument_id, answer in answers.items():
                        if isinstance(answer, Quote):
                            quotes[instrument_id] = answer
                            del waiting[instrument_id]
                        else:
                            first_errors.setdefault(instrument_id, answer)
                            waiting[instrument_id].popleft()
        return QuoteBatch(quotes=quotes, failures=failures)

    async def _quote_slice(
        self, config: _Config, provider_id: str, refs: tuple[InstrumentRef, ...]
    ) -> dict[int, Quote | ProviderError]:
        """One ``get_quotes`` call: what the provider said about each of ``refs``.

        Raises the ``ProviderError`` of a call that failed as a whole. A failure the
        provider reported for one symbol is returned, and is held against nobody: only
        an error the call raised blocks a provider or counts against its health.
        """
        requests = [
            QuoteRequest(instrument_id=ref.instrument_id, symbol=ref.symbols[provider_id])
            for ref in refs
        ]
        batch: QuoteBatch = await self._call(config, provider_id, "quote", requests)
        answers: dict[int, Quote | ProviderError] = {}
        for request in requests:
            quote = batch.quotes.get(request.instrument_id)
            if quote is not None:
                answers[request.instrument_id] = quote
            else:
                answers[request.instrument_id] = batch.failures.get(
                    request.instrument_id
                ) or ProviderUnavailable(f"{provider_id} gave no answer for {request.symbol}")
        # An answer in which every symbol failed for a reason of the provider's own is
        # how a provider that asks symbol by symbol reports being down. It is no success.
        if any(isinstance(answer, (Quote, *_ABOUT_THE_REQUEST)) for answer in answers.values()):
            self._answered(provider_id)
        return answers

    # --- everything else -------------------------------------------------------------

    async def describe(self, symbol: str, provider_id: str | None = None) -> SymbolInfo:
        """What ``symbol`` is, with ``source`` naming the provider that said so.

        With a ``provider_id``, only that provider is asked, whether or not the chain
        names it. Raises the first error met, or ``ProviderUnavailable`` if no provider
        could be asked.
        """
        config = self._config
        if provider_id is None:
            asked = self._usable(config, "describe")
        else:
            asked = (provider_id,) if self._can(config, provider_id, "describe") else ()
        source, answer = await self._first(config, "describe", [(p, (symbol,)) for p in asked])
        info: SymbolInfo = answer
        return info if info.source is not None else info.model_copy(update={"source": source})

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """The first answer down the chain that found anything. Providers are not merged.

        Empty if a provider answered and none found anything. Raises the first error
        met, or ``ProviderUnavailable``, if no provider answered at all.
        """
        config = self._config
        first_error: ProviderError | None = None
        answered = False
        for provider_id in self._usable(config, "search"):
            if self._blocked(provider_id):
                continue
            try:
                hits: list[SearchHit] = await self._ask(config, provider_id, "search", query, limit)
            except ProviderError as error:
                if first_error is None:
                    first_error = error
                continue
            if hits:
                return hits
            answered = True
        if answered:
            return []
        raise first_error if first_error is not None else _no_provider()

    async def history(
        self, ref: InstrumentRef, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """The bars of ``ref`` from ``start`` to ``end``. Raises as ``describe`` does."""
        config = self._config
        capability: Capability = "history_daily" if interval == "1d" else "history_intraday"
        candidates = self._for_ref(config, capability, ref, interval, start, end)
        _, answer = await self._first(config, capability, candidates)
        series: BarSeries = answer
        return series

    async def splits(self, ref: InstrumentRef, since: date | None = None) -> list[Split]:
        """The splits of ``ref`` from ``since`` on. Raises as ``describe`` does."""
        config = self._config
        _, answer = await self._first(config, "splits", self._for_ref(config, "splits", ref, since))
        splits: list[Split] = answer
        return splits

    async def dividends(self, ref: InstrumentRef, since: date | None = None) -> list[Dividend]:
        """The dividends of ``ref`` from ``since`` on. Raises as ``describe`` does."""
        config = self._config
        candidates = self._for_ref(config, "dividends", ref, since)
        _, answer = await self._first(config, "dividends", candidates)
        dividends: list[Dividend] = answer
        return dividends

    async def fx_live(self, base: str, quotes: list[str]) -> dict[str, FxRate]:
        """The current rate from ``base`` to each of ``quotes`` that any provider has.

        Each provider down the chain is asked only for the quotes still missing. Returns
        what was found, by quote, which may be nothing. Never raises a ``ProviderError``.
        """
        config = self._config
        missing = list(dict.fromkeys(quotes))
        found: dict[str, FxRate] = {}
        for provider_id in self._usable(config, "fx_live"):
            if not missing:
                break
            if self._blocked(provider_id):
                continue
            try:
                rates: list[FxRate] = await self._ask(config, provider_id, "fx_live", base, missing)
            except ProviderError:
                continue
            for rate in rates:
                if rate.base == base and rate.quote in missing:
                    found[rate.quote] = rate
                    missing.remove(rate.quote)
        return found

    async def fx_historical(self, base: str, quote: str, on: date) -> FxRate:
        """The rate from ``base`` to ``quote`` for the day ``on``. Raises as ``describe`` does."""
        config = self._config
        candidates = [(p, (base, quote, on)) for p in self._usable(config, "fx_historical")]
        _, answer = await self._first(config, "fx_historical", candidates)
        rate: FxRate = answer
        return rate


def _distinct(refs: Iterable[InstrumentRef]) -> dict[int, InstrumentRef]:
    """``refs`` by instrument id, each once, in the order first seen.

    Raises ``ValueError`` if one id stands for two different instruments: answering
    both with one price would be wrong, and silently so.
    """
    distinct: dict[int, InstrumentRef] = {}
    for ref in refs:
        seen = distinct.setdefault(ref.instrument_id, ref)
        if seen != ref:
            raise ValueError(
                f"instrument id {ref.instrument_id} was given for two different instruments"
            )
    return distinct
