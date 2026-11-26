"""The contracts a market data provider and a notifier fulfil.

A provider does some of the things in ``Capability`` and has one protocol
here for each. ``tests/providers/contract.py`` holds the rules every one of
them keeps.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, ClassVar, Literal, Protocol

from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    DeliveryError,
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
    Interval,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)

__all__ = [
    "METHOD_FOR",
    "AuthError",
    "CapabilityNotSupported",
    "Checking",
    "DeliveryError",
    "DescribeProvider",
    "DividendsProvider",
    "FundamentalsProvider",
    "FxHistoricalProvider",
    "FxLiveProvider",
    "HistoryProvider",
    "KeyCheck",
    "MarketDataProvider",
    "Notifier",
    "ProbeOutcome",
    "Probing",
    "Provider",
    "ProviderError",
    "ProviderUnavailable",
    "QuoteProvider",
    "RateLimited",
    "SearchProvider",
    "SplitsProvider",
    "SymbolNotSupported",
]


class Provider(Protocol):
    # Written to every value the provider returns, as its ``source``.
    id: ClassVar[str]
    display_name: ClassVar[str]
    requires_api_key: ClassVar[bool]


class QuoteProvider(Provider, Protocol):
    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        """Fetch a quote for each request. Every price is in the major unit.

        A symbol that cannot be quoted goes in ``failures`` and the rest are
        still returned. Raises a ``ProviderError`` only when the whole
        provider is unusable.
        """
        ...


class DescribeProvider(Provider, Protocol):
    async def describe(self, symbol: str) -> SymbolInfo:
        """Look up what ``symbol`` is. Raises ``SymbolNotSupported`` if unknown."""
        ...


class SearchProvider(Provider, Protocol):
    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Find up to ``limit`` instruments matching ``query``, best first. May find none."""
        ...


class HistoryProvider(Provider, Protocol):
    async def get_history(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """Fetch the bars from ``start`` to ``end``, ascending, split-adjusted.

        Raises ``SymbolNotSupported`` if the symbol is unknown.
        """
        ...


class SplitsProvider(Provider, Protocol):
    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        """Fetch the splits with an ex-date on or after ``since`` (all of them if None).

        Raises ``SymbolNotSupported`` if the symbol is unknown.
        """
        ...


class DividendsProvider(Provider, Protocol):
    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        """Fetch the dividends with an ex-date on or after ``since`` (all of them if None).

        Raises ``SymbolNotSupported`` if the symbol is unknown.
        """
        ...


class FundamentalsProvider(Provider, Protocol):
    async def get_fundamentals(self, symbol: str) -> Fundamentals:
        """Fetch the market value and the trailing price to earnings of ``symbol``.

        The market value is in the major unit of its currency. A figure the source has
        none of is None, and an answer with both None is still an answer. Raises
        ``SymbolNotSupported`` if the symbol is unknown.
        """
        ...


class FxLiveProvider(Provider, Protocol):
    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        """Fetch the current rate from ``base`` to each of ``quotes``.

        A quote the provider has no rate for is left out of the answer.
        """
        ...


class FxHistoricalProvider(Provider, Protocol):
    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        """Fetch the rate for the day ``on``, or the nearest earlier day the provider has.

        Raises ``SymbolNotSupported`` if it has none.
        """
        ...


class Probing(Protocol):
    """Optional: a provider whose abilities depend on the key it was given."""

    async def probe(self) -> frozenset[Capability]:
        """Find out which capabilities this key can use."""
        ...


# What trying one capability with a key showed: a call went through; the key or its
# plan does not allow it; or nothing was learnt (an outage, a refusal for rate).
ProbeOutcome = Literal["confirmed", "refused", "unchecked"]


@dataclass(frozen=True)
class KeyCheck:
    """What trying a key showed, capability by capability."""

    # The service refused the key itself. Every outcome is then ``refused``.
    key_refused: bool
    outcomes: Mapping[Capability, ProbeOutcome]


class Checking(Protocol):
    """Optional: a provider that can say what trying its key showed, and what it did not."""

    async def check(self) -> KeyCheck:
        """Try each capability once and say how each try ended."""
        ...


class MarketDataProvider(QuoteProvider, DescribeProvider, Protocol):
    """What the alert check needs: quotes, and a description of a symbol."""


# The method that carries out each capability.
METHOD_FOR: dict[Capability, str] = {
    "quote": "get_quotes",
    "describe": "describe",
    "search": "search",
    "history_daily": "get_history",
    "history_intraday": "get_history",
    "splits": "get_splits",
    "dividends": "get_dividends",
    "fx_live": "get_rates",
    "fx_historical": "get_historical",
    "fundamentals": "get_fundamentals",
}


class Notifier(Protocol):
    # The value written to ``NotificationLog.channel``.
    channel: str
    # The secret address, used only to redact it from error text. Never logged.
    address: str | None

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        """Deliver one message. Raises ``DeliveryError`` if it cannot be delivered.

        ``url`` is where to read more. ``payload`` is what a webhook is sent in place of
        the words; a notifier that sends words takes no notice of it.
        """
        ...
