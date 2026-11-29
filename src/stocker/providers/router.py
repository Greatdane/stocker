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
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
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
    Fundamentals,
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
from stocker.providers.ratelimit import LocallyThrottled, RateLimiter, one_failure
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


# What the error says when nobody is in use for what was asked.
_NO_PROVIDER = "no provider"


def _no_provider() -> ProviderUnavailable:
    return ProviderUnavailable(_NO_PROVIDER)


def nobody_to_ask(error: ProviderError) -> bool:
    """Whether ``error`` is the router's own, for a question no provider is in use for.

    Nobody was asked and nobody failed: asking again later gets the same answer, until
    the providers in use or their chains are changed.
    """
    return isinstance(error, ProviderUnavailable) and error.args == (_NO_PROVIDER,)


def _no_symbol(ref: InstrumentRef) -> SymbolNotSupported:
    return SymbolNotSupported(f"no provider in use has a symbol for instrument {ref.instrument_id}")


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

    @property
    def chains(self) -> Chains:
        """The chains in force: who is asked for what, in which order."""
        return self._config.chains

    def provider(self, provider_id: str) -> Provider | None:
        """The provider with that id if it is in use: switched on, and holding a key if
        it needs one. None otherwise."""
        return self._config.providers.get(provider_id)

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

    def _held_back(self, provider_id: str) -> LocallyThrottled | None:
        """Why the provider is not asked now, if it is being left alone after a refusal.

        The limiter owns the clock: it says whether a block is still running. The error
        is what a request would get from the provider's own throttle, were it sent. It is
        never reported to the limiter or the board, since nobody was asked anything.
        """
        until = self._limiter.blocked_until(provider_id)
        if until is None:
            return None
        return LocallyThrottled(f"{provider_id} is not asked again until {until.isoformat()}")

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
        except ProviderError as error:
            retry_after = error.retry_after if isinstance(error, RateLimited) else None
            self._failed(provider_id, capability, error, retry_after)
            raise

    def _failed(
        self,
        provider_id: str,
        capability: Capability,
        error: ProviderError,
        retry_after: timedelta | None,
    ) -> None:
        """Report one failure of a provider to the limiter and the board, where it is one.

        An error about the request, and a request the limiter held back, are held
        against nobody. ``retry_after`` goes to the limiter as the provider gave it:
        the limiter decides what it is worth.
        """
        # The class only: a message may hold what must not be logged.
        logger.debug("%s failed %s: %s", provider_id, capability, type(error).__name__)
        if isinstance(error, (*_ABOUT_THE_REQUEST, LocallyThrottled)):
            return
        if isinstance(error, RateLimited):
            blocked_until = self._limiter.refused(provider_id, retry_after)
            self._health.failure(provider_id, error, blocked_until)
        else:
            self._health.failure(provider_id, error)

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
        *,
        accept: Callable[[Any], bool] | None = None,
    ) -> tuple[str, Any]:
        """The first answer from ``candidates``, each a provider and what to call it with.

        Returns the provider's id with its answer. Raises the first error met. If none
        was met because every candidate is being left alone after a refusal, raises
        ``LocallyThrottled``; if there was no candidate at all, ``ProviderUnavailable``.

        An answer that ``accept`` turns down is not returned, and the next candidate is
        asked. It counts as ``SymbolNotSupported`` from that provider: the provider
        answered, and is not blamed for an answer that is of no use to the caller.
        """
        first_error: ProviderError | None = None
        held_back: LocallyThrottled | None = None
        for provider_id, args in candidates:
            blocked = self._held_back(provider_id)
            if blocked is not None:
                held_back = held_back or blocked
                continue
            try:
                answer = await self._ask(config, provider_id, capability, *args)
            except ProviderError as error:
                if first_error is None:
                    first_error = error
                continue
            if accept is None or accept(answer):
                return provider_id, answer
            if first_error is None:
                first_error = SymbolNotSupported(f"{provider_id} has no answer that can be used")
        raise first_error or held_back or _no_provider()

    async def _first_for_ref(
        self, config: _Config, capability: Capability, ref: InstrumentRef, *args: object
    ) -> Any:
        """The first answer down the ref's chain, each provider called with its own symbol
        for the ref ahead of ``args``.

        Raises as ``_first`` does, and ``SymbolNotSupported`` if providers are in use
        for this but none of them has a symbol for the ref.
        """
        usable = self._usable(config, capability, mic=ref.mic, kind=ref.kind)
        candidates = [(p, (ref.symbols[p], *args)) for p in usable if ref.symbols.get(p)]
        if usable and not candidates:
            raise _no_symbol(ref)
        _, answer = await self._first(config, capability, candidates)
        return answer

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
                failures[ref.instrument_id] = _no_symbol(ref)
            else:
                failures[ref.instrument_id] = _no_provider()

        # Providers not asked again in this call, each with the reason: it failed as a
        # whole here, or the limiter is leaving it alone after an earlier refusal.
        failed: dict[str, ProviderError] = {}
        held_back: dict[str, LocallyThrottled] = {}
        # For a ref passed from one blocked provider to the next: the first block met.
        only_held_back: dict[int, LocallyThrottled] = {}
        while waiting:
            groups: dict[str, list[InstrumentRef]] = {}
            for instrument_id, chain in list(waiting.items()):
                while chain:
                    head = chain[0]
                    if head in failed:
                        # The failure that kept this ref from being asked is its failure too.
                        first_errors.setdefault(instrument_id, failed[head])
                    else:
                        blocked = held_back.get(head) or self._held_back(head)
                        if blocked is None:
                            break
                        held_back[head] = blocked
                        only_held_back.setdefault(instrument_id, blocked)
                    chain.popleft()
                if chain:
                    groups.setdefault(chain[0], []).append(wanted[instrument_id])
                else:
                    del waiting[instrument_id]
                    # A provider that was asked, or failed, left an error. With none,
                    # every provider of the chain was one the limiter is holding back.
                    failures[instrument_id] = (
                        first_errors.get(instrument_id) or only_held_back[instrument_id]
                    )
            for provider_id, group in groups.items():
                for some in batched(group, self._batch_size):
                    if provider_id in failed:
                        # An earlier slice failed. These are regrouped on the next round.
                        continue
                    try:
                        answers, failure = await self._quote_slice(config, provider_id, some)
                    except ProviderError as error:
                        # An unknown symbol is about this slice, not about the provider.
                        failure = None if isinstance(error, SymbolNotSupported) else error
                        answers = dict.fromkeys((ref.instrument_id for ref in some), error)
                    if failure is not None:
                        failed[provider_id] = failure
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
    ) -> tuple[dict[int, Quote | ProviderError], ProviderError | None]:
        """One ``get_quotes`` call: what the provider said about each of ``refs``, and
        the error that stands for the provider's failure if the answer amounts to one.

        Raises the ``ProviderError`` of a call that failed as a whole. Of what the call
        returned:

        * with at least one quote it is a success, and a failure beside the quotes is
          about that symbol alone and is held against nobody;
        * with no quote and an error about the request (an unknown symbol) among the
          failures, the provider is neither praised nor blamed;
        * with no quote and nothing but outage-class failures, the provider has failed,
          once: that is how one that asks symbol by symbol reports being down or refused.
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
        errors = [answer for answer in answers.values() if not isinstance(answer, Quote)]
        if len(errors) < len(answers):
            self._answered(provider_id)
            return answers, None
        if any(isinstance(error, _ABOUT_THE_REQUEST) for error in errors):
            return answers, None
        failure, retry_after = one_failure(errors)
        self._failed(provider_id, "quote", failure, retry_after)
        return answers, failure

    # --- everything else -------------------------------------------------------------

    async def describe(self, symbol: str, provider_id: str | None = None) -> SymbolInfo:
        """What ``symbol`` is, with ``source`` naming the provider that said so.

        With a ``provider_id``, only that provider is asked, whether or not the chain
        names it. Raises the first error met; ``LocallyThrottled`` if nobody was asked
        because each is being left alone after a refusal; ``ProviderUnavailable`` if no
        provider is in use for this.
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

        Empty if a provider answered and none found anything. If none answered at all,
        raises as ``describe`` does.
        """
        config = self._config
        first_error: ProviderError | None = None
        held_back: LocallyThrottled | None = None
        answered = False
        for provider_id in self._usable(config, "search"):
            blocked = self._held_back(provider_id)
            if blocked is not None:
                held_back = held_back or blocked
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
        raise first_error or held_back or _no_provider()

    async def history(
        self, ref: InstrumentRef, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """The bars of ``ref`` from ``start`` to ``end``.

        Raises as ``describe`` does, and ``SymbolNotSupported`` if no provider in use
        for this has a symbol for ``ref``.
        """
        capability: Capability = "history_daily" if interval == "1d" else "history_intraday"
        series: BarSeries = await self._first_for_ref(
            self._config, capability, ref, interval, start, end
        )
        return series

    async def splits(self, ref: InstrumentRef, since: date | None = None) -> list[Split]:
        """The splits of ``ref`` from ``since`` on. Raises as ``history`` does."""
        splits: list[Split] = await self._first_for_ref(self._config, "splits", ref, since)
        return splits

    async def dividends(self, ref: InstrumentRef, since: date | None = None) -> list[Dividend]:
        """The dividends of ``ref`` from ``since`` on. Raises as ``history`` does."""
        dividends: list[Dividend] = await self._first_for_ref(self._config, "dividends", ref, since)
        return dividends

    async def fundamentals(self, ref: InstrumentRef) -> Fundamentals:
        """The market value and price to earnings of ``ref``, from the first provider in
        its chain that declares them and answers. Raises as ``history`` does."""
        fundamentals: Fundamentals = await self._first_for_ref(self._config, "fundamentals", ref)
        return fundamentals

    async def fx_live(
        self,
        base: str,
        quotes: list[str],
        *,
        accept: Callable[[FxRate], bool] | None = None,
        failures: list[ProviderError] | None = None,
    ) -> dict[str, FxRate]:
        """The current rate from ``base`` to each of ``quotes`` that any provider has.

        Each provider down the chain is asked only for the quotes still missing. Returns
        what was found, by quote, which may be nothing. Never raises a ``ProviderError``.

        A rate that ``accept`` turns down is left out, and its quote stays missing for
        the next provider.

        ``failures``, when given, is added to: one error for each provider that was to
        be asked for a quote and could not answer (an outage, a refusal, being left alone
        after one), and ``ProviderUnavailable`` if no provider is in use for this at
        all. A provider that answered without the pair, or said it has none, adds
        nothing. So a quote that is missing with nothing added is one nobody carries.
        """
        config = self._config
        missing = list(dict.fromkeys(quotes))
        found: dict[str, FxRate] = {}
        usable = self._usable(config, "fx_live")
        if not usable and failures is not None:
            failures.append(_no_provider())
        for provider_id in usable:
            if not missing:
                break
            held_back = self._held_back(provider_id)
            if held_back is not None:
                if failures is not None:
                    failures.append(held_back)
                continue
            try:
                rates: list[FxRate] = await self._ask(config, provider_id, "fx_live", base, missing)
            except ProviderError as error:
                if failures is not None and not isinstance(error, _ABOUT_THE_REQUEST):
                    failures.append(error)
                continue
            for rate in rates:
                if rate.base != base or rate.quote not in missing:
                    continue
                if accept is None or accept(rate):
                    found[rate.quote] = rate
                    missing.remove(rate.quote)
        return found

    async def fx_historical(
        self,
        base: str,
        quote: str,
        on: date,
        *,
        accept: Callable[[FxRate], bool] | None = None,
    ) -> FxRate:
        """The rate from ``base`` to ``quote`` for the day ``on``. Raises as ``describe`` does.

        A rate that ``accept`` turns down counts as ``SymbolNotSupported`` from the
        provider that gave it, and the next one in the chain is asked.
        """
        config = self._config
        candidates = [(p, (base, quote, on)) for p in self._usable(config, "fx_historical")]
        _, answer = await self._first(config, "fx_historical", candidates, accept=accept)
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
