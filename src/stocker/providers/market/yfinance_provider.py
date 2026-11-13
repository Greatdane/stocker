"""Quotes and symbol descriptions from Yahoo, through the yfinance library.

yfinance is imported only when a request is made: it is slow to load, and
nothing that merely imports this module should pay for it.
"""

import asyncio
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.minor_units import to_major
from stocker.domain.types import InstrumentKind, Quote, QuoteBatch, QuoteRequest, SymbolInfo

if TYPE_CHECKING:
    from stocker.providers.base import MarketDataProvider

# How many symbols may be asked of Yahoo at the same time.
MAX_IN_FLIGHT = 4

# Yahoo's ``quoteType`` -> our kind. A type that is not listed is not supported.
KINDS: dict[str, InstrumentKind] = {
    "EQUITY": "share",
    "ETF": "etf",
    "MUTUALFUND": "fund",
    "CRYPTOCURRENCY": "crypto",
    "INDEX": "index",
    "CURRENCY": "fx",
}


def _positive_decimal(value: object) -> Decimal | None:
    """Convert a number from yfinance, or return None if it is not a usable price."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _fetch_quote_fields(symbol: str) -> tuple[object, object, object]:
    """Read (last price, previous close, currency) from Yahoo. Blocking."""
    import yfinance

    fast_info = yfinance.Ticker(symbol).fast_info
    return fast_info.last_price, fast_info.previous_close, fast_info.currency


def _fetch_info(symbol: str) -> Mapping[str, Any]:
    """Read Yahoo's description of ``symbol``. Blocking."""
    import yfinance

    info: Mapping[str, Any] = yfinance.Ticker(symbol).info
    return info


def _classify(symbol: str, error: Exception) -> ProviderError:
    """Turn whatever yfinance raised for ``symbol`` into one of our errors."""
    from yfinance.exceptions import YFRateLimitError

    if isinstance(error, ProviderError):
        return error
    if isinstance(error, YFRateLimitError):
        return RateLimited(symbol)
    # yfinance answers an unknown symbol with a KeyError for the missing data,
    # or a ValueError when it mistakes the symbol for an ISIN.
    if isinstance(error, LookupError | ValueError):
        return SymbolNotSupported(symbol)
    # Connection failures and timeouts are OSErrors, both the built-in ones and
    # those of yfinance's HTTP client. Anything else means Yahoo did not answer
    # in a way yfinance could read.
    return ProviderUnavailable(symbol)


class YFinanceProvider:
    id: ClassVar[str] = "yfinance"
    display_name: ClassVar[str] = "Yahoo"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, clock: Clock) -> None:
        self._clock = clock

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        # yfinance is synchronous, so each symbol is fetched on a worker thread.
        in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)

        async def fetch(request: QuoteRequest) -> Quote | ProviderError:
            async with in_flight:
                try:
                    return await self._quote(request)
                except Exception as error:
                    return _classify(request.symbol, error)

        results = await asyncio.gather(*(fetch(request) for request in requests))
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request, result in zip(requests, results, strict=True):
            if isinstance(result, Quote):
                quotes[request.instrument_id] = result
            else:
                failures[request.instrument_id] = result
        return QuoteBatch(quotes=quotes, failures=failures)

    async def _quote(self, request: QuoteRequest) -> Quote:
        last_price, previous_close, quoted_currency = await asyncio.to_thread(
            _fetch_quote_fields, request.symbol
        )
        price = _positive_decimal(last_price)
        quoted_currency = _text(quoted_currency)
        if price is None or quoted_currency is None:
            raise SymbolNotSupported(request.symbol)
        currency, major_price, scale = to_major(quoted_currency, price)
        prev_close = _positive_decimal(previous_close)
        return Quote(
            instrument_id=request.instrument_id,
            price=major_price,
            currency=currency,
            prev_close=None if prev_close is None else prev_close / scale,
            # Yahoo's fast_info carries no timestamp of its own.
            as_of=self._clock.now(),
            market_state=None,
            source=self.id,
        )

    async def describe(self, symbol: str) -> SymbolInfo:
        try:
            info = await asyncio.to_thread(_fetch_info, symbol)
        except Exception as error:
            raise _classify(symbol, error) from error
        kind = KINDS.get(info.get("quoteType") or "")
        quoted_currency = _text(info.get("currency"))
        if kind is None or quoted_currency is None:
            raise SymbolNotSupported(symbol)
        currency, _, scale = to_major(quoted_currency, Decimal(1))
        return SymbolInfo(
            symbol=symbol,
            name=_text(info.get("shortName")) or _text(info.get("longName")) or symbol,
            kind=kind,
            currency=currency,
            unit_scale=scale,
            exchange_code=_text(info.get("exchange")),
            base_asset=_text(info.get("fromCurrency")) if kind == "crypto" else None,
        )


if TYPE_CHECKING:
    from stocker.clock import SystemClock

    # Type-checked proof that the provider fulfils the contract.
    _provider: MarketDataProvider = YFinanceProvider(SystemClock())
