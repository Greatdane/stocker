"""Market data providers, and the choice between them."""

from stocker.clock import Clock
from stocker.config import Settings
from stocker.providers.base import MarketDataProvider
from stocker.providers.fake import FakeProvider
from stocker.providers.market.yfinance_provider import YFinanceProvider


def make_provider(settings: Settings, clock: Clock) -> MarketDataProvider:
    """Build the provider named by ``settings.provider``.

    The fake one comes knowing a few made-up stocks, so there is something to try.
    """
    if settings.provider == "fake":
        fake = FakeProvider(clock)
        fake.add_demo_stocks()
        return fake
    return YFinanceProvider(clock)
