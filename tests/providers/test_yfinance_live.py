"""An opt-in check against the real Yahoo service: ``pytest -m live``.

It asserts only the shape of the answer, never a value, and stores nothing.
"""

from decimal import Decimal

import pytest

from stocker.clock import SystemClock
from stocker.domain.types import QuoteRequest
from stocker.providers.market.yfinance_provider import YFinanceProvider

SYMBOLS = ["AAPL", "VOD.L", "7203.T", "BTC-USD"]


@pytest.mark.live
async def test_real_quotes_have_the_expected_shape() -> None:
    provider = YFinanceProvider(SystemClock())
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=symbol) for n, symbol in enumerate(SYMBOLS)]
    )
    assert batch.failures == {}
    for n in range(len(SYMBOLS)):
        quote = batch.quotes[n]
        assert isinstance(quote.price, Decimal)
        assert quote.price > 0
        assert len(quote.currency) == 3
        assert quote.currency.isupper()
        # A float32 widened to a double would show sixteen or so digits here.
        assert -int(quote.price.as_tuple().exponent) <= 10
        assert quote.prev_close is None
