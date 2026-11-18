"""The values that pass between providers and the rest of the application."""

from datetime import date
from decimal import Decimal
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator

from stocker.domain.errors import ProviderError

# The one definition of this vocabulary: the database constrains its column to the same values.
InstrumentKind = Literal["share", "etf", "fund", "crypto", "index", "fx"]

# What a provider may be able to do. ``stocker.providers.base.METHOD_FOR`` names the method
# behind each one.
Capability = Literal[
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
]
# How long one bar of price history covers.
Interval = Literal["1d", "30m", "5m"]
# Where the market is in its day.
MarketState = Literal["pre", "regular", "post", "closed"]
# The trading outside regular hours that an extended price comes from.
ExtendedSession = Literal["pre", "post"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Quote(_Frozen):
    instrument_id: int
    # In the major unit of ``currency`` (pounds, never pence).
    price: Decimal
    currency: str
    prev_close: Decimal | None
    as_of: AwareDatetime
    market_state: MarketState | None
    # The ``id`` of the provider the quote came from.
    source: str
    # The latest price from trading before the open or after the close, when the provider
    # has one. In the major unit of ``currency``, like ``price``.
    extended_price: Decimal | None = None
    extended_as_of: AwareDatetime | None = None
    extended_session: ExtendedSession | None = None


class QuoteRequest(_Frozen):
    instrument_id: int
    # The provider's own name for the instrument.
    symbol: str


class QuoteBatch(_Frozen):
    """The answer to a batch of requests, keyed by instrument id.

    Each requested instrument appears in exactly one of the two mappings.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    quotes: dict[int, Quote]
    failures: dict[int, ProviderError]


class SymbolInfo(_Frozen):
    symbol: str
    name: str
    kind: InstrumentKind
    # ISO code of the major unit (GBP, never GBX).
    currency: str
    # How many of the provider's quoted units make one major unit: 100 for pence, else 1.
    unit_scale: int
    exchange_code: str | None
    # Crypto and fx only.
    base_asset: str | None
    # The ``id`` of the provider that described the symbol, when it says.
    source: str | None = None


class SearchHit(_Frozen):
    # The provider's own name for the instrument.
    symbol: str
    name: str
    kind: InstrumentKind
    exchange_code: str | None
    exchange_name: str | None
    source: str


class Bar(_Frozen):
    # For a daily bar, midnight UTC of the bar's own calendar date; otherwise its start.
    ts: AwareDatetime
    # Prices are in the major unit of the series' currency.
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int | None


class BarSeries(_Frozen):
    """Price history for one symbol: split-adjusted, not dividend-adjusted."""

    symbol: str
    interval: Interval
    currency: str
    # Ascending by ``ts``, each moment once. A missing bar is a gap, never a zero.
    bars: tuple[Bar, ...]
    # Every split with an ex-date up to this day is already worked into the bars.
    adjusted_through: date
    source: str


class Split(_Frozen):
    """``ratio_to`` new shares for every ``ratio_from`` old ones: 1 and 3 is a 3-for-1 split."""

    ex_date: date
    ratio_from: int
    ratio_to: int
    source: str


class Dividend(_Frozen):
    """What was paid for one share: as paid on the ex-date, not split-adjusted."""

    ex_date: date
    # Per share as shares were counted on ``ex_date``, in the major unit of ``currency``.
    # A split since does not change it.
    amount: Decimal
    currency: str
    source: str


class Fundamentals(_Frozen):
    """What a source says a company is worth and how its price stands to its earnings.

    An answer with nothing in it is still an answer: the source was asked and had none.
    """

    # In the major unit of ``market_cap_currency``. None when the source has none.
    market_cap: Decimal | None
    # An ISO code in its major unit (GBP, never GBX). None exactly when ``market_cap`` is.
    market_cap_currency: str | None
    # The price over the last twelve months' earnings for a share. None when the source
    # has none, as for a company with a loss.
    trailing_pe: Decimal | None
    # When the source answered.
    as_of: AwareDatetime
    source: str

    @model_validator(mode="after")
    def _a_market_value_has_its_currency(self) -> Self:
        if (self.market_cap is None) != (self.market_cap_currency is None):
            raise ValueError("a market value and its currency come together or not at all")
        return self


class FxRate(_Frozen):
    """One ``base`` buys ``rate`` of ``quote``."""

    base: str
    quote: str
    rate: Decimal
    # The day the rate is for, which a daily source may set earlier than the day asked.
    rate_date: date
    # False for a daily or historical rate, True for one that moves through the day.
    live: bool
    source: str
    fetched_at: AwareDatetime
