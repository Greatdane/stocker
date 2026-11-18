"""The rules every market data provider keeps, written once.

``tests/providers/test_contract.py`` runs each rule against every entry in
``CASES``. A provider's task appends its own case: the provider built over
synthetic answers, never the network.

What a case's provider must be able to answer, for the capabilities it declares:

- ``quote``: ``symbol`` at ``PRICE`` in a major currency; ``minor_symbol`` (when
  given) quoted at ``MINOR_PRICE`` pence, which must come out as ``MAJOR_PRICE``
  in ``GBP``; nothing for ``unknown_symbol``.
- ``describe``: ``symbol``, and ``minor_symbol`` when given.
- ``search``: at least one hit for the query ``symbol``.
- ``history_daily`` / ``history_intraday``: at least one bar for ``symbol`` between
  ``HISTORY_START`` and ``HISTORY_END``, at ``"1d"`` and ``INTRADAY`` respectively.
- ``splits`` / ``dividends``: at least one of each for ``symbol``.
- ``fundamentals``: for ``symbol``, a market value of ``MARKET_CAP`` in a major
  currency and a price to earnings of ``TRAILING_PE``; for ``minor_symbol`` (when
  given), whose source states ``MINOR_MARKET_CAP``, that many pounds or no market
  value at all; nothing for ``unknown_symbol``.
- ``fx_live`` / ``fx_historical``: ``fx_pair``, the historical rate on ``FX_DAY``.
"""

import math
import re
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fx_stubs import Served
from pydantic import BaseModel
from yahoo_stubs import Stub, StubSearch, StubYahoo, chart_time
from yfinance.exceptions import YFRateLimitError

from stocker.domain.errors import ProviderUnavailable, RateLimited
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.minor_units import is_currency
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    Interval,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.base import Provider
from stocker.providers.fake import FakeProvider
from stocker.providers.fx.fawazahmed0 import Fawazahmed0Provider
from stocker.providers.fx.frankfurter import FrankfurterProvider
from stocker.providers.fx.open_er_api import OpenErApiProvider
from stocker.providers.market import coingecko_provider, finnhub_provider
from stocker.providers.market.coingecko_provider import CoinGeckoProvider
from stocker.providers.market.finnhub_provider import FinnhubProvider
from stocker.providers.market.yfinance_provider import YFinanceProvider

PRICE = Decimal("12.34")
MINOR_PRICE = Decimal("74.2")
MAJOR_PRICE = Decimal("0.742")
HISTORY_START = datetime(2026, 1, 5, tzinfo=UTC)
HISTORY_END = datetime(2026, 1, 10, tzinfo=UTC)
INTRADAY: Interval = "5m"
FX_DAY = date(2026, 1, 9)
MARKET_CAP = Decimal("38190000000")
TRAILING_PE = Decimal("32.31")
MINOR_MARKET_CAP = Decimal("20000000000")
SEARCH_LIMIT = 5


@dataclass
class ContractCase:
    name: str
    # The provider, wired to synthetic answers.
    build: Callable[[pytest.MonkeyPatch], Provider]
    capabilities: frozenset[Capability]
    # Priced 12.34 in a major currency.
    symbol: str
    # Quoted 74.2 in pence; None if the provider has no such market.
    minor_symbol: str | None
    unknown_symbol: str
    fx_pair: tuple[str, str] | None
    # Make the next call be refused for rate.
    refuse: Callable[[Provider], None] | None
    # Make the next call fail to connect.
    break_: Callable[[Provider], None] | None


_CURRENCY = re.compile(r"[A-Z]{3}")


def is_currency_code(code: str) -> bool:
    """Whether ``code`` can be the major currency of a price."""
    return _CURRENCY.fullmatch(code) is not None and is_currency(code)


def is_positive_decimal(value: object) -> bool:
    """Whether ``value`` can be a price, an amount or a rate."""
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def floats_in(value: object, path: str = "") -> list[str]:
    """Where a ``float`` hides in ``value``: anything a provider returned, dumped or not."""
    if isinstance(value, BaseModel):
        return floats_in(value.model_dump(), path)
    if isinstance(value, float):
        return [f"{path} = {value!r}" + (" (not finite)" if not math.isfinite(value) else "")]
    if isinstance(value, dict):
        return [found for key, item in value.items() for found in floats_in(item, f"{path}.{key}")]
    if isinstance(value, list | tuple | set | frozenset):
        return [found for i, item in enumerate(value) for found in floats_in(item, f"{path}[{i}]")]
    return []


async def ask(provider: Any, capability: Capability, case: ContractCase) -> object:
    """Make the one standard call that exercises ``capability`` for ``case``."""
    if capability == "quote":
        return await provider.get_quotes([QuoteRequest(instrument_id=1, symbol=case.symbol)])
    if capability == "describe":
        return await provider.describe(case.symbol)
    if capability == "search":
        return await provider.search(case.symbol, limit=SEARCH_LIMIT)
    if capability == "history_daily":
        return await provider.get_history(case.symbol, "1d", HISTORY_START, HISTORY_END)
    if capability == "history_intraday":
        return await provider.get_history(case.symbol, INTRADAY, HISTORY_START, HISTORY_END)
    if capability == "splits":
        return await provider.get_splits(case.symbol)
    if capability == "dividends":
        return await provider.get_dividends(case.symbol)
    if capability == "fundamentals":
        return await provider.get_fundamentals(case.symbol)
    assert case.fx_pair is not None, f"{case.name} declares {capability} but names no fx_pair"
    base, quote = case.fx_pair
    if capability == "fx_live":
        return await provider.get_rates(base, [quote])
    return await provider.get_historical(base, quote, FX_DAY)


def _bars(interval: Interval) -> BarSeries:
    step = 1 if interval == "1d" else 0
    bars = tuple(
        Bar(
            ts=datetime(2026, 1, 6 + i * step, 14, 30 + 5 * i * (1 - step), tzinfo=UTC),
            open=Decimal("12.10") + i,
            high=Decimal("12.50") + i,
            low=Decimal("12.00") + i,
            close=PRICE + i,
            volume=1000 * (i + 1),
        )
        for i in range(3)
    )
    return BarSeries(
        symbol="ZZZT",
        interval=interval,
        currency="USD",
        bars=bars,
        adjusted_through=date(2026, 1, 10),
        source="fake",
    )


def _build_fake(monkeypatch: pytest.MonkeyPatch) -> Provider:
    fake = FakeProvider()
    fake.set_quote("ZZZT", PRICE, currency="USD", prev_close=Decimal("12.00"))
    fake.set_quote("ZZZP.L", MINOR_PRICE, currency="GBp", prev_close=Decimal("73"))
    for symbol, currency, scale in (("ZZZT", "USD", 1), ("ZZZP.L", "GBP", 100)):
        fake.set_info(
            symbol,
            SymbolInfo(
                symbol=symbol,
                name="Made-up Company",
                kind="share",
                currency=currency,
                unit_scale=scale,
                exchange_code=None,
                base_asset=None,
                source="fake",
            ),
        )
    fake.set_history("ZZZT", _bars("1d"))
    fake.set_history("ZZZT", _bars(INTRADAY))
    fake.set_splits(
        "ZZZT", [Split(ex_date=date(2025, 6, 2), ratio_from=1, ratio_to=3, source="fake")]
    )
    fake.set_dividends(
        "ZZZT",
        [
            Dividend(
                ex_date=date(2025, 9, 15), amount=Decimal("0.24"), currency="USD", source="fake"
            )
        ],
    )
    fake.set_fundamentals("ZZZT", market_cap=MARKET_CAP, currency="USD", trailing_pe=TRAILING_PE)
    fake.set_fundamentals("ZZZP.L", market_cap=MINOR_MARKET_CAP, currency="GBP", trailing_pe=None)
    fake.set_search(
        "ZZZT",
        [
            SearchHit(
                symbol="ZZZT",
                name="Made-up Company",
                kind="share",
                exchange_code=None,
                exchange_name=None,
                source="fake",
            )
        ],
    )
    fake.set_rate("GBP", "JPY", Decimal("191.42"))
    fake.set_historical_rate("GBP", "JPY", FX_DAY, Decimal("190.10"), rate_date=date(2026, 1, 8))
    return fake


def _refuse_fake(provider: Provider) -> None:
    assert isinstance(provider, FakeProvider)
    provider.fail_all(RateLimited("fake"))


def _break_fake(provider: Provider) -> None:
    assert isinstance(provider, FakeProvider)
    provider.fail_all(ProviderUnavailable("fake"))


# The Yahoo provider's clock. It serves intraday history only for its last weeks, so
# the clock stands just after the days whose history the rules ask for.
_YAHOO_NOW = HISTORY_END + timedelta(days=1)
# When its made-up prices were traded: seconds since 1970, as Yahoo writes a time.
_YAHOO_TRADED = int((_YAHOO_NOW - timedelta(days=2)).timestamp())


class _Clock:
    def now(self) -> datetime:
        return _YAHOO_NOW


# The stubs each Yahoo provider built here reads from, for ``refuse`` and ``break_``.
_yahoo_stubs: weakref.WeakKeyDictionary[Provider, tuple[StubYahoo, Stub, StubSearch]] = (
    weakref.WeakKeyDictionary()
)


def _build_yfinance(monkeypatch: pytest.MonkeyPatch) -> Provider:
    yahoo, ticker, search = StubYahoo(), Stub(), StubSearch()
    yahoo.install(monkeypatch)
    ticker.install(monkeypatch)
    search.install(monkeypatch)
    yahoo.add(
        "ZZZT",
        regularMarketPrice=float(PRICE),
        regularMarketPreviousClose=12.0,
        regularMarketTime=_YAHOO_TRADED,
        currency="USD",
        marketState="REGULAR",
        longName="Made-up Company",
        quoteType="EQUITY",
        exchange="NMS",
        marketCap=int(MARKET_CAP),
        trailingPE=float(TRAILING_PE),
    )
    yahoo.add(
        "ZZZP.L",
        regularMarketPrice=float(MINOR_PRICE),
        regularMarketPreviousClose=73.0,
        regularMarketTime=_YAHOO_TRADED,
        currency="GBp",
        marketState="POST",
        postMarketPrice=74.6,
        postMarketTime=_YAHOO_TRADED + 3600,
        longName="Made-up Company",
        quoteType="EQUITY",
        exchange="LSE",
        marketCap=int(MINOR_MARKET_CAP),
    )
    # What ``Ticker.info`` would say. It is read only when the batched call is broken,
    # which no rule here makes it: a description read from it during a refusal or an
    # outage would come back as an answer and fail the rule.
    ticker.add_info(
        "ZZZT", longName="Made-up Company", quoteType="EQUITY", currency="USD", exchange="NMS"
    )
    ticker.add_info(
        "ZZZP.L", longName="Made-up Company", quoteType="EQUITY", currency="GBp", exchange="LSE"
    )
    search.answer(
        "ZZZT",
        [
            {
                "symbol": "ZZZT",
                "longname": "Made-up Company",
                "shortname": "MADE-UP CO",
                "quoteType": "EQUITY",
                "exchange": "NMS",
                "exchDisp": "NASDAQ",
            },
            {
                "symbol": "ZZZT.L",
                "shortname": "MADE-UP CO",
                "quoteType": "EQUITY",
                "exchange": "LSE",
                "exchDisp": "London",
            },
        ],
    )
    ticker.add_history(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        rows=[
            (f"2026-01-0{6 + i}", 12.1 + i, 12.5 + i, 12.0 + i, float(PRICE) + i, 1000 * (i + 1))
            for i in range(3)
        ],
    )
    ticker.add_history(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        interval=INTRADAY,
        rows=[
            (f"2026-01-06 09:{30 + 5 * i}", 12.1 + i, 12.5 + i, 12.0 + i, float(PRICE) + i, 1000)
            for i in range(3)
        ],
    )
    ticker.add_actions(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        dividends=[("2025-09-15", 0.24)],
        splits=[("2025-06-02", 3.0)],
    )
    # A currency pair is a symbol like any other: its quote is the rate now, and the
    # close of its daily bar the rate of a day.
    yahoo.add(
        "GBPJPY=X",
        regularMarketPrice=191.42,
        regularMarketTime=_YAHOO_TRADED,
        currency="JPY",
        quoteType="CURRENCY",
        exchange="CCY",
    )
    ticker.add_history(
        "GBPJPY=X",
        currency="JPY",
        price_hint=3,
        rows=[(f"2026-01-0{8 + i}", 190.0, 191.0, 189.0, 190.1 + i, 0) for i in range(2)],
    )
    provider = YFinanceProvider(_Clock(), batch_size=50)
    _yahoo_stubs[provider] = (yahoo, ticker, search)
    return provider


def _refuse_yfinance(provider: Provider) -> None:
    yahoo, ticker, search = _yahoo_stubs[provider]
    yahoo.error = YFRateLimitError()
    search.error = YFRateLimitError()
    # History and actions are downloads of their own, and yfinance passes a refusal on.
    for symbol in ("ZZZT", "GBPJPY=X"):
        ticker.fail(symbol, YFRateLimitError())


def _break_yfinance(provider: Provider) -> None:
    # The batched call cannot connect, and nor can a search. The chart's prices and
    # ``Ticker.info`` are left answering: an outage must not be met by asking again symbol
    # by symbol, and a provider that did so would come back with answers here.
    yahoo, ticker, search = _yahoo_stubs[provider]
    yahoo.error = ConnectionError("no route to the made-up host")
    search.error = ConnectionError("no route to the made-up host")
    for symbol in ("ZZZT", "ZZZP.L"):
        ticker.add(symbol, last_price=1.0, currency="USD", market_time=chart_time(_YAHOO_TRADED))
        # Its history and actions do not arrive either. yfinance hides that, handing back
        # what it does for a symbol Yahoo does not know, so the provider has to find out.
        ticker.lose_chart(symbol)
    ticker.lose_chart("GBPJPY=X")


# The clock of the providers that speak HTTP: the day after the one the rules ask a rate for.
class _FxClock:
    def now(self) -> datetime:
        return datetime(FX_DAY.year, FX_DAY.month, FX_DAY.day, 12, tzinfo=UTC) + timedelta(days=1)


# The made-up service each of them built here asks, for ``refuse`` and ``break_``.
_services: weakref.WeakKeyDictionary[Provider, Served] = weakref.WeakKeyDictionary()


def _build_frankfurter(monkeypatch: pytest.MonkeyPatch) -> Provider:
    served = Served()
    # Asked for a day, it answers with the nearest earlier day it has a rate for.
    served.answer(
        "api.frankfurter.dev/v2/rates",
        '[{"date":"2026-01-10","base":"GBP","quote":"JPY","rate":191.42}]',
    )
    served.answer("date=", '[{"date":"2026-01-08","base":"GBP","quote":"JPY","rate":190.1}]')
    provider = FrankfurterProvider(served.client("frankfurter"), _FxClock())
    _services[provider] = served
    return provider


def _build_fawazahmed0(monkeypatch: pytest.MonkeyPatch) -> Provider:
    served = Served()
    served.answer("@latest/", '{"date":"2026-01-10","gbp":{"jpy":191.42,"usd":1.31}}')
    served.answer(f"@{FX_DAY.isoformat()}/", '{"date":"2026-01-09","gbp":{"jpy":190.1}}')
    provider = Fawazahmed0Provider(served.client("fawazahmed0"), _FxClock())
    _services[provider] = served
    return provider


def _build_open_er_api(monkeypatch: pytest.MonkeyPatch) -> Provider:
    served = Served()
    updated = int(datetime(2026, 1, 10, 0, 0, 1, tzinfo=UTC).timestamp())
    served.answer(
        "open.er-api.com/v6/latest/GBP",
        f'{{"result":"success","base_code":"GBP","time_last_update_unix":{updated},'
        '"rates":{"GBP":1,"JPY":191.42}}',
    )
    provider = OpenErApiProvider(served.client("open_er_api"), _FxClock())
    _services[provider] = served
    return provider


def _build_finnhub(monkeypatch: pytest.MonkeyPatch) -> Provider:
    served = Served()
    traded = int((_FxClock().now() - timedelta(days=1)).timestamp())
    # Midnight in New York on the three days after the first the rules ask history for.
    days = [int((HISTORY_START + timedelta(days=1 + i, hours=5)).timestamp()) for i in range(3)]
    served.answer(
        "/stock/symbol",
        '[{"currency":"USD","description":"MADE-UP COMPANY","displaySymbol":"ZZZT",'
        '"mic":"XMAD","symbol":"ZZZT","type":"Common Stock"}]',
    )
    served.answer("/quote", f'{{"c":12.34,"h":12.5,"l":12.0,"o":12.1,"pc":12.0,"t":{traded}}}')
    served.answer(
        "/search",
        '{"count":1,"result":[{"description":"MADE-UP COMPANY","displaySymbol":"ZZZT",'
        '"symbol":"ZZZT","type":"Common Stock"}]}',
    )
    served.answer(
        "/stock/split", '[{"symbol":"ZZZT","date":"2025-06-02","fromFactor":1,"toFactor":3}]'
    )
    served.answer(
        "/stock/candle",
        f'{{"s":"ok","t":{days},"o":[12.1,13.1,14.1],"h":[12.5,13.5,14.5],'
        '"l":[12.0,13.0,14.0],"c":[12.34,13.34,14.34],"v":[1000,2000,3000]}',
    )
    provider = FinnhubProvider(served.client("finnhub"), _FxClock(), load_exchange_table())
    _services[provider] = served
    return provider


def _build_coingecko(monkeypatch: pytest.MonkeyPatch) -> Provider:
    served = Served()
    updated = int((_FxClock().now() - timedelta(minutes=5)).timestamp())
    served.answer("/simple/price", f'{{"madeupcoin":{{"usd":12.34,"last_updated_at":{updated}}}}}')
    served.answer("/coins/madeupcoin", '{"id":"madeupcoin","symbol":"muc","name":"Made-up Coin"}')
    served.answer(
        "/search",
        '{"coins":[{"id":"madeupcoin","name":"Made-up Coin","api_symbol":"madeupcoin",'
        '"symbol":"MUC","market_cap_rank":7}],"exchanges":[],"icos":[],"categories":[],"nfts":[]}',
    )
    provider = CoinGeckoProvider(served.client("coingecko"), _FxClock())
    _services[provider] = served
    return provider


def _refuse_http(provider: Provider) -> None:
    _services[provider].refuse()


def _break_http(provider: Provider) -> None:
    _services[provider].error = httpx.ConnectError("no route to the made-up host")


# Each provider task appends its case.
CASES: list[ContractCase] = [
    ContractCase(
        name="fake",
        build=_build_fake,
        capabilities=frozenset(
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
        ),
        symbol="ZZZT",
        minor_symbol="ZZZP.L",
        unknown_symbol="NOPE",
        fx_pair=("GBP", "JPY"),
        refuse=_refuse_fake,
        break_=_break_fake,
    ),
    ContractCase(
        name="yfinance",
        build=_build_yfinance,
        capabilities=frozenset(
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
        ),
        symbol="ZZZT",
        minor_symbol="ZZZP.L",
        unknown_symbol="NOPE",
        fx_pair=("GBP", "JPY"),
        refuse=_refuse_yfinance,
        break_=_break_yfinance,
    ),
    *(
        ContractCase(
            name=name,
            build=build,
            capabilities=capabilities,
            # Unused: these provide exchange rates only.
            symbol="ZZZT",
            minor_symbol=None,
            unknown_symbol="NOPE",
            fx_pair=("GBP", "JPY"),
            refuse=_refuse_http,
            break_=_break_http,
        )
        for name, build, capabilities in (
            ("frankfurter", _build_frankfurter, frozenset({"fx_live", "fx_historical"})),
            ("fawazahmed0", _build_fawazahmed0, frozenset({"fx_live", "fx_historical"})),
            ("open_er_api", _build_open_er_api, frozenset({"fx_live"})),
        )
    ),
    ContractCase(
        name="finnhub",
        build=_build_finnhub,
        capabilities=finnhub_provider.SPEC.capabilities,
        symbol="ZZZT",
        # It refuses every market that quotes in a minor unit.
        minor_symbol=None,
        unknown_symbol="NOPE",
        fx_pair=None,
        refuse=_refuse_http,
        break_=_break_http,
    ),
    ContractCase(
        name="coingecko",
        build=_build_coingecko,
        capabilities=coingecko_provider.SPEC.capabilities,
        symbol="madeupcoin:usd",
        minor_symbol=None,
        unknown_symbol="nosuchcoin:usd",
        fx_pair=None,
        refuse=_refuse_http,
        break_=_break_http,
    ),
]
