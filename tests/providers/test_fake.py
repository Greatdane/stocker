from datetime import UTC, datetime
from decimal import Decimal

import pytest

from stocker.domain.types import QuoteRequest, SymbolInfo
from stocker.providers.base import (
    AuthError,
    DeliveryError,
    MarketDataProvider,
    Notifier,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.fake import FakeNotifier, FakeProvider

NOON = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


async def test_fake_provider_reports_per_symbol_failures() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    p.fail("BBB", SymbolNotSupported("BBB"))
    batch = await p.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="AAA"), QuoteRequest(instrument_id=2, symbol="BBB")]
    )
    assert batch.quotes[1].price == Decimal("10")
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert set(batch.quotes) == {1}
    assert set(batch.failures) == {2}


async def test_fake_provider_unknown_symbol_is_a_failure_not_an_exception() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    batch = await p.get_quotes(
        [QuoteRequest(instrument_id=7, symbol="NOPE"), QuoteRequest(instrument_id=1, symbol="AAA")]
    )
    assert isinstance(batch.failures[7], SymbolNotSupported)
    assert batch.quotes[1].price == Decimal("10")


async def test_fake_provider_fills_in_the_quote() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10.5"), currency="EUR", as_of=NOON, prev_close=Decimal("10"))
    batch = await p.get_quotes([QuoteRequest(instrument_id=3, symbol="AAA")])
    quote = batch.quotes[3]
    assert quote.instrument_id == 3
    assert quote.price == Decimal("10.5")
    assert quote.currency == "EUR"
    assert quote.prev_close == Decimal("10")
    assert quote.as_of == NOON
    assert quote.market_state is None
    assert quote.source == "fake"


async def test_fake_provider_defaults_to_dollars_and_no_previous_close() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])).quotes[1]
    assert quote.currency == "USD"
    assert quote.prev_close is None


async def test_fake_provider_takes_the_quote_time_from_its_clock() -> None:
    clock = FixedClock(NOON)
    p = FakeProvider(clock)
    p.set_quote("AAA", Decimal("10"))
    clock.moment = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
    p.set_quote("BBB", Decimal("20"))
    batch = await p.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="AAA"), QuoteRequest(instrument_id=2, symbol="BBB")]
    )
    assert batch.quotes[1].as_of == NOON
    assert batch.quotes[2].as_of == datetime(2026, 3, 5, 12, 0, tzinfo=UTC)


async def test_fake_provider_without_a_clock_uses_a_fixed_utc_time() -> None:
    first, second = FakeProvider(), FakeProvider()
    first.set_quote("AAA", Decimal("10"))
    second.set_quote("AAA", Decimal("10"))
    request = [QuoteRequest(instrument_id=1, symbol="AAA")]
    as_of = (await first.get_quotes(request)).quotes[1].as_of
    assert as_of == (await second.get_quotes(request)).quotes[1].as_of
    assert as_of.tzinfo is UTC


async def test_fake_provider_quotes_minor_units_in_the_major_unit() -> None:
    p = FakeProvider()
    p.set_quote("VOD.L", Decimal("74.2"), currency="GBp", prev_close=Decimal("73"))
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="VOD.L")])).quotes[1]
    assert quote.price == Decimal("0.742")
    assert quote.currency == "GBP"
    assert quote.prev_close == Decimal("0.73")


async def test_fake_provider_latest_instruction_wins() -> None:
    p = FakeProvider()
    request = [QuoteRequest(instrument_id=1, symbol="AAA")]
    p.set_quote("AAA", Decimal("10"))
    p.fail("AAA", RateLimited("slow down"))
    assert isinstance((await p.get_quotes(request)).failures[1], RateLimited)
    p.set_quote("AAA", Decimal("11"))
    batch = await p.get_quotes(request)
    assert batch.quotes[1].price == Decimal("11")
    assert batch.failures == {}


async def test_fake_provider_the_same_symbol_can_serve_two_instruments() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    batch = await p.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="AAA"), QuoteRequest(instrument_id=2, symbol="AAA")]
    )
    assert batch.quotes[1].instrument_id == 1
    assert batch.quotes[2].instrument_id == 2


async def test_fake_provider_describes_a_known_symbol() -> None:
    info = SymbolInfo(
        symbol="AAA",
        name="Example plc",
        kind="share",
        currency="GBP",
        unit_scale=100,
        exchange_code="XLON",
        base_asset=None,
    )
    p = FakeProvider()
    p.set_info("AAA", info)
    assert await p.describe("AAA") == info


async def test_fake_provider_describe_raises_for_an_unknown_symbol() -> None:
    with pytest.raises(SymbolNotSupported):
        await FakeProvider().describe("NOPE")


async def test_fake_provider_describe_raises_the_configured_error() -> None:
    p = FakeProvider()
    p.fail("AAA", ProviderUnavailable("down"))
    with pytest.raises(ProviderUnavailable):
        await p.describe("AAA")


def test_fake_provider_declares_what_the_contract_asks() -> None:
    provider: MarketDataProvider = FakeProvider()
    assert provider.id == "fake"
    assert provider.display_name
    assert provider.requires_api_key is False


async def test_fake_notifier_records_what_it_sent() -> None:
    notifier = FakeNotifier()
    await notifier.send("Title", "Body")
    await notifier.send("Second", "Body two", url="https://example.test/alerts/1")
    assert notifier.sent == [
        ("Title", "Body", None),
        ("Second", "Body two", "https://example.test/alerts/1"),
    ]


def test_fake_notifier_defaults_and_overrides() -> None:
    default: Notifier = FakeNotifier()
    assert default.channel == "fake"
    assert default.address is None
    custom = FakeNotifier(channel="ntfy", address="ntfy://example.test/topic")
    assert custom.channel == "ntfy"
    assert custom.address == "ntfy://example.test/topic"


async def test_fake_notifier_fails_when_told_to() -> None:
    error = DeliveryError("refused")
    notifier = FakeNotifier(fail_with=error)
    with pytest.raises(DeliveryError) as caught:
        await notifier.send("Title", "Body")
    assert caught.value is error
    assert notifier.sent == []


def test_errors_form_one_family_and_delivery_stands_apart() -> None:
    for error in (ProviderUnavailable, SymbolNotSupported, RateLimited, AuthError):
        assert issubclass(error, ProviderError)
    assert not issubclass(DeliveryError, ProviderError)


async def test_fake_provider_fail_all_makes_the_whole_provider_fail() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    p.fail_all(ProviderUnavailable("down for the count"))
    with pytest.raises(ProviderUnavailable, match="down for the count"):
        await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    with pytest.raises(ProviderUnavailable):
        await p.describe("AAA")
