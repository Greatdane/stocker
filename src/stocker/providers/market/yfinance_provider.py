"""Quotes, symbol descriptions, search, price history, splits, dividends, exchange
rates, and market value and price to earnings from Yahoo, through the yfinance library.

An exchange rate is the price of a currency pair, which Yahoo lists as a symbol
like any other: ``stocker.providers.fx.yfinance_fx`` reads it through the quotes
and the history here.
"""

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING, ClassVar

from stocker.clock import Clock
from stocker.providers.fx.yfinance_fx import YFinanceFx
from stocker.providers.market import MAX_AHEAD_OF_CLOCK
from stocker.providers.market.yahoo_history import (
    ACTIONS_KEPT,
    INTRADAY_REACH,
    YahooHistory,
    _Actions,
)
from stocker.providers.market.yahoo_lookup import KINDS, YahooLookup
from stocker.providers.market.yahoo_quotes import (
    _RANGE_YFINANCE_ASKS_FOR_ITSELF,
    EXTENDED_FIELDS,
    MARKET_STATES,
    MAX_IN_FLIGHT,
    YahooQuotes,
)
from stocker.providers.market.yahoo_session import (
    _FX_MARK,
    BATCH_PROBE_INTERVAL,
    CLIENT_ERRORS_BEFORE_FALLBACK,
)
from stocker.providers.ratelimit import Limits, Throttle
from stocker.providers.registry import ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import (
        DividendsProvider,
        FundamentalsProvider,
        FxHistoricalProvider,
        FxLiveProvider,
        HistoryProvider,
        MarketDataProvider,
        SearchProvider,
        SplitsProvider,
    )

# What this module hands on from the modules the provider is written in. The two "warned
# once" flags are not among them: each is one name, in ``yahoo_session``.
__all__ = [
    "ACTIONS_KEPT",
    "BATCH_PROBE_INTERVAL",
    "CLIENT_ERRORS_BEFORE_FALLBACK",
    "EXTENDED_FIELDS",
    "INTRADAY_REACH",
    "KINDS",
    "MARKET_STATES",
    "MAX_AHEAD_OF_CLOCK",
    "MAX_IN_FLIGHT",
    "SPEC",
    "_RANGE_YFINANCE_ASKS_FOR_ITSELF",
    "YFinanceProvider",
]


class YFinanceProvider(YahooQuotes, YahooHistory, YahooLookup, YFinanceFx):
    id: ClassVar[str] = "yfinance"
    display_name: ClassVar[str] = "Yahoo"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, clock: Clock, throttle: Throttle | None = None, *, batch_size: int) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be at least 1, not {batch_size}")
        self._clock = clock
        # Awaited once before each request for quotes.
        self._throttle = throttle
        self._batch_size = batch_size
        # Client errors (HTTP 4xx, other than 429) from the batched call since it last worked.
        self._client_errors = 0
        # Set once those were too many: when the batched call may next be tried.
        self._probe_batch_at: datetime | None = None
        # How many symbols the chart path has asked Yahoo about: where its next pass starts.
        self._chart_asked = 0
        # The splits and dividends last downloaded for a symbol, and when.
        self._actions: dict[str, tuple[datetime, _Actions]] = {}
        # Held while those of a symbol are downloaded, so that two who ask share one download.
        self._actions_locks: dict[str, asyncio.Lock] = {}

    def _fx_symbol(self, base: str, quote: str) -> str:
        """How Yahoo writes the pair that prices one ``base`` in ``quote``."""
        return f"{base}{quote}{_FX_MARK}"


SPEC = ProviderSpec(
    id=YFinanceProvider.id,
    display_name=YFinanceProvider.display_name,
    requires_api_key=YFinanceProvider.requires_api_key,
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
    factory=lambda context: YFinanceProvider(
        context.clock, context.throttle, batch_size=context.settings.quote_batch_size
    ),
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
    _provider: MarketDataProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _search: SearchProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _history: HistoryProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _splits: SplitsProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _dividends: DividendsProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _fundamentals: FundamentalsProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _fx_live: FxLiveProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _fx_historical: FxHistoricalProvider = YFinanceProvider(SystemClock(), batch_size=1)
