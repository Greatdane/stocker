"""The contracts a market data provider and a notifier fulfil."""

from typing import ClassVar, Protocol

from stocker.domain.errors import (
    AuthError,
    DeliveryError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import QuoteBatch, QuoteRequest, SymbolInfo

__all__ = [
    "AuthError",
    "DeliveryError",
    "MarketDataProvider",
    "Notifier",
    "ProviderError",
    "ProviderUnavailable",
    "RateLimited",
    "SymbolNotSupported",
]


class MarketDataProvider(Protocol):
    id: ClassVar[str]
    display_name: ClassVar[str]
    requires_api_key: ClassVar[bool]

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        """Fetch a quote for each request. Every price is in the major unit.

        A symbol that cannot be quoted goes in ``failures`` and the rest are
        still returned. Raises a ``ProviderError`` only when the whole
        provider is unusable.
        """
        ...

    async def describe(self, symbol: str) -> SymbolInfo:
        """Look up what ``symbol`` is. Raises ``SymbolNotSupported`` if unknown."""
        ...


class Notifier(Protocol):
    # The value written to ``NotificationLog.channel``.
    channel: str
    # The secret address, used only to redact it from error text. Never logged.
    address: str | None

    async def send(self, title: str, body: str, *, url: str | None = None) -> None:
        """Deliver one message. Raises ``DeliveryError`` if it cannot be delivered."""
        ...
