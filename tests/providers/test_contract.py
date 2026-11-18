"""Runs the shared contract (``contract.py``) against every provider's case."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from contract import (
    CASES,
    FX_DAY,
    HISTORY_END,
    HISTORY_START,
    INTRADAY,
    MAJOR_PRICE,
    MARKET_CAP,
    MINOR_MARKET_CAP,
    PRICE,
    SEARCH_LIMIT,
    TRAILING_PE,
    ContractCase,
    ask,
    floats_in,
    is_currency_code,
    is_positive_decimal,
)

from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import (
    BarSeries,
    Capability,
    FxRate,
    Interval,
    QuoteBatch,
    QuoteRequest,
)
from stocker.providers.base import METHOD_FOR


def _need(case: ContractCase, *capabilities: Capability) -> list[Capability]:
    """The declared ones among ``capabilities``; skips the test when there are none."""
    declared = [c for c in capabilities if c in case.capabilities]
    if not declared:
        pytest.skip(f"{case.name} does not declare {' or '.join(capabilities)}")
    return declared


def _is_aware(moment: datetime) -> bool:
    return moment.tzinfo is not None and moment.utcoffset() is not None


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
class TestContract:
    async def test_declared_capabilities_have_their_methods(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = case.build(monkeypatch)
        assert provider.id and provider.display_name
        assert isinstance(provider.requires_api_key, bool)
        assert case.capabilities
        for capability in case.capabilities:
            assert callable(getattr(provider, METHOD_FOR[capability], None)), capability

    async def test_quotes_are_decimal_major_unit_and_sourced(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _need(case, "quote")
        provider: Any = case.build(monkeypatch)
        requests = [QuoteRequest(instrument_id=1, symbol=case.symbol)]
        if case.minor_symbol is not None:
            requests.append(QuoteRequest(instrument_id=2, symbol=case.minor_symbol))
        batch = await provider.get_quotes(requests)
        assert batch.failures == {}
        assert set(batch.quotes) == {r.instrument_id for r in requests}

        quote = batch.quotes[1]
        assert quote.price == PRICE
        if case.minor_symbol is not None:
            minor = batch.quotes[2]
            assert (minor.price, minor.currency) == (MAJOR_PRICE, "GBP")
        for instrument_id, q in batch.quotes.items():
            assert q.instrument_id == instrument_id
            assert is_positive_decimal(q.price)
            assert q.prev_close is None or is_positive_decimal(q.prev_close)
            assert q.extended_price is None or is_positive_decimal(q.extended_price)
            assert is_currency_code(q.currency)
            assert q.source == provider.id
            assert _is_aware(q.as_of)
            assert q.extended_as_of is None or _is_aware(q.extended_as_of)

    async def test_unknown_symbol_does_not_lose_the_batch(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _need(
            case, "quote", "describe", "history_daily", "splits", "dividends", "fundamentals"
        )
        provider: Any = case.build(monkeypatch)
        if "quote" in declared:
            batch = await provider.get_quotes(
                [
                    QuoteRequest(instrument_id=1, symbol=case.unknown_symbol),
                    QuoteRequest(instrument_id=2, symbol=case.symbol),
                ]
            )
            assert isinstance(batch.failures.get(1), SymbolNotSupported)
            assert set(batch.failures) == {1}
            assert batch.quotes[2].price == PRICE
        if "describe" in declared:
            with pytest.raises(SymbolNotSupported):
                await provider.describe(case.unknown_symbol)
        if "history_daily" in declared:
            with pytest.raises(SymbolNotSupported):
                await provider.get_history(case.unknown_symbol, "1d", HISTORY_START, HISTORY_END)
        if "splits" in declared:
            with pytest.raises(SymbolNotSupported):
                await provider.get_splits(case.unknown_symbol)
        if "dividends" in declared:
            with pytest.raises(SymbolNotSupported):
                await provider.get_dividends(case.unknown_symbol)
        if "fundamentals" in declared:
            with pytest.raises(SymbolNotSupported):
                await provider.get_fundamentals(case.unknown_symbol)

    async def test_no_float_leaves_the_provider(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = case.build(monkeypatch)
        for capability in sorted(case.capabilities):
            answer = await ask(provider, capability, case)
            if isinstance(answer, QuoteBatch):
                answer = list(answer.quotes.values())
            assert floats_in(answer, capability) == []

    async def test_descriptions_and_search_hits_are_sourced(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _need(case, "describe", "search")
        provider: Any = case.build(monkeypatch)
        if "describe" in declared:
            symbols = [case.symbol] + ([case.minor_symbol] if case.minor_symbol else [])
            for symbol in symbols:
                info = await provider.describe(symbol)
                assert info.source == provider.id
                assert is_currency_code(info.currency)
                assert info.unit_scale >= 1
            if case.minor_symbol is not None:
                assert (info.currency, info.unit_scale) == ("GBP", 100)
        if "search" in declared:
            hits = await provider.search(case.symbol, limit=SEARCH_LIMIT)
            assert 1 <= len(hits) <= SEARCH_LIMIT
            for hit in hits:
                assert hit.symbol and hit.name
                assert hit.source == provider.id

    async def test_history_is_ordered_and_consistent(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _need(case, "history_daily", "history_intraday")
        provider: Any = case.build(monkeypatch)
        intervals: dict[Capability, Interval] = {
            "history_daily": "1d",
            "history_intraday": INTRADAY,
        }
        for capability in declared:
            interval = intervals[capability]
            series = await provider.get_history(case.symbol, interval, HISTORY_START, HISTORY_END)
            assert isinstance(series, BarSeries)
            assert (series.symbol, series.interval) == (case.symbol, interval)
            assert series.source == provider.id
            assert is_currency_code(series.currency)
            assert isinstance(series.adjusted_through, date)
            assert series.bars, f"{case.name} served no {interval} bars to check"
            stamps = [bar.ts for bar in series.bars]
            assert stamps == sorted(set(stamps)), "bars ascend, with no moment twice"
            for bar in series.bars:
                assert _is_aware(bar.ts)
                assert HISTORY_START <= bar.ts <= HISTORY_END
                for value in (bar.open, bar.high, bar.low, bar.close):
                    assert is_positive_decimal(value)
                assert bar.low <= min(bar.open, bar.close)
                assert max(bar.open, bar.close) <= bar.high
                assert bar.volume is None or (isinstance(bar.volume, int) and bar.volume >= 0)

    async def test_splits_and_dividends_are_well_formed(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _need(case, "splits", "dividends")
        provider: Any = case.build(monkeypatch)
        if "splits" in declared:
            splits = await provider.get_splits(case.symbol)
            assert splits, f"{case.name} served no split to check"
            for split in splits:
                for ratio in (split.ratio_from, split.ratio_to):
                    assert isinstance(ratio, int) and not isinstance(ratio, bool) and ratio > 0
                assert isinstance(split.ex_date, date)
                assert split.source == provider.id
            assert [s.ex_date for s in splits] == sorted(s.ex_date for s in splits)
        if "dividends" in declared:
            dividends = await provider.get_dividends(case.symbol)
            assert dividends, f"{case.name} served no dividend to check"
            for dividend in dividends:
                assert is_positive_decimal(dividend.amount)
                assert is_currency_code(dividend.currency)
                assert isinstance(dividend.ex_date, date)
                assert dividend.source == provider.id
            assert [d.ex_date for d in dividends] == sorted(d.ex_date for d in dividends)

    async def test_fundamentals_are_decimal_in_a_major_currency_sourced_and_timed(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _need(case, "fundamentals")
        provider: Any = case.build(monkeypatch)
        symbols = [case.symbol] + ([case.minor_symbol] if case.minor_symbol else [])
        answers = {symbol: await provider.get_fundamentals(symbol) for symbol in symbols}
        for figures in answers.values():
            assert figures.source == provider.id
            assert _is_aware(figures.as_of)
            assert figures.market_cap is None or is_positive_decimal(figures.market_cap)
            assert figures.trailing_pe is None or is_positive_decimal(figures.trailing_pe)
            # A market value and its currency come together or not at all.
            assert (figures.market_cap is None) == (figures.market_cap_currency is None)
            if figures.market_cap_currency is not None:
                assert is_currency_code(figures.market_cap_currency)
        stated = answers[case.symbol]
        assert (stated.market_cap, stated.market_cap_currency, stated.trailing_pe) == (
            MARKET_CAP,
            "USD",
            TRAILING_PE,
        )
        if case.minor_symbol is not None:
            # In pounds as the source states it, or left out: never a hundredth of it,
            # and never in pence.
            minor = answers[case.minor_symbol]
            assert (minor.market_cap, minor.market_cap_currency) in (
                (MINOR_MARKET_CAP, "GBP"),
                (None, None),
            )

    async def test_rates_carry_their_date(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = _need(case, "fx_live", "fx_historical")
        assert case.fx_pair is not None
        base, quote = case.fx_pair
        provider: Any = case.build(monkeypatch)

        def check(rate: FxRate) -> None:
            assert (rate.base, rate.quote) == (base, quote)
            assert is_positive_decimal(rate.rate)
            assert isinstance(rate.rate_date, date) and not isinstance(rate.rate_date, datetime)
            assert rate.source == provider.id
            assert _is_aware(rate.fetched_at)

        if "fx_live" in declared:
            rates = await provider.get_rates(base, [quote])
            assert len(rates) == 1
            check(rates[0])
        if "fx_historical" in declared:
            rate = await provider.get_historical(base, quote, FX_DAY)
            check(rate)
            assert rate.live is False
            assert rate.rate_date <= FX_DAY

    async def test_refusal_is_rate_limited(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if case.refuse is None:
            pytest.skip(f"{case.name} cannot be made to refuse")
        for capability in sorted(case.capabilities):
            provider = case.build(monkeypatch)
            case.refuse(provider)
            with pytest.raises(RateLimited):
                await ask(provider, capability, case)

    async def test_connection_failure_is_unavailable(
        self, case: ContractCase, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if case.break_ is None:
            pytest.skip(f"{case.name} cannot be made to fail to connect")
        for capability in sorted(case.capabilities):
            provider = case.build(monkeypatch)
            case.break_(provider)
            if capability == "quote":
                # A provider that asks symbol by symbol may report the failure per symbol.
                try:
                    batch = await ask(provider, capability, case)
                except ProviderUnavailable:
                    continue
                assert isinstance(batch, QuoteBatch)
                assert batch.quotes == {}
                assert set(batch.failures) == {1}
                assert isinstance(batch.failures[1], ProviderUnavailable)
            else:
                with pytest.raises(ProviderUnavailable):
                    await ask(provider, capability, case)


def test_the_fake_case_declares_every_capability() -> None:
    fake = next(case for case in CASES if case.name == "fake")
    assert fake.capabilities == frozenset(METHOD_FOR)


def test_floats_are_found_wherever_they_hide() -> None:
    assert floats_in({"a": [Decimal("1"), {"b": (1.5,)}]}, "x") == ["x.a[1].b[0] = 1.5"]
    assert floats_in([Decimal("1"), 2, "3", None]) == []
