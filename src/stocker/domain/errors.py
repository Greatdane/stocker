"""What can go wrong when talking to a market data provider or a notifier.

These live here, not in ``stocker.providers``, so the domain types can refer
to them without importing the providers package.
"""


class ProviderError(Exception):
    """A market data provider could not do what was asked."""


class ProviderUnavailable(ProviderError):
    """The provider cannot be reached or is not answering properly."""


class SymbolNotSupported(ProviderError):
    """The provider does not know the symbol."""


class RateLimited(ProviderError):
    """The provider refused the request because too many were made."""


class AuthError(ProviderError):
    """The provider refused the credentials."""


class DeliveryError(Exception):
    """A notifier could not deliver a message."""
