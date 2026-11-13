"""The Yahoo provider, with ``yfinance.Ticker`` replaced by a stub.

Nothing here touches the network and every value is made up. The stub has the
shape of yfinance 1.x: ``Ticker(symbol).fast_info`` exposes ``last_price``,
``previous_close`` and ``currency`` as attributes that fetch (and so can
raise) when read, and ``Ticker(symbol).info`` is a plain dict. An unknown
symbol raises ``KeyError`` from ``fast_info`` and has an ``info`` with no
``quoteType``.
"""

import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import curl_cffi.requests.exceptions as curl_errors
import pytest
import yfinance
from yfinance.exceptions import YFRateLimitError

from stocker.config import Settings
from stocker.domain.types import QuoteRequest
from stocker.providers.base import (
    MarketDataProvider,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.fake import FakeProvider
from stocker.providers.market import make_provider
from stocker.providers.market.yfinance_provider import YFinanceProvider

NOON = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOON


class StubFastInfo:
    def __init__(self, stub: "Stub", symbol: str) -> None:
        self._stub = stub
        self._symbol = symbol

    def _read(self, field: str) -> Any:
        with self._stub.fetching():
            error = self._stub.errors.get(self._symbol)
            if error is not None:
                raise error
            if self._symbol not in self._stub.fast:
                raise KeyError(field)
            return self._stub.fast[self._symbol][field]

    @property
    def last_price(self) -> Any:
        return self._read("last_price")

    @property
    def previous_close(self) -> Any:
        return self._read("previous_close")

    @property
    def currency(self) -> Any:
        return self._read("currency")


class StubTicker:
    def __init__(self, stub: "Stub", symbol: str) -> None:
        self._stub = stub
        self._symbol = symbol

    @property
    def fast_info(self) -> StubFastInfo:
        return StubFastInfo(self._stub, self._symbol)

    @property
    def info(self) -> dict[str, Any]:
        error = self._stub.errors.get(self._symbol)
        if error is not None:
            raise error
        return self._stub.infos.get(self._symbol, {"trailingPegRatio": None})


class Stub:
    """What the stubbed ``yfinance.Ticker`` answers, and a record of how it was used."""

    def __init__(self) -> None:
        self.fast: dict[str, dict[str, Any]] = {}
        self.infos: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, Exception] = {}
        self.fetch_seconds = 0.0
        self.most_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()

    def add(self, symbol: str, *, last_price: Any, previous_close: Any, currency: Any) -> None:
        self.fast[symbol] = {
            "last_price": last_price,
            "previous_close": previous_close,
            "currency": currency,
        }

    def add_info(self, symbol: str, **info: Any) -> None:
        self.infos[symbol] = info

    def fail(self, symbol: str, error: Exception) -> None:
        self.errors[symbol] = error

    def ticker(self, symbol: str) -> StubTicker:
        return StubTicker(self, symbol)

    def fetching(self) -> "_Fetch":
        return _Fetch(self)


class _Fetch:
    def __init__(self, stub: Stub) -> None:
        self._stub = stub

    def __enter__(self) -> None:
        with self._stub._lock:
            self._stub._in_flight += 1
            self._stub.most_in_flight = max(self._stub.most_in_flight, self._stub._in_flight)
        time.sleep(self._stub.fetch_seconds)

    def __exit__(self, *exc: object) -> None:
        with self._stub._lock:
            self._stub._in_flight -= 1


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Stub:
    stub = Stub()
    monkeypatch.setattr(yfinance, "Ticker", stub.ticker)
    return stub


@pytest.fixture
def provider() -> YFinanceProvider:
    return YFinanceProvider(FixedClock())


def test_provider_identity() -> None:
    provider: MarketDataProvider = YFinanceProvider(FixedClock())
    assert (provider.id, provider.display_name, provider.requires_api_key) == (
        "yfinance",
        "Yahoo",
        False,
    )


async def test_quote_is_decimal_in_major_units(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("VOD.L", last_price=74.2, previous_close=73.4, currency="GBp")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=7, symbol="VOD.L")])
    q = batch.quotes[7]
    assert (q.price, q.currency, q.prev_close, q.source) == (
        Decimal("0.742"),
        "GBP",
        Decimal("0.734"),
        "yfinance",
    )
    assert isinstance(q.price, Decimal)
    assert (q.instrument_id, q.as_of, q.market_state) == (7, NOON, None)
    assert batch.failures == {}


async def test_major_unit_quote_is_unchanged(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("AAA", last_price=10.1, previous_close=9.95, currency="USD")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    q = batch.quotes[1]
    assert (q.price, q.currency, q.prev_close) == (Decimal("10.1"), "USD", Decimal("9.95"))


@pytest.mark.parametrize("bad", [None, float("nan"), 0.0, -1.0, float("inf")])
async def test_unpriceable_symbol_is_a_failure_and_others_survive(
    provider: YFinanceProvider, stub: Stub, bad: float | None
) -> None:
    stub.add("GOOD", last_price=10.0, previous_close=9.0, currency="USD")
    stub.add("BAD", last_price=bad, previous_close=None, currency="USD")
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="GOOD"), QuoteRequest(instrument_id=2, symbol="BAD")]
    )
    assert 1 in batch.quotes and isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1}
    assert set(batch.failures) == {2}


@pytest.mark.parametrize("currency", [None, ""])
async def test_missing_currency_is_a_failure(
    provider: YFinanceProvider, stub: Stub, currency: str | None
) -> None:
    stub.add("AAA", last_price=10.0, previous_close=9.0, currency=currency)
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert batch.quotes == {}


@pytest.mark.parametrize("previous_close", [None, float("nan"), 0.0])
async def test_unusable_previous_close_is_left_out(
    provider: YFinanceProvider, stub: Stub, previous_close: float | None
) -> None:
    stub.add("AAA", last_price=10.0, previous_close=previous_close, currency="USD")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert batch.quotes[1].price == Decimal("10.0")
    assert batch.quotes[1].prev_close is None


async def test_unknown_symbol_is_a_failure(provider: YFinanceProvider, stub: Stub) -> None:
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="NOSUCH")])
    assert isinstance(batch.failures[1], SymbolNotSupported)


async def test_rate_limit_is_classified(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("GOOD", last_price=10.0, previous_close=9.0, currency="USD")
    stub.fail("LIMITED", YFRateLimitError())
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="GOOD"),
            QuoteRequest(instrument_id=2, symbol="LIMITED"),
        ]
    )
    assert isinstance(batch.failures[2], RateLimited)
    assert set(batch.quotes) == {1}


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("refused"),
        TimeoutError("slow"),
        curl_errors.ConnectionError("refused"),
        curl_errors.Timeout("slow"),
    ],
)
async def test_network_error_is_classified(
    provider: YFinanceProvider, stub: Stub, error: Exception
) -> None:
    stub.add("GOOD", last_price=10.0, previous_close=9.0, currency="USD")
    stub.fail("DOWN", error)
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="GOOD"), QuoteRequest(instrument_id=2, symbol="DOWN")]
    )
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_unexpected_error_does_not_lose_the_batch(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("GOOD", last_price=10.0, previous_close=9.0, currency="USD")
    stub.fail("ODD", RuntimeError("unexpected"))
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="GOOD"), QuoteRequest(instrument_id=2, symbol="ODD")]
    )
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_at_most_four_symbols_in_flight(provider: YFinanceProvider, stub: Stub) -> None:
    stub.fetch_seconds = 0.02
    requests = []
    for n in range(12):
        stub.add(f"S{n}", last_price=10.0, previous_close=9.0, currency="USD")
        requests.append(QuoteRequest(instrument_id=n, symbol=f"S{n}"))
    batch = await provider.get_quotes(requests)
    assert len(batch.quotes) == 12
    assert 1 < stub.most_in_flight <= 4


async def test_describe_crypto(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_info(
        "BTC-USD",
        shortName="Bitcoin USD",
        quoteType="CRYPTOCURRENCY",
        currency="USD",
        exchange="CCC",
        fromCurrency="BTC",
    )
    info = await provider.describe("BTC-USD")
    assert (info.kind, info.currency, info.base_asset, info.unit_scale) == (
        "crypto",
        "USD",
        "BTC",
        1,
    )
    assert (info.symbol, info.name, info.exchange_code) == ("BTC-USD", "Bitcoin USD", "CCC")


async def test_describe_share_quoted_in_pence(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_info(
        "VOD.L", longName="Example Group plc", quoteType="EQUITY", currency="GBp", exchange="LSE"
    )
    info = await provider.describe("VOD.L")
    assert (info.name, info.kind, info.currency, info.unit_scale, info.base_asset) == (
        "Example Group plc",
        "share",
        "GBP",
        100,
        None,
    )


@pytest.mark.parametrize(
    "quote_type,kind",
    [
        ("EQUITY", "share"),
        ("ETF", "etf"),
        ("MUTUALFUND", "fund"),
        ("CRYPTOCURRENCY", "crypto"),
        ("INDEX", "index"),
        ("CURRENCY", "fx"),
    ],
)
async def test_describe_maps_every_kind(
    provider: YFinanceProvider, stub: Stub, quote_type: str, kind: str
) -> None:
    stub.add_info("AAA", shortName="Example", quoteType=quote_type, currency="USD", exchange="XXX")
    assert (await provider.describe("AAA")).kind == kind


async def test_describe_unknown_type_is_refused(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_info("AAA=F", shortName="Example", quoteType="FUTURE", currency="USD", exchange="XXX")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("AAA=F")


async def test_describe_unknown_symbol_is_refused(provider: YFinanceProvider, stub: Stub) -> None:
    with pytest.raises(SymbolNotSupported):
        await provider.describe("NOSUCH")


async def test_describe_without_currency_is_refused(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_info("AAA", shortName="Example", quoteType="EQUITY", exchange="XXX")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("AAA")


async def test_describe_classifies_errors(provider: YFinanceProvider, stub: Stub) -> None:
    stub.fail("LIMITED", YFRateLimitError())
    stub.fail("DOWN", ConnectionError("refused"))
    with pytest.raises(RateLimited):
        await provider.describe("LIMITED")
    with pytest.raises(ProviderUnavailable):
        await provider.describe("DOWN")


def test_make_provider_follows_settings() -> None:
    clock = FixedClock()
    assert isinstance(make_provider(Settings(provider="yfinance"), clock), YFinanceProvider)
    fake = make_provider(Settings(provider="fake"), clock)
    assert isinstance(fake, FakeProvider)
    fake.set_quote("AAA", Decimal("10"))
    assert fake._quotes["AAA"].as_of == NOON


def test_yfinance_is_not_imported_until_it_is_used() -> None:
    code = (
        "import sys\n"
        "import stocker.providers.market\n"
        "import stocker.providers.market.yfinance_provider\n"
        "sys.exit(1 if 'yfinance' in sys.modules else 0)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
