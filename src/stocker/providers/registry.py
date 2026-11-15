"""The data providers Stocker has, and what each one declares about itself.

A provider is one module that defines ``SPEC``, and one line in
``PROVIDER_MODULES``. Everything else learns about it from its spec: what it
can do, how often it may be asked, the terms its data comes with, and how to
build it.
"""

import importlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, get_args

import httpx

from stocker.clock import Clock
from stocker.config import Settings
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import Capability
from stocker.providers.base import Provider
from stocker.providers.ratelimit import Limits, Throttle

if TYPE_CHECKING:
    from stocker.providers.fake import FakeProvider

# Each module defines ``SPEC``. This list is the only place a provider is named.
PROVIDER_MODULES: tuple[str, ...] = (
    "stocker.providers.market.yfinance_provider",
    "stocker.providers.fx.frankfurter",
    "stocker.providers.fx.fawazahmed0",
    "stocker.providers.fx.open_er_api",
    "stocker.providers.market.finnhub_provider",
    "stocker.providers.market.coingecko_provider",
)

# An id is part of an environment variable's name and of a canonical id.
_ID = re.compile(r"[a-z][a-z0-9_]*", re.ASCII)
_CAPABILITIES: frozenset[str] = frozenset(get_args(Capability))


@dataclass(frozen=True)
class Credit:
    """The attribution a source asks for, and where it has to be shown."""

    text: str
    url: str
    where: Literal["settings", "beside_prices"]


@dataclass(frozen=True)
class ProviderContext:
    """What a provider is built from.

    The key, and the settings with their passphrase, are left out of what is printed
    for a context, so neither can reach a log, a traceback or a test report that way.
    """

    settings: Settings = field(repr=False)
    clock: Clock
    # Awaited once before each request the provider sends.
    throttle: Throttle
    http: httpx.AsyncClient
    # A secret: a provider never logs it or puts it in an error.
    api_key: str | None = field(repr=False)
    exchanges: ExchangeTable


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    display_name: str
    requires_api_key: bool
    capabilities: frozenset[Capability]
    factory: Callable[[ProviderContext], Provider]
    limits: Limits
    enabled_by_default: bool = True
    credit: Credit | None = None
    # ``cache_24h``: the source's terms forbid keeping its data longer.
    storage: Literal["permanent", "cache_24h"] = "permanent"
    redistributable: bool = True
    terms_url: str = ""
    # Outranks ``Settings.quote_cache_seconds`` for this provider's quotes.
    quote_cache_seconds: int | None = None
    # How the provider writes a symbol that trades on no exchange, by pseudo-venue:
    # {"INDEX": "^{ticker}", "FX": "{ticker}=X", ...}.
    pseudo_formats: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.id):
            raise ValueError(
                f"{self.id!r} is not a provider id: lower-case letters, digits and "
                "underscores, starting with a letter"
            )
        unknown = sorted(set(self.capabilities) - _CAPABILITIES)
        if unknown:
            raise ValueError(f"{self.id}: {unknown[0]!r} is not a capability")
        # Copies that cannot be changed, so one spec can be shared by everything.
        object.__setattr__(self, "capabilities", frozenset(self.capabilities))
        object.__setattr__(self, "pseudo_formats", MappingProxyType(dict(self.pseudo_formats)))


class UnknownProvider(KeyError):
    """No provider with that id is registered."""


class Registry:
    """The providers, by id. Raises ``ValueError`` if two have the same id."""

    def __init__(self, specs: Iterable[ProviderSpec]) -> None:
        self._specs: dict[str, ProviderSpec] = {}
        for spec in specs:
            if spec.id in self._specs:
                raise ValueError(f"the provider id {spec.id!r} is registered twice")
            self._specs[spec.id] = spec

    def get(self, provider_id: str) -> ProviderSpec:
        """The spec of the provider with that id. Raises ``UnknownProvider`` if there is none."""
        try:
            return self._specs[provider_id]
        except KeyError:
            raise UnknownProvider(provider_id) from None

    def all(self) -> list[ProviderSpec]:
        """Every spec, in the order they were registered."""
        return list(self._specs.values())


def load_registry(modules: Sequence[str] = PROVIDER_MODULES) -> Registry:
    """The registry of the ``SPEC`` each of ``modules`` defines, in that order.

    Raises ``TypeError`` if a module defines none.
    """
    specs = []
    for name in modules:
        spec = getattr(importlib.import_module(name), "SPEC", None)
        if not isinstance(spec, ProviderSpec):
            raise TypeError(f"the provider module {name} must define SPEC, a ProviderSpec")
        specs.append(spec)
    return Registry(specs)


def fake_registry(fake: "FakeProvider") -> Registry:
    """A registry of ``fake`` alone, for tests and for ``STOCKER_PROVIDER=fake``."""
    # Imported here: the fake's module needs this one for its spec.
    from stocker.providers.fake import fake_spec

    return Registry([fake_spec(fake)])
