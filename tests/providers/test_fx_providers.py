"""The exchange-rate providers, against a made-up web service and a stubbed yfinance.

Nothing here touches the network, and every rate is invented. A body is written as the
text a service would send, shaped like its real answers.
"""

import struct
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from contract import floats_in
from fx_stubs import NOW, FixedClock, Served
from yahoo_stubs import TRADED, Stub, StubYahoo, chart_time
from yfinance.exceptions import YFRateLimitError

from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import FxRate, Quote, QuoteRequest
from stocker.providers.base import FxHistoricalProvider, FxLiveProvider
from stocker.providers.fx import fawazahmed0, frankfurter, open_er_api, usable_rate
from stocker.providers.fx.fawazahmed0 import Fawazahmed0Provider
from stocker.providers.fx.frankfurter import FrankfurterProvider
from stocker.providers.fx.open_er_api import OpenErApiProvider
from stocker.providers.http import JsonClient
from stocker.providers.market import yfinance_provider
from stocker.providers.market.yfinance_provider import YFinanceProvider
from stocker.providers.ratelimit import Limits, LocallyThrottled
from stocker.providers.registry import PROVIDER_MODULES, Credit, load_registry

SATURDAY = date(2026, 11, 14)
FRIDAY = date(2026, 11, 13)
# When Yahoo's made-up prices were traded: Friday 13 November 2026, 14:00 UTC.
TRADED_ON = datetime.fromtimestamp(TRADED, UTC).date()

FRANKFURTER = "api.frankfurter.dev/v2/rates"
JSDELIVR = "cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@"
PAGES = "currency-api.pages.dev"
OPEN_ER = "open.er-api.com/v6/latest/"


def float32(number: float) -> float:
    """``number`` as Yahoo's chart sends it: a float32 widened to a double."""
    widened: float = struct.unpack("f", struct.pack("f", number))[0]
    return widened


@pytest.fixture
def served() -> Served:
    return Served()


@pytest.fixture
def frankfurter_(served: Served) -> FrankfurterProvider:
    return FrankfurterProvider(served.client("frankfurter"), FixedClock())


@pytest.fixture
def fawazahmed0_(served: Served) -> Fawazahmed0Provider:
    return Fawazahmed0Provider(served.client("fawazahmed0"), FixedClock())


@pytest.fixture
def open_er_api_(served: Served) -> OpenErApiProvider:
    return OpenErApiProvider(served.client("open_er_api"), FixedClock())


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> StubYahoo:
    yahoo = StubYahoo()
    yahoo.install(monkeypatch)
    return yahoo


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Stub:
    stub = Stub()
    stub.install(monkeypatch)
    return stub


@pytest.fixture
def provider(served: Served, monkeypatch: pytest.MonkeyPatch) -> YFinanceProvider:
    monkeypatch.setattr(yfinance_provider, "_fallback_warned", False)
    return YFinanceProvider(FixedClock(), served.throttle, batch_size=50)


def pair(yahoo: StubYahoo, symbol: str, price: Any, currency: Any, **fields: Any) -> None:
    """Make Yahoo quote the currency pair ``symbol`` at ``price``."""
    row = {
        "regularMarketPrice": price,
        "regularMarketTime": TRADED,
        "currency": currency,
        "quoteType": "CURRENCY",
        "priceHint": 4,
    }
    yahoo.add(symbol, **{**row, **fields})


def by_quote(rates: list[FxRate]) -> dict[str, FxRate]:
    return {rate.quote: rate for rate in rates}


# --- What every one of them does the same way -------------------------------------


@pytest.mark.parametrize(
    "value,rate",
    [
        (Decimal("191.42"), Decimal("191.42")),
        (Decimal("1.5E-7"), Decimal("1.5E-7")),
        (3, Decimal(3)),
        (Decimal(0), None),
        (0, None),
        (Decimal("-1.31"), None),
        (-2, None),
        (Decimal("NaN"), None),
        (Decimal("sNaN"), None),
        (Decimal("Infinity"), None),
        (Decimal("-Infinity"), None),
        (None, None),
        (True, None),
        ("191.42", None),
        # A float never comes out of the shared client; one that did is not trusted.
        (191.42, None),
        ([Decimal("191.42")], None),
    ],
)
def test_a_rate_is_a_finite_decimal_above_zero_or_nothing(value: object, rate: object) -> None:
    assert usable_rate(value) == rate
    assert rate is None or isinstance(usable_rate(value), Decimal)


@pytest.mark.parametrize("base,quote", [("GBp", "JPY"), ("GBP", "XQZ"), ("", "USD")])
@pytest.mark.parametrize("backwards", [False, True])
async def test_codes_that_are_not_currencies_are_refused_without_a_request(
    base: str,
    quote: str,
    backwards: bool,
    served: Served,
    yahoo: StubYahoo,
    stub: Stub,
    frankfurter_: FrankfurterProvider,
    fawazahmed0_: Fawazahmed0Provider,
    open_er_api_: OpenErApiProvider,
    provider: YFinanceProvider,
) -> None:
    if backwards:
        base, quote = quote, base
    live: list[FxLiveProvider] = [frankfurter_, fawazahmed0_, open_er_api_, provider]
    historical: list[FxHistoricalProvider] = [frankfurter_, fawazahmed0_, provider]
    for one in live:
        with pytest.raises(SymbolNotSupported):
            await one.get_rates(base, [quote])
        # One code that is no currency among good ones refuses the lot.
        with pytest.raises(SymbolNotSupported):
            await one.get_rates(base, ["EUR", quote])
    for other in historical:
        with pytest.raises(SymbolNotSupported):
            await other.get_historical(base, quote, SATURDAY)
    assert served.requests == []
    assert served.throttle.count == 0
    assert yahoo.requests == 0
    assert stub.history_calls == []


@pytest.mark.parametrize("code", ["gbp", "Gbp", "GBX", "ZAc", "ILA", "KWF", "GBPX", " GBP"])
async def test_a_currency_is_written_exactly_and_in_its_major_unit(
    code: str, served: Served, frankfurter_: FrankfurterProvider
) -> None:
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_rates(code, ["JPY"])
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_historical("JPY", code, SATURDAY)
    assert served.requests == []


async def test_asking_for_no_quote_asks_nothing(
    served: Served,
    yahoo: StubYahoo,
    frankfurter_: FrankfurterProvider,
    fawazahmed0_: Fawazahmed0Provider,
    open_er_api_: OpenErApiProvider,
    provider: YFinanceProvider,
) -> None:
    for one in (frankfurter_, fawazahmed0_, open_er_api_, provider):
        assert await one.get_rates("GBP", []) == []
    assert served.requests == [] and served.throttle.count == 0 and yahoo.requests == 0


BAD_RATES = ["0", "0.0", "-191.42", "null", "true", '"191.42"', "NaN", "Infinity", "[191.42]"]


@pytest.mark.parametrize("bad", BAD_RATES)
async def test_zero_and_negative_rates_are_dropped(
    bad: str,
    served: Served,
    yahoo: StubYahoo,
    frankfurter_: FrankfurterProvider,
    fawazahmed0_: Fawazahmed0Provider,
    open_er_api_: OpenErApiProvider,
) -> None:
    served.answer(
        FRANKFURTER,
        f'[{{"date":"2026-11-13","base":"GBP","quote":"JPY","rate":{bad}}},'
        '{"date":"2026-11-13","base":"GBP","quote":"USD","rate":1.31}]',
    )
    served.answer(JSDELIVR, f'{{"date":"2026-11-13","gbp":{{"jpy":{bad},"usd":1.31}}}}')
    served.answer(
        OPEN_ER,
        '{"result":"success","base_code":"GBP","time_last_update_unix":1794441601,'
        f'"rates":{{"JPY":{bad},"USD":1.31}}}}',
    )
    for one in (frankfurter_, fawazahmed0_, open_er_api_):
        rates = await one.get_rates("GBP", ["JPY", "USD"])
        # The pair with the bad rate is missing; the other one is not held back by it.
        assert [(rate.quote, rate.rate) for rate in rates] == [("USD", Decimal("1.31"))], one.id
    for other in (frankfurter_, fawazahmed0_):
        with pytest.raises(SymbolNotSupported):
            await other.get_historical("GBP", "JPY", FRIDAY)


@pytest.mark.parametrize(
    "bad", [0, 0.0, -191.42, None, "made-up", True, float("nan"), float("inf")]
)
async def test_yahoo_rates_that_are_no_rate_are_dropped(
    bad: Any, yahoo: StubYahoo, provider: YFinanceProvider
) -> None:
    pair(yahoo, "GBPJPY=X", bad, "JPY")
    pair(yahoo, "GBPUSD=X", 1.31, "USD")
    rates = await provider.get_rates("GBP", ["JPY", "USD"])
    assert [(rate.quote, rate.rate) for rate in rates] == [("USD", Decimal("1.31"))]


def test_every_fx_provider_fulfils_its_protocols(
    frankfurter_: FrankfurterProvider,
    fawazahmed0_: Fawazahmed0Provider,
    open_er_api_: OpenErApiProvider,
    provider: YFinanceProvider,
) -> None:
    for one in (frankfurter_, fawazahmed0_, open_er_api_, provider):
        assert load_registry().get(one.id).display_name == one.display_name
        assert one.requires_api_key is False


# --- Frankfurter ------------------------------------------------------------------


async def test_frankfurter_reads_rates_and_their_date(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, '[{"date":"2026-11-06","base":"GBP","quote":"JPY","rate":191.42}]')
    rate = await frankfurter_.get_historical("GBP", "JPY", date(2026, 11, 7))
    assert (rate.rate, rate.rate_date, rate.live, rate.source) == (
        Decimal("191.42"),
        date(2026, 11, 6),
        False,
        "frankfurter",
    )
    assert (rate.base, rate.quote, rate.fetched_at) == ("GBP", "JPY", NOW)
    (request,) = served.requests
    assert request.url.params["base"] == "GBP" and request.url.params["quotes"] == "JPY"
    assert request.url.params["date"] == "2026-11-07"
    assert str(request.url).startswith("https://api.frankfurter.dev/v2/rates?")
    assert served.throttle.count == 1
    assert floats_in(rate) == []


async def test_frankfurter_live_rates_cost_one_request(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(
        FRANKFURTER,
        '[{"date":"2026-11-14","base":"GBP","quote":"JPY","rate":191.42},'
        '{"date":"2026-11-13","base":"GBP","quote":"USD","rate":1.3105}]',
    )
    rates = by_quote(await frankfurter_.get_rates("GBP", ["JPY", "USD", "JPY"]))
    assert (rates["JPY"].rate, rates["JPY"].rate_date) == (Decimal("191.42"), SATURDAY)
    # Each rate has its own date: the source's, not today's and not its neighbour's.
    assert (rates["USD"].rate, rates["USD"].rate_date) == (Decimal("1.3105"), FRIDAY)
    assert all(rate.live is False and rate.source == "frankfurter" for rate in rates.values())
    assert all(rate.fetched_at == NOW for rate in rates.values())
    (request,) = served.requests
    assert request.url.params["quotes"] == "JPY,USD"
    assert "date" not in request.url.params


async def test_frankfurter_leaves_out_a_quote_it_did_not_answer(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, '[{"date":"2026-11-13","base":"GBP","quote":"USD","rate":1.31}]')
    assert [rate.quote for rate in await frankfurter_.get_rates("GBP", ["JPY", "USD"])] == ["USD"]
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_historical("GBP", "JPY", FRIDAY)


async def test_frankfurter_a_day_it_has_nothing_for_is_unsupported(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    # What it answers for a day that has not come: an empty list.
    served.answer(FRANKFURTER, "[]")
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_historical("GBP", "JPY", FRIDAY)
    assert await frankfurter_.get_rates("GBP", ["JPY"]) == []


@pytest.mark.parametrize("status", [400, 422])
async def test_frankfurter_unknown_currency_is_unsupported(
    status: int, served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(
        FRANKFURTER, f'{{"status":{status},"message":"invalid currency: XTS"}}', status=status
    )
    with pytest.raises(SymbolNotSupported) as raised:
        await frankfurter_.get_historical("GBP", "XTS", FRIDAY)
    assert "invalid currency" not in str(raised.value)
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_rates("XTS", ["JPY"])
    # The one quote it names is left out, and there is no other to ask for again.
    assert await frankfurter_.get_rates("GBP", ["XTS"]) == []
    assert len(served.requests) == 3


async def test_frankfurter_one_unknown_quote_does_not_cost_the_others(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    # It refuses the whole request for one currency it does not have, and names it.
    served.answer(FRANKFURTER, '{"status":422,"message":"invalid currency: XTS"}', status=422)
    served.answer(
        "quotes=JPY%2CUSD",
        '[{"date":"2026-11-13","base":"GBP","quote":"JPY","rate":191.42},'
        '{"date":"2026-11-13","base":"GBP","quote":"USD","rate":1.31}]',
    )
    rates = await frankfurter_.get_rates("GBP", ["JPY", "XTS", "USD"])
    assert sorted(rate.quote for rate in rates) == ["JPY", "USD"]
    assert [request.url.params["quotes"] for request in served.requests] == [
        "JPY,XTS,USD",
        "JPY,USD",
    ]
    assert served.throttle.count == 2


async def test_frankfurter_a_refusal_that_names_no_quote_is_not_asked_again(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, '{"status":422,"message":"made-up reason"}', status=422)
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_rates("GBP", ["JPY", "USD"])
    assert len(served.requests) == 1


async def test_frankfurter_a_refusal_of_the_base_is_not_asked_again(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, '{"status":422,"message":"invalid currency: XTS"}', status=422)
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_rates("XTS", ["JPY", "USD"])
    assert len(served.requests) == 1


@pytest.mark.parametrize(
    "status,body",
    [
        (422, "<html>made-up page</html>"),
        (422, '["made-up"]'),
        (422, '{"made-up": true}'),
        (500, '{"status":500,"message":"made-up reason"}'),
        (200, '{"status":200,"message":"made-up reason"}'),
        (200, '{"rates": []}'),
        (200, "null"),
    ],
)
async def test_frankfurter_an_answer_that_is_neither_rates_nor_a_reason_is_unavailable(
    status: int, body: str, served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, body, status=status)
    with pytest.raises(ProviderUnavailable):
        await frankfurter_.get_historical("GBP", "JPY", FRIDAY)
    with pytest.raises(ProviderUnavailable):
        await frankfurter_.get_rates("GBP", ["JPY"])


@pytest.mark.parametrize(
    "row",
    [
        '{"date":"2026-11-13","base":"EUR","quote":"JPY","rate":191.42}',
        '{"date":"2026-11-13","base":"GBP","quote":"USD","rate":191.42}',
        '{"date":"2026-11-13","base":"GBP","quote":"jpy","rate":191.42}',
        # A day after the one asked for, or after today, is not a day it can be from.
        '{"date":"2026-11-14","base":"GBP","quote":"JPY","rate":191.42}',
        '{"date":"2027-01-04","base":"GBP","quote":"JPY","rate":191.42}',
        '{"date":"13/11/2026","base":"GBP","quote":"JPY","rate":191.42}',
        '{"date":"2026-11-13T00:00:00Z","base":"GBP","quote":"JPY","rate":191.42}',
        '{"date":20261113,"base":"GBP","quote":"JPY","rate":191.42}',
        '{"base":"GBP","quote":"JPY","rate":191.42}',
        '{"date":"2026-11-13","base":"GBP","quote":"JPY"}',
        '"made-up"',
        "null",
    ],
)
async def test_frankfurter_a_row_that_does_not_answer_the_question_is_passed_over(
    row: str, served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.answer(FRANKFURTER, f"[{row}]")
    with pytest.raises(SymbolNotSupported):
        await frankfurter_.get_historical("GBP", "JPY", FRIDAY)


async def test_frankfurter_a_live_rate_dated_in_the_future_is_not_believed(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    # Today is the 15th. A source east of Greenwich may already be on the 16th.
    served.answer(
        FRANKFURTER,
        '[{"date":"2026-11-16","base":"GBP","quote":"JPY","rate":191.42},'
        '{"date":"2026-11-17","base":"GBP","quote":"USD","rate":1.31}]',
    )
    assert [rate.quote for rate in await frankfurter_.get_rates("GBP", ["JPY", "USD"])] == ["JPY"]


async def test_frankfurter_refusal_and_outage(
    served: Served, frankfurter_: FrankfurterProvider
) -> None:
    served.refuse(retry_after="90")
    with pytest.raises(RateLimited) as refused:
        await frankfurter_.get_rates("GBP", ["JPY", "USD"])
    assert refused.value.retry_after == timedelta(seconds=90)
    assert len(served.requests) == 1
    served.error = httpx.ConnectError("made-up failure")
    with pytest.raises(ProviderUnavailable):
        await frankfurter_.get_historical("GBP", "JPY", FRIDAY)


# --- fawazahmed0 ------------------------------------------------------------------


async def test_fawazahmed0_reads_lower_case_keys(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer(JSDELIVR, '{"date":"2026-11-12","gbp":{"jpy":191.4,"usd":1.31,"eur":1.14}}')
    rates = by_quote(await fawazahmed0_.get_rates("GBP", ["JPY", "USD", "CHF"]))
    assert set(rates) == {"JPY", "USD"}
    assert (rates["JPY"].rate, rates["USD"].rate) == (Decimal("191.4"), Decimal("1.31"))
    for rate in rates.values():
        assert (rate.base, rate.rate_date, rate.live) == ("GBP", date(2026, 11, 12), False)
        assert (rate.source, rate.fetched_at) == ("fawazahmed0", NOW)
        assert floats_in(rate) == []
    assert served.addresses() == [
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/gbp.json"
    ]
    assert served.throttle.count == 1


async def test_fawazahmed0_reads_the_file_of_a_day(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer("@2026-11-14/", '{"date":"2026-11-14","gbp":{"jpy":191.4}}')
    rate = await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    assert (rate.rate, rate.rate_date, rate.live) == (Decimal("191.4"), SATURDAY, False)
    assert served.addresses() == [
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@2026-11-14/v1/currencies/gbp.json"
    ]


async def test_fawazahmed0_dates_a_rate_as_its_file_does(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer("@2026-11-14/", '{"date":"2026-11-13","gbp":{"jpy":191.4}}')
    rate = await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    assert rate.rate_date == FRIDAY


async def test_fawazahmed0_a_quote_the_file_lacks_is_unsupported(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer(JSDELIVR, '{"date":"2026-11-14","gbp":{"usd":1.31}}')
    with pytest.raises(SymbolNotSupported):
        await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    # The file answered, so the other host is not asked the same thing.
    assert len(served.requests) == 1


@pytest.mark.parametrize(
    "first",
    [
        {"status": 503, "body": "made-up outage"},
        {"status": 404, "body": "Couldn't find the requested release version."},
        {"status": 403, "body": "made-up refusal of the address"},
        {"status": 200, "body": "<html>made-up page</html>"},
        {"status": 200, "body": '{"date":"2026-11-12"}'},
        {"status": 200, "body": '{"gbp":{"jpy":190.1}}'},
        {"status": 200, "body": '{"date":"12 November","gbp":{"jpy":190.1}}'},
        {"status": 200, "body": '{"date":"2026-11-12","gbp":[190.1]}'},
        {"status": 200, "body": "[]"},
    ],
)
async def test_fawazahmed0_falls_back_to_the_second_host(
    first: dict[str, Any], served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer(JSDELIVR, first["body"], status=first["status"])
    served.answer(PAGES, '{"date":"2026-11-12","gbp":{"jpy":191.4}}')
    (rate,) = await fawazahmed0_.get_rates("GBP", ["JPY"])
    assert (rate.rate, rate.rate_date) == (Decimal("191.4"), date(2026, 11, 12))
    assert served.addresses() == [
        "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/gbp.json",
        "https://latest.currency-api.pages.dev/v1/currencies/gbp.json",
    ]
    # Each request takes its own turn.
    assert served.throttle.count == 2


async def test_fawazahmed0_falls_back_for_a_day_too(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.error = None
    served.answer(JSDELIVR, "made-up outage", status=500)
    served.answer(PAGES, '{"date":"2026-11-14","gbp":{"jpy":191.4}}')
    rate = await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    assert rate.rate == Decimal("191.4")
    assert (
        served.addresses()[1] == "https://2026-11-14.currency-api.pages.dev/v1/currencies/gbp.json"
    )


async def test_fawazahmed0_falls_back_when_the_first_host_cannot_be_reached(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "cdn.jsdelivr.net":
            served.requests.append(request)
            raise httpx.ConnectTimeout("made-up timeout")
        return served.handler(request)

    served.answer(PAGES, '{"date":"2026-11-12","gbp":{"jpy":191.4}}')
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    one = Fawazahmed0Provider(JsonClient("fawazahmed0", http, served.throttle), FixedClock())
    (rate,) = await one.get_rates("GBP", ["JPY"])
    assert rate.rate == Decimal("191.4")
    assert len(served.requests) == 2


async def test_fawazahmed0_a_refusal_is_not_answered_with_another_request(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.refuse()
    with pytest.raises(RateLimited):
        await fawazahmed0_.get_rates("GBP", ["JPY"])
    assert len(served.requests) == 1
    with pytest.raises(RateLimited):
        await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    assert len(served.requests) == 2


async def test_fawazahmed0_a_request_held_back_is_not_tried_on_the_other_host(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.throttle.error = LocallyThrottled("fawazahmed0: not yet")
    with pytest.raises(LocallyThrottled):
        await fawazahmed0_.get_rates("GBP", ["JPY"])
    assert served.requests == [] and served.throttle.count == 1


async def test_fawazahmed0_a_refusal_by_the_second_host_is_a_refusal(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer(JSDELIVR, "made-up outage", status=503)
    served.answer(PAGES, "Too Many Requests", status=429, headers={"Retry-After": "30"})
    with pytest.raises(RateLimited) as refused:
        await fawazahmed0_.get_rates("GBP", ["JPY"])
    assert refused.value.retry_after == timedelta(seconds=30)


async def test_fawazahmed0_a_date_it_has_no_file_for_is_unsupported(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    # Neither host knows the address: both answer 404, the second with a page.
    served.answer(JSDELIVR, "Couldn't find the requested release version.", status=404)
    served.answer(PAGES, "<html>made-up page</html>", status=404)
    with pytest.raises(SymbolNotSupported):
        await fawazahmed0_.get_historical("GBP", "JPY", date(2021, 11, 15))
    assert len(served.requests) == 2


async def test_fawazahmed0_an_outage_of_both_hosts_is_not_an_unknown_date(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer(JSDELIVR, "Couldn't find the requested release version.", status=404)
    served.answer(PAGES, "made-up outage", status=503)
    with pytest.raises(ProviderUnavailable):
        await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    served.error = httpx.ConnectError("made-up failure")
    with pytest.raises(ProviderUnavailable):
        await fawazahmed0_.get_rates("GBP", ["JPY"])


@pytest.mark.parametrize("dated", ["2026-11-15", "2027-01-04"])
async def test_fawazahmed0_a_file_dated_after_the_day_asked_for_is_not_believed(
    dated: str, served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer("currency-api", f'{{"date":"{dated}","gbp":{{"jpy":191.4}}}}')
    with pytest.raises(SymbolNotSupported):
        await fawazahmed0_.get_historical("GBP", "JPY", SATURDAY)
    assert len(served.requests) == 1


async def test_fawazahmed0_a_latest_file_dated_in_the_future_is_not_believed(
    served: Served, fawazahmed0_: Fawazahmed0Provider
) -> None:
    served.answer("currency-api", '{"date":"2026-11-17","gbp":{"jpy":191.4}}')
    assert await fawazahmed0_.get_rates("GBP", ["JPY"]) == []
    # One day ahead of our clock is a source whose day has already begun.
    served.answer("currency-api", '{"date":"2026-11-16","gbp":{"jpy":191.4}}')
    assert len(await fawazahmed0_.get_rates("GBP", ["JPY"])) == 1


# --- open.er-api ------------------------------------------------------------------

OPEN_ER_BODY = (
    '{"result":"success","provider":"https://www.exchangerate-api.com",'
    '"time_last_update_unix":1794441601,"time_next_update_unix":1794528001,'
    '"base_code":"GBP","rates":{"GBP":1,"JPY":191.42,"USD":1.3105}}'
)


async def test_open_er_api_dates_rates_from_the_last_update(
    served: Served, open_er_api_: OpenErApiProvider
) -> None:
    served.answer(OPEN_ER, OPEN_ER_BODY)
    rates = by_quote(await open_er_api_.get_rates("GBP", ["JPY", "USD", "CHF", "GBP"]))
    assert set(rates) == {"JPY", "USD", "GBP"}
    assert (rates["JPY"].rate, rates["USD"].rate) == (Decimal("191.42"), Decimal("1.3105"))
    assert rates["GBP"].rate == Decimal(1) and isinstance(rates["GBP"].rate, Decimal)
    for rate in rates.values():
        assert (rate.base, rate.rate_date, rate.live) == ("GBP", date(2026, 11, 12), False)
        assert (rate.source, rate.fetched_at) == ("open_er_api", NOW)
        assert floats_in(rate) == []
    assert served.addresses() == ["https://open.er-api.com/v6/latest/GBP"]
    assert served.throttle.count == 1


@pytest.mark.parametrize(
    "body",
    [
        '{"result":"error","error-type":"made-up"}',
        '{"result":"error","error-type":"malformed-request"}',
        '{"result":"error"}',
        '{"base_code":"GBP","time_last_update_unix":1794441601,"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"EUR","time_last_update_unix":1794441601,'
        '"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","time_last_update_unix":"yesterday",'
        '"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","time_last_update_unix":0,"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","time_last_update_unix":true,'
        '"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","time_last_update_unix":99999999999999999999,'
        '"rates":{"JPY":191.42}}',
        '{"result":"success","base_code":"GBP","time_last_update_unix":1794441601,'
        '"rates":[191.42]}',
        "[]",
    ],
)
async def test_open_er_api_error_result_is_unavailable(
    body: str, served: Served, open_er_api_: OpenErApiProvider
) -> None:
    served.answer(OPEN_ER, body)
    with pytest.raises(ProviderUnavailable) as raised:
        await open_er_api_.get_rates("GBP", ["JPY"])
    assert type(raised.value) is ProviderUnavailable


async def test_open_er_api_an_update_timed_after_tomorrow_is_not_believed(
    served: Served, open_er_api_: OpenErApiProvider
) -> None:
    # Today is the 15th; these are the first second of the 17th and the last of the 16th.
    body = (
        '{"result":"success","base_code":"GBP","time_last_update_unix":%d,"rates":{"JPY":191.42}}'
    )
    served.answer(OPEN_ER, body % 1794873600)
    assert await open_er_api_.get_rates("GBP", ["JPY"]) == []
    served.answer(OPEN_ER, body % 1794873599)
    (rate,) = await open_er_api_.get_rates("GBP", ["JPY"])
    assert rate.rate_date == date(2026, 11, 16)


async def test_open_er_api_a_currency_it_does_not_carry_is_unsupported(
    served: Served, open_er_api_: OpenErApiProvider
) -> None:
    # The service is up and says so: this must not count against it as an outage.
    served.answer(OPEN_ER, '{"result":"error","error-type":"unsupported-code"}')
    with pytest.raises(SymbolNotSupported) as raised:
        await open_er_api_.get_rates("GBP", ["JPY"])
    assert type(raised.value) is SymbolNotSupported


async def test_open_er_api_refusal_blocks_for_twenty_minutes(
    served: Served, open_er_api_: OpenErApiProvider
) -> None:
    served.refuse()
    with pytest.raises(RateLimited) as refused:
        await open_er_api_.get_rates("GBP", ["JPY"])
    assert refused.value.retry_after == timedelta(minutes=20)
    # A time the service names itself is the one that counts.
    served.refuse(retry_after="60")
    with pytest.raises(RateLimited) as refused:
        await open_er_api_.get_rates("GBP", ["JPY"])
    assert refused.value.retry_after == timedelta(seconds=60)


async def test_open_er_api_a_request_held_back_here_is_not_given_the_services_block(
    served: Served, open_er_api_: OpenErApiProvider
) -> None:
    held_back = LocallyThrottled("open_er_api: not yet")
    served.throttle.error = held_back
    with pytest.raises(LocallyThrottled) as raised:
        await open_er_api_.get_rates("GBP", ["JPY"])
    assert raised.value is held_back and raised.value.retry_after is None
    assert served.requests == []


async def test_open_er_api_outage(served: Served, open_er_api_: OpenErApiProvider) -> None:
    served.error = httpx.ReadTimeout("made-up timeout")
    with pytest.raises(ProviderUnavailable):
        await open_er_api_.get_rates("GBP", ["JPY"])


def test_open_er_api_terms_are_on_its_spec() -> None:
    spec = load_registry().get("open_er_api")
    assert spec.enabled_by_default is False and spec.redistributable is False
    assert spec.credit == Credit(
        "Rates By Exchange Rate API", "https://www.exchangerate-api.com", "settings"
    )
    assert spec.display_name == "ExchangeRate-API"
    assert spec.capabilities == frozenset({"fx_live"})
    assert spec.limits == Limits(per_minute=2, burst=1)
    assert spec.terms_url == "https://www.exchangerate-api.com/docs/free"
    assert (spec.requires_api_key, spec.storage) == (False, "permanent")


def test_frankfurter_and_fawazahmed0_terms_are_on_their_specs() -> None:
    registry = load_registry()
    one, other = registry.get("frankfurter"), registry.get("fawazahmed0")
    assert (one.display_name, other.display_name) == (
        "Frankfurter",
        "Currency API (fawazahmed0)",
    )
    assert (one.terms_url, other.terms_url) == (
        "https://frankfurter.dev/",
        "https://github.com/fawazahmed0/exchange-api",
    )
    for spec in (one, other):
        assert spec.capabilities == frozenset({"fx_live", "fx_historical"})
        assert spec.limits == Limits(per_minute=30, burst=5)
        assert spec.enabled_by_default is True and spec.redistributable is True
        assert spec.credit is None and spec.requires_api_key is False
        assert spec.storage == "permanent"


def test_the_fx_providers_are_registered_by_their_modules_alone() -> None:
    assert [frankfurter.SPEC.id, fawazahmed0.SPEC.id, open_er_api.SPEC.id] == [
        "frankfurter",
        "fawazahmed0",
        "open_er_api",
    ]
    for module in (frankfurter, fawazahmed0, open_er_api):
        assert module.__name__ in PROVIDER_MODULES
    # Yahoo's exchange rates come with Yahoo: one provider, one line.
    assert "stocker.providers.fx.yfinance_fx" not in PROVIDER_MODULES
    assert {"fx_live", "fx_historical"} <= load_registry().get("yfinance").capabilities


# --- Yahoo ------------------------------------------------------------------------


async def test_yahoo_live_rates_cost_one_request(
    provider: YFinanceProvider, yahoo: StubYahoo, served: Served
) -> None:
    pair(yahoo, "GBPJPY=X", 191.42, "JPY")
    pair(yahoo, "GBPUSD=X", 1.3105, "USD")
    rates = by_quote(await provider.get_rates("GBP", ["JPY", "USD", "JPY"]))
    assert yahoo.asked() == [["GBPJPY=X", "GBPUSD=X"]]
    assert served.throttle.count == 1
    assert (rates["JPY"].rate, rates["USD"].rate) == (Decimal("191.42"), Decimal("1.3105"))
    for rate in rates.values():
        assert (rate.base, rate.live, rate.source) == ("GBP", True, "yfinance")
        assert (rate.rate_date, rate.fetched_at) == (TRADED_ON, NOW)
        assert floats_in(rate) == []


async def test_yahoo_dates_a_live_rate_by_when_it_was_traded(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    # Traded at 23:30 UTC on the 12th: the day in UTC, wherever the clock stands now.
    late = int(datetime(2026, 11, 12, 23, 30, tzinfo=UTC).timestamp())
    pair(yahoo, "GBPJPY=X", 191.42, "JPY", regularMarketTime=late)
    (rate,) = await provider.get_rates("GBP", ["JPY"])
    assert rate.rate_date == date(2026, 11, 12)


async def test_yahoo_finds_a_dollar_pair_under_its_short_name(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    # Yahoo answers USDJPY=X as JPY=X now and then.
    pair(yahoo, "JPY=X", 146.25, "JPY")
    yahoo.rename("USDJPY=X", "JPY=X")
    (rate,) = await provider.get_rates("USD", ["JPY"])
    assert yahoo.asked() == [["USDJPY=X"]]
    assert (rate.base, rate.quote, rate.rate) == ("USD", "JPY", Decimal("146.25"))


async def test_yahoo_leaves_out_a_pair_it_does_not_know(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    pair(yahoo, "GBPUSD=X", 1.3105, "USD")
    assert [rate.quote for rate in await provider.get_rates("GBP", ["JPY", "USD"])] == ["USD"]
    assert await provider.get_rates("GBP", ["JPY"]) == []


@pytest.mark.parametrize("currency", ["USD", "GBP", "GBp", None, "XQZ"])
async def test_yahoo_a_pair_priced_in_another_currency_is_not_the_pair_asked_for(
    currency: Any, provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    pair(yahoo, "GBPJPY=X", 191.42, currency)
    assert await provider.get_rates("GBP", ["JPY"]) == []


async def test_yahoo_a_live_rate_without_a_usable_time_is_left_out(
    provider: YFinanceProvider, yahoo: StubYahoo
) -> None:
    pair(yahoo, "GBPJPY=X", 191.42, "JPY", regularMarketTime=None)
    pair(yahoo, "GBPUSD=X", 1.3105, "USD")
    assert [rate.quote for rate in await provider.get_rates("GBP", ["JPY", "USD"])] == ["USD"]


async def test_yahoo_live_refusal_and_outage(provider: YFinanceProvider, yahoo: StubYahoo) -> None:
    pair(yahoo, "GBPJPY=X", 191.42, "JPY")
    yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await provider.get_rates("GBP", ["JPY"])
    yahoo.error = ConnectionError("made-up failure")
    with pytest.raises(ProviderUnavailable):
        await provider.get_rates("GBP", ["JPY"])
    assert yahoo.requests == 2


async def test_yahoo_live_rates_survive_the_batched_call_breaking(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.remove()
    stub.add("GBPJPY=X", last_price=float32(191.42), currency="JPY", market_price=191.42)
    stub.add("GBPUSD=X", last_price=float32(1.3105), currency="USD", price_hint=4)
    rates = by_quote(await provider.get_rates("GBP", ["JPY", "USD", "CHF"]))
    assert set(rates) == {"JPY", "USD"}
    assert (rates["JPY"].rate, rates["USD"].rate) == (Decimal("191.42"), Decimal("1.3105"))
    assert all(rate.live and rate.rate_date == TRADED_ON for rate in rates.values())


async def test_yahoo_an_outage_while_falling_back_is_not_an_empty_answer(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    # Symbol by symbol, an outage comes back as a failure for each pair, not raised.
    yahoo.remove()
    with pytest.raises(ProviderUnavailable):
        await provider.get_rates("GBP", ["JPY", "USD"])


def _chart_failures(
    monkeypatch: pytest.MonkeyPatch, provider: YFinanceProvider, failures: dict[str, Exception]
) -> None:
    """Make the chart fallback fail for each pair with the error named for its quote."""

    async def chart_quote(request: QuoteRequest) -> Quote:
        raise failures[request.symbol[3:6]]

    monkeypatch.setattr(provider, "_chart_quote", chart_quote)


async def test_yahoo_a_refusal_is_not_hidden_behind_a_pair_held_back_here(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    yahoo.remove()
    refusal = RateLimited("yfinance", retry_after=timedelta(seconds=90))
    _chart_failures(
        monkeypatch,
        provider,
        {
            "JPY": LocallyThrottled("yfinance: not yet", retry_after=timedelta(seconds=5)),
            "USD": RateLimited("yfinance", retry_after=timedelta(seconds=30)),
            "CHF": refusal,
        },
    )
    with pytest.raises(RateLimited) as raised:
        await provider.get_rates("GBP", ["JPY", "USD", "CHF"])
    # Yahoo's own refusal, and of those the one that says to stay away longest.
    assert raised.value is refusal


async def test_yahoo_a_refusal_is_not_hidden_behind_a_pair_it_does_not_know(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    yahoo.remove()
    refusal = RateLimited("yfinance")
    _chart_failures(monkeypatch, provider, {"JPY": SymbolNotSupported("GBPJPY=X"), "USD": refusal})
    with pytest.raises(RateLimited) as raised:
        await provider.get_rates("GBP", ["JPY", "USD"])
    assert raised.value is refusal and not isinstance(raised.value, LocallyThrottled)


async def test_yahoo_an_outage_outranks_a_pair_held_back_here(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    yahoo.remove()
    _chart_failures(
        monkeypatch,
        provider,
        {"JPY": LocallyThrottled("yfinance: not yet"), "USD": ProviderUnavailable("GBPUSD=X")},
    )
    with pytest.raises(ProviderUnavailable):
        await provider.get_rates("GBP", ["JPY", "USD"])


async def test_yahoo_pairs_all_held_back_here_stay_held_back(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    yahoo.remove()
    held_back = LocallyThrottled("yfinance: not yet")
    _chart_failures(monkeypatch, provider, {"JPY": held_back, "USD": held_back})
    with pytest.raises(LocallyThrottled) as raised:
        await provider.get_rates("GBP", ["JPY", "USD"])
    assert raised.value is held_back


async def test_yahoo_pairs_it_does_not_know_are_an_empty_answer_not_an_error(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    yahoo.remove()
    unknown = SymbolNotSupported("made-up")
    _chart_failures(monkeypatch, provider, {"JPY": unknown, "USD": unknown})
    assert await provider.get_rates("GBP", ["JPY", "USD"]) == []


async def test_yahoo_a_priced_pair_is_returned_whatever_became_of_the_others(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    yahoo.remove()
    stub.add("GBPJPY=X", last_price=float32(191.42), currency="JPY", market_price=191.42)
    stub.fail("GBPUSD=X", YFRateLimitError())
    rates = await provider.get_rates("GBP", ["JPY", "USD"])
    assert [(rate.quote, rate.rate) for rate in rates] == [("JPY", Decimal("191.42"))]


async def test_yahoo_historical_takes_the_last_bar_on_or_before_the_day(
    provider: YFinanceProvider, stub: Stub, served: Served
) -> None:
    stub.add_history(
        "GBPJPY=X",
        currency="JPY",
        price_hint=3,
        rows=[
            ("2026-11-12", 190.1, 190.9, 189.8, float32(190.55), 0),
            ("2026-11-13", 190.6, 191.9, 190.2, float32(191.42), 0),
        ],
    )
    rate = await provider.get_historical("GBP", "JPY", SATURDAY)
    assert (rate.rate, rate.rate_date, rate.live) == (Decimal("191.42"), FRIDAY, False)
    assert (rate.base, rate.quote, rate.source, rate.fetched_at) == ("GBP", "JPY", "yfinance", NOW)
    assert floats_in(rate) == []
    ((symbol, asked),) = stub.history_calls
    assert symbol == "GBPJPY=X"
    assert (asked["start"], asked["end"]) == (date(2026, 11, 7), date(2026, 11, 15))
    assert (asked["interval"], asked["auto_adjust"]) == ("1d", False)
    assert served.throttle.count == 1

    # The day itself, when it has a bar.
    rate = await provider.get_historical("GBP", "JPY", date(2026, 11, 12))
    assert (rate.rate, rate.rate_date) == (Decimal("190.55"), date(2026, 11, 12))


async def test_yahoo_historical_never_takes_a_later_bar(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "GBPJPY=X",
        currency="JPY",
        rows=[
            ("2026-11-04", 190.1, 190.9, 189.8, float32(188.25), 0),
            ("2026-11-12", 190.1, 190.9, 189.8, float32(190.55), 0),
        ],
    )
    # The 11th has no bar, and the 12th is after it: the 4th is the nearest earlier day.
    rate = await provider.get_historical("GBP", "JPY", date(2026, 11, 11))
    assert (rate.rate, rate.rate_date) == (Decimal("188.25"), date(2026, 11, 4))


async def test_yahoo_historical_with_no_bar_in_the_week_before_is_unsupported(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "GBPJPY=X",
        currency="JPY",
        rows=[
            ("2026-11-03", 190.1, 190.9, 189.8, float32(188.25), 0),
            ("2026-11-12", 190.1, 190.9, 189.8, float32(190.55), 0),
        ],
    )
    with pytest.raises(SymbolNotSupported):
        await provider.get_historical("GBP", "JPY", date(2026, 11, 11))


async def test_yahoo_is_not_asked_for_a_day_too_far_ahead_to_have_a_rate(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub, served: Served
) -> None:
    stub.add_history(
        "GBPJPY=X", currency="JPY", rows=[("2026-11-13", 1.3, 1.4, 1.2, float32(191.42), 0)]
    )
    # Today is the 15th. Seven days back from the 24th is the 17th, which has not begun
    # anywhere; nor has any day near the end of time.
    for day in (date(2026, 11, 24), date(2027, 1, 2), date.max):
        with pytest.raises(SymbolNotSupported):
            await provider.get_historical("GBP", "JPY", day)
    assert stub.history_calls == [] and yahoo.requests == 0 and served.throttle.count == 0
    # A day ahead whose week reaches back to days that have begun is asked for as usual.
    rate = await provider.get_historical("GBP", "JPY", date(2026, 11, 20))
    assert rate.rate_date == FRIDAY
    with pytest.raises(SymbolNotSupported):
        await provider.get_historical("GBP", "JPY", date.min)


async def test_yahoo_historical_passes_over_a_bar_without_a_close(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "GBPJPY=X",
        currency="JPY",
        rows=[
            ("2026-11-12", 190.1, 190.9, 189.8, float32(190.55), 0),
            ("2026-11-13", 190.6, 191.9, 190.2, None, 0),
        ],
    )
    rate = await provider.get_historical("GBP", "JPY", SATURDAY)
    assert (rate.rate, rate.rate_date) == (Decimal("190.55"), date(2026, 11, 12))


async def test_yahoo_historical_of_a_pair_priced_in_another_currency_is_unsupported(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "GBPJPY=X", currency="USD", rows=[("2026-11-13", 1.3, 1.4, 1.2, float32(1.31), 0)]
    )
    with pytest.raises(SymbolNotSupported):
        await provider.get_historical("GBP", "JPY", SATURDAY)


async def test_yahoo_historical_of_a_pair_it_does_not_know_is_unsupported(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    # No chart came, and asked what the pair is, Yahoo says it knows none such.
    with pytest.raises(SymbolNotSupported):
        await provider.get_historical("GBP", "JPY", SATURDAY)
    assert yahoo.asked() == [["GBPJPY=X"]]


async def test_yahoo_historical_refusal_and_outage(
    provider: YFinanceProvider, yahoo: StubYahoo, stub: Stub
) -> None:
    stub.fail("GBPJPY=X", YFRateLimitError())
    with pytest.raises(RateLimited):
        await provider.get_historical("GBP", "JPY", SATURDAY)
    # The chart got lost, and Yahoo cannot be asked what the pair is either.
    stub.errors.clear()
    stub.add_history(
        "GBPJPY=X", currency="JPY", rows=[("2026-11-13", 1.3, 1.4, 1.2, float32(191.42), 0)]
    )
    stub.lose_chart("GBPJPY=X")
    yahoo.error = ConnectionError("made-up failure")
    with pytest.raises(ProviderUnavailable):
        await provider.get_historical("GBP", "JPY", SATURDAY)
    # And when Yahoo does know the pair, a chart that got lost is still an outage.
    yahoo.error = None
    pair(yahoo, "GBPJPY=X", 191.42, "JPY")
    with pytest.raises(ProviderUnavailable):
        await provider.get_historical("GBP", "JPY", SATURDAY)


async def test_yahoo_historical_rate_is_dated_by_the_exchanges_own_day(
    provider: YFinanceProvider, stub: Stub
) -> None:
    assert chart_time().tzinfo is not None
    stub.add_history(
        "GBPJPY=X",
        currency="JPY",
        tz="Asia/Tokyo",
        rows=[("2026-11-13", 190.6, 191.9, 190.2, float32(191.42), 0)],
    )
    # Midnight in Tokyo is the day before in UTC; the bar is the 13th's all the same.
    rate = await provider.get_historical("GBP", "JPY", FRIDAY)
    assert rate.rate_date == FRIDAY
