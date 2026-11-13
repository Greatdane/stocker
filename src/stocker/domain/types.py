"""The values that pass between providers and the rest of the application."""

from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from stocker.domain.errors import ProviderError

# The one definition of this vocabulary: the database constrains its column to the same values.
InstrumentKind = Literal["share", "etf", "fund", "crypto", "index", "fx"]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Quote(_Frozen):
    instrument_id: int
    # In the major unit of ``currency`` (pounds, never pence).
    price: Decimal
    currency: str
    prev_close: Decimal | None
    as_of: AwareDatetime
    market_state: str | None
    # The ``id`` of the provider the quote came from.
    source: str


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
