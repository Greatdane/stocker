"""Market data providers, and the choice between them."""

from stocker.clock import Clock
from stocker.config import Settings
from stocker.providers.base import MarketDataProvider
from stocker.providers.fake import FakeProvider
from stocker.providers.market.yfinance_provider import YFinanceProvider


def make_provider(settings: Settings, clock: Clock) -> MarketDataProvider:
    """Build the provider named by ``settings.provider``."""
    if settings.provider == "fake":
        return FakeProvider(clock)
    return YFinanceProvider(clock)
