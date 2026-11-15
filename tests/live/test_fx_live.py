"""Opt-in checks against the real exchange-rate services: ``pytest -m live``.

They assert only the shape of an answer, never a value, and store nothing. Each test
sends one or two requests. The one for ExchangeRate-API must not be run more than once
an hour: its service blocks an address that asks more often.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest

from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.domain.types import FxRate
from stocker.providers.base import FxHistoricalProvider, FxLiveProvider
from stocker.providers.fx.fawazahmed0 import Fawazahmed0Provider
from stocker.providers.fx.frankfurter import FrankfurterProvider
from stocker.providers.fx.open_er_api import OpenErApiProvider
from stocker.providers.http import JsonClient
from stocker.providers.market.yfinance_provider import YFinanceProvider

BASE, QUOTE = "GBP", "JPY"
# Longer than any run of days on which no rate is published.
OLDEST_LIVE = timedelta(days=10)
LONG_AGO = timedelta(days=30)
OLDEST_BEFORE_THE_DAY = timedelta(days=7)


async def _no_wait() -> None:
    return None


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


def _is_a_rate(rate: FxRate, source: str) -> None:
    assert (rate.base, rate.quote, rate.source) == (BASE, QUOTE, source)
    assert isinstance(rate.rate, Decimal)
    assert rate.rate.is_finite() and rate.rate > 0


async def _live_rate(provider: FxLiveProvider, *, live: bool) -> None:
    today = SystemClock().now().date()
    rates = await provider.get_rates(BASE, [QUOTE])
    assert len(rates) == 1
    _is_a_rate(rates[0], provider.id)
    assert rates[0].live is live
    assert today - OLDEST_LIVE <= rates[0].rate_date <= today + timedelta(days=1)


async def _rate_of_a_day_long_ago(provider: FxHistoricalProvider) -> None:
    day = SystemClock().now().date() - LONG_AGO
    rate = await provider.get_historical(BASE, QUOTE, day)
    _is_a_rate(rate, provider.id)
    assert rate.live is False
    assert day - OLDEST_BEFORE_THE_DAY <= rate.rate_date <= day


@pytest.mark.live
async def test_real_frankfurter_rates_have_the_expected_shape(http: httpx.AsyncClient) -> None:
    provider = FrankfurterProvider(JsonClient("frankfurter", http, _no_wait), SystemClock())
    await _live_rate(provider, live=False)
    await _rate_of_a_day_long_ago(provider)


@pytest.mark.live
async def test_real_fawazahmed0_rates_have_the_expected_shape(http: httpx.AsyncClient) -> None:
    provider = Fawazahmed0Provider(JsonClient("fawazahmed0", http, _no_wait), SystemClock())
    await _live_rate(provider, live=False)
    await _rate_of_a_day_long_ago(provider)


@pytest.mark.live
async def test_real_exchangerate_api_rates_have_the_expected_shape(
    http: httpx.AsyncClient,
) -> None:
    provider = OpenErApiProvider(JsonClient("open_er_api", http, _no_wait), SystemClock())
    await _live_rate(provider, live=False)


@pytest.mark.live
async def test_real_yahoo_rates_have_the_expected_shape() -> None:
    provider = YFinanceProvider(SystemClock(), batch_size=Settings().quote_batch_size)
    await _live_rate(provider, live=True)
    await _rate_of_a_day_long_ago(provider)
