"""An opt-in check against the real Finnhub: ``pytest -m live``, with a key in
``STOCKER_FINNHUB_API_KEY``.

It asserts only the shape of an answer, never a value, and stores nothing. It sends
about seven requests, one of them for the whole list of symbols.
"""

import os
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from stocker.clock import SystemClock
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import QuoteRequest
from stocker.providers.http import JsonClient
from stocker.providers.market.finnhub_provider import KEY_HEADER, FinnhubProvider

KEY_VARIABLE = "STOCKER_FINNHUB_API_KEY"
SYMBOL = "AAPL"
# Longer than any run of days on which the market is shut.
OLDEST = timedelta(days=10)


async def _no_wait() -> None:
    return None


@pytest.mark.live
async def test_real_finnhub_answers_have_the_expected_shape() -> None:
    key = os.environ.get(KEY_VARIABLE)
    if not key:
        pytest.skip(f"{KEY_VARIABLE} is not set")
    clock = SystemClock()
    async with httpx.AsyncClient() as http:
        client = JsonClient("finnhub", http, _no_wait, headers={KEY_HEADER: key})
        provider = FinnhubProvider(client, clock, load_exchange_table())
        assert "quote" in await provider.probe()
        batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol=SYMBOL)])
    # Never the batch itself: a failure's text is the provider's, the quote is real data.
    assert set(batch.quotes) == {1}, sorted(type(e).__name__ for e in batch.failures.values())
    quote = batch.quotes[1]
    assert isinstance(quote.price, Decimal)
    assert quote.price.is_finite() and quote.price > 0
    assert (quote.currency, quote.source) == ("USD", "finnhub")
    now = clock.now()
    assert now - OLDEST <= quote.as_of <= now + timedelta(minutes=5)
