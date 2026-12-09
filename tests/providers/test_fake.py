from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import get_args

import pytest

from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    Fundamentals,
    FxRate,
    Interval,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.base import (
    METHOD_FOR,
    AuthError,
    DeliveryError,
    MarketDataProvider,
    Notifier,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.fake import DEMO_STOCKS, FakeNotifier, FakeProvider
from stocker.web import figures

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


async def test_fake_provider_can_say_where_the_market_is_in_its_day() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"), market_state="closed")
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])).quotes[1]
    assert quote.market_state == "closed"
    assert quote.extended_price is None
    assert quote.extended_as_of is None
    assert quote.extended_session is None


async def test_fake_provider_can_give_a_price_from_outside_regular_hours() -> None:
    p = FakeProvider()
    early = NOON + timedelta(hours=20)
    p.set_quote(
        "AAA",
        Decimal("410"),
        as_of=NOON,
        market_state="pre",
        extended_price=Decimal("412.10"),
        extended_as_of=early,
        extended_session="pre",
    )
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])).quotes[1]
    assert quote.market_state == "pre"
    assert quote.extended_price == Decimal("412.10")
    assert quote.extended_as_of == early
    assert quote.extended_session == "pre"


async def test_fake_provider_gives_an_extended_price_in_the_major_unit_too() -> None:
    p = FakeProvider()
    p.set_quote(
        "ZZZP.L",
        Decimal("74.2"),
        currency="GBp",
        extended_price=Decimal("75"),
        extended_as_of=NOON,
        extended_session="post",
    )
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="ZZZP.L")])).quotes[1]
    assert quote.extended_price == Decimal("0.75")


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
    assert notifier.payloads == [None, None]


async def test_fake_notifier_records_the_payload_each_message_came_with() -> None:
    notifier = FakeNotifier()
    await notifier.send("Title", "Body", payload={"event": "alert"})
    await notifier.send("Second", "Body two")
    assert notifier.payloads == [{"event": "alert"}, None]
    assert len(notifier.sent) == 2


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


async def test_fake_provider_fail_all_with_nothing_ends_the_outage() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    p.fail("BBB", SymbolNotSupported("BBB"))
    p.fail_all(ProviderUnavailable("down for the count"))
    p.fail_all(None)
    batch = await p.get_quotes(
        [QuoteRequest(instrument_id=1, symbol="AAA"), QuoteRequest(instrument_id=2, symbol="BBB")]
    )
    assert batch.quotes[1].price == Decimal("10")
    # What was set for one symbol is as it was.
    assert isinstance(batch.failures[2], SymbolNotSupported)


def _series(symbol: str = "AAA", interval: Interval = "1d", days: int = 3) -> BarSeries:
    bars = tuple(
        Bar(
            ts=datetime(2026, 3, 1 + day, tzinfo=UTC),
            open=Decimal("10.0"),
            high=Decimal("10.6"),
            low=Decimal("9.8"),
            close=Decimal("10.4"),
            volume=1000 + day,
        )
        for day in range(days)
    )
    return BarSeries(
        symbol=symbol,
        interval=interval,
        currency="USD",
        bars=bars,
        adjusted_through=date(2026, 3, 4),
        source="fake",
    )


async def test_fake_serves_history_splits_dividends_search_and_rates() -> None:
    p = FakeProvider(FixedClock(NOON))
    series = _series()
    split = Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source="fake")
    dividend = Dividend(
        ex_date=date(2026, 6, 5), amount=Decimal("0.24"), currency="USD", source="fake"
    )
    hit = SearchHit(
        symbol="AAA",
        name="Example Inc",
        kind="share",
        exchange_code=None,
        exchange_name=None,
        source="fake",
    )
    p.set_history("AAA", series)
    p.set_splits("AAA", [split])
    p.set_dividends("AAA", [dividend])
    p.set_search("example", [hit])
    p.set_rate("GBP", "JPY", Decimal("191.42"))
    p.set_historical_rate(
        "GBP", "JPY", date(2026, 11, 7), Decimal("190.10"), rate_date=date(2026, 11, 6)
    )

    start, end = datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
    assert await p.get_history("AAA", "1d", start, end) == series
    assert await p.get_splits("AAA") == [split]
    assert await p.get_dividends("AAA") == [dividend]
    assert await p.search("example") == [hit]

    rates = await p.get_rates("GBP", ["JPY"])
    assert rates == [
        FxRate(
            base="GBP",
            quote="JPY",
            rate=Decimal("191.42"),
            rate_date=date(2026, 3, 4),
            live=True,
            source="fake",
            fetched_at=NOON,
        )
    ]
    historical = await p.get_historical("GBP", "JPY", date(2026, 11, 7))
    assert (historical.rate, historical.rate_date, historical.live, historical.source) == (
        Decimal("190.10"),
        date(2026, 11, 6),
        False,
        "fake",
    )


async def test_fake_history_keeps_only_the_bars_asked_for() -> None:
    p = FakeProvider()
    p.set_history("AAA", _series(days=5))
    series = await p.get_history(
        "AAA", "1d", datetime(2026, 3, 2, tzinfo=UTC), datetime(2026, 3, 3, tzinfo=UTC)
    )
    assert [bar.ts.day for bar in series.bars] == [2, 3]
    assert (series.symbol, series.currency, series.adjusted_through) == (
        "AAA",
        "USD",
        date(2026, 3, 4),
    )


async def test_fake_history_is_kept_by_interval() -> None:
    p = FakeProvider()
    p.set_history("AAA", _series(interval="1d"))
    start, end = datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
    with pytest.raises(SymbolNotSupported):
        await p.get_history("AAA", "5m", start, end)
    with pytest.raises(SymbolNotSupported):
        await p.get_history("NOPE", "1d", start, end)


async def test_fake_splits_and_dividends_honour_since() -> None:
    p = FakeProvider()
    old = Split(ex_date=date(2020, 1, 6), ratio_from=1, ratio_to=2, source="fake")
    new = Split(ex_date=date(2024, 1, 8), ratio_from=10, ratio_to=1, source="fake")
    paid = Dividend(ex_date=date(2024, 1, 8), amount=Decimal("0.1"), currency="USD", source="fake")
    p.set_splits("AAA", [old, new])
    p.set_dividends("AAA", [paid])
    assert await p.get_splits("AAA", since=date(2024, 1, 8)) == [new]
    assert await p.get_dividends("AAA", since=date(2024, 1, 9)) == []


async def test_fake_known_symbol_without_actions_has_none_and_an_unknown_one_raises() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    assert await p.get_splits("AAA") == []
    assert await p.get_dividends("AAA") == []
    with pytest.raises(SymbolNotSupported):
        await p.get_splits("NOPE")
    with pytest.raises(SymbolNotSupported):
        await p.get_dividends("NOPE")


async def test_fake_symbol_failure_reaches_history_and_actions() -> None:
    p = FakeProvider()
    p.set_history("AAA", _series())
    p.fail("AAA", ProviderUnavailable("down"))
    start, end = datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
    with pytest.raises(ProviderUnavailable):
        await p.get_history("AAA", "1d", start, end)
    with pytest.raises(ProviderUnavailable):
        await p.get_splits("AAA")
    with pytest.raises(ProviderUnavailable):
        await p.get_dividends("AAA")


async def test_fake_search_ignores_case_honours_the_limit_and_may_find_nothing() -> None:
    p = FakeProvider()
    hits = [
        SearchHit(
            symbol=symbol,
            name="Example",
            kind="share",
            exchange_code=None,
            exchange_name=None,
            source="fake",
        )
        for symbol in ("AAA", "AAB", "AAC")
    ]
    p.set_search("Example", hits)
    assert await p.search(" example ", limit=2) == hits[:2]
    assert await p.search("nothing") == []


async def test_fake_rates_leave_out_a_pair_it_was_not_given() -> None:
    p = FakeProvider()
    p.set_rate("GBP", "JPY", Decimal("191.42"), rate_date=date(2026, 11, 12), live=False)
    rates = await p.get_rates("GBP", ["USD", "JPY"])
    assert [(r.quote, r.rate_date, r.live) for r in rates] == [("JPY", date(2026, 11, 12), False)]
    with pytest.raises(SymbolNotSupported):
        await p.get_historical("GBP", "JPY", date(2026, 11, 7))


async def test_fake_historical_rate_is_dated_the_day_asked_unless_told() -> None:
    p = FakeProvider()
    p.set_historical_rate("GBP", "JPY", date(2026, 11, 7), Decimal("191.42"))
    assert (await p.get_historical("GBP", "JPY", date(2026, 11, 7))).rate_date == date(2026, 11, 7)


async def test_fake_records_its_calls() -> None:
    p = FakeProvider()
    p.set_quote("AAA", Decimal("10"))
    await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])
    assert p.calls == [("get_quotes", ("AAA",))]


async def test_fake_records_every_kind_of_call_even_one_that_fails() -> None:
    p = FakeProvider()
    start, end = datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 4, 1, tzinfo=UTC)
    p.fail_all(ProviderUnavailable("down"))
    with pytest.raises(ProviderUnavailable):
        await p.get_quotes(
            [
                QuoteRequest(instrument_id=1, symbol="AAA"),
                QuoteRequest(instrument_id=2, symbol="BBB"),
            ]
        )
    for call in (
        p.describe("AAA"),
        p.search("example", limit=5),
        p.get_history("AAA", "1d", start, end),
        p.get_splits("AAA"),
        p.get_dividends("AAA", since=date(2024, 1, 8)),
        p.get_fundamentals("AAA"),
        p.get_rates("GBP", ["JPY", "USD"]),
        p.get_historical("GBP", "JPY", date(2026, 11, 7)),
    ):
        with pytest.raises(ProviderUnavailable):
            await call
    assert p.calls == [
        ("get_quotes", ("AAA", "BBB")),
        ("describe", ("AAA",)),
        ("search", ("example", 5)),
        ("get_history", ("AAA", "1d", start, end)),
        ("get_splits", ("AAA", None)),
        ("get_dividends", ("AAA", date(2024, 1, 8))),
        ("get_fundamentals", ("AAA",)),
        ("get_rates", ("GBP", "JPY", "USD")),
        ("get_historical", ("GBP", "JPY", date(2026, 11, 7))),
    ]


class FalsyClock(FixedClock):
    def __bool__(self) -> bool:
        return False


async def test_fake_with_a_falsy_clock_still_uses_it() -> None:
    p = FakeProvider(FalsyClock(NOON))
    p.set_quote("AAA", Decimal("10"))
    quote = (await p.get_quotes([QuoteRequest(instrument_id=1, symbol="AAA")])).quotes[1]
    assert quote.as_of == NOON


def test_fake_fulfils_every_capability_contract() -> None:
    p = FakeProvider()
    assert set(METHOD_FOR) == set(get_args(Capability))
    for method in METHOD_FOR.values():
        assert callable(getattr(p, method))


def test_method_for_names_the_method_behind_each_capability() -> None:
    assert METHOD_FOR == {
        "quote": "get_quotes",
        "describe": "describe",
        "search": "search",
        "history_daily": "get_history",
        "history_intraday": "get_history",
        "splits": "get_splits",
        "dividends": "get_dividends",
        "fx_live": "get_rates",
        "fx_historical": "get_historical",
        "fundamentals": "get_fundamentals",
    }


async def test_demo_stocks_come_with_everything_a_command_can_ask_for() -> None:
    p = FakeProvider(FixedClock(NOON))
    p.add_demo_stocks()
    today = date(2026, 3, 4)
    window = (datetime(2026, 2, 2, 12, 0, tzinfo=UTC), NOON)

    for symbol, _name, _kind, currency, price in DEMO_STOCKS:
        series = await p.get_history(symbol, "1d", *window)
        assert len(series.bars) == 30
        assert [bar.ts for bar in series.bars] == [
            datetime(2026, 3, 4, tzinfo=UTC) - timedelta(days=29 - i) for i in range(30)
        ]
        assert series.bars[-1].close == price
        assert (series.currency, series.adjusted_through, series.source) == (
            currency,
            today,
            "fake",
        )
        for bar in series.bars:
            assert bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
            # To the cent, as a made-up share is quoted: a page writes a price with every
            # decimal it has, up to four, so a low of 96.129 would be read as €96.129.
            for value in (bar.open, bar.high, bar.low, bar.close):
                assert value == value.quantize(Decimal("0.01")), (symbol, bar.ts, value)
        assert (await p.describe(symbol)).source == "fake"

    assert await p.get_splits("DEMO.A") == [
        Split(ex_date=date(2025, 6, 2), ratio_from=1, ratio_to=2, source="fake")
    ]
    assert await p.get_splits("DEMO.B") == []
    assert await p.get_splits("DEMO-USD") == []
    assert await p.get_dividends("DEMO.A") == [
        Dividend(ex_date=date(2025, 9, 15), amount=Decimal("0.50"), currency="EUR", source="fake")
    ]
    assert await p.get_dividends("DEMO.B") == [
        Dividend(ex_date=date(2025, 10, 13), amount=Decimal("0.04"), currency="GBP", source="fake")
    ]
    assert await p.get_dividends("DEMO-USD") == []

    figures = [await p.get_fundamentals(symbol) for symbol, *_ in DEMO_STOCKS]
    assert [(f.market_cap, f.market_cap_currency, f.trailing_pe) for f in figures] == [
        (Decimal("38190000000"), "EUR", Decimal("32.31")),
        (Decimal("20000000000"), "GBP", None),
        (None, None, None),
    ]
    assert all((f.as_of, f.source) == (NOON, "fake") for f in figures)

    rates = await p.get_rates("EUR", ["GBP"]) + await p.get_rates("USD", ["GBP"])
    assert [(r.base, r.quote, r.rate, r.rate_date, r.live) for r in rates] == [
        ("EUR", "GBP", Decimal("0.85"), today, True),
        ("USD", "GBP", Decimal("0.79"), today, True),
    ]
    for back in (0, 1, 30):
        on = today - timedelta(days=back)
        for base, rate in (("EUR", Decimal("0.85")), ("USD", Decimal("0.79"))):
            historical = await p.get_historical(base, "GBP", on)
            assert (historical.rate, historical.rate_date, historical.live) == (
                rate,
                on - timedelta(days=1),
                False,
            )
    with pytest.raises(SymbolNotSupported):
        await p.get_historical("EUR", "GBP", today - timedelta(days=31))

    hits = await p.search("demo")
    assert [(h.symbol, h.name, h.kind, h.source) for h in hits] == [
        ("DEMO.A", "Made-up Company A", "share", "fake"),
        ("DEMO.B", "Made-up Company B", "share", "fake"),
        ("DEMO-USD", "Made-up Coin", "crypto", "fake"),
    ]


async def test_a_demo_stock_is_found_by_any_part_of_its_ticker_or_name() -> None:
    # The search page says "Try the ticker, or part of the name": both must find it.
    p = FakeProvider(FixedClock(NOON))
    p.add_demo_stocks()

    async def found(query: str) -> list[str]:
        return [h.symbol for h in await p.search(query)]

    assert await found("demo") == ["DEMO.A", "DEMO.B", "DEMO-USD"]
    assert await found("DEMO.A") == ["DEMO.A"]
    assert await found(" demo.b ") == ["DEMO.B"]
    assert await found("usd") == ["DEMO-USD"]
    assert await found("Made-up") == ["DEMO.A", "DEMO.B", "DEMO-USD"]
    assert await found("company") == ["DEMO.A", "DEMO.B"]
    assert await found("COIN") == ["DEMO-USD"]
    assert await found("demo") == await found("DEMO")
    assert (await p.search("made", limit=2))[1].symbol == "DEMO.B"
    assert len(await p.search("made", limit=2)) == 2
    assert await found("nothing like it") == []
    assert await found("   ") == []


async def test_a_part_search_finds_no_demo_stock_until_they_are_added() -> None:
    p = FakeProvider()
    assert await p.search("DEMO.A") == []


# --- market value and price to earnings ----------------------------------------------


async def test_fake_serves_the_fundamentals_it_was_told_dated_by_its_clock() -> None:
    p = FakeProvider(FixedClock(NOON))
    p.set_fundamentals(
        "AAA", market_cap=Decimal("38190000000"), currency="EUR", trailing_pe=Decimal("32.31")
    )
    assert await p.get_fundamentals("AAA") == Fundamentals(
        market_cap=Decimal("38190000000"),
        market_cap_currency="EUR",
        trailing_pe=Decimal("32.31"),
        as_of=NOON,
        source="fake",
    )
    assert p.calls == [("get_fundamentals", ("AAA",))]


async def test_fake_fundamentals_may_have_nothing_in_them() -> None:
    p = FakeProvider(FixedClock(NOON))
    p.set_fundamentals("AAA", market_cap=None, currency=None, trailing_pe=None)
    # A symbol it knows by anything else answers too, with nothing.
    p.set_quote("BBB", Decimal("10"))
    for symbol in ("AAA", "BBB"):
        figures = await p.get_fundamentals(symbol)
        assert (figures.market_cap, figures.market_cap_currency, figures.trailing_pe) == (
            None,
            None,
            None,
        )
        assert (figures.as_of, figures.source) == (NOON, "fake")


async def test_fake_fundamentals_of_an_unknown_or_failing_symbol() -> None:
    p = FakeProvider()
    with pytest.raises(SymbolNotSupported):
        await p.get_fundamentals("NOPE")
    p.set_fundamentals("AAA", market_cap=None, currency=None, trailing_pe=Decimal("9"))
    p.fail("AAA", RateLimited("AAA"))
    with pytest.raises(RateLimited):
        await p.get_fundamentals("AAA")


def test_fake_refuses_a_market_value_without_its_currency() -> None:
    p = FakeProvider()
    with pytest.raises(ValueError):
        p.set_fundamentals("AAA", market_cap=Decimal("1"), currency=None, trailing_pe=None)
    with pytest.raises(ValueError):
        p.set_fundamentals("AAA", market_cap=None, currency="EUR", trailing_pe=None)


# --- the demo stocks' previous closes ------------------------------------------------


async def test_each_demo_stock_has_a_made_up_previous_close() -> None:
    p = FakeProvider(FixedClock(NOON))
    p.add_demo_stocks()
    requests = [
        QuoteRequest(instrument_id=i, symbol=symbol)
        for i, (symbol, *_) in enumerate(DEMO_STOCKS, start=1)
    ]

    batch = await p.get_quotes(requests)

    assert [(batch.quotes[i].price, batch.quotes[i].prev_close) for i in (1, 2, 3)] == [
        (Decimal("100.00"), Decimal("98.00")),
        (Decimal("2.50"), Decimal("2.55")),
        (Decimal("25000.00"), Decimal("24750.00")),
    ]


async def test_a_demo_stocks_day_change_is_the_one_its_previous_close_gives() -> None:
    p = FakeProvider(FixedClock(NOON))
    p.add_demo_stocks()
    requests = [
        QuoteRequest(instrument_id=i, symbol=symbol)
        for i, (symbol, *_) in enumerate(DEMO_STOCKS, start=1)
    ]
    batch = await p.get_quotes(requests)

    shown = []
    for i in (1, 2, 3):
        quote = batch.quotes[i]
        assert quote.prev_close is not None
        change = figures.price_change(
            quote.price - quote.prev_close,
            quote.currency,
            1,
            of=quote.prev_close,
            locale="en_GB",
        )
        shown.append((change.direction, change.money.text, change.percent))

    assert shown == [
        ("up", "€2.00", "2.04%"),
        ("down", "£0.05", "1.96%"),
        # As en_GB writes dollars.
        ("up", "US$250.00", "1.01%"),
    ]
