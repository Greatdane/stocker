"""An opt-in check against the real Yahoo service: ``pytest -m live``.

It asserts only the shape of the answer, never a value, and stores nothing.
"""

from datetime import timedelta
from decimal import Decimal

import pytest

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.domain.types import QuoteRequest
from stocker.providers.market.yfinance_provider import YFinanceProvider

SYMBOLS = ["AAPL", "VOD.L", "7203.T", "BTC-USD"]
# Longer than any run of days on which an exchange stays shut.
OLDEST = timedelta(days=10)


@pytest.mark.live
async def test_real_quotes_have_the_expected_shape() -> None:
    clock = SystemClock()
    provider = YFinanceProvider(clock, batch_size=Settings().quote_batch_size)
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=symbol) for n, symbol in enumerate(SYMBOLS)]
    )
    now = clock.now()
    assert batch.failures == {}
    for n in range(len(SYMBOLS)):
        quote = batch.quotes[n]
        assert isinstance(quote.price, Decimal)
        assert quote.price > 0
        assert len(quote.currency) == 3
        assert quote.currency.isupper()
        # A float32 widened to a double would show sixteen or so digits here.
        assert -int(quote.price.as_tuple().exponent) <= 10
        # Yahoo's own time for the price, not the moment it was fetched.
        assert now - OLDEST <= quote.as_of <= now
        assert quote.market_state in ("pre", "regular", "post", "closed")
        assert isinstance(quote.prev_close, Decimal)
        assert quote.prev_close > 0


@pytest.mark.live
async def test_a_real_search_finds_a_london_listing_and_describes_it_in_pence() -> None:
    provider = YFinanceProvider(SystemClock(), batch_size=Settings().quote_batch_size)
    hits = await provider.search("vodafone")
    assert hits
    for hit in hits:
        assert hit.symbol and hit.name
        assert hit.source == "yfinance"
    london = [hit for hit in hits if hit.symbol == "VOD.L"]
    assert london
    assert london[0].exchange_code

    info = await provider.describe("VOD.L")
    assert info.unit_scale == 100
    assert (info.currency, info.kind, info.source) == ("GBP", "share", "yfinance")
    assert info.name and info.exchange_code
