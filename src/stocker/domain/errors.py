"""What can go wrong when talking to a market data provider or a notifier.

These live here, not in ``stocker.providers``, so the domain types can refer
to them without importing the providers package.
"""

from datetime import timedelta


class ProviderError(Exception):
    """A market data provider could not do what was asked."""


class ProviderUnavailable(ProviderError):
    """The provider cannot be reached or is not answering properly."""


class SymbolNotSupported(ProviderError):
    """The provider does not know the symbol."""


class CapabilityNotSupported(ProviderError):
    """The provider, or the key it was given, cannot do what was asked."""


class RateLimited(ProviderError):
    """The provider refused the request because too many were made."""

    def __init__(self, *args: object, retry_after: timedelta | None = None) -> None:
        super().__init__(*args)
        # How long the provider said to stay away, when it said.
        self.retry_after = retry_after


class AuthError(ProviderError):
    """The provider refused the credentials."""


class DeliveryError(Exception):
    """A notifier could not deliver a message."""
