"""An opt-in check against the real Yahoo service: ``pytest -m live``.

It asserts only the shape of the answer, never a value, and stores nothing.
"""

from datetime import date, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.domain.types import Bar, QuoteRequest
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


def _decimal_places(number: Decimal) -> int:
    return -int(number.as_tuple().exponent)


def _is_well_formed(bar: Bar) -> bool:
    prices = (bar.open, bar.high, bar.low, bar.close)
    return (
        all(isinstance(price, Decimal) and price > 0 for price in prices)
        and bar.low <= bar.close <= bar.high
        and bar.low <= bar.open <= bar.high
        # A float32 widened to a double would show sixteen or so digits here.
        and all(_decimal_places(price) <= 10 for price in prices)
        and (bar.volume is None or (type(bar.volume) is int and bar.volume >= 0))
    )


@pytest.mark.live
async def test_real_history_splits_and_dividends_have_the_expected_shape() -> None:
    clock = SystemClock()
    provider = YFinanceProvider(clock, batch_size=Settings().quote_batch_size)
    now = clock.now()

    series = await provider.get_history("AAPL", "1d", now - timedelta(days=30), now)
    assert (series.symbol, series.interval, series.source) == ("AAPL", "1d", "yfinance")
    assert series.currency == "USD"
    # Today at the exchange, which is not always today in UTC; and a day either way,
    # for a run that crosses midnight.
    there = now.astimezone(ZoneInfo("America/New_York")).date()
    assert abs((series.adjusted_through - there).days) <= 1
    assert len(series.bars) >= 10
    stamps = [bar.ts for bar in series.bars]
    assert stamps == sorted(set(stamps))
    for bar in series.bars:
        assert _is_well_formed(bar)
        # A daily bar is timed at midnight UTC of its own day.
        assert (bar.ts.hour, bar.ts.minute, bar.ts.second) == (0, 0, 0)
        assert now - timedelta(days=30) <= bar.ts <= now

    intraday = await provider.get_history("AAPL", "5m", now - timedelta(days=5), now)
    assert intraday.bars
    assert all(_is_well_formed(bar) for bar in intraday.bars)
    assert all(bar.ts.minute % 5 == 0 for bar in intraday.bars)

    splits = await provider.get_splits("AAPL")
    assert splits
    for split in splits:
        assert type(split.ratio_from) is int and type(split.ratio_to) is int
        assert split.ratio_from >= 1 and split.ratio_to >= 1
        assert split.ratio_from != split.ratio_to
        assert type(split.ex_date) is date and split.ex_date <= now.date()
        assert split.source == "yfinance"
    assert [split.ex_date for split in splits] == sorted(split.ex_date for split in splits)

    dividends = await provider.get_dividends("VOD.L")
    assert dividends
    for dividend in dividends:
        assert isinstance(dividend.amount, Decimal) and dividend.amount > 0
        assert _decimal_places(dividend.amount) <= 12
        assert dividend.currency in {"GBP", "USD", "EUR"}
        assert dividend.source == "yfinance"
    assert [paid.ex_date for paid in dividends] == sorted(paid.ex_date for paid in dividends)
