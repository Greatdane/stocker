"""Quotes and symbol descriptions from Yahoo, through the yfinance library.

yfinance is imported only when a request is made: it is slow to load, and
nothing that merely imports this module should pay for it.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, ClassVar

from babel import numbers

from stocker.clock import Clock
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.minor_units import is_currency, to_major
from stocker.domain.types import InstrumentKind, Quote, QuoteBatch, QuoteRequest, SymbolInfo
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderSpec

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


# What a float32 can hold. Yahoo's chart prices are float32 widened to double.
_FLOAT32_DIGITS = Context(prec=7)
# Room to round any price Yahoo could send to any number of places it could hint at.
_ROUNDING = Context(prec=60)
_MAX_PRICE_HINT = 18


def _currency_code(value: object) -> str | None:
    """``value`` if it is a currency code Stocker can price in, else None."""
    code = _text(value)
    if code is None or not is_currency(code):
        return None
    return code


def _plain(number: Decimal) -> Decimal:
    """``number``, which is finite, without trailing zeros after the point or E notation."""
    stripped = number.normalize(_ROUNDING)
    if int(stripped.as_tuple().exponent) > 0:
        return stripped.quantize(Decimal(1), context=_ROUNDING)
    return stripped


def _without_float_noise(price: Decimal, price_hint: object, major_currency: str) -> Decimal | None:
    """Round a price that came as a float32 widened to double (74.19999694824219) to what it says.

    ``price`` is in the quoted unit. It is rounded to the number of decimal
    places Yahoo's ``priceHint`` gives, and never to fewer than the standard
    places of ``major_currency``: for a price in pence that leaves two places
    of pence, four of pounds. Without a usable hint, or with one so coarse it
    would round the price to nothing, seven significant digits are kept,
    which is all a float32 holds.
    """
    try:
        if (
            isinstance(price_hint, int)
            and not isinstance(price_hint, bool)
            and 0 <= price_hint <= _MAX_PRICE_HINT
        ):
            places = max(price_hint, numbers.get_currency_precision(major_currency))
            rounded = price.quantize(Decimal(1).scaleb(-places), context=_ROUNDING)
            if rounded > 0:
                return _plain(rounded)
        return _plain(_FLOAT32_DIGITS.plus(price))
    except InvalidOperation:
        return None


@dataclass(frozen=True)
class _QuoteFields:
    """What Yahoo said about a symbol, as it came."""

    # The last close of the price history: a float32 widened to double.
    last_price: object
    # ``regularMarketPrice`` from the chart metadata: the price as Yahoo states it.
    market_price: object
    # ``priceHint``: how many decimal places Yahoo shows the price with.
    price_hint: object
    currency: object


def _fetch_quote_fields(symbol: str) -> _QuoteFields:
    """Read the latest price of ``symbol`` and its currency from Yahoo. Blocking.

    One download: reading ``last_price`` fetches the price history and raises
    if Yahoo refuses or does not know the symbol, and the metadata then read
    is what came with that same answer. The previous close is not read: it
    costs a second download and nothing uses it yet.
    """
    import yfinance

    ticker = yfinance.Ticker(symbol)
    last_price = ticker.fast_info.last_price
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    return _QuoteFields(
        last_price=last_price,
        market_price=metadata.get("regularMarketPrice"),
        price_hint=metadata.get("priceHint"),
        currency=metadata.get("currency"),
    )


def _fetch_info(symbol: str) -> Mapping[str, Any]:
    """Read Yahoo's description of ``symbol``. Blocking."""
    import yfinance

    info: Mapping[str, Any] = yfinance.Ticker(symbol).info
    return info


# How Yahoo marks a currency pair: GBPJPY=X, or JPY=X for a pair that starts with the dollar.
_FX_MARK = "=X"
_FX_UNNAMED_BASE = "USD"
_CURRENCY_LENGTH = 3


def _fx_base(symbol: str) -> str | None:
    """The currency a Yahoo currency-pair symbol prices, or None if it is not written as one."""
    if not symbol.endswith(_FX_MARK):
        return None
    pair = symbol.removesuffix(_FX_MARK)
    if len(pair) == _CURRENCY_LENGTH:
        return _FX_UNNAMED_BASE
    if len(pair) != 2 * _CURRENCY_LENGTH:
        return None
    return _currency_code(pair[:_CURRENCY_LENGTH])


def _base_asset(kind: InstrumentKind, symbol: str, info: Mapping[str, Any]) -> str | None:
    if kind == "crypto":
        return _text(info.get("fromCurrency"))
    if kind == "fx":
        return _fx_base(symbol)
    return None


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
        fields = await asyncio.to_thread(_fetch_quote_fields, request.symbol)
        quoted_currency = _currency_code(fields.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(request.symbol)
        currency, _one, scale = to_major(quoted_currency, Decimal(1))
        # The price as Yahoo states it, when it does; else the chart's, with its noise removed.
        price = _positive_decimal(fields.market_price)
        if price is None:
            chart_price = _positive_decimal(fields.last_price)
            if chart_price is not None:
                price = _without_float_noise(chart_price, fields.price_hint, currency)
        if price is None:
            raise SymbolNotSupported(request.symbol)
        return Quote(
            instrument_id=request.instrument_id,
            price=price / scale,
            currency=currency,
            # Not fetched yet: see ``_fetch_quote_fields``.
            prev_close=None,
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
        quoted_currency = _currency_code(info.get("currency"))
        if kind is None or quoted_currency is None:
            raise SymbolNotSupported(symbol)
        currency, _, scale = to_major(quoted_currency, Decimal(1))
        return SymbolInfo(
            symbol=symbol,
            # The long name is the company's; the short one is cut off and often in capitals.
            name=_text(info.get("longName")) or _text(info.get("shortName")) or symbol,
            kind=kind,
            currency=currency,
            unit_scale=scale,
            exchange_code=_text(info.get("exchange")),
            base_asset=_base_asset(kind, symbol, info),
            source=self.id,
        )


SPEC = ProviderSpec(
    id=YFinanceProvider.id,
    display_name=YFinanceProvider.display_name,
    requires_api_key=YFinanceProvider.requires_api_key,
    capabilities=frozenset({"quote", "describe"}),
    factory=lambda context: YFinanceProvider(context.clock),
    # Yahoo publishes no limit. These are kept low on purpose: the access is unofficial.
    limits=Limits(per_minute=30, burst=10),
    terms_url="https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html",
    pseudo_formats={
        "INDEX": "^{ticker}",
        "FX": "{ticker}=X",
        "CRYPTO": "{ticker}",
        "FUND": "{ticker}",
    },
)

if TYPE_CHECKING:
    from stocker.clock import SystemClock

    # Type-checked proof that the provider fulfils the contract.
    _provider: MarketDataProvider = YFinanceProvider(SystemClock())
