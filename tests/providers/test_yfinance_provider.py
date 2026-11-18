"""The Yahoo provider, with yfinance replaced by the stubs in ``yahoo_stubs``.

Nothing here touches the network and every value is made up.

Quotes have two paths. The batched one (the ``yahoo`` fixture) prices many
symbols in one request, and every number in its answer is exact. The chart one
(the ``stub`` fixture, reached only when the batched call is broken: the
``chart`` fixture breaks it) asks symbol by symbol, and its prices written with
many digits, such as ``74.19999694824219``, are what a float32 (here 74.2)
becomes when widened to a double.

A description is read from the same batched call, one symbol in one request,
and from ``Ticker.info`` only when that call is broken. A search is its own
call (the ``search_stub`` fixture).
"""

import json
import logging
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import curl_cffi.requests.exceptions as curl_errors
import pandas as pd
import pytest
import yfinance
from yahoo_stubs import (
    CHART_TRADED,
    TRADED,
    Stub,
    StubSearch,
    StubYahoo,
    chart_time,
    from_the_session,
    http_error,
)
from yfinance import const
from yfinance.data import YfData
from yfinance.exceptions import YFDataException, YFRateLimitError

from stocker.config import Settings
from stocker.domain.minor_units import MINOR_UNITS
from stocker.domain.types import Fundamentals, QuoteRequest, SearchHit, SymbolInfo
from stocker.providers.base import (
    FundamentalsProvider,
    MarketDataProvider,
    ProviderUnavailable,
    RateLimited,
    SearchProvider,
    SymbolNotSupported,
)
from stocker.providers.fake import FakeProvider
from stocker.providers.market import yahoo_lookup, yahoo_session, yfinance_provider
from stocker.providers.market.yfinance_provider import SPEC, YFinanceProvider
from stocker.providers.ratelimit import LocallyThrottled
from stocker.providers.registry import ProviderContext
from stocker.providers.router import _ABOUT_THE_REQUEST

TRADED_AT = datetime.fromtimestamp(TRADED, UTC)
# The provider's clock: after every time a made-up price is given here.
NOW = TRADED_AT + timedelta(days=2)
CHART_TRADED_AT = datetime.fromtimestamp(CHART_TRADED, UTC)
BATCH_SIZE = 50
LOGGER = "stocker.providers.market.yfinance_provider"


class FixedClock:
    def __init__(self) -> None:
        # A test that needs time to pass sets this.
        self.moment = NOW

    def now(self) -> datetime:
        return self.moment


class CountingThrottle:
    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> None:
        self.count += 1


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> StubYahoo:
    yahoo = StubYahoo()
    yahoo.install(monkeypatch)
    return yahoo


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Stub:
    stub = Stub()
    stub.install(monkeypatch)
    return stub


@pytest.fixture
def search_stub(monkeypatch: pytest.MonkeyPatch) -> StubSearch:
    search_stub = StubSearch()
    search_stub.install(monkeypatch)
    return search_stub


@pytest.fixture
def chart(yahoo: StubYahoo, stub: Stub) -> Stub:
    """The chart path alone: the batched call is gone, as after a change in yfinance."""
    yahoo.remove()
    return stub


@pytest.fixture
def throttle() -> CountingThrottle:
    return CountingThrottle()


@pytest.fixture
def throttle_count(throttle: CountingThrottle) -> Callable[[], int]:
    return lambda: throttle.count


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def provider(
    clock: FixedClock, throttle: CountingThrottle, monkeypatch: pytest.MonkeyPatch
) -> YFinanceProvider:
    # Each test starts as a new process does: nothing has been warned of yet.
    monkeypatch.setattr(yahoo_session, "_fallback_warned", False)
    return YFinanceProvider(clock, throttle, batch_size=BATCH_SIZE)


class Either:
    """One of the two quote paths, for a rule that both must keep."""

    def __init__(self, path: str, yahoo: StubYahoo, stub: Stub) -> None:
        self.path = path
        self._yahoo = yahoo
        self._stub = stub
        if path == "chart":
            yahoo.remove()

    def add(self, symbol: str, price: Any, currency: Any) -> None:
        if self.path == "chart":
            self._stub.add(symbol, last_price=price, currency=currency)
            return
        fields = {"regularMarketPrice": price, "currency": currency, "regularMarketTime": TRADED}
        self._yahoo.add(symbol, **{k: v for k, v in fields.items() if v is not None})

    @property
    def traded_at(self) -> datetime:
        return CHART_TRADED_AT if self.path == "chart" else TRADED_AT


@pytest.fixture(params=["batch", "chart"])
def either(request: pytest.FixtureRequest, yahoo: StubYahoo, stub: Stub) -> Either:
    return Either(request.param, yahoo, stub)


def ask(*symbols: str) -> list[QuoteRequest]:
    return [QuoteRequest(instrument_id=n, symbol=symbol) for n, symbol in enumerate(symbols, 1)]


def digits(value: Decimal) -> str:
    """``value`` as it is written, which ``==`` on two Decimals does not compare."""
    return str(value)


def test_provider_identity() -> None:
    provider: MarketDataProvider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    searching: SearchProvider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    assert searching.id == provider.id
    assert SPEC.capabilities == frozenset(
        {
            "quote",
            "describe",
            "search",
            "history_daily",
            "history_intraday",
            "splits",
            "dividends",
            "fx_live",
            "fx_historical",
            "fundamentals",
        }
    )
    assert (provider.id, provider.display_name, provider.requires_api_key) == (
        "yfinance",
        "Yahoo",
        False,
    )


def test_the_internal_batch_call_still_exists() -> None:
    # The batched request is not part of yfinance's public interface. If an upgrade
    # removes it, this fails here and not in production.
    from yfinance import const, data

    assert callable(data.YfData.get_raw_json)
    assert const._QUERY1_URL_.startswith("https://")


def test_batch_size_comes_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TypeError):
        YFinanceProvider(FixedClock())  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="batch_size"):
        YFinanceProvider(FixedClock(), batch_size=0)

    async def throttle() -> None: ...

    context = ProviderContext(
        settings=Settings(quote_batch_size=7),
        clock=FixedClock(),
        throttle=throttle,
        http=None,  # type: ignore[arg-type]
        api_key=None,
        exchanges=None,  # type: ignore[arg-type]
    )
    built = SPEC.factory(context)
    assert isinstance(built, YFinanceProvider)
    assert (built._batch_size, built._throttle) == (7, throttle)


# --- the batched path ---------------------------------------------------------------


async def test_fifty_symbols_cost_one_request(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, throttle_count: Callable[[], int]
) -> None:
    for n in range(50):
        yahoo.add(f"ZZ{n}", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(50)]
    )
    assert len(batch.quotes) == 50 and batch.failures == {}
    assert yahoo.requests == 1 and throttle_count() == 1
    assert stub.metadata_reads == []
    assert yahoo.urls[0].startswith("https://") and yahoo.urls[0].endswith("/v7/finance/quote?")
    assert yahoo.params[0]["formatted"] == "false"
    assert yahoo.asked() == [[f"ZZ{n}" for n in range(50)]]


async def test_one_hundred_and_twenty_symbols_cost_three_requests(
    provider: YFinanceProvider, yahoo: StubYahoo, throttle_count: Callable[[], int]
) -> None:
    for n in range(120):
        yahoo.add(f"ZZ{n}", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    batch = await provider.get_quotes(
        [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(120)]
    )
    assert set(batch.quotes) == set(range(120)) and batch.failures == {}
    assert yahoo.requests == 3 and throttle_count() == 3
    assert [len(symbols) for symbols in yahoo.asked()] == [50, 50, 20]


async def test_no_symbols_cost_no_request(
    provider: YFinanceProvider, yahoo: StubYahoo, throttle_count: Callable[[], int]
) -> None:
    batch = await provider.get_quotes([])
    assert (batch.quotes, batch.failures) == ({}, {})
    assert yahoo.requests == 0 and throttle_count() == 0


async def test_a_symbol_wanted_twice_is_asked_for_once(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    batch = await provider.get_quotes(ask("ZZZT", "ZZZT"))
    assert yahoo.asked() == [["ZZZT"]]
    assert (batch.quotes[1].instrument_id, batch.quotes[2].instrument_id) == (1, 2)


async def test_a_symbol_asked_for_in_small_letters_is_found(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    batch = await provider.get_quotes(ask("zzzt"))
    assert batch.quotes[1].price == Decimal("12.34") and batch.failures == {}


@pytest.mark.parametrize(
    ("asked", "answered"), [("JPY=X", "USDJPY=X"), ("USDJPY=X", "JPY=X"), ("jpy=x", "USDJPY=X")]
)
async def test_a_dollar_pair_answered_under_its_other_spelling_is_found(
    provider: YFinanceProvider, yahoo: StubYahoo, asked: str, answered: str
) -> None:
    # Yahoo writes the same pair with and without the dollar, and not always as it was asked.
    yahoo.add(answered, regularMarketPrice=151.25, regularMarketTime=TRADED, currency="JPY")
    yahoo.add("GBPJPY=X", regularMarketPrice=191.5, regularMarketTime=TRADED, currency="JPY")
    yahoo.rename(asked, answered)
    batch = await provider.get_quotes(ask(asked, "GBPJPY=X"))
    assert batch.failures == {}
    assert (batch.quotes[1].price, batch.quotes[2].price) == (Decimal("151.25"), Decimal("191.5"))


@pytest.mark.parametrize(
    ("asked", "other"),
    [
        # Only the dollar is ever left out, and only of a pair.
        ("EURJPY=X", "JPY=X"),
        ("JPY=X", "EURJPY=X"),
        ("JPY", "USDJPY=X"),
        ("ZZZT", "USDZZZT"),
        ("USDJPY", "JPY=X"),
    ],
)
async def test_no_other_symbol_is_taken_for_the_one_asked(
    provider: YFinanceProvider, yahoo: StubYahoo, asked: str, other: str
) -> None:
    yahoo.add(other, regularMarketPrice=151.25, regularMarketTime=TRADED, currency="JPY")
    yahoo.rename(asked, other)
    batch = await provider.get_quotes(ask(asked))
    assert isinstance(batch.failures[1], SymbolNotSupported) and batch.quotes == {}


async def test_quote_carries_yahoos_own_time_previous_close_and_state(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZP.L",
        regularMarketPrice=74.2,
        regularMarketPreviousClose=73.4,
        regularMarketTime=TRADED,
        currency="GBp",
        marketState="REGULAR",
    )
    batch = await provider.get_quotes([QuoteRequest(instrument_id=7, symbol="ZZZP.L")])
    q = batch.quotes[7]
    assert (q.price, q.prev_close, q.currency) == (Decimal("0.742"), Decimal("0.734"), "GBP")
    assert isinstance(q.price, Decimal) and isinstance(q.prev_close, Decimal)
    assert q.as_of == TRADED_AT and q.as_of != NOW
    assert q.as_of.utcoffset() is not None and type(q.as_of) is datetime
    assert (q.instrument_id, q.market_state, q.source) == (7, "regular", "yfinance")
    assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)
    assert batch.failures == {}


async def test_batched_prices_are_taken_exactly_as_written(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    # No rounding by any hint: these are not chart prices.
    yahoo.add(
        "TINY-USD",
        regularMarketPrice=0.00001234,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=2,
    )
    yahoo.add("ZZZJ.T", regularMarketPrice=2845.5, regularMarketTime=TRADED, currency="JPY")
    batch = await provider.get_quotes(ask("TINY-USD", "ZZZJ.T"))
    assert digits(batch.quotes[1].price) == "0.00001234"
    assert digits(batch.quotes[2].price) == "2845.5"


@pytest.mark.parametrize("prev_close", [None, 0, -1.0, float("nan"), "n/a"])
async def test_an_unusable_previous_close_is_left_out(
    provider: YFinanceProvider, yahoo: StubYahoo, prev_close: Any
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=12.34,
        regularMarketTime=TRADED,
        currency="USD",
        regularMarketPreviousClose=prev_close,
    )
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].prev_close is None


async def test_after_hours_price_rides_beside_the_close(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=1794603600,
        currency="USD",
        marketState="POST",
        postMarketPrice=101.25,
        postMarketTime=1794607200,
        preMarketPrice=99.5,
        preMarketTime=1794570000,
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.price, q.extended_price, q.extended_session) == (
        Decimal("100.0"),
        Decimal("101.25"),
        "post",
    )
    assert q.as_of == datetime.fromtimestamp(1794603600, UTC)
    assert q.extended_as_of == datetime.fromtimestamp(1794607200, UTC)
    assert q.market_state == "post"


async def test_pre_market_price(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=1794603600,
        currency="USD",
        marketState="PRE",
        preMarketPrice=98.75,
        preMarketTime=1794650400,
        postMarketPrice=101.25,
        postMarketTime=1794607200,
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.price, q.extended_price, q.extended_session) == (
        Decimal("100.0"),
        Decimal("98.75"),
        "pre",
    )
    assert q.extended_as_of == datetime.fromtimestamp(1794650400, UTC)
    assert q.market_state == "pre"


async def test_no_extended_price_in_the_regular_session(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=TRADED,
        currency="USD",
        marketState="REGULAR",
        preMarketPrice=98.75,
        preMarketTime=1794570000,
        postMarketPrice=101.25,
        postMarketTime=1794520800,
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)


@pytest.mark.parametrize("state", ["POSTPOST", "PREPRE", "CLOSED"])
async def test_a_closed_market_shows_the_after_hours_price(
    provider: YFinanceProvider, yahoo: StubYahoo, state: str
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=1794603600,
        currency="USD",
        marketState=state,
        postMarketPrice=101.25,
        postMarketTime=1794607200,
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.extended_price, q.extended_session) == (Decimal("101.25"), "post")
    assert q.market_state == "closed"


async def test_extended_price_in_pence_is_converted_too(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZP.L",
        regularMarketPrice=74.2,
        regularMarketTime=1794603600,
        currency="GBp",
        marketState="POST",
        postMarketPrice=74.6,
        postMarketTime=1794607200,
    )
    q = (await provider.get_quotes(ask("ZZZP.L"))).quotes[1]
    assert (q.price, q.extended_price, q.currency) == (Decimal("0.742"), Decimal("0.746"), "GBP")


@pytest.mark.parametrize(
    ("price", "time"),
    [(None, 1794607200), (0, 1794607200), (float("nan"), 1794607200), (101.25, None), (101.25, 0)],
)
async def test_an_extended_price_that_is_unusable_or_undated_is_left_out(
    provider: YFinanceProvider, yahoo: StubYahoo, price: Any, time: Any
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=1794603600,
        currency="USD",
        marketState="POST",
        postMarketPrice=price,
        postMarketTime=time,
    )
    batch = await provider.get_quotes(ask("ZZZT"))
    q = batch.quotes[1]
    assert q.price == Decimal("100.0")
    assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("REGULAR", "regular"),
        ("PRE", "pre"),
        ("POST", "post"),
        ("PREPRE", "closed"),
        ("POSTPOST", "closed"),
        ("CLOSED", "closed"),
        ("ODD", None),
        ("regular", None),
        (None, None),
        (7, None),
        (["REGULAR"], None),
    ],
)
async def test_market_state_names(
    provider: YFinanceProvider, yahoo: StubYahoo, state: Any, expected: str | None
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=12.34,
        regularMarketTime=TRADED,
        currency="USD",
        marketState=state,
    )
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].market_state == expected


async def test_symbol_missing_from_the_answer_is_unsupported_and_the_rest_survive(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    batch = await provider.get_quotes(ask("NOPE", "ZZZT"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert set(batch.failures) == {1} and set(batch.quotes) == {2}
    assert yahoo.requests == 1 and stub.metadata_reads == []


async def test_an_answer_that_knows_no_symbol_is_no_reason_to_ask_again(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    batch = await provider.get_quotes(ask("NOPE", "NOWAY"))
    assert all(isinstance(batch.failures[n], SymbolNotSupported) for n in (1, 2))
    assert yahoo.requests == 1 and stub.metadata_reads == []
    assert caplog.records == []


@pytest.mark.parametrize(
    "time", [None, "soon", 0, -5, True, float("nan"), float("inf"), 1e30, datetime(2026, 3, 4)]
)
async def test_a_price_without_a_usable_time_is_a_failure(
    provider: YFinanceProvider, yahoo: StubYahoo, time: Any
) -> None:
    yahoo.add("GOOD", regularMarketPrice=10.0, regularMarketTime=TRADED, currency="USD")
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=time, currency="USD")
    batch = await provider.get_quotes(ask("GOOD", "ZZZT"))
    # Never a quote stamped with the clock's time: its age would be a guess.
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1} and set(batch.failures) == {2}


async def test_refusal_of_the_batch_is_rate_limited(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD")
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited) as raised:
        await provider.get_quotes(ask("ZZZT"))
    assert not isinstance(raised.value, LocallyThrottled)
    # A refusal is answered by staying away, not by asking symbol by symbol.
    assert yahoo.requests == 1 and stub.metadata_reads == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_refusal_stops_the_slices_that_were_still_to_come(
    throttle: CountingThrottle, yahoo: StubYahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = YFinanceProvider(FixedClock(), throttle, batch_size=2)
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await provider.get_quotes(ask("ZZ1", "ZZ2", "ZZ3", "ZZ4", "ZZ5"))
    assert yahoo.requests == 1 and throttle.count == 1


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("refused"),
        TimeoutError("slow"),
        curl_errors.ConnectionError("refused"),
        curl_errors.Timeout("slow"),
        curl_errors.HTTPError("HTTP Error 502: "),
        # Not an answer yfinance could read, which says nothing of the call having changed.
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        RuntimeError("unexpected"),
    ],
)
async def test_an_outage_costs_one_request_and_is_not_taken_for_a_changed_library(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
    error: Exception,
) -> None:
    for n in range(10):
        stub.add(f"ZZ{n}", last_price=12.34, currency="USD")
    yahoo.error = error
    with pytest.raises(ProviderUnavailable):
        await provider.get_quotes(
            [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(10)]
        )
    assert yahoo.requests == 1 and throttle_count() == 1
    assert stub.metadata_reads == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_a_throttle_that_refuses_sends_nothing(yahoo: StubYahoo, stub: Stub) -> None:
    async def throttle() -> None:
        raise LocallyThrottled("yfinance is not asked again yet")

    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    with pytest.raises(LocallyThrottled):
        await provider.get_quotes(ask("ZZZT"))
    assert yahoo.requests == 0 and stub.metadata_reads == []


async def test_without_a_throttle_quotes_are_still_fetched(yahoo: StubYahoo) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    provider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].price == Decimal("12.34")


# --- falling back to the chart path -------------------------------------------------


async def test_broken_batch_call_falls_back_to_the_chart_path_and_warns_once(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
) -> None:
    yahoo.remove()
    stub.add("ZZZT", last_price=12.34000015258789, currency="USD")
    stub.add("ZZZP.L", last_price=74.19999694824219, currency="GBp")
    first = await provider.get_quotes(ask("ZZZT", "ZZZP.L"))
    assert first.failures == {}
    assert (digits(first.quotes[1].price), digits(first.quotes[2].price)) == ("12.34", "0.742")
    # One turn for each symbol's own request, and none for the batched call: that it
    # cannot be made was found out before a turn was taken.
    assert throttle_count() == 2
    second = await provider.get_quotes(ask("ZZZT"))
    assert digits(second.quotes[1].price) == "12.34"
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].name == LOGGER and warnings[0].levelno == logging.WARNING
    assert "batched quote call is unavailable" in warnings[0].getMessage()
    assert "AttributeError" in warnings[0].getMessage()


def _rename_the_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(YfData, "get_raw_json")


def _rename_the_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(const, "_QUERY1_URL_")


def _move_the_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(yfinance, "data")
    monkeypatch.setitem(sys.modules, "yfinance.data", None)


def _change_the_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    def get_raw_json(_data: YfData, request: Any) -> Any:
        raise AssertionError("a call that cannot be made as we make it must not be made")

    monkeypatch.setattr(YfData, "get_raw_json", get_raw_json)


@pytest.mark.parametrize(
    "change",
    [
        _rename_the_call,
        _rename_the_address,
        _move_the_module,
        _change_the_arguments,
    ],
)
async def test_every_sign_of_a_changed_library_falls_back(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: Callable[[pytest.MonkeyPatch], None],
) -> None:
    change(monkeypatch)
    stub.add("ZZZT", last_price=12.34, currency="USD")
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].price == Decimal("12.34") and batch.failures == {}
    # Found out before anything was sent.
    assert yahoo.requests == 0
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


@pytest.mark.parametrize(
    "error",
    [
        # What yfinance's own code for cookies and consent pages raises when Yahoo
        # sends a page it did not expect. None of it says our call has changed.
        KeyError("value"),
        TypeError("'NoneType' object is not subscriptable"),
        AttributeError("'NoneType' object has no attribute 'find'"),
        ImportError("cannot import name 'made_up'"),
        IndexError("list index out of range"),
    ],
)
async def test_an_error_from_inside_the_call_is_an_outage_not_a_changed_library(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
    error: Exception,
) -> None:
    for n in range(10):
        stub.add(f"ZZ{n}", last_price=12.34, currency="USD")
    stub.add_info("ZZ0", quoteType="EQUITY", currency="USD", exchange="NMS")
    yahoo.error = error
    with pytest.raises(ProviderUnavailable):
        await provider.get_quotes(
            [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(10)]
        )
    assert yahoo.requests == 1 and throttle_count() == 1
    with pytest.raises(ProviderUnavailable):
        await provider.describe("ZZ0")
    assert yahoo.requests == 2
    assert stub.metadata_reads == [] and stub.info_reads == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize(
    "answer",
    [
        None,
        [],
        "<html>",
        {},
        {"quoteResponse": None},
        {"quoteResponse": {}},
        {"quoteResponse": {"result": None, "error": None}},
        {"quoteResponse": {"result": {"ZZZT": {}}}},
        {"quoteResponse": {"result": ["ZZZT"]}},
        {"finance": {"result": []}},
    ],
)
async def test_an_answer_of_another_shape_falls_back(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    answer: Any,
) -> None:
    yahoo.answer = answer
    stub.add("ZZZT", last_price=12.34, currency="USD")
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].price == Decimal("12.34") and batch.failures == {}
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


async def test_the_batched_call_is_tried_again_on_the_next_call(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD")
    yahoo.remove()
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    yahoo.restore()
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == TRADED_AT


async def test_a_bug_in_reading_the_answer_is_not_swallowed(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the call to yfinance is watched for signs of change, not our own reading of it.
    def broken(_request: Any, _row: Any) -> Any:
        raise AttributeError("a mistake of ours")

    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD")
    monkeypatch.setattr(provider, "_quote_from", broken)
    with pytest.raises(AttributeError, match="a mistake of ours"):
        await provider.get_quotes(ask("ZZZT"))
    assert stub.metadata_reads == []


async def test_chart_path_uses_the_metadata_time(provider: YFinanceProvider, chart: Stub) -> None:
    # yfinance turns the chart's time into a pandas Timestamp in the exchange's zone.
    in_tokyo = pd.Timestamp(CHART_TRADED, unit="s", tz="UTC").tz_convert("Asia/Tokyo")
    chart.add("ZZZJ.T", last_price=2845.5, currency="JPY", market_time=in_tokyo)
    chart.add("ZZZT", last_price=12.34, currency="USD", market_time=CHART_TRADED)
    batch = await provider.get_quotes(ask("ZZZJ.T", "ZZZT"))
    for q in batch.quotes.values():
        assert q.as_of == CHART_TRADED_AT and q.as_of != NOW
        assert type(q.as_of) is datetime and q.as_of.utcoffset() is not None
        assert (q.prev_close, q.market_state, q.extended_price, q.source) == (
            None,
            None,
            None,
            "yfinance",
        )
    assert set(batch.quotes) == {1, 2}


@pytest.mark.parametrize("time", [None, "soon", 0, -5, pd.NaT, pd.Timestamp("2026-03-04 12:00")])
async def test_chart_price_without_a_usable_time_is_a_failure(
    provider: YFinanceProvider, chart: Stub, time: Any
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.add("ZZZT", last_price=12.34, currency="USD", market_time=time)
    batch = await provider.get_quotes(ask("GOOD", "ZZZT"))
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_each_chart_quote_takes_one_turn_and_one_download(
    provider: YFinanceProvider, chart: Stub, throttle_count: Callable[[], int]
) -> None:
    chart.add("AAA", last_price=10.0, currency="USD")
    batch = await provider.get_quotes(ask("AAA"))
    # The stub's previous_close raises when read, which would make this a failure:
    # on this path the previous close would cost a second download.
    assert batch.failures == {}
    assert batch.quotes[1].prev_close is None
    assert chart.metadata_reads == ["AAA"]
    assert throttle_count() == 1


async def test_a_chart_symbol_the_throttle_holds_back_is_a_failure_of_its_own(
    yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = 0

    async def throttle() -> None:
        nonlocal turns
        turns += 1
        if turns > 1:
            raise LocallyThrottled("yfinance: the next request is 20 seconds away")

    monkeypatch.setattr(yahoo_session, "_fallback_warned", True)
    yahoo.remove()
    stub.add("AAA", last_price=10.0, currency="USD")
    stub.add("BBB", last_price=11.0, currency="USD")
    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    batch = await provider.get_quotes(ask("AAA", "BBB"))
    assert len(batch.quotes) == 1 and len(batch.failures) == 1
    assert isinstance(next(iter(batch.failures.values())), LocallyThrottled)
    assert len(stub.metadata_reads) == 1


async def test_an_unexpected_error_is_logged_at_debug_with_its_class(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    yahoo.error = RuntimeError("the batch went wrong")
    with pytest.raises(ProviderUnavailable) as raised:
        await provider.get_quotes(ask("ZZZT"))
    assert isinstance(raised.value.__cause__, RuntimeError)
    # The same on the chart path, where the error is one symbol's.
    yahoo.remove()
    stub.fail("ODD", ZeroDivisionError("the chart went wrong"))
    batch = await provider.get_quotes(ask("ODD"))
    assert isinstance(batch.failures[1], ProviderUnavailable)
    # And when describing a symbol.
    yahoo.restore()
    yahoo.error = ConnectionError("refused by the made-up host")
    with pytest.raises(ProviderUnavailable):
        await provider.describe("DOWN")
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("RuntimeError" in m and "the batch went wrong" in m for m in debug)
    assert any("ZeroDivisionError" in m and "the chart went wrong" in m for m in debug)
    assert any("ConnectionError" in m and "refused by the made-up host" in m for m in debug)


async def test_an_error_that_is_not_an_outage_is_not_logged_as_one(
    provider: YFinanceProvider, chart: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.fail("LIMITED", YFRateLimitError())
    batch = await provider.get_quotes(ask("NOSUCH", "LIMITED", "GOOD"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert isinstance(batch.failures[2], RateLimited)
    assert [r for r in caplog.records if r.levelno == logging.DEBUG] == []


# --- prices whose time cannot be right ----------------------------------------------


@pytest.mark.parametrize(
    ("state", "field"),
    [
        ("POST", "postMarket"),
        ("POSTPOST", "postMarket"),
        ("CLOSED", "postMarket"),
        ("PRE", "preMarket"),
    ],
)
@pytest.mark.parametrize("seconds_after", [-3600, -1, 0])
async def test_an_extended_price_no_later_than_the_regular_one_is_left_out(
    provider: YFinanceProvider, yahoo: StubYahoo, state: str, field: str, seconds_after: int
) -> None:
    # Yahoo keeps yesterday's after-hours price in today's answer.
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=TRADED,
        currency="USD",
        marketState=state,
        **{f"{field}Price": 101.25, f"{field}Time": TRADED + seconds_after},
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.price, q.as_of) == (Decimal("100.0"), TRADED_AT)
    assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)


async def test_an_extended_price_one_second_later_is_kept(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=TRADED,
        currency="USD",
        marketState="PRE",
        preMarketPrice=98.75,
        preMarketTime=TRADED + 1,
    )
    q = (await provider.get_quotes(ask("ZZZT"))).quotes[1]
    assert (q.extended_price, q.extended_session) == (Decimal("98.75"), "pre")


def _seconds(moment: datetime) -> int:
    return int(moment.timestamp())


async def test_a_price_timed_four_minutes_ahead_of_the_clock_is_accepted(
    provider: YFinanceProvider, either: Either, yahoo: StubYahoo, stub: Stub
) -> None:
    ahead = NOW + timedelta(minutes=4)
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=_seconds(ahead), currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD", market_time=chart_time(_seconds(ahead)))
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].as_of == ahead and batch.failures == {}


async def test_a_price_timed_six_minutes_ahead_of_the_clock_is_refused(
    provider: YFinanceProvider, either: Either, yahoo: StubYahoo, stub: Stub
) -> None:
    # It would pass for a fresh price for as long as its time lay ahead.
    ahead = NOW + timedelta(minutes=6)
    either.add("GOOD", 10.0, "USD")
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=_seconds(ahead), currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD", market_time=chart_time(_seconds(ahead)))
    batch = await provider.get_quotes(ask("GOOD", "ZZZT"))
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1} and set(batch.failures) == {2}


@pytest.mark.parametrize(("minutes", "kept"), [(4, True), (6, False)])
async def test_an_extended_price_timed_ahead_of_the_clock_is_dropped_past_five_minutes(
    provider: YFinanceProvider, yahoo: StubYahoo, minutes: int, kept: bool
) -> None:
    ahead = NOW + timedelta(minutes=minutes)
    yahoo.add(
        "ZZZT",
        regularMarketPrice=100.0,
        regularMarketTime=TRADED,
        currency="USD",
        marketState="POST",
        postMarketPrice=101.25,
        postMarketTime=_seconds(ahead),
    )
    batch = await provider.get_quotes(ask("ZZZT"))
    q = batch.quotes[1]
    # The regular price is good either way.
    assert (q.price, q.as_of) == (Decimal("100.0"), TRADED_AT)
    if kept:
        assert (q.extended_price, q.extended_as_of) == (Decimal("101.25"), ahead)
    else:
        assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)


def test_the_allowance_for_a_clock_that_runs_behind_is_five_minutes() -> None:
    assert timedelta(minutes=5) == yfinance_provider.MAX_AHEAD_OF_CLOCK


# --- float noise in a batched answer ------------------------------------------------


async def test_float_noise_in_a_batched_answer_is_rounded_away(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZP.L",
        regularMarketPrice=74.19999694824219,
        regularMarketPreviousClose=73.4000015258789,
        regularMarketTime=TRADED,
        currency="GBp",
        priceHint=2,
        marketState="POST",
        postMarketPrice=74.5999984741211,
        postMarketTime=TRADED + 3600,
    )
    yahoo.add(
        "ZZZ-USD",
        regularMarketPrice=0.12345678359270096,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=8,
    )
    # No hint: seven significant digits, all a float32 holds.
    yahoo.add(
        "ZZZE.DE", regularMarketPrice=69.36000061035156, regularMarketTime=TRADED, currency="EUR"
    )
    batch = await provider.get_quotes(ask("ZZZP.L", "ZZZ-USD", "ZZZE.DE"))
    pence = batch.quotes[1]
    assert (digits(pence.price), digits(pence.prev_close or Decimal(0))) == ("0.742", "0.734")
    assert digits(pence.extended_price or Decimal(0)) == "0.746"
    assert digits(batch.quotes[2].price) == "0.12345678"
    assert digits(batch.quotes[3].price) == "69.36"


async def test_a_batched_price_that_is_not_float_noise_is_kept_as_written(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    # However many places it has, and whether or not a hint came with it.
    yahoo.add("ZZZB", regularMarketPrice=140123456.789, regularMarketTime=TRADED, currency="USD")
    yahoo.add(
        "TINY-USD",
        regularMarketPrice=0.000012345678,
        regularMarketPreviousClose=0.000012345699,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=8,
    )
    # A float32 exactly, and a price as it stands.
    yahoo.add(
        "ZZZH",
        regularMarketPrice=74.25,
        regularMarketPreviousClose=0.5,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=2,
        marketState="POST",
        postMarketPrice=271.0625,
        postMarketTime=TRADED + 60,
    )
    yahoo.add(
        "ZZZK.KW", regularMarketPrice=1.012, regularMarketTime=TRADED, currency="KWD", priceHint=2
    )
    exact = await provider.get_quotes(ask("ZZZB", "TINY-USD", "ZZZH", "ZZZK.KW"))
    assert digits(exact.quotes[1].price) == "140123456.789"
    assert digits(exact.quotes[2].price) == "0.000012345678"
    assert digits(exact.quotes[2].prev_close or Decimal(0)) == "0.000012345699"
    assert (digits(exact.quotes[3].price), exact.quotes[3].prev_close) == ("74.25", Decimal("0.5"))
    assert digits(exact.quotes[3].extended_price or Decimal(0)) == "271.0625"
    assert digits(exact.quotes[4].price) == "1.012"
    # Four places where two are hinted, as Yahoo writes an after-hours price: exact.
    yahoo.add(
        "ZZZT",
        regularMarketPrice=12.3456,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=2,
    )
    yahoo.add(
        "ZZZ-USD",
        regularMarketPrice=0.1234567891,
        regularMarketTime=TRADED,
        currency="USD",
        priceHint=8,
    )
    batch = await provider.get_quotes(ask("ZZZT", "ZZZ-USD"))
    assert digits(batch.quotes[1].price) == "12.3456"
    assert digits(batch.quotes[2].price) == "0.1234567891"


# --- an error from the session code, on the chart path --------------------------------


@pytest.mark.parametrize("error", [KeyError("value"), IndexError("list index out of range")])
async def test_a_lookup_error_from_yfinances_session_code_is_not_an_unknown_symbol(
    provider: YFinanceProvider, chart: Stub, error: Exception
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.fail("ZZZT", from_the_session(error))
    chart.fail("NOSUCH", type(error)(*error.args))
    batch = await provider.get_quotes(ask("GOOD", "ZZZT", "NOSUCH"))
    # The consent page was not the one expected: that says nothing about the symbol.
    assert isinstance(batch.failures[2], ProviderUnavailable)
    # The same class raised for the symbol's own data still means Yahoo does not know it.
    assert isinstance(batch.failures[3], SymbolNotSupported)
    assert set(batch.quotes) == {1}
    with pytest.raises(ProviderUnavailable):
        await provider.describe("ZZZT")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("NOSUCH")


# --- the chart path takes the symbols in turn ---------------------------------------


class SomeAtATime:
    """A throttle that lets ``admitted`` requests through after each ``open`` and holds
    the rest back, as the limiter does when a burst is spent."""

    def __init__(self, admitted: int) -> None:
        self._admitted = admitted
        self._left = 0

    def open(self) -> None:
        self._left = self._admitted

    async def __call__(self) -> None:
        if self._left == 0:
            raise LocallyThrottled("yfinance: the next request is 20 seconds away")
        self._left -= 1


@pytest.mark.parametrize(("symbols", "admitted"), [(7, 2), (7, 3), (10, 4), (5, 1), (3, 5)])
async def test_in_fallback_every_symbol_is_priced_in_turn(
    yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch, symbols: int, admitted: int
) -> None:
    monkeypatch.setattr(yahoo_session, "_fallback_warned", True)
    yahoo.remove()
    for n in range(symbols):
        stub.add(f"ZZ{n}", last_price=10.0 + n, currency="USD")
    requests = [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(symbols)]
    throttle = SomeAtATime(admitted)
    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    priced: list[set[int]] = []
    # As many calls as it takes when each prices a different handful.
    for _ in range(-(-symbols // admitted)):
        throttle.open()
        batch = await provider.get_quotes(requests)
        assert set(batch.quotes) | set(batch.failures) == set(range(symbols))
        assert all(isinstance(e, LocallyThrottled) for e in batch.failures.values())
        # Each answer under its own id, whatever order the symbols were asked in.
        assert all(q.price == Decimal(10 + n) for n, q in batch.quotes.items())
        priced.append(set(batch.quotes))
    assert all(len(some) == min(admitted, symbols) for some in priced)
    assert set().union(*priced) == set(range(symbols))


async def test_without_rotation_the_same_symbols_would_be_priced_every_time(
    yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What the rotation is for: two calls in a row do not price the same two symbols.
    monkeypatch.setattr(yahoo_session, "_fallback_warned", True)
    yahoo.remove()
    for n in range(6):
        stub.add(f"ZZ{n}", last_price=10.0, currency="USD")
    requests = [QuoteRequest(instrument_id=n, symbol=f"ZZ{n}") for n in range(6)]
    throttle = SomeAtATime(2)
    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    throttle.open()
    first = set((await provider.get_quotes(requests)).quotes)
    throttle.open()
    second = set((await provider.get_quotes(requests)).quotes)
    assert (first, second) == ({0, 1}, {2, 3})


# --- Yahoo saying the request itself is wrong ---------------------------------------


def _priced(yahoo: StubYahoo, stub: Stub) -> None:
    yahoo.add("ZZZT", regularMarketPrice=12.34, regularMarketTime=TRADED, currency="USD")
    stub.add("ZZZT", last_price=12.34, currency="USD")


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_three_client_errors_running_switch_to_the_chart_path(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    status: int,
) -> None:
    _priced(yahoo, stub)
    yahoo.error = http_error(status)
    # The first two are an outage like any other: one request each, nothing asked twice.
    for sent in (1, 2):
        with pytest.raises(ProviderUnavailable):
            await provider.get_quotes(ask("ZZZT"))
        assert yahoo.requests == sent and stub.metadata_reads == []
    assert _warnings(caplog) == []
    # The third says the endpoint has changed: waiting will not mend that.
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].as_of == CHART_TRADED_AT
    assert yahoo.requests == 3
    assert len(_warnings(caplog)) == 1 and f"HTTP {status}" in _warnings(caplog)[0].getMessage()
    # From here the batched call is not even made.
    batch = await provider.get_quotes(ask("ZZZT"))
    assert batch.quotes[1].as_of == CHART_TRADED_AT
    assert yahoo.requests == 3 and len(_warnings(caplog)) == 1


async def test_the_numbers_of_the_switch_are_named() -> None:
    assert yfinance_provider.CLIENT_ERRORS_BEFORE_FALLBACK == 3
    assert timedelta(minutes=30) == yfinance_provider.BATCH_PROBE_INTERVAL


async def test_a_good_answer_between_client_errors_starts_the_count_again(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    _priced(yahoo, stub)
    for _ in range(3):
        yahoo.error = http_error(404)
        for _ in range(2):
            with pytest.raises(ProviderUnavailable):
                await provider.get_quotes(ask("ZZZT"))
        yahoo.error = None
        assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == TRADED_AT
    assert stub.metadata_reads == [] and _warnings(caplog) == []


@pytest.mark.parametrize(
    "other",
    [YFRateLimitError(), http_error(429), http_error(502), ConnectionError("refused")],
)
async def test_only_client_errors_count_towards_the_switch(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    other: Exception,
) -> None:
    _priced(yahoo, stub)
    yahoo.error = other
    for _ in range(5):
        with pytest.raises((RateLimited, ProviderUnavailable)):
            await provider.get_quotes(ask("ZZZT"))
    assert yahoo.requests == 5 and stub.metadata_reads == [] and _warnings(caplog) == []


async def test_a_429_is_a_refusal_however_it_arrives(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    _priced(yahoo, stub)
    yahoo.error = http_error(429)
    with pytest.raises(RateLimited) as raised:
        await provider.get_quotes(ask("ZZZT"))
    assert not isinstance(raised.value, LocallyThrottled)


async def _switch_to_the_chart_path(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    yahoo.error = http_error(404)
    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            await provider.get_quotes(ask("ZZZT"))
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT


async def test_after_the_switch_the_batched_call_is_tried_once_every_thirty_minutes(
    provider: YFinanceProvider,
    clock: FixedClock,
    yahoo: StubYahoo,
    stub: Stub,
    throttle_count: Callable[[], int],
) -> None:
    _priced(yahoo, stub)
    await _switch_to_the_chart_path(provider, yahoo)
    assert yahoo.requests == 3
    clock.moment = NOW + timedelta(minutes=29)
    turns = throttle_count()
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    # No request to the batched call, and no turn spent on one: only the chart's.
    assert yahoo.requests == 3 and throttle_count() == turns + 1
    clock.moment = NOW + timedelta(minutes=30)
    # The try fails as before, and the prices still come the other way.
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    assert yahoo.requests == 4
    # And the half hour starts again from that try.
    clock.moment = NOW + timedelta(minutes=59)
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    assert yahoo.requests == 4
    clock.moment = NOW + timedelta(minutes=60)
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    assert yahoo.requests == 5


async def test_one_batched_call_that_works_ends_the_switch(
    provider: YFinanceProvider,
    clock: FixedClock,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _priced(yahoo, stub)
    await _switch_to_the_chart_path(provider, yahoo)
    yahoo.error = None
    # Mended at once, but not found out until the next try is due.
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    clock.moment = NOW + timedelta(minutes=30)
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == TRADED_AT
    # Back to the batched call for every call, with the count at nothing again.
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == TRADED_AT
    yahoo.error = http_error(404)
    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            await provider.get_quotes(ask("ZZZT"))
    assert len(_warnings(caplog)) == 1


async def test_a_try_that_meets_an_outage_or_a_refusal_leaves_the_switch_on(
    provider: YFinanceProvider, clock: FixedClock, yahoo: StubYahoo, stub: Stub
) -> None:
    _priced(yahoo, stub)
    await _switch_to_the_chart_path(provider, yahoo)
    clock.moment = NOW + timedelta(minutes=30)
    yahoo.error = ConnectionError("refused")
    with pytest.raises(ProviderUnavailable):
        await provider.get_quotes(ask("ZZZT"))
    clock.moment = NOW + timedelta(minutes=31)
    yahoo.error = None
    assert (await provider.get_quotes(ask("ZZZT"))).quotes[1].as_of == CHART_TRADED_AT
    clock.moment = NOW + timedelta(minutes=60)
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await provider.get_quotes(ask("ZZZT"))
    assert yahoo.requests == 5


async def test_a_clock_set_back_does_not_put_off_the_next_try(
    provider: YFinanceProvider, clock: FixedClock, yahoo: StubYahoo, stub: Stub
) -> None:
    _priced(yahoo, stub)
    await _switch_to_the_chart_path(provider, yahoo)
    clock.moment = NOW - timedelta(hours=5)
    await provider.get_quotes(ask("ZZZT"))
    assert yahoo.requests == 4


async def test_describing_counts_towards_the_switch_and_follows_it(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="By batch")
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="By info")
    yahoo.error = http_error(403)
    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            await provider.describe("ZZZT")
    assert (await provider.describe("ZZZT")).name == "By info"
    assert (await provider.describe("ZZZT")).name == "By info"
    assert yahoo.requests == 3


# --- yfinance failing before anything is sent ---------------------------------------


@pytest.mark.parametrize(
    "error",
    [OSError("too many open files"), RuntimeError("no session"), ValueError("bad proxy")],
)
async def test_a_session_that_cannot_be_set_up_is_an_outage(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
    error: Exception,
) -> None:
    def no_session(session: Any = None) -> Any:
        raise error

    _priced(yahoo, stub)
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS")
    monkeypatch.setattr(yfinance.data, "YfData", no_session)
    with pytest.raises(ProviderUnavailable) as raised:
        await provider.get_quotes(ask("ZZZT"))
    assert raised.value.__cause__ is error
    with pytest.raises(ProviderUnavailable):
        await provider.describe("ZZZT")
    # One failure each, nothing sent, no turn taken, and not taken for a changed library.
    assert yahoo.requests == 0 and throttle_count() == 0
    assert stub.metadata_reads == [] and stub.info_reads == []
    assert _warnings(caplog) == []


# --- an outage while falling back ---------------------------------------------------


def _nothing_came(chart: Stub, symbol: str) -> None:
    """Leave of ``symbol`` what yfinance 1.8.0 leaves of a chart it could not get, be
    it for an outage or for a symbol Yahoo does not know: no price and no metadata."""
    chart.fast[symbol] = {"last_price": None}
    chart.metadata[symbol] = {}


@pytest.mark.parametrize("as_yfinance_leaves_it", [True, False])
async def test_an_outage_while_falling_back_is_unavailable_for_every_symbol(
    provider: YFinanceProvider, chart: Stub, as_yfinance_leaves_it: bool
) -> None:
    symbols = [f"ZZ{n}" for n in range(6)]
    if as_yfinance_leaves_it:
        for symbol in symbols:
            _nothing_came(chart, symbol)
    # Otherwise the stub raises a KeyError for each, as older yfinance did.
    batch = await provider.get_quotes(ask(*symbols))
    assert batch.quotes == {} and set(batch.failures) == set(range(1, 7))
    # Nothing but outages and no quote: what the router counts as one failure of the
    # provider. One "unknown symbol" among them and it would blame nobody.
    assert all(type(error) is ProviderUnavailable for error in batch.failures.values())
    assert not any(isinstance(error, _ABOUT_THE_REQUEST) for error in batch.failures.values())


def _only_yfinances_own_request_came(chart: Stub, symbol: str) -> None:
    """Leave of ``symbol`` what yfinance would if the download asked of it left no
    metadata: reading the metadata then makes it ask Yahoo for the last five days by
    itself, and what that brings has a price, a currency and a time in it."""
    chart.add(symbol, last_price=99.0, currency="USD", market_price=99.0)
    chart.metadata[symbol]["range"] = "5d"


async def test_what_yfinance_asked_for_by_itself_is_no_quote_in_fallback(
    provider: YFinanceProvider, chart: Stub
) -> None:
    for symbol in ("ZZ1", "ZZ2"):
        _only_yfinances_own_request_came(chart, symbol)
    # Nothing came of what was asked, for either: an outage, and no price of 99.
    batch = await provider.get_quotes(ask("ZZ1", "ZZ2"))
    assert batch.quotes == {}
    assert all(type(error) is ProviderUnavailable for error in batch.failures.values())

    # Beside a symbol that was priced it is the fallback's "nothing came": unknown.
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.metadata["GOOD"]["range"] = "1y"
    batch = await provider.get_quotes(ask("ZZ1", "GOOD"))
    assert set(batch.quotes) == {2} and batch.quotes[2].price == Decimal("10")
    assert type(batch.failures[1]) is SymbolNotSupported


@pytest.mark.parametrize("as_yfinance_leaves_it", [True, False])
async def test_an_unknown_symbol_among_known_ones_is_still_unsupported_in_fallback(
    provider: YFinanceProvider, chart: Stub, as_yfinance_leaves_it: bool
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.add("ALSO", last_price=11.0, currency="USD")
    if as_yfinance_leaves_it:
        _nothing_came(chart, "NOSUCH")
    batch = await provider.get_quotes(ask("GOOD", "NOSUCH", "ALSO"))
    # A price came for the others, so Yahoo was answering: it does not know this one.
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1, 3} and set(batch.failures) == {2}


async def test_what_yahoo_said_of_a_symbol_is_believed_whatever_became_of_the_others(
    provider: YFinanceProvider, chart: Stub
) -> None:
    # A currency came with it, so an answer came: these are about the symbol.
    chart.add("ODD", last_price=250.0, currency="XQZ")
    chart.add("BAD", last_price=None, currency="USD")
    _nothing_came(chart, "LOST")
    chart.fail("DOWN", ConnectionError("refused"))
    chart.fail("LIMITED", YFRateLimitError())
    batch = await provider.get_quotes(ask("ODD", "BAD", "LOST", "DOWN", "LIMITED"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert type(batch.failures[3]) is ProviderUnavailable
    assert type(batch.failures[4]) is ProviderUnavailable
    assert isinstance(batch.failures[5], RateLimited)


async def test_no_request_is_added_to_tell_an_outage_from_an_unknown_symbol(
    provider: YFinanceProvider, chart: Stub, throttle_count: Callable[[], int]
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    await provider.get_quotes(ask("GOOD", "NOSUCH"))
    await provider.get_quotes(ask("NOSUCH", "NOWAY"))
    # One turn and one download for each symbol asked, and no description read.
    assert throttle_count() == 4 and chart.info_reads == []


# --- rules both paths keep ----------------------------------------------------------


async def test_quote_is_decimal_in_major_units(provider: YFinanceProvider, either: Either) -> None:
    either.add("ZZZP.L", 74.2, "GBp")
    batch = await provider.get_quotes([QuoteRequest(instrument_id=7, symbol="ZZZP.L")])
    q = batch.quotes[7]
    assert (q.price, q.currency, q.source) == (Decimal("0.742"), "GBP", "yfinance")
    assert isinstance(q.price, Decimal)
    assert (q.instrument_id, q.as_of) == (7, either.traded_at)
    assert batch.failures == {}


async def test_major_unit_quote_is_unchanged(provider: YFinanceProvider, either: Either) -> None:
    either.add("AAA", 10.1, "USD")
    batch = await provider.get_quotes(ask("AAA"))
    q = batch.quotes[1]
    assert (q.price, q.currency, q.as_of) == (Decimal("10.1"), "USD", either.traded_at)


@pytest.mark.parametrize("currency", ["GBp", "GBX", "ZAc", "ILA"])
async def test_known_minor_units_are_converted(
    provider: YFinanceProvider, either: Either, currency: str
) -> None:
    either.add("AAA", 250.0, currency)
    batch = await provider.get_quotes(ask("AAA"))
    assert batch.quotes[1].price == Decimal("2.5")
    assert batch.quotes[1].currency in ("GBP", "ZAR", "ILS")


async def test_fils_are_converted(provider: YFinanceProvider, either: Either) -> None:
    either.add("ZZZK.KW", 1012, "KWF")
    batch = await provider.get_quotes(ask("ZZZK.KW"))
    assert (batch.quotes[1].price, batch.quotes[1].currency) == (Decimal("1.012"), "KWD")


async def test_three_letters_that_are_no_currency_are_a_failure(
    provider: YFinanceProvider, either: Either
) -> None:
    either.add("ODD", 250.0, "XQZ")
    batch = await provider.get_quotes(ask("ODD"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert not batch.quotes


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
    provider: YFinanceProvider, either: Either, currency: Any
) -> None:
    either.add("GOOD", 10.0, "USD")
    either.add("ODD", 250.0, currency)
    batch = await provider.get_quotes(ask("GOOD", "ODD"))
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1}


@pytest.mark.parametrize("currency", [*STRANGE_CURRENCIES, "XQZ"])
async def test_describe_refuses_an_unrecognised_currency_code(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, currency: Any
) -> None:
    yahoo.add("ODD", shortName="Example", quoteType="EQUITY", currency=currency, exchange="X")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("ODD")
    assert stub.info_reads == []


@pytest.mark.parametrize("bad", [None, float("nan"), 0.0, -1.0, float("inf"), "n/a", True])
async def test_unpriceable_symbol_is_a_failure_and_others_survive(
    provider: YFinanceProvider, either: Either, bad: Any
) -> None:
    either.add("GOOD", 10.0, "USD")
    either.add("BAD", bad, "USD")
    batch = await provider.get_quotes(ask("GOOD", "BAD"))
    assert 1 in batch.quotes and isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1}
    assert set(batch.failures) == {2}


@pytest.mark.parametrize("currency", [None, ""])
async def test_missing_currency_is_a_failure(
    provider: YFinanceProvider, either: Either, currency: str | None
) -> None:
    either.add("AAA", 10.0, currency)
    batch = await provider.get_quotes(ask("AAA"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert batch.quotes == {}


async def test_unknown_symbol_is_a_failure(provider: YFinanceProvider, either: Either) -> None:
    either.add("GOOD", 10.0, "USD")
    batch = await provider.get_quotes(ask("NOSUCH", "GOOD"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert set(batch.quotes) == {2}


# --- the chart path: prices that come as floats --------------------------------------


async def test_float32_noise_is_rounded_away(provider: YFinanceProvider, chart: Stub) -> None:
    chart.add("VOD.L", last_price=74.19999694824219, currency="GBp")
    chart.add("VOW3.DE", last_price=69.36000061035156, currency="EUR")
    chart.add("7203.T", last_price=2845.5, currency="JPY")
    batch = await provider.get_quotes(ask("VOD.L", "VOW3.DE", "7203.T"))
    assert batch.failures == {}
    assert (batch.quotes[1].currency, digits(batch.quotes[1].price)) == ("GBP", "0.742")
    assert digits(batch.quotes[2].price) == "69.36"
    assert digits(batch.quotes[3].price) == "2845.5"
    assert {q.as_of for q in batch.quotes.values()} == {CHART_TRADED_AT}


async def test_exact_market_price_is_preferred_to_the_chart_price(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("VOD.L", last_price=74.19999694824219, market_price=74.2, currency="GBp")
    # No rounding is applied to the exact value, whatever the hint says.
    chart.add(
        "TINY-USD", last_price=1.2339999557298142e-05, market_price=0.00001234, currency="USD"
    )
    batch = await provider.get_quotes(ask("VOD.L", "TINY-USD"))
    assert digits(batch.quotes[1].price) == "0.742"
    assert digits(batch.quotes[2].price) == "0.00001234"
    assert batch.quotes[1].as_of == CHART_TRADED_AT


@pytest.mark.parametrize("market_price", [float("nan"), 0.0, -1.0, "n/a"])
async def test_unusable_market_price_falls_back_to_the_chart_price(
    provider: YFinanceProvider, chart: Stub, market_price: Any
) -> None:
    chart.add("AAA", last_price=10.130000114440918, market_price=market_price, currency="USD")
    batch = await provider.get_quotes(ask("AAA"))
    assert digits(batch.quotes[1].price) == "10.13"


async def test_crypto_price_keeps_the_digits_its_hint_allows(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("AAA-USD", last_price=0.12345678359270096, currency="USD", price_hint=8)
    chart.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=8)
    batch = await provider.get_quotes(ask("AAA-USD", "TINY-USD"))
    assert digits(batch.quotes[1].price) == "0.12345678"
    assert digits(batch.quotes[2].price) == "0.00001234"
    assert batch.quotes[1].as_of == CHART_TRADED_AT


async def test_hint_never_rounds_below_the_standard_places_of_the_currency(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("AAA", last_price=10.130000114440918, currency="USD", price_hint=0)
    chart.add("PENCE.L", last_price=74.25, currency="GBp", price_hint=0)
    batch = await provider.get_quotes(ask("AAA", "PENCE.L"))
    assert digits(batch.quotes[1].price) == "10.13"
    # Two places of pence are four places of pounds.
    assert digits(batch.quotes[2].price) == "0.7425"
    assert batch.quotes[2].as_of == CHART_TRADED_AT


@pytest.mark.parametrize("price_hint", [None, "2", True, -1, 2.5])
async def test_without_a_usable_hint_a_price_keeps_seven_significant_digits(
    provider: YFinanceProvider, chart: Stub, price_hint: Any
) -> None:
    chart.add("AAA", last_price=10.130000114440918, currency="USD", price_hint=price_hint)
    chart.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=price_hint)
    batch = await provider.get_quotes(ask("AAA", "TINY-USD"))
    assert digits(batch.quotes[1].price) == "10.13"
    assert digits(batch.quotes[2].price) == "0.00001234"
    assert batch.quotes[1].as_of == CHART_TRADED_AT


async def test_hint_too_coarse_for_the_price_does_not_round_it_to_nothing(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("TINY-USD", last_price=1.2339999557298142e-05, currency="USD", price_hint=2)
    batch = await provider.get_quotes(ask("TINY-USD"))
    assert digits(batch.quotes[1].price) == "0.00001234"


async def test_whole_number_price_is_written_plainly(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("AAA", last_price=2800.0, currency="JPY", price_hint=2)
    batch = await provider.get_quotes(ask("AAA"))
    assert digits(batch.quotes[1].price) == "2800"


async def test_rate_limit_is_classified(provider: YFinanceProvider, chart: Stub) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.fail("LIMITED", YFRateLimitError())
    batch = await provider.get_quotes(ask("GOOD", "LIMITED"))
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
    provider: YFinanceProvider, chart: Stub, error: Exception
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.fail("DOWN", error)
    batch = await provider.get_quotes(ask("GOOD", "DOWN"))
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_unexpected_error_does_not_lose_the_batch(
    provider: YFinanceProvider, chart: Stub
) -> None:
    chart.add("GOOD", last_price=10.0, currency="USD")
    chart.fail("ODD", RuntimeError("unexpected"))
    batch = await provider.get_quotes(ask("GOOD", "ODD"))
    assert isinstance(batch.failures[2], ProviderUnavailable)
    assert set(batch.quotes) == {1}


async def test_at_most_four_symbols_in_flight(provider: YFinanceProvider, chart: Stub) -> None:
    chart.fetch_seconds = 0.02
    requests = []
    for n in range(12):
        chart.add(f"S{n}", last_price=10.0, currency="USD")
        requests.append(QuoteRequest(instrument_id=n, symbol=f"S{n}"))
    batch = await provider.get_quotes(requests)
    assert len(batch.quotes) == 12
    assert 1 < chart.most_in_flight <= 4
    assert {q.as_of for q in batch.quotes.values()} == {CHART_TRADED_AT}


# --- describing a symbol ------------------------------------------------------------


async def test_describe_costs_one_request_and_prefers_the_long_name(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, throttle_count: Callable[[], int]
) -> None:
    yahoo.add(
        "ZZZP.L",
        quoteType="EQUITY",
        currency="GBp",
        exchange="LSE",
        longName="Made-up Holdings plc",
        shortName="MADE-UP HLDGS",
        regularMarketPrice=74.2,
        regularMarketTime=1794578400,
    )
    info = await provider.describe("ZZZP.L")
    assert info == SymbolInfo(
        symbol="ZZZP.L",
        name="Made-up Holdings plc",
        kind="share",
        currency="GBP",
        unit_scale=100,
        exchange_code="LSE",
        base_asset=None,
        source="yfinance",
    )
    assert yahoo.requests == 1 and throttle_count() == 1
    assert yahoo.asked() == [["ZZZP.L"]]
    assert yahoo.urls[0].endswith("/v7/finance/quote?")
    assert stub.info_reads == []


async def test_describe_needs_no_price(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    # A symbol that cannot be priced just now can still be said to exist.
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", shortName="Made-up")
    assert (await provider.describe("ZZZT")).name == "Made-up"


async def test_describe_finds_a_symbol_asked_for_in_small_letters(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="Made-up Inc.")
    info = await provider.describe("zzzt")
    # The symbol stays as it was asked for: it is what the caller stores and asks again.
    assert (info.symbol, info.name) == ("zzzt", "Made-up Inc.")


async def test_describe_finds_a_dollar_pair_answered_under_its_other_spelling(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("USDJPY=X", quoteType="CURRENCY", currency="JPY", exchange="CCY", shortName="USD/JPY")
    yahoo.rename("JPY=X", "USDJPY=X")
    info = await provider.describe("JPY=X")
    assert (info.symbol, info.kind, info.currency, info.base_asset) == ("JPY=X", "fx", "JPY", "USD")


async def test_describe_crypto(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    yahoo.add(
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


@pytest.mark.parametrize(
    ("symbol", "fields", "currency", "base"),
    [
        ("ZZZ-USD", {"quoteType": "CRYPTOCURRENCY", "fromCurrency": "ZZZ"}, "USD", "ZZZ"),
        # Yahoo's own word is believed before the symbol is read.
        ("ZZZ-USD", {"quoteType": "CRYPTOCURRENCY", "fromCurrency": "ZZZ9"}, "USD", "ZZZ9"),
        ("ZZZ-USD", {"quoteType": "CRYPTOCURRENCY"}, "USD", "ZZZ"),
        ("ZZZ-USD", {"quoteType": "CRYPTOCURRENCY", "fromCurrency": ""}, "USD", "ZZZ"),
        ("ZZZ-USD", {"quoteType": "CRYPTOCURRENCY", "fromCurrency": 7}, "USD", "ZZZ"),
        # Up to the last dash: the base may have one of its own.
        ("ZZ-Z-EUR", {"quoteType": "CRYPTOCURRENCY"}, "EUR", "ZZ-Z"),
        # Nothing before a dash, or no dash: nothing is guessed.
        ("-USD", {"quoteType": "CRYPTOCURRENCY"}, "USD", None),
        ("ZZZUSD", {"quoteType": "CRYPTOCURRENCY"}, "USD", None),
        # Read from the symbol, the base is written in capitals, as Yahoo writes it.
        ("zzz-usd", {"quoteType": "CRYPTOCURRENCY"}, "USD", "ZZZ"),
        ("Zz-z-eur", {"quoteType": "CRYPTOCURRENCY"}, "EUR", "ZZ-Z"),
        ("GBPJPY=X", {"quoteType": "CURRENCY"}, "JPY", "GBP"),
        ("JPY=X", {"quoteType": "CURRENCY"}, "JPY", "USD"),
    ],
)
async def test_describe_crypto_and_currency_pairs_name_their_base(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    symbol: str,
    fields: dict[str, Any],
    currency: str,
    base: str | None,
) -> None:
    yahoo.add(symbol, shortName="Made-up pair", currency=currency, exchange="CCC", **fields)
    info = await provider.describe(symbol)
    assert (info.currency, info.base_asset) == (currency, base)


async def test_describe_share_quoted_in_pence(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    yahoo.add(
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


async def test_describe_prefers_the_long_name(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    yahoo.add(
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
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="")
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
    provider: YFinanceProvider, yahoo: StubYahoo, symbol: str, currency: str, base: str | None
) -> None:
    yahoo.add(
        symbol, shortName="Example pair", quoteType="CURRENCY", currency=currency, exchange="CCY"
    )
    info = await provider.describe(symbol)
    assert (info.kind, info.currency, info.base_asset) == ("fx", currency, base)


async def test_describe_gives_only_crypto_and_currency_pairs_a_base_asset(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add(
        "ZZZ-T",
        shortName="Example",
        quoteType="EQUITY",
        currency="USD",
        exchange="NMS",
        fromCurrency="USD",
    )
    assert (await provider.describe("ZZZ-T")).base_asset is None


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
    provider: YFinanceProvider, yahoo: StubYahoo, quote_type: str, kind: str
) -> None:
    yahoo.add("AAA", shortName="Example", quoteType=quote_type, currency="USD", exchange="XXX")
    assert (await provider.describe("AAA")).kind == kind


@pytest.mark.parametrize("quote_type", ["FUTURE", "OPTION", "equity", "", None, 7, ["EQUITY"]])
async def test_describe_unknown_type_is_refused(
    provider: YFinanceProvider, yahoo: StubYahoo, quote_type: Any
) -> None:
    yahoo.add("AAA=F", shortName="Example", quoteType=quote_type, currency="USD", exchange="XXX")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("AAA=F")


async def test_describe_unknown_symbol_is_refused(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("NOSUCH")
    # Yahoo answered: it is no reason to ask a second way.
    assert yahoo.requests == 1 and stub.info_reads == []
    assert caplog.records == []


async def test_describe_without_currency_is_refused(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("AAA", shortName="Example", quoteType="EQUITY", exchange="XXX")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("AAA")


async def test_describe_classifies_errors(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS")
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS")
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited) as raised:
        await provider.describe("ZZZT")
    assert not isinstance(raised.value, LocallyThrottled)
    for error in (
        ConnectionError("refused"),
        TimeoutError("slow"),
        curl_errors.HTTPError("HTTP Error 502: "),
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        RuntimeError("unexpected"),
    ):
        yahoo.error = error
        with pytest.raises(ProviderUnavailable):
            await provider.describe("ZZZT")
    # Neither a refusal nor an outage is met by asking again another way.
    assert yahoo.requests == 6 and stub.info_reads == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_describe_sends_nothing_when_the_throttle_refuses(
    yahoo: StubYahoo, stub: Stub
) -> None:
    async def throttle() -> None:
        raise LocallyThrottled("yfinance is not asked again yet")

    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    with pytest.raises(LocallyThrottled):
        await provider.describe("ZZZT")
    assert yahoo.requests == 0 and stub.info_reads == []


async def test_describe_falls_back_to_info_when_the_batch_call_is_broken(
    provider: YFinanceProvider,
    yahoo: StubYahoo,
    stub: Stub,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
) -> None:
    yahoo.remove()
    stub.add_info(
        "ZZZP.L",
        quoteType="EQUITY",
        currency="GBp",
        exchange="LSE",
        longName="Made-up Holdings plc",
        shortName="MADE-UP HLDGS",
    )
    stub.add_info("ZZZ-USD", quoteType="CRYPTOCURRENCY", currency="USD", exchange="CCC")
    info = await provider.describe("ZZZP.L")
    assert info == SymbolInfo(
        symbol="ZZZP.L",
        name="Made-up Holdings plc",
        kind="share",
        currency="GBP",
        unit_scale=100,
        exchange_code="LSE",
        base_asset=None,
        source="yfinance",
    )
    assert stub.info_reads == ["ZZZP.L"]
    # One turn for the description's own request, and none for the batched call: that
    # it cannot be made was found out before a turn was taken.
    assert throttle_count() == 1
    # The same rules on this path, and the warning only once.
    coin = await provider.describe("ZZZ-USD")
    assert (coin.kind, coin.base_asset, coin.name) == ("crypto", "ZZZ", "ZZZ-USD")
    with pytest.raises(SymbolNotSupported):
        await provider.describe("NOSUCH")
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "batched quote call is unavailable" in warnings[0].getMessage()


async def test_describe_falls_back_on_an_answer_of_another_shape(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.answer = {"finance": {"result": []}}
    stub.add_info("ZZZT", quoteType="ETF", currency="USD", exchange="PCX", shortName="Made-up")
    assert (await provider.describe("ZZZT")).kind == "etf"


async def test_describe_classifies_errors_on_the_fallback_path(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.remove()
    stub.fail("LIMITED", YFRateLimitError())
    stub.fail("DOWN", ConnectionError("refused"))
    with pytest.raises(RateLimited):
        await provider.describe("LIMITED")
    with pytest.raises(ProviderUnavailable):
        await provider.describe("DOWN")


async def test_describe_tries_the_batched_call_again_next_time(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="By batch")
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS", longName="By info")
    yahoo.remove()
    assert (await provider.describe("ZZZT")).name == "By info"
    yahoo.restore()
    assert (await provider.describe("ZZZT")).name == "By batch"


# --- searching ----------------------------------------------------------------------


async def test_search_maps_yahoos_fields(
    provider: YFinanceProvider, search_stub: StubSearch, throttle_count: Callable[[], int]
) -> None:
    search_stub.answer(
        "made up",
        [
            {
                "symbol": "ZZZP.L",
                "longname": "Made-up Holdings plc",
                "shortname": "MADE-UP HLDGS",
                "quoteType": "EQUITY",
                "exchange": "LSE",
                "exchDisp": "London",
            },
            {
                "symbol": "ZZZ=F",
                "shortname": "Made-up future",
                "quoteType": "FUTURE",
                "exchange": "CME",
                "exchDisp": "CME",
            },
            {
                "symbol": "ZZZ-USD",
                "shortname": "Made-up Coin USD",
                "quoteType": "CRYPTOCURRENCY",
                "exchange": "CCC",
                "exchDisp": "CCC",
            },
        ],
    )
    hits = await provider.search("made up")
    assert hits == [
        SearchHit(
            symbol="ZZZP.L",
            name="Made-up Holdings plc",
            kind="share",
            exchange_code="LSE",
            exchange_name="London",
            source="yfinance",
        ),
        SearchHit(
            symbol="ZZZ-USD",
            name="Made-up Coin USD",
            kind="crypto",
            exchange_code="CCC",
            exchange_name="CCC",
            source="yfinance",
        ),
    ]
    assert search_stub.requests == 1 and throttle_count() == 1
    assert search_stub.calls[0] == (
        "made up",
        {
            "max_results": 10,
            "news_count": 0,
            "lists_count": 0,
            "include_cb": False,
            "recommended": 0,
            "enable_fuzzy_query": False,
        },
    )


@pytest.mark.parametrize("query", ["", "   ", "\t\n", "\u00a0"])
async def test_blank_search_asks_nothing(
    provider: YFinanceProvider,
    search_stub: StubSearch,
    throttle_count: Callable[[], int],
    query: str,
) -> None:
    assert await provider.search(query) == []
    assert search_stub.requests == 0 and throttle_count() == 0


async def test_search_passes_the_limit(provider: YFinanceProvider, search_stub: StubSearch) -> None:
    search_stub.answer(
        "made up",
        [
            {"symbol": f"ZZ{n}", "shortname": "Made-up", "quoteType": "EQUITY", "exchange": "NMS"}
            for n in range(8)
        ],
    )
    hits = await provider.search("made up", limit=5)
    assert search_stub.calls[0][1]["max_results"] == 5
    assert [hit.symbol for hit in hits] == ["ZZ0", "ZZ1", "ZZ2", "ZZ3", "ZZ4"]


async def test_search_never_returns_more_than_the_limit(
    provider: YFinanceProvider, search_stub: StubSearch
) -> None:
    # Whatever Yahoo does with the number it was given.
    search_stub.quotes = [
        {"symbol": f"ZZ{n}", "shortname": "Made-up", "quoteType": "EQUITY"} for n in range(8)
    ]
    assert [hit.symbol for hit in await provider.search("made up", limit=3)] == [
        "ZZ0",
        "ZZ1",
        "ZZ2",
    ]


@pytest.mark.parametrize("limit", [0, -1])
async def test_search_for_no_results_asks_nothing(
    provider: YFinanceProvider, search_stub: StubSearch, limit: int
) -> None:
    assert await provider.search("made up", limit=limit) == []
    assert search_stub.requests == 0


async def test_search_query_is_sent_without_the_space_around_it(
    provider: YFinanceProvider, search_stub: StubSearch
) -> None:
    search_stub.answer("made up", [{"symbol": "ZZZT", "quoteType": "EQUITY"}])
    assert [hit.symbol for hit in await provider.search("  made up\n")] == ["ZZZT"]


async def test_search_names_and_drops(provider: YFinanceProvider, search_stub: StubSearch) -> None:
    search_stub.answer(
        "zzz",
        [
            {"symbol": "ZZZA", "shortname": "SHORT ONLY", "quoteType": "ETF", "exchange": "PCX"},
            {"symbol": "ZZZB", "longname": "", "shortname": "", "quoteType": "MUTUALFUND"},
            {"symbol": "^ZZZ", "longname": "Made-up Index", "quoteType": "INDEX", "exchDisp": 7},
            {"symbol": "ZZZJPY=X", "shortname": "ZZZ/JPY", "quoteType": "CURRENCY"},
            # Dropped: no symbol, a symbol that is not text, a type that is not listed or
            # not text, and things that are not results at all.
            {"symbol": "", "shortname": "No symbol", "quoteType": "EQUITY"},
            {"symbol": 7, "shortname": "Odd symbol", "quoteType": "EQUITY"},
            {"shortname": "No symbol at all", "quoteType": "EQUITY"},
            {"symbol": "ZZZC", "shortname": "Made-up option", "quoteType": "OPTION"},
            {"symbol": "ZZZD", "shortname": "No type"},
            {"symbol": "ZZZE", "shortname": "Odd type", "quoteType": ["EQUITY"]},
            {"symbol": "ZZZF", "shortname": "Small letters", "quoteType": "equity"},
            "ZZZG",
            None,
        ],
    )
    hits = await provider.search("zzz", limit=20)
    assert [(h.symbol, h.name, h.kind, h.exchange_code, h.exchange_name) for h in hits] == [
        ("ZZZA", "SHORT ONLY", "etf", "PCX", None),
        ("ZZZB", "ZZZB", "fund", None, None),
        ("^ZZZ", "Made-up Index", "index", None, None),
        ("ZZZJPY=X", "ZZZ/JPY", "fx", None, None),
    ]


async def test_search_keeps_symbols_and_names_exactly_as_yahoo_wrote_them(
    provider: YFinanceProvider, search_stub: StubSearch
) -> None:
    name = '<script>alert("made up")</script> & Sons'
    search_stub.answer(
        "zzz",
        [
            {
                "symbol": "zzz.L",
                "longname": name,
                "quoteType": "EQUITY",
                "exchange": "<b>LSE</b>",
                "exchDisp": "<i>London</i>",
            }
        ],
    )
    (hit,) = await provider.search("zzz")
    assert (hit.symbol, hit.name) == ("zzz.L", name)
    assert (hit.exchange_code, hit.exchange_name) == ("<b>LSE</b>", "<i>London</i>")
    # Plain text for a page to escape, never something that says it is safe to show as it is.
    for text in (hit.symbol, hit.name, hit.exchange_code, hit.exchange_name):
        assert type(text) is str and not hasattr(text, "__html__")


async def test_each_search_is_a_request_of_its_own(
    provider: YFinanceProvider, search_stub: StubSearch, monkeypatch: pytest.MonkeyPatch
) -> None:
    # yfinance keeps the answer to a search for as long as the process runs, an empty one
    # or an error page included. It is told to forget before each search.
    search_stub.answer("made up", [{"symbol": "ZZZT", "quoteType": "EQUITY"}])
    await provider.search("made up")
    await provider.search("made up")
    assert search_stub.forgotten_before == [0, 1]
    # And if a later yfinance keeps nothing, or keeps it elsewhere, a search still answers.
    from yfinance.data import YfData

    monkeypatch.delattr(YfData.cache_get, "cache_clear")
    assert [hit.symbol for hit in await provider.search("made up")] == ["ZZZT"]
    monkeypatch.delattr(YfData, "cache_get")
    assert [hit.symbol for hit in await provider.search("made up")] == ["ZZZT"]


async def test_search_that_finds_nothing_is_empty(
    provider: YFinanceProvider, search_stub: StubSearch
) -> None:
    assert await provider.search("nothing by this name") == []
    assert search_stub.requests == 1


async def test_search_refusal_and_outage_are_classified(
    provider: YFinanceProvider,
    search_stub: StubSearch,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    search_stub.answer("made up", [{"symbol": "ZZZT", "quoteType": "EQUITY"}])
    search_stub.error = YFRateLimitError()
    with pytest.raises(RateLimited) as refused:
        await provider.search("made up")
    assert not isinstance(refused.value, LocallyThrottled)
    assert caplog.records == []
    outages = [
        ConnectionError("refused by the made-up host"),
        TimeoutError("slow"),
        curl_errors.ConnectionError("refused"),
        curl_errors.Timeout("slow"),
        curl_errors.HTTPError("HTTP Error 502: "),
        YFDataException("*** YAHOO! FINANCE IS CURRENTLY DOWN! ***"),
        # Not an answer yfinance could read. Never "no such symbol": nothing was looked up.
        ValueError("Expecting value: line 1 column 1 (char 0)"),
        KeyError("quotes"),
        RuntimeError("unexpected"),
    ]
    for error in outages:
        search_stub.error = error
        with pytest.raises(ProviderUnavailable) as down:
            await provider.search("made up")
        assert type(down.value.__cause__) is type(error)
    assert search_stub.requests == throttle_count() == 1 + len(outages)
    debug = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("ConnectionError" in m and "refused by the made-up host" in m for m in debug)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize("quotes", [None, "ZZZT", {"symbol": "ZZZT"}, 7])
async def test_search_answer_that_is_no_list_is_unavailable(
    provider: YFinanceProvider, search_stub: StubSearch, quotes: Any
) -> None:
    search_stub.quotes = quotes
    with pytest.raises(ProviderUnavailable):
        await provider.search("made up")


@pytest.mark.parametrize(
    "body",
    [
        # What yfinance keeps of a body that was not JSON: an error page, a block page.
        {},
        # JSON, but an error and not an answer to the search.
        {"finance": {"result": None, "error": {"code": "Made-up", "description": "made up"}}},
        {"count": 0, "news": [], "lists": []},
        {"count": 0, "quotes": None},
        {"count": 1, "quotes": {"symbol": "ZZZT", "quoteType": "EQUITY"}},
        None,
        [],
    ],
)
async def test_search_answer_that_is_no_answer_is_unavailable_not_empty(
    provider: YFinanceProvider,
    search_stub: StubSearch,
    caplog: pytest.LogCaptureFixture,
    throttle_count: Callable[[], int],
    body: Any,
) -> None:
    # yfinance raises for none of these: its ``quotes`` is just empty. "Yahoo found
    # nothing" would send nobody to another source and tell nobody Yahoo is unwell.
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    search_stub.body = body
    with pytest.raises(ProviderUnavailable) as raised:
        await provider.search("made up")
    assert not isinstance(raised.value, RateLimited)
    assert "Made-up" not in str(raised.value)
    assert search_stub.requests == 1 and throttle_count() == 1
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]


@pytest.mark.parametrize(
    "body",
    [
        {"count": 0, "quotes": [], "news": [], "lists": []},
        {"quotes": []},
    ],
)
async def test_search_answer_that_is_whole_and_empty_is_empty(
    provider: YFinanceProvider, search_stub: StubSearch, caplog: pytest.LogCaptureFixture, body: Any
) -> None:
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    search_stub.body = body
    assert await provider.search("nothing by this name") == []
    assert caplog.records == []


class _Page:
    """What yfinance's HTTP client hands back: here a page made up for the test."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.status_code = 200

    def json(self) -> Any:
        return json.loads(self.text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<html><body>Made-up error page</body></html>", None),
        ('{"finance": {"result": null, "error": {"code": "Made-up"}}}', None),
        ('{"count": 0, "quotes": [], "news": []}', []),
        ('{"count": 1, "quotes": [{"symbol": "ZZZT", "quoteType": "EQUITY"}]}', ["ZZZT"]),
    ],
)
async def test_the_installed_search_keeps_a_body_the_way_the_provider_reads_it(
    provider: YFinanceProvider, monkeypatch: pytest.MonkeyPatch, text: str, expected: Any
) -> None:
    # yfinance's own Search, with only its request replaced: if an upgrade changes what
    # it keeps of a bad answer, this fails here and not in production.
    from yfinance.data import YfData

    def cache_get(_data: YfData, url: str, params: Any = None, timeout: int = 30) -> _Page:
        return _Page(text)

    monkeypatch.setattr(YfData, "cache_get", cache_get)
    logging.getLogger("yfinance").addFilter(quiet := logging.Filter("nothing of yfinance's"))
    try:
        if expected is None:
            with pytest.raises(ProviderUnavailable):
                await provider.search("made up")
        else:
            assert [hit.symbol for hit in await provider.search("made up")] == expected
    finally:
        logging.getLogger("yfinance").removeFilter(quiet)


async def test_search_still_answers_when_yfinance_no_longer_keeps_the_body(
    provider: YFinanceProvider, search_stub: StubSearch
) -> None:
    # Then a body that was no answer cannot be told from one that found nothing.
    search_stub.keeps_response = False
    search_stub.answer("made up", [{"symbol": "ZZZT", "quoteType": "EQUITY"}])
    assert [hit.symbol for hit in await provider.search("made up")] == ["ZZZT"]
    assert await provider.search("nothing by this name") == []
    search_stub.body = {}
    assert await provider.search("made up") == []
    search_stub.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await provider.search("made up")


async def test_search_sends_nothing_when_the_throttle_refuses(search_stub: StubSearch) -> None:
    async def throttle() -> None:
        raise LocallyThrottled("yfinance is not asked again yet")

    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    with pytest.raises(LocallyThrottled):
        await provider.search("made up")
    assert search_stub.requests == 0


async def test_without_a_throttle_search_and_describe_still_answer(
    yahoo: StubYahoo, search_stub: StubSearch
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", exchange="NMS")
    search_stub.answer("zzz", [{"symbol": "ZZZT", "quoteType": "EQUITY"}])
    provider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    assert (await provider.describe("ZZZT")).kind == "share"
    assert [hit.symbol for hit in await provider.search("zzz")] == ["ZZZT"]


# --- market value and price to earnings ----------------------------------------------
#
# Both are read from the batched call, one symbol in one request, and from
# ``Ticker.info`` only when that call is broken. The two name these fields alike. Every
# figure here is made up.


class Figures:
    """One of the two places the figures are read from, for a rule both must keep."""

    def __init__(self, path: str, yahoo: StubYahoo, stub: Stub) -> None:
        self.path = path
        self._yahoo = yahoo
        self._stub = stub
        if path == "info":
            yahoo.remove()

    def add(self, symbol: str, **fields: Any) -> None:
        if self.path == "info":
            # ``Ticker.info`` has no ``symbol`` of the batched row's kind, and much else.
            self._stub.add_info(symbol, trailingPegRatio=None, **fields)
        else:
            self._yahoo.add(
                symbol, **{"regularMarketPrice": 12.34, "regularMarketTime": TRADED} | fields
            )


@pytest.fixture(params=["batch", "info"])
def figures(request: pytest.FixtureRequest, yahoo: StubYahoo, stub: Stub) -> Figures:
    return Figures(request.param, yahoo, stub)


def test_the_provider_fulfils_the_fundamentals_contract() -> None:
    provider: FundamentalsProvider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    assert callable(provider.get_fundamentals)


async def test_market_value_and_pe_are_read_from_either_place(
    provider: YFinanceProvider, figures: Figures
) -> None:
    figures.add("ZZZT", quoteType="EQUITY", currency="EUR", marketCap=38190000000, trailingPE=32.31)
    f = await provider.get_fundamentals("ZZZT")
    assert f == Fundamentals(
        market_cap=Decimal("38190000000"),
        market_cap_currency="EUR",
        trailing_pe=Decimal("32.31"),
        # When the source answered: the provider's clock, not a time in the answer.
        as_of=NOW,
        source="yfinance",
    )
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe, f.source) == (
        Decimal("38190000000"),
        "EUR",
        Decimal("32.31"),
        provider.id,
    )


async def test_fundamentals_cost_one_row_of_the_batched_call_and_nothing_else(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, throttle_count: Callable[[], int]
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="EUR", marketCap=38190000000, trailingPE=32.31)
    stub.add_info("ZZZT", quoteType="EQUITY", currency="EUR", marketCap=1, trailingPE=1.0)
    await provider.get_fundamentals("ZZZT")
    assert yahoo.requests == 1 and throttle_count() == 1
    assert yahoo.asked() == [["ZZZT"]]
    assert yahoo.urls[0].endswith("/v7/finance/quote?")
    assert stub.info_reads == []


async def test_with_the_batched_call_broken_fundamentals_come_from_info_and_it_is_said_once(
    provider: YFinanceProvider, chart: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    chart.add_info("ZZZT", quoteType="EQUITY", currency="EUR", marketCap=38190000000)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        first = await provider.get_fundamentals("ZZZT")
        await provider.get_fundamentals("ZZZT")
    assert (first.market_cap, first.trailing_pe) == (Decimal("38190000000"), None)
    assert chart.info_reads == ["ZZZT", "ZZZT"]
    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize(
    "unusable",
    [None, float("nan"), float("inf"), 0, 0.0, -1, -32.31, True, "n/a", "", [], {}],
    ids=repr,
)
async def test_a_figure_that_is_missing_nan_or_not_above_zero_is_none(
    provider: YFinanceProvider, figures: Figures, unusable: Any
) -> None:
    fields: dict[str, Any] = {"quoteType": "EQUITY", "currency": "USD"}
    if unusable is not None:
        fields |= {"marketCap": unusable, "trailingPE": unusable}
    figures.add("ZZZT", **fields)
    f = await provider.get_fundamentals("ZZZT")
    # Both None is still an answer: it has its source and its time.
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe) == (None, None, None)
    assert (f.as_of, f.source) == (NOW, "yfinance")


async def test_each_figure_stands_without_the_other(
    provider: YFinanceProvider, figures: Figures
) -> None:
    figures.add("ZZZA", quoteType="EQUITY", currency="USD", marketCap=20000000000)
    figures.add("ZZZB", quoteType="EQUITY", currency="USD", trailingPE=9.5)
    a = await provider.get_fundamentals("ZZZA")
    b = await provider.get_fundamentals("ZZZB")
    assert (a.market_cap, a.market_cap_currency, a.trailing_pe) == (
        Decimal("20000000000"),
        "USD",
        None,
    )
    assert (b.market_cap, b.market_cap_currency, b.trailing_pe) == (None, None, Decimal("9.5"))


async def test_a_symbol_the_source_does_not_know_is_symbol_not_supported(
    provider: YFinanceProvider, figures: Figures
) -> None:
    figures.add("ZZZT", quoteType="EQUITY", currency="USD", marketCap=1000)
    with pytest.raises(SymbolNotSupported):
        await provider.get_fundamentals("NOPE")


@pytest.mark.parametrize(
    "fields",
    [
        {"currency": "USD"},
        {"quoteType": "FUTURE", "currency": "USD"},
        {"quoteType": "EQUITY"},
        {"quoteType": "EQUITY", "currency": "QQQ"},
        {"quoteType": "EQUITY", "currency": "usd"},
    ],
    ids=["no kind", "a kind not handled", "no currency", "no such currency", "small letters"],
)
async def test_what_describe_refuses_has_no_fundamentals_either(
    provider: YFinanceProvider, figures: Figures, fields: dict[str, Any]
) -> None:
    figures.add("ODD", marketCap=38190000000, trailingPE=32.31, **fields)
    with pytest.raises(SymbolNotSupported):
        await provider.describe("ODD")
    with pytest.raises(SymbolNotSupported):
        await provider.get_fundamentals("ODD")


def test_the_minor_units_whose_market_value_was_checked_are_named() -> None:
    # What the opt-in live check showed for each, on the day docs/providers.md gives.
    checked = yahoo_lookup.MARKET_VALUE_IN_MAJOR_UNIT
    assert checked == {"GBp", "ZAc", "ILA", "KWF"}
    assert checked <= set(MINOR_UNITS)


@pytest.mark.parametrize(
    ("quoted", "major"), [("GBp", "GBP"), ("ZAc", "ZAR"), ("ILA", "ILS"), ("KWF", "KWD")]
)
async def test_a_share_quoted_in_a_checked_minor_unit_has_its_market_value_as_stated(
    provider: YFinanceProvider, figures: Figures, quoted: str, major: str
) -> None:
    # The source states it in the major unit already: it is not divided again.
    figures.add(
        "ZZZP.L", quoteType="EQUITY", currency=quoted, marketCap=20000000000, trailingPE=11.5
    )
    f = await provider.get_fundamentals("ZZZP.L")
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe) == (
        Decimal("20000000000"),
        major,
        Decimal("11.5"),
    )


@pytest.mark.parametrize("quoted", sorted(set(MINOR_UNITS) - {"GBp", "ZAc", "ILA", "KWF"}))
async def test_a_share_quoted_in_a_minor_unit_nobody_checked_has_no_market_value(
    provider: YFinanceProvider, figures: Figures, quoted: str
) -> None:
    # A figure a hundred times out is worse than none. The ratio has no unit and stays.
    figures.add(
        "ZZZP.L", quoteType="EQUITY", currency=quoted, marketCap=20000000000, trailingPE=11.5
    )
    f = await provider.get_fundamentals("ZZZP.L")
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe) == (None, None, Decimal("11.5"))


async def test_the_fallback_goes_by_the_unit_the_source_quotes_in(
    provider: YFinanceProvider, yahoo: StubYahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not by what is stored for the instrument: the provider is told nothing of that.
    monkeypatch.setattr(yahoo_lookup, "MARKET_VALUE_IN_MAJOR_UNIT", frozenset({"ZAc"}))
    yahoo.add("ZZZP.L", quoteType="EQUITY", currency="GBp", marketCap=20000000000)
    yahoo.add("ZZZT.L", quoteType="EQUITY", currency="GBP", marketCap=20000000000)
    pence = await provider.get_fundamentals("ZZZP.L")
    pounds = await provider.get_fundamentals("ZZZT.L")
    assert (pence.market_cap, pence.market_cap_currency) == (None, None)
    assert (pounds.market_cap, pounds.market_cap_currency) == (Decimal("20000000000"), "GBP")


# A made-up company: 1,000,000,000 shares at 20.00, so worth 20,000,000,000.
_SHARES = 1_000_000_000


@pytest.mark.parametrize(
    ("quoted", "price", "stated"),
    [
        # Stated in pence where pounds were expected, and the other way about.
        ("GBp", 2000.0, 2_000_000_000_000),
        ("GBp", 2000.0, 200_000_000),
        ("USD", 20.0, 2_000_000_000_000),
        ("KWF", 20000.0, 20_000_000_000_000),
        # Just past either end of what is allowed.
        ("USD", 20.0, 200_000_000_001),
        ("USD", 20.0, 1_999_999_999),
    ],
)
async def test_a_market_value_far_from_price_times_shares_is_left_out_and_only_the_ratio_logged(
    provider: YFinanceProvider,
    figures: Figures,
    caplog: pytest.LogCaptureFixture,
    quoted: str,
    price: float,
    stated: int,
) -> None:
    figures.add(
        "ZZZP.L",
        quoteType="EQUITY",
        currency=quoted,
        marketCap=stated,
        trailingPE=11.5,
        **{"regularMarketPrice": price, "sharesOutstanding": _SHARES},
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        f = await provider.get_fundamentals("ZZZP.L")
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe) == (None, None, Decimal("11.5"))
    said = [r.getMessage() for r in caplog.records if "market value" in r.getMessage()]
    assert len(said) == 1 and "ZZZP.L" in said[0]
    # How far out it is, and no figure the source gave.
    for figure in (str(stated), str(_SHARES), str(price), str(int(price))):
        assert figure not in said[0]


@pytest.mark.parametrize(
    ("quoted", "major", "price", "stated"),
    [
        ("GBp", "GBP", 2000.0, 20_000_000_000),
        # Several classes of share, of which the row counts one: about twice.
        ("USD", "USD", 20.0, 41_300_000_000),
        ("USD", "USD", 20.0, 9_700_000_000),
        # The ends of what is allowed are allowed.
        ("USD", "USD", 20.0, 200_000_000_000),
        ("USD", "USD", 20.0, 2_000_000_000),
    ],
)
async def test_a_market_value_within_ten_times_of_price_times_shares_is_kept(
    provider: YFinanceProvider,
    figures: Figures,
    caplog: pytest.LogCaptureFixture,
    quoted: str,
    major: str,
    price: float,
    stated: int,
) -> None:
    figures.add(
        "ZZZP.L",
        quoteType="EQUITY",
        currency=quoted,
        marketCap=stated,
        **{"regularMarketPrice": price, "sharesOutstanding": _SHARES},
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        f = await provider.get_fundamentals("ZZZP.L")
    assert (f.market_cap, f.market_cap_currency) == (Decimal(stated), major)
    assert not [r for r in caplog.records if "market value" in r.getMessage()]


@pytest.mark.parametrize(
    "beside",
    [
        {},
        {"regularMarketPrice": 20.0},
        {"sharesOutstanding": _SHARES},
        {"regularMarketPrice": 0, "sharesOutstanding": _SHARES},
        {"regularMarketPrice": 20.0, "sharesOutstanding": float("nan")},
    ],
    ids=["neither", "no shares", "no price", "a price of nothing", "shares that are no number"],
)
async def test_without_a_price_and_a_number_of_shares_the_market_value_is_not_checked(
    provider: YFinanceProvider, yahoo: StubYahoo, beside: dict[str, Any]
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", marketCap=2_000_000_000_000, **beside)
    f = await provider.get_fundamentals("ZZZT")
    assert (f.market_cap, f.market_cap_currency) == (Decimal("2000000000000"), "USD")


def test_how_far_a_market_value_may_stand_from_price_times_shares_is_named() -> None:
    assert yahoo_lookup.MARKET_VALUE_WITHIN == 10


async def test_fundamentals_never_leave_as_floats_or_with_float_noise(
    provider: YFinanceProvider, figures: Figures
) -> None:
    figures.add(
        "ZZZT",
        quoteType="EQUITY",
        currency="USD",
        marketCap=3.819e10,
        trailingPE=32.310001373291016,
    )
    f = await provider.get_fundamentals("ZZZT")
    assert f.market_cap is not None and f.trailing_pe is not None
    assert not isinstance(f.market_cap, float) and not isinstance(f.trailing_pe, float)
    assert (digits(f.market_cap), digits(f.trailing_pe)) == ("38190000000", "32.31")


async def test_a_coin_has_a_market_value_and_no_price_to_earnings(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZ-USD", quoteType="CRYPTOCURRENCY", currency="USD", marketCap=1234567890123)
    f = await provider.get_fundamentals("ZZZ-USD")
    assert (f.market_cap, f.market_cap_currency, f.trailing_pe) == (
        Decimal("1234567890123"),
        "USD",
        None,
    )


async def test_fundamentals_find_a_symbol_asked_for_in_small_letters(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", trailingPE=9.5)
    assert (await provider.get_fundamentals("zzzt")).trailing_pe == Decimal("9.5")


async def test_a_refusal_or_an_outage_for_fundamentals_is_not_met_by_asking_another_way(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", trailingPE=9.5)
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", trailingPE=9.5)
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await provider.get_fundamentals("ZZZT")
    yahoo.error = ConnectionError("no route to the made-up host")
    with pytest.raises(ProviderUnavailable):
        await provider.get_fundamentals("ZZZT")
    assert yahoo.requests == 2 and stub.info_reads == []


async def test_fundamentals_count_towards_the_switch_and_follow_it(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.add("ZZZT", quoteType="EQUITY", currency="USD", trailingPE=9.5)
    stub.add_info("ZZZT", quoteType="EQUITY", currency="USD", trailingPE=7.5)
    yahoo.error = http_error(403)
    for _ in range(2):
        with pytest.raises(ProviderUnavailable):
            await provider.get_fundamentals("ZZZT")
    assert (await provider.get_fundamentals("ZZZT")).trailing_pe == Decimal("7.5")
    assert (await provider.get_fundamentals("ZZZT")).trailing_pe == Decimal("7.5")
    assert yahoo.requests == 3


def test_a_fake_provider_made_directly_starts_empty() -> None:
    fake = FakeProvider(FixedClock())
    assert fake._quotes == {} and fake._infos == {}


def test_yfinance_is_not_imported_until_it_is_used() -> None:
    code = (
        "import sys\n"
        "import stocker.providers.market\n"
        "import stocker.providers.market.yahoo_session\n"
        "import stocker.providers.market.yahoo_quotes\n"
        "import stocker.providers.market.yahoo_history\n"
        "import stocker.providers.market.yahoo_lookup\n"
        "import stocker.providers.market.yfinance_provider\n"
        "sys.exit(1 if 'yfinance' in sys.modules else 0)\n"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
