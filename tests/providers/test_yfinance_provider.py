"""The Yahoo provider, with ``yfinance.Ticker`` replaced by a stub.

Nothing here touches the network and every value is made up. The stub has the
shape of yfinance 1.x: ``Ticker(symbol).fast_info.last_price`` fetches (and so
can raise) when read, ``Ticker(symbol).get_history_metadata()`` is the chart
metadata that fetch left behind (``currency``, ``priceHint`` and, usually,
``regularMarketPrice``), and ``Ticker(symbol).info`` is a plain dict. An
unknown symbol raises ``KeyError`` from ``fast_info`` and has an ``info`` with
no ``quoteType``.

Prices written with many digits, such as ``74.19999694824219``, are what a
float32 (here 74.2) becomes when widened to a double: Yahoo's chart prices
arrive like that.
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
        # A second download in the real library, for a value nothing uses yet.
        raise AssertionError("the previous close must not be fetched")


class StubTicker:
    def __init__(self, stub: "Stub", symbol: str) -> None:
        self._stub = stub
        self._symbol = symbol

    @property
    def fast_info(self) -> StubFastInfo:
        return StubFastInfo(self._stub, self._symbol)

    def get_history_metadata(self) -> dict[str, Any]:
        self._stub.metadata_reads.append(self._symbol)
        return self._stub.metadata.get(self._symbol, {})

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
        self.metadata: dict[str, dict[str, Any]] = {}
        self.metadata_reads: list[str] = []
        self.infos: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, Exception] = {}
        self.fetch_seconds = 0.0
        self.most_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()

    def add(
        self,
        symbol: str,
        *,
        last_price: Any,
        currency: Any,
        price_hint: Any = 2,
        market_price: Any = None,
    ) -> None:
        """Make ``symbol`` quote at ``last_price``.

        ``market_price`` is the metadata's ``regularMarketPrice``; when it is
        None the metadata has none, and the provider is left with ``last_price``.
        """
        self.fast[symbol] = {"last_price": last_price}
        metadata = {"currency": currency, "priceHint": price_hint}
        if market_price is not None:
            metadata["regularMarketPrice"] = market_price
        self.metadata[symbol] = {k: v for k, v in metadata.items() if v is not None}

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
    stub.add("VOD.L", last_price=74.2, currency="GBp")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=7, symbol="VOD.L")])
    q = batch.quotes[7]
    assert (q.price, q.currency, q.prev_close, q.source) == (
        Decimal("0.742"),
        "GBP",
        None,
        "yfinance",
    )
    assert isinstance(q.price, Decimal)
    assert (q.instrument_id, q.as_of, q.market_state) == (7, NOON, None)
    assert batch.failures == {}


async def test_major_unit_quote_is_unchanged(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("AAA", last_price=10.1, currency="USD")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    q = batch.quotes[1]
    assert (q.price, q.currency, q.prev_close) == (Decimal("10.1"), "USD", None)


def digits(value: Decimal) -> str:
    """``value`` as it is written, which ``==`` on two Decimals does not compare."""
    return str(value)


async def test_float32_noise_is_rounded_away(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("VOD.L", last_price=74.19999694824219, currency="GBp")
    stub.add("VOW3.DE", last_price=69.36000061035156, currency="EUR")
    stub.add("7203.T", last_price=2845.5, currency="JPY")
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="VOD.L"),
            QuoteRequest(instrument_id=2, symbol="VOW3.DE"),
            QuoteRequest(instrument_id=3, symbol="7203.T"),
        ]
    )
    assert batch.failures == {}
    assert (batch.quotes[1].currency, digits(batch.quotes[1].price)) == ("GBP", "0.742")
    assert digits(batch.quotes[2].price) == "69.36"
    assert digits(batch.quotes[3].price) == "2845.5"


async def test_exact_market_price_is_preferred_to_the_chart_price(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("VOD.L", last_price=74.19999694824219, market_price=74.2, currency="GBp")
    # No rounding is applied to the exact value, whatever the hint says.
    stub.add("TINY-USD", last_price=1.2339999557298142e-05, market_price=0.00001234, currency="USD")
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="VOD.L"),
            QuoteRequest(instrument_id=2, symbol="TINY-USD"),
        ]
    )
    assert digits(batch.quotes[1].price) == "0.742"
    assert digits(batch.quotes[2].price) == "0.00001234"


@pytest.mark.parametrize("market_price", [float("nan"), 0.0, -1.0, "n/a"])
async def test_unusable_market_price_falls_back_to_the_chart_price(
    provider: YFinanceProvider, stub: Stub, market_price: Any
) -> None:
    stub.add("AAA", last_price=10.130000114440918, market_price=market_price, currency="USD")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert digits(batch.quotes[1].price) == "10.13"


async def test_crypto_price_keeps_the_digits_its_hint_allows(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("AAA-USD", last_price=0.12345678359270096, currency="USD", price_hint=8)
    stub.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=8)
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="AAA-USD"),
            QuoteRequest(instrument_id=2, symbol="TINY-USD"),
        ]
    )
    assert digits(batch.quotes[1].price) == "0.12345678"
    assert digits(batch.quotes[2].price) == "0.00001234"


async def test_hint_never_rounds_below_the_standard_places_of_the_currency(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("AAA", last_price=10.130000114440918, currency="USD", price_hint=0)
    stub.add("PENCE.L", last_price=74.25, currency="GBp", price_hint=0)
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="AAA"),
            QuoteRequest(instrument_id=2, symbol="PENCE.L"),
        ]
    )
    assert digits(batch.quotes[1].price) == "10.13"
    # Two places of pence are four places of pounds.
    assert digits(batch.quotes[2].price) == "0.7425"


@pytest.mark.parametrize("price_hint", [None, "2", True, -1, 2.5])
async def test_without_a_usable_hint_a_price_keeps_seven_significant_digits(
    provider: YFinanceProvider, stub: Stub, price_hint: Any
) -> None:
    stub.add("AAA", last_price=10.130000114440918, currency="USD", price_hint=price_hint)
    stub.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=price_hint)
    batch = await provider.get_quotes(
        [
            QuoteRequest(instrument_id=1, symbol="AAA"),
            QuoteRequest(instrument_id=2, symbol="TINY-USD"),
        ]
    )
    assert digits(batch.quotes[1].price) == "10.13"
    assert digits(batch.quotes[2].price) == "0.00001234"


async def test_hint_too_coarse_for_the_price_does_not_round_it_to_nothing(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=2)
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="TINY-USD")])
    assert digits(batch.quotes[1].price) == "0.00001234"


async def test_whole_number_price_is_written_plainly(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("AAA", last_price=2800.0, currency="JPY", price_hint=2)
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert digits(batch.quotes[1].price) == "2800"


async def test_each_quote_reads_the_price_once_and_never_the_previous_close(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("AAA", last_price=10.0, currency="USD")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    # The stub's previous_close raises when read, which would make this a failure.
    assert batch.failures == {}
    assert batch.quotes[1].prev_close is None
    assert stub.metadata_reads == ["AAA"]


@pytest.mark.parametrize("currency", ["GBp", "GBX", "ZAc", "ILA"])
async def test_known_minor_units_are_converted(
    provider: YFinanceProvider, stub: Stub, currency: str
) -> None:
    stub.add("AAA", last_price=250.0, currency=currency)
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert batch.quotes[1].price == Decimal("2.5")
    assert batch.quotes[1].currency in ("GBP", "ZAR", "ILS")


async def test_fils_are_converted_to_dinars(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("ZZZK.KW", last_price=1012.0, market_price=1012, currency="KWF")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="ZZZK.KW")])
    assert (batch.quotes[1].price, batch.quotes[1].currency) == (Decimal("1.012"), "KWD")


async def test_three_letters_that_are_no_currency_are_a_failure(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("ODD", last_price=250.0, market_price=250.0, currency="XQZ")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="ODD")])
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert not batch.quotes
    stub.add_info("ODD", shortName="Example", quoteType="EQUITY", currency="XQZ", exchange="X")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("ODD")


# A minor unit Stocker has no entry for, and other things that are not ISO currency codes.
STRANGE_CURRENCIES = [
    "GBx",
    "USd",
    "usd",
    "US",
    "EURO",
    "U$D",
    "US1",
    " USD",
    "\uff35\uff33\uff24",
    826,
]


@pytest.mark.parametrize("currency", STRANGE_CURRENCIES)
async def test_unrecognised_currency_code_is_a_failure(
    provider: YFinanceProvider, stub: Stub, currency: Any
) -> None:
    stub.add("GOOD", last_price=10.0, currency="USD")
    stub.add("ODD", last_price=250.0, market_price=250.0, currency=currency)
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="GOOD"), QuoteRequest(instrument_id=2, symbol="ODD")]
    )
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1}


@pytest.mark.parametrize("currency", STRANGE_CURRENCIES)
async def test_describe_refuses_an_unrecognised_currency_code(
    provider: YFinanceProvider, stub: Stub, currency: Any
) -> None:
    stub.add_info("ODD", shortName="Example", quoteType="EQUITY", currency=currency, exchange="X")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("ODD")


@pytest.mark.parametrize("bad", [None, float("nan"), 0.0, -1.0, float("inf")])
async def test_unpriceable_symbol_is_a_failure_and_others_survive(
    provider: YFinanceProvider, stub: Stub, bad: float | None
) -> None:
    stub.add("GOOD", last_price=10.0, currency="USD")
    stub.add("BAD", last_price=bad, currency="USD")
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
    stub.add("AAA", last_price=10.0, currency=currency)
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert batch.quotes == {}


async def test_unknown_symbol_is_a_failure(provider: YFinanceProvider, stub: Stub) -> None:
    batch = await provider.get_quotes([QuoteRequest(instrument_id=1, symbol="NOSUCH")])
    assert isinstance(batch.failures[1], SymbolNotSupported)


async def test_rate_limit_is_classified(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add("GOOD", last_price=10.0, currency="USD")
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
    stub.add("GOOD", last_price=10.0, currency="USD")
    stub.fail("DOWN", error)
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="GOOD"), QuoteRequest(instrument_id=2, symbol="DOWN")]
    )
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_unexpected_error_does_not_lose_the_batch(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add("GOOD", last_price=10.0, currency="USD")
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
        stub.add(f"S{n}", last_price=10.0, currency="USD")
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


async def test_describe_prefers_the_long_name(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_info(
        "ZZZP.L",
        shortName="EXAMPLE GRP PLC ORD USD0.20",
        longName="Example Group plc",
        quoteType="EQUITY",
        currency="GBp",
        exchange="LSE",
    )
    info = await provider.describe("ZZZP.L")
    assert info.name == "Example Group plc"
    assert info.source == "yfinance"


async def test_describe_without_any_name_uses_the_symbol(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="")
    assert (await provider.describe("ZZZT")).name == "ZZZT"


@pytest.mark.parametrize(
    ("symbol", "currency", "base"),
    [
        ("GBPJPY=X", "JPY", "GBP"),
        ("EURUSD=X", "USD", "EUR"),
        # Yahoo leaves the dollar out of a pair that starts with it.
        ("JPY=X", "JPY", "USD"),
        # Not a pair written the way Yahoo writes them: nothing is guessed.
        ("GBPJPY", "JPY", None),
        ("GBPJP=X", "JPY", None),
        ("QQQJPY=X", "JPY", None),
        ("gbpJPY=X", "JPY", None),
    ],
)
async def test_describe_reads_the_base_of_a_currency_pair_from_its_symbol(
    provider: YFinanceProvider, stub: Stub, symbol: str, currency: str, base: str | None
) -> None:
    stub.add_info(
        symbol, shortName="Example pair", quoteType="CURRENCY", currency=currency, exchange="CCY"
    )
    info = await provider.describe(symbol)
    assert (info.kind, info.currency, info.base_asset) == ("fx", currency, base)


async def test_describe_gives_only_crypto_and_currency_pairs_a_base_asset(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_info(
        "ZZZT",
        shortName="Example",
        quoteType="EQUITY",
        currency="USD",
        exchange="NMS",
        fromCurrency="USD",
    )
    assert (await provider.describe("ZZZT")).base_asset is None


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


DEMO_SYMBOLS = ["DEMO.A", "DEMO.B", "DEMO-USD"]


async def test_fake_provider_from_settings_knows_the_demo_stocks() -> None:
    fake = make_provider(Settings(provider="fake"), FixedClock())
    batch = await fake.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=symbol) for n, symbol in enumerate(DEMO_SYMBOLS)]
    )
    assert batch.failures == {}
    described = [await fake.describe(symbol) for symbol in DEMO_SYMBOLS]
    for n, info in enumerate(described):
        quote = batch.quotes[n]
        assert quote.price > 0 and isinstance(quote.price, Decimal)
        assert quote.currency == info.currency
        assert quote.as_of == NOON
        assert info.symbol == DEMO_SYMBOLS[n]
        # Nobody should take these for real companies or real prices.
        assert "made-up" in info.name.lower()
    assert [info.kind for info in described] == ["share", "share", "crypto"]
    assert len({info.currency for info in described}) == 3


async def test_demo_prices_are_always_fresh() -> None:
    class MovingClock:
        moment = NOON

        def now(self) -> datetime:
            return self.moment

    clock = MovingClock()
    fake = make_provider(Settings(provider="fake"), clock)
    clock.moment = datetime(2026, 3, 9, 8, 30, tzinfo=UTC)
    batch = await fake.get_quotes([QuoteRequest(instrument_id=1, symbol="DEMO.A")])
    # A price as old as the start of the process would soon be too old to act on.
    assert batch.quotes[1].as_of == clock.moment


def test_a_fake_provider_made_directly_starts_empty() -> None:
    fake = FakeProvider(FixedClock())
    assert fake._quotes == {} and fake._infos == {}


def test_yfinance_is_not_imported_until_it_is_used() -> None:
    code = (
        "import sys\n"
        "import stocker.providers.market\n"
        "import stocker.providers.market.yfinance_provider\n"
        "sys.exit(1 if 'yfinance' in sys.modules else 0)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
