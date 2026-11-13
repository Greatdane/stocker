from datetime import UTC, datetime
from decimal import Decimal
from typing import get_args

import pytest
from pydantic import ValidationError

from stocker.db import models
from stocker.domain.types import InstrumentKind, Quote, QuoteBatch, QuoteRequest, SymbolInfo
from stocker.providers.base import SymbolNotSupported

AS_OF = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


def _quote(**overrides: object) -> Quote:
    fields: dict[str, object] = {
        "instrument_id": 1,
        "price": Decimal("10"),
        "currency": "USD",
        "prev_close": None,
        "as_of": AS_OF,
        "market_state": None,
        "source": "fake",
    }
    return Quote.model_validate(fields | overrides)


def test_models_are_frozen() -> None:
    quote = _quote()
    with pytest.raises(ValidationError):
        quote.price = Decimal("11")  # type: ignore[misc]
    request = QuoteRequest(instrument_id=1, symbol="AAA")
    with pytest.raises(ValidationError):
        request.symbol = "BBB"  # type: ignore[misc]


def test_quote_refuses_a_time_without_a_timezone() -> None:
    with pytest.raises(ValidationError):
        _quote(as_of=datetime(2026, 1, 2, 15, 0))


def test_quote_batch_carries_errors_as_values() -> None:
    error = SymbolNotSupported("BBB")
    batch = QuoteBatch(quotes={1: _quote()}, failures={2: error})
    assert batch.failures[2] is error


def test_symbol_info_refuses_an_unknown_kind() -> None:
    with pytest.raises(ValidationError):
        SymbolInfo.model_validate(
            {
                "symbol": "AAA",
                "name": "Example",
                "kind": "bond",
                "currency": "USD",
                "unit_scale": 1,
                "exchange_code": None,
                "base_asset": None,
            }
        )


def test_instrument_kind_is_the_database_vocabulary() -> None:
    assert models.InstrumentKind is InstrumentKind
    assert get_args(InstrumentKind) == ("share", "etf", "fund", "crypto", "index", "fx")
