from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import get_args

import pytest
from pydantic import ValidationError

from stocker.db import models
from stocker.domain.errors import CapabilityNotSupported, ProviderError, RateLimited
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    ExtendedSession,
    Fundamentals,
    FxRate,
    InstrumentKind,
    Interval,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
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


def test_quote_extended_fields_default_to_none() -> None:
    q = Quote(
        instrument_id=1,
        price=Decimal("10"),
        currency="USD",
        prev_close=None,
        as_of=datetime(2026, 1, 2, 15, 0, tzinfo=UTC),
        market_state=None,
        source="fake",
    )
    assert (q.extended_price, q.extended_as_of, q.extended_session) == (None, None, None)


def test_quote_market_state_is_a_fixed_vocabulary() -> None:
    for state in ("pre", "regular", "post", "closed", None):
        assert _quote(market_state=state).market_state == state
    with pytest.raises(ValidationError):
        _quote(market_state="REGULAR")


def test_quote_extended_session_is_pre_or_post() -> None:
    quote = _quote(extended_price=Decimal("10.5"), extended_as_of=AS_OF, extended_session="post")
    assert (quote.extended_price, quote.extended_session) == (Decimal("10.5"), "post")
    with pytest.raises(ValidationError):
        _quote(extended_session="regular")
    with pytest.raises(ValidationError):
        _quote(extended_as_of=datetime(2026, 1, 2, 15, 0))


def test_symbol_info_source_defaults_to_none() -> None:
    info = SymbolInfo(
        symbol="AAA",
        name="Example",
        kind="share",
        currency="USD",
        unit_scale=1,
        exchange_code=None,
        base_asset=None,
    )
    assert info.source is None


def test_split_reads_as_new_for_old() -> None:
    s = Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source="fake")
    assert (s.ratio_from, s.ratio_to) == (1, 3)


def test_rate_limited_carries_retry_after() -> None:
    assert RateLimited("x", retry_after=timedelta(minutes=20)).retry_after == timedelta(minutes=20)
    assert RateLimited("x").retry_after is None
    assert str(RateLimited("x", retry_after=timedelta(minutes=20))) == "x"


def test_capability_not_supported_is_a_provider_error() -> None:
    assert issubclass(CapabilityNotSupported, ProviderError)


def test_the_new_values_are_frozen_and_keep_their_decimals() -> None:
    bar = Bar(
        ts=AS_OF,
        open=Decimal("1.0"),
        high=Decimal("1.2"),
        low=Decimal("0.9"),
        close=Decimal("1.1"),
        volume=None,
    )
    series = BarSeries(
        symbol="AAA",
        interval="1d",
        currency="USD",
        bars=(bar,),
        adjusted_through=date(2026, 1, 2),
        source="fake",
    )
    assert series.bars[0].close == Decimal("1.1")
    with pytest.raises(ValidationError):
        series.symbol = "BBB"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        BarSeries.model_validate(series.model_dump() | {"interval": "1h"})
    with pytest.raises(ValidationError):
        Bar.model_validate(bar.model_dump() | {"ts": datetime(2026, 1, 2)})
    dividend = Dividend(
        ex_date=date(2026, 6, 5), amount=Decimal("0.24"), currency="USD", source="fake"
    )
    assert dividend.amount == Decimal("0.24")
    rate = FxRate(
        base="GBP",
        quote="JPY",
        rate=Decimal("191.42"),
        rate_date=date(2026, 1, 2),
        live=True,
        source="fake",
        fetched_at=AS_OF,
    )
    assert rate.rate == Decimal("191.42")
    hit = SearchHit(
        symbol="AAA",
        name="Example",
        kind="share",
        exchange_code=None,
        exchange_name=None,
        source="fake",
    )
    assert hit.kind == "share"


def test_the_vocabularies_are_as_the_plan_fixed_them() -> None:
    assert get_args(Capability) == (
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
    )
    assert get_args(Interval) == ("1d", "30m", "5m")
    assert get_args(ExtendedSession) == ("pre", "post")


def test_fundamentals_are_frozen_decimal_and_carry_their_source_and_time() -> None:
    figures = Fundamentals(
        market_cap=Decimal("38190000000"),
        market_cap_currency="EUR",
        trailing_pe=Decimal("32.31"),
        as_of=AS_OF,
        source="fake",
    )
    assert (figures.market_cap, figures.trailing_pe) == (Decimal("38190000000"), Decimal("32.31"))
    with pytest.raises(ValidationError):
        figures.source = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        Fundamentals.model_validate(figures.model_dump() | {"as_of": datetime(2026, 1, 2)})


def test_fundamentals_with_nothing_in_them_are_still_an_answer() -> None:
    nothing = Fundamentals(
        market_cap=None, market_cap_currency=None, trailing_pe=None, as_of=AS_OF, source="fake"
    )
    assert (nothing.market_cap, nothing.market_cap_currency, nothing.trailing_pe) == (
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("market_cap", "currency"), [(Decimal("20000000000"), None), (None, "GBP")]
)
def test_a_market_value_and_its_currency_come_together_or_not_at_all(
    market_cap: Decimal | None, currency: str | None
) -> None:
    with pytest.raises(ValidationError):
        Fundamentals(
            market_cap=market_cap,
            market_cap_currency=currency,
            trailing_pe=None,
            as_of=AS_OF,
            source="fake",
        )
