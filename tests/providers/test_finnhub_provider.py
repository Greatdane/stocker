"""The Finnhub provider, against a made-up service: no test reaches the network.

Every symbol, name and number here is invented. The bodies have the shape of the
answers in Finnhub's published API specification.
"""

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fx_stubs import NOW, Served

from stocker.config import Settings
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import Dividend, QuoteRequest, Split
from stocker.providers.market.finnhub_provider import (
    LIST_KEPT,
    LIST_RETRY,
    SPEC,
    FinnhubProvider,
)
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderContext, load_registry

# Made up. It must never be seen in an address, an error or the log.
KEY = "test-key-not-real"

TRADED = 1794578400  # 13 November 2026, 14:00 UTC


def listing(symbol: str, *, currency: str = "USD", kind: str = "Common Stock") -> dict[str, str]:
    return {
        "currency": currency,
        "description": f"MADE-UP {symbol}",
        "displaySymbol": symbol,
        "mic": "XMAD",
        "symbol": symbol,
        "type": kind,
    }


LISTED = json.dumps(
    [
        listing("ZZZT"),
        listing("ZZZU"),
        listing("ZZZE", kind="ETP"),
        listing("ZZZP", currency="GBP"),
        listing("ZZZX", currency="GBX"),
        listing("ZZZN", currency="not a currency"),
        *(listing(f"ZZ{i}") for i in range(8)),
    ]
)
QUOTE = f'{{"c":12.34,"h":12.5,"l":12.0,"o":12.1,"pc":12.0,"t":{TRADED}}}'


class MovingClock:
    def __init__(self) -> None:
        self.moment = NOW

    def now(self) -> datetime:
        return self.moment


@pytest.fixture
def clock() -> MovingClock:
    return MovingClock()


@pytest.fixture
def served() -> Served:
    service = Served()
    service.answer("/stock/symbol", LISTED)
    service.answer("/quote", QUOTE)
    return service


def build(served: Served, clock: MovingClock, tmp_path: Path, http: httpx.AsyncClient) -> Any:
    return SPEC.factory(
        ProviderContext(
            settings=Settings(data_dir=tmp_path),
            clock=clock,
            throttle=served.throttle,
            http=http,
            api_key=KEY,
            exchanges=load_exchange_table(),
        )
    )


@pytest.fixture
def finnhub(served: Served, clock: MovingClock, tmp_path: Path) -> Any:
    return build(served, clock, tmp_path, served.http())


def paths(served: Served) -> list[str]:
    return [request.url.path.removeprefix("/api/v1") for request in served.requests]


def ask_for(*symbols: str) -> list[QuoteRequest]:
    return [QuoteRequest(instrument_id=i, symbol=s) for i, s in enumerate(symbols, start=1)]


# --- quotes ---------------------------------------------------------------------------


async def test_quote_takes_price_and_time_from_the_quote_and_currency_from_the_list(
    finnhub: Any, served: Served
) -> None:
    q = (await finnhub.get_quotes(ask_for("ZZZT"))).quotes[1]
    assert (q.price, q.prev_close, q.currency, q.source) == (
        Decimal("12.34"),
        Decimal("12.0"),
        "USD",
        "finnhub",
    )
    assert q.as_of == datetime.fromtimestamp(TRADED, UTC)
    assert q.market_state is None and q.extended_price is None
    assert paths(served) == ["/stock/symbol", "/quote"]
    assert served.requests[0].url.host == "finnhub.io"
    assert served.requests[0].url.params["exchange"] == "US"
    assert served.requests[1].url.params["symbol"] == "ZZZT"


async def test_the_list_of_symbols_is_asked_for_once_a_day(
    finnhub: Any, served: Served, clock: MovingClock
) -> None:
    await finnhub.get_quotes(ask_for("ZZZT", "ZZZU"))
    await finnhub.get_quotes(ask_for("ZZZT"))
    await finnhub.describe("ZZZT")
    assert paths(served).count("/stock/symbol") == 1
    assert paths(served).count("/quote") == 3

    clock.moment += LIST_KEPT
    await finnhub.get_quotes(ask_for("ZZZT"))
    assert paths(served).count("/stock/symbol") == 2


async def test_symbols_asked_together_fetch_the_list_once(finnhub: Any, served: Served) -> None:
    await asyncio.gather(finnhub.get_quotes(ask_for("ZZZT")), finnhub.describe("ZZZU"))
    assert paths(served).count("/stock/symbol") == 1


@pytest.mark.parametrize(
    "body",
    [
        '{"c":0,"h":0,"l":0,"o":0,"pc":0,"t":0}',
        '{"c":12.34,"pc":12.0,"t":0}',
        '{"c":12.34,"pc":12.0}',
        f'{{"c":0,"pc":12.0,"t":{TRADED}}}',
        f'{{"c":-1.5,"pc":12.0,"t":{TRADED}}}',
        f'{{"c":"12.34","pc":12.0,"t":{TRADED}}}',
        f'{{"c":12.34,"pc":12.0,"t":{TRADED}.5}}',
        f'{{"c":null,"t":{TRADED}}}',
        "[]",
    ],
)
async def test_a_quote_without_a_price_or_a_time_is_no_quote(
    finnhub: Any, served: Served, body: str
) -> None:
    served.answer("/quote", body)
    batch = await finnhub.get_quotes(ask_for("ZZZT"))
    assert batch.quotes == {}
    assert isinstance(batch.failures[1], SymbolNotSupported)


async def test_a_previous_close_that_is_no_price_is_left_out(finnhub: Any, served: Served) -> None:
    served.answer("/quote", f'{{"c":12,"pc":0,"t":{TRADED}}}')
    q = (await finnhub.get_quotes(ask_for("ZZZT"))).quotes[1]
    assert (q.price, q.prev_close) == (Decimal("12"), None)
    assert isinstance(q.price, Decimal)


async def test_a_symbol_that_is_not_listed_is_unknown_and_not_asked_about(
    finnhub: Any, served: Served
) -> None:
    batch = await finnhub.get_quotes(ask_for("NOPE", "ZZZT"))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    assert set(batch.quotes) == {2}
    assert paths(served).count("/quote") == 1
    for call in (finnhub.describe, finnhub.get_splits, finnhub.get_dividends):
        with pytest.raises(SymbolNotSupported):
            await call("NOPE")
    with pytest.raises(SymbolNotSupported):
        await finnhub.get_history("NOPE", "1d", NOW - timedelta(days=5), NOW)


@pytest.mark.parametrize("symbol", ["ZZZP", "ZZZX", "ZZZN"])
async def test_minor_unit_markets_are_refused_until_verified(
    finnhub: Any, served: Served, symbol: str
) -> None:
    # GBP may mean pence here; GBX and the third are no currency a price can be put in.
    batch = await finnhub.get_quotes(ask_for(symbol))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    with pytest.raises(SymbolNotSupported):
        await finnhub.describe(symbol)
    with pytest.raises(SymbolNotSupported):
        await finnhub.get_history(symbol, "1d", NOW - timedelta(days=5), NOW)
    with pytest.raises(SymbolNotSupported):
        await finnhub.get_dividends(symbol)
    assert paths(served) == ["/stock/symbol"]


async def test_nothing_asked_for_asks_nobody(finnhub: Any, served: Served) -> None:
    batch = await finnhub.get_quotes([])
    assert (batch.quotes, batch.failures) == ({}, {})
    assert served.requests == []


async def test_at_most_four_quotes_are_in_flight(
    served: Served, clock: MovingClock, tmp_path: Path
) -> None:
    flying = peak = 0

    async def slowly(request: httpx.Request) -> httpx.Response:
        nonlocal flying, peak
        flying += 1
        peak = max(peak, flying)
        await asyncio.sleep(0.001)
        flying -= 1
        return served.handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(slowly))
    finnhub = build(served, clock, tmp_path, http)
    batch = await finnhub.get_quotes(ask_for(*(f"ZZ{i}" for i in range(8))))
    assert len(batch.quotes) == 8
    assert peak == 4


# --- the key, and what the service refuses ------------------------------------------


async def test_the_key_travels_in_a_header_and_never_in_the_url_or_errors(
    finnhub: Any, served: Served, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await finnhub.get_quotes(ask_for("ZZZT"))
    served.answer("/stock/split", "{}", status=403)
    served.answer("/search", "{}", status=500)
    errors = []
    for call in (finnhub.get_splits("ZZZT"), finnhub.search("made-up")):
        with pytest.raises((CapabilityNotSupported, ProviderUnavailable)) as raised:
            await call
        errors.append(raised.value)
    assert len(served.requests) == 4
    for request in served.requests:
        assert request.headers["X-Finnhub-Token"] == KEY
        assert KEY not in str(request.url)
        assert "token" not in request.url.params
    for error in errors:
        assert KEY not in f"{error} {error!r} {error.__cause__!r} {error.__context__!r}"
    assert KEY not in caplog.text
    assert KEY not in f"{finnhub!r} {vars(finnhub)!r}"


async def test_401_is_a_bad_key_and_403_is_a_missing_capability(
    finnhub: Any, served: Served
) -> None:
    await finnhub.get_quotes(ask_for("ZZZT"))  # the list is in hand from here on

    served.answer("/stock/split", '{"error":"made-up refusal"}', status=403)
    with pytest.raises(CapabilityNotSupported) as missing:
        await finnhub.get_splits("ZZZT")
    assert missing.value.status == 403
    assert str(missing.value) == "finnhub: HTTP 403"

    # A 403 for one symbol's quote says nothing about the next symbol's.
    served.answer("/quote?symbol=ZZZU", "{}", status=403)
    batch = await finnhub.get_quotes(ask_for("ZZZU", "ZZZT"))
    assert isinstance(batch.failures[1], CapabilityNotSupported)
    assert set(batch.quotes) == {2}

    served.answer("/stock/split", "{}", status=401)
    with pytest.raises(AuthError):
        await finnhub.get_splits("ZZZT")
    served.answer("/quote", "{}", status=401)
    with pytest.raises(AuthError):
        await finnhub.get_quotes(ask_for("ZZZT"))


async def test_429_is_rate_limited(finnhub: Any, served: Served) -> None:
    await finnhub.get_quotes(ask_for("ZZZT"))
    served.requests.clear()
    served.refuse(retry_after="30")
    with pytest.raises(RateLimited) as refused:
        await finnhub.get_quotes(ask_for(*(f"ZZ{i}" for i in range(8))))
    assert refused.value.retry_after == timedelta(seconds=30)
    # Nothing more is sent once it has refused: only what was already on its way.
    assert len(served.requests) <= 4
    for call in (finnhub.get_splits("ZZZT"), finnhub.search("made-up")):
        with pytest.raises(RateLimited):
            await call


async def test_a_refused_list_of_symbols_is_a_refusal(finnhub: Any, served: Served) -> None:
    served.refuse()
    with pytest.raises(RateLimited):
        await finnhub.get_quotes(ask_for("ZZZT"))
    with pytest.raises(RateLimited):
        await finnhub.describe("ZZZT")


async def test_an_outage_is_reported_for_each_symbol(finnhub: Any, served: Served) -> None:
    await finnhub.get_quotes(ask_for("ZZZT"))
    served.error = httpx.ConnectError("no route to the made-up host")
    batch = await finnhub.get_quotes(ask_for("ZZZT", "ZZZU"))
    assert batch.quotes == {}
    assert all(isinstance(batch.failures[i], ProviderUnavailable) for i in (1, 2))


@pytest.mark.parametrize("body", ["{}", "[]", '[{"symbol":7}]', '{"error":"made up"}'])
async def test_a_list_that_lists_nothing_is_an_outage_and_is_not_kept(
    finnhub: Any, served: Served, body: str
) -> None:
    served.answer("/stock/symbol", body)
    with pytest.raises(ProviderUnavailable):
        await finnhub.get_quotes(ask_for("ZZZT"))
    served.answer("/stock/symbol", LISTED)
    assert set((await finnhub.get_quotes(ask_for("ZZZT"))).quotes) == {1}


# --- describe and search ------------------------------------------------------------


async def test_describe_is_read_from_the_list(finnhub: Any, served: Served) -> None:
    share = await finnhub.describe("ZZZT")
    assert share.model_dump() == {
        "symbol": "ZZZT",
        "name": "MADE-UP ZZZT",
        "kind": "share",
        "currency": "USD",
        "unit_scale": 1,
        "exchange_code": "XMAD",
        "base_asset": None,
        "source": "finnhub",
    }
    assert (await finnhub.describe("ZZZE")).kind == "etf"
    assert paths(served) == ["/stock/symbol"]


async def test_search_keeps_shares_and_etfs(finnhub: Any, served: Served) -> None:
    served.answer(
        "/search",
        json.dumps(
            {
                "count": 5,
                "result": [
                    {"description": "MADE-UP INC", "symbol": "ZZZT", "type": "Common Stock"},
                    {"description": "MADE-UP WARRANT", "symbol": "ZZZT.WS", "type": "Warrant"},
                    {"description": "MADE-UP FUND", "symbol": "ZZZE", "type": "ETP"},
                    {"description": "", "symbol": "ZZZU", "type": "Common Stock"},
                    {"description": "MADE-UP TWO", "symbol": "ZZZU", "type": "Common Stock"},
                ],
            }
        ),
    )
    hits = await finnhub.search("made-up")
    assert [(h.symbol, h.name, h.kind, h.source) for h in hits] == [
        ("ZZZT", "MADE-UP INC", "share", "finnhub"),
        ("ZZZE", "MADE-UP FUND", "etf", "finnhub"),
        ("ZZZU", "MADE-UP TWO", "share", "finnhub"),
    ]
    assert all(h.exchange_code is None and h.exchange_name is None for h in hits)
    assert served.requests[-1].url.params["q"] == "made-up"
    assert served.requests[-1].url.params["exchange"] == "US"
    assert len(await finnhub.search("made-up", limit=2)) == 2

    served.answer("/search", '{"count":0,"result":[]}')
    assert await finnhub.search("nothing") == []
    served.answer("/search", '{"count":0}')
    with pytest.raises(ProviderUnavailable):
        await finnhub.search("nothing")


# --- splits, dividends and history --------------------------------------------------


async def test_splits_and_dividends(finnhub: Any, served: Served) -> None:
    served.answer(
        "/stock/split",
        json.dumps(
            [
                {"symbol": "ZZZT", "date": "2022-08-25", "fromFactor": 1, "toFactor": 3},
                {"symbol": "ZZZT", "date": "2019-03-04", "fromFactor": 10, "toFactor": 1},
                {"symbol": "ZZZT", "date": "2020-02-03", "fromFactor": 2.0, "toFactor": 3.0},
                {"symbol": "ZZZT", "date": "2021-01-04", "fromFactor": 1, "toFactor": 1},
                {"symbol": "ZZZT", "date": "2021-02-04", "fromFactor": 0, "toFactor": 3},
                {"symbol": "ZZZT", "date": "not a day", "fromFactor": 1, "toFactor": 2},
                "not a split",
            ]
        ),
    )
    assert await finnhub.get_splits("ZZZT") == [
        Split(ex_date=date(2019, 3, 4), ratio_from=10, ratio_to=1, source="finnhub"),
        Split(ex_date=date(2020, 2, 3), ratio_from=2, ratio_to=3, source="finnhub"),
        Split(ex_date=date(2022, 8, 25), ratio_from=1, ratio_to=3, source="finnhub"),
    ]
    asked = served.requests[-1].url.params
    assert (asked["symbol"], asked["from"], asked["to"]) == ("ZZZT", "1970-01-01", "2026-11-15")

    await finnhub.get_splits("ZZZT", since=date(2021, 6, 1))
    assert served.requests[-1].url.params["from"] == "2021-06-01"

    served.answer(
        "/stock/dividend",
        json.dumps(
            [
                {
                    "symbol": "ZZZT",
                    "date": "2026-06-05",
                    "amount": 0.24,
                    "adjustedAmount": 0.08,
                    "currency": "USD",
                },
                {"symbol": "ZZZT", "date": "2026-06-04", "amount": 0.24, "currency": "GBP"},
                {"symbol": "ZZZT", "date": "2026-03-05", "amount": 0, "currency": "USD"},
                {"symbol": "ZZZT", "date": "2025-12-05", "amount": 1, "currency": "USD"},
            ],
        ),
    )
    # ``amount``, never ``adjustedAmount``.
    assert await finnhub.get_dividends("ZZZT", since=date(2025, 1, 1)) == [
        Dividend(ex_date=date(2025, 12, 5), amount=Decimal("1"), currency="USD", source="finnhub"),
        Dividend(
            ex_date=date(2026, 6, 5), amount=Decimal("0.24"), currency="USD", source="finnhub"
        ),
    ]
    assert served.requests[-1].url.params["from"] == "2025-01-01"

    served.answer("/stock/split", "{}")
    with pytest.raises(ProviderUnavailable):
        await finnhub.get_splits("ZZZT")


def candles(**changed: Any) -> str:
    day = int(datetime(2026, 11, 10, 5, tzinfo=UTC).timestamp())  # midnight in New York
    body: dict[str, Any] = {
        "s": "ok",
        "t": [day, day + 86400, day + 2 * 86400],
        "o": [12.1, 13.1, 14.1],
        "h": [12.5, 13.5, 14.5],
        "l": [12, 13, 14],
        "c": [12.34, 13.34, 14.34],
        "v": [1000, 2000.0, 3000.5],
    }
    return json.dumps({**body, **changed})


async def test_daily_candles_become_bars(finnhub: Any, served: Served) -> None:
    start, end = datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 12, tzinfo=UTC)
    served.answer("/stock/candle", candles())
    series = await finnhub.get_history("ZZZT", "1d", start, end)
    assert (series.symbol, series.interval, series.currency, series.source) == (
        "ZZZT",
        "1d",
        "USD",
        "finnhub",
    )
    assert series.adjusted_through == NOW.date()
    assert [bar.ts for bar in series.bars] == [
        datetime(2026, 11, 10 + i, tzinfo=UTC) for i in range(3)
    ]
    first = series.bars[0]
    assert (first.open, first.high, first.low, first.close) == (
        Decimal("12.1"),
        Decimal("12.5"),
        Decimal("12"),
        Decimal("12.34"),
    )
    assert [bar.volume for bar in series.bars] == [1000, 2000, None]
    asked = served.requests[-1].url.params
    assert (asked["symbol"], asked["resolution"]) == ("ZZZT", "D")
    assert (asked["from"], asked["to"]) == (str(int(start.timestamp())), str(int(end.timestamp())))

    # A bar outside what was asked for is left out, and a bar without a price is a gap.
    served.answer("/stock/candle", candles(c=[12.34, 0, 14.34]))
    series = await finnhub.get_history("ZZZT", "1d", start, end - timedelta(days=1))
    assert [bar.ts.day for bar in series.bars] == [10]

    served.answer("/stock/candle", '{"s":"no_data"}')
    assert (await finnhub.get_history("ZZZT", "1d", start, end)).bars == ()


@pytest.mark.parametrize(
    "mic,moment,day",
    [
        # 21:00 in New York: the next day has begun in UTC, and not at the exchange.
        ("XNYS", datetime(2026, 11, 16, 2, 0, tzinfo=UTC), date(2026, 11, 15)),
        # 03:00 in New York: the same day there as in UTC.
        ("XNYS", datetime(2026, 11, 16, 8, 0, tzinfo=UTC), date(2026, 11, 16)),
        # An exchange the table does not have: the day that has begun everywhere.
        ("ZZZZ", datetime(2026, 11, 16, 8, 0, tzinfo=UTC), date(2026, 11, 15)),
        ("", datetime(2026, 11, 16, 8, 0, tzinfo=UTC), date(2026, 11, 15)),
    ],
)
async def test_history_is_adjusted_through_the_day_at_the_exchange(
    finnhub: Any, served: Served, clock: MovingClock, mic: str, moment: datetime, day: date
) -> None:
    served.answer("/stock/symbol", json.dumps([{**listing("ZZZT"), "mic": mic}]))
    served.answer("/stock/candle", candles())
    clock.moment = moment
    start, end = datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 12, tzinfo=UTC)

    series = await finnhub.get_history("ZZZT", "1d", start, end)

    assert series.adjusted_through == day


@pytest.mark.parametrize(
    "body",
    [candles(s="error"), candles(v=[1000]), candles(t="soon"), candles(t=[1.5, 2, 3]), "[]"],
)
async def test_candles_that_cannot_be_read_are_an_outage(
    finnhub: Any, served: Served, body: str
) -> None:
    served.answer("/stock/candle", body)
    with pytest.raises(ProviderUnavailable):
        await finnhub.get_history("ZZZT", "1d", NOW - timedelta(days=9), NOW)


@pytest.mark.parametrize("interval", ["5m", "30m"])
async def test_intraday_history_is_not_offered(finnhub: Any, served: Served, interval: str) -> None:
    with pytest.raises(CapabilityNotSupported):
        await finnhub.get_history("ZZZT", interval, NOW - timedelta(days=1), NOW)
    assert served.requests == []


# --- what a key can do --------------------------------------------------------------


def serve_everything(served: Served) -> None:
    served.answer("/search", '{"count":0,"result":[]}')
    served.answer("/stock/split", "[]")
    served.answer("/stock/dividend", "[]")
    served.answer("/stock/candle", '{"s":"no_data"}')


async def test_probe_reports_what_the_key_can_do(finnhub: Any, served: Served) -> None:
    serve_everything(served)
    assert await finnhub.probe() == SPEC.capabilities
    assert sorted(paths(served)) == [
        "/quote",
        "/search",
        "/stock/candle",
        "/stock/split",
        "/stock/symbol",
    ]
    assert {r.url.params.get("symbol", "AAPL") for r in served.requests} == {"AAPL"}

    served.answer("/stock/candle", "{}", status=403)
    served.answer("/stock/dividend", "{}", status=403)
    assert await finnhub.probe() == frozenset({"quote", "describe", "search", "splits"})


async def test_probe_with_a_bad_key_reports_nothing(finnhub: Any, served: Served) -> None:
    served.everything = httpx.Response(401, content=b'{"error":"made-up refusal"}')
    assert await finnhub.probe() == frozenset()
    # One refusal of the key is enough: the rest are not asked.
    assert len(served.requests) == 1


async def test_probe_does_not_take_an_outage_for_a_missing_capability(
    finnhub: Any, served: Served
) -> None:
    serve_everything(served)
    served.answer("/search", "{}", status=500)
    assert await finnhub.probe() == SPEC.capabilities


async def test_check_tells_what_worked_from_what_was_refused_and_what_was_not_tried(
    finnhub: Any, served: Served
) -> None:
    serve_everything(served)
    served.answer("/stock/candle", "{}", status=403)
    served.answer("/search", "{}", status=500)
    served.answer("/stock/split", "{}", status=429)
    check = await finnhub.check()
    assert not check.key_refused
    assert check.outcomes == {
        "quote": "confirmed",
        "describe": "confirmed",
        "search": "unchecked",
        "splits": "unchecked",
        "history_daily": "refused",
    }


async def test_check_with_nothing_reachable_confirms_nothing(finnhub: Any, served: Served) -> None:
    served.everything = httpx.Response(503, content=b"{}")
    check = await finnhub.check()
    assert not check.key_refused
    assert set(check.outcomes.values()) == {"unchecked"}
    assert set(check.outcomes) == SPEC.capabilities


async def test_check_with_a_bad_key_says_the_key_was_refused(finnhub: Any, served: Served) -> None:
    served.everything = httpx.Response(401, content=b'{"error":"made-up refusal"}')
    check = await finnhub.check()
    assert check.key_refused and set(check.outcomes.values()) == {"refused"}
    assert len(served.requests) == 1


# --- what it declares ---------------------------------------------------------------


def test_finnhub_terms_are_on_its_spec() -> None:
    spec = load_registry().get("finnhub")
    assert spec is SPEC
    assert (spec.display_name, spec.requires_api_key) == ("Finnhub", True)
    assert spec.limits == Limits(per_minute=50, burst=10)
    assert spec.terms_url == "https://finnhub.io/terms-of-service"
    assert spec.enabled_by_default is True
    assert spec.redistributable is False
    assert spec.storage == "permanent" and spec.credit is None
    assert (FinnhubProvider.id, FinnhubProvider.requires_api_key) == ("finnhub", True)
    # Dividends are built but not offered: which basis they are on is not established.
    assert spec.capabilities == {"quote", "describe", "search", "splits", "history_daily"}
    assert callable(FinnhubProvider.get_dividends)
    # Market value and price to earnings are neither built nor offered.
    assert not hasattr(FinnhubProvider, "get_fundamentals")


# --- a list that cannot be fetched again ---------------------------------------------


def break_the_list(served: Served, how: str) -> None:
    if how == "timeout":
        served.error = httpx.ReadTimeout("the made-up host is slow")
    elif how == "empty":
        served.answer("/stock/symbol", "[]")
    else:
        served.answer("/stock/symbol", "made-up refusal", status=int(how))


def list_requests(served: Served) -> int:
    return paths(served).count("/stock/symbol")


@pytest.mark.parametrize("how", ["502", "timeout", "empty", "429", "401"])
async def test_a_list_past_its_day_is_used_when_it_cannot_be_fetched_again(
    finnhub: Any,
    served: Served,
    clock: MovingClock,
    caplog: pytest.LogCaptureFixture,
    how: str,
) -> None:
    await finnhub.describe("ZZZT")
    clock.moment += LIST_KEPT
    break_the_list(served, how)

    caplog.set_level(logging.WARNING)
    for _ in range(3):
        assert (await finnhub.describe("ZZZT")).currency == "USD"
        with pytest.raises(SymbolNotSupported):
            await finnhub.describe("NOPE")
    # One attempt, and one warning, however often the list is needed.
    assert list_requests(served) == 2
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "finnhub" in warnings[0].getMessage()
    assert KEY not in caplog.text and "http" not in caplog.text.lower()

    # No second attempt until the wait is over, then one, and still no second warning.
    clock.moment += LIST_RETRY - timedelta(seconds=1)
    await finnhub.describe("ZZZT")
    assert list_requests(served) == 2
    clock.moment += timedelta(seconds=1)
    await finnhub.describe("ZZZT")
    await finnhub.describe("ZZZT")
    assert list_requests(served) == 3
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1


async def test_a_quote_goes_ahead_on_the_list_in_hand_when_the_new_one_is_refused(
    finnhub: Any, served: Served, clock: MovingClock
) -> None:
    await finnhub.get_quotes(ask_for("ZZZT"))
    clock.moment += LIST_KEPT
    served.answer("/stock/symbol", "made-up refusal", status=429, headers={"Retry-After": "60"})
    batch = await finnhub.get_quotes(ask_for("ZZZT", "ZZZU"))
    assert set(batch.quotes) == {1, 2} and batch.failures == {}


async def test_a_list_fetched_again_replaces_the_old_one_and_the_next_failure_is_logged(
    finnhub: Any, served: Served, clock: MovingClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    await finnhub.describe("ZZZT")
    clock.moment += LIST_KEPT
    served.answer("/stock/symbol", "made-up outage", status=502)
    await finnhub.describe("ZZZT")

    clock.moment += LIST_RETRY
    served.answer("/stock/symbol", json.dumps([listing("ZZZNEW")]))
    assert (await finnhub.describe("ZZZNEW")).currency == "USD"
    with pytest.raises(SymbolNotSupported):
        await finnhub.describe("ZZZT")
    # The new list is good for its own day.
    clock.moment += LIST_KEPT - timedelta(seconds=1)
    await finnhub.describe("ZZZNEW")
    assert list_requests(served) == 3

    clock.moment += timedelta(seconds=1)
    served.answer("/stock/symbol", "made-up outage", status=502)
    await finnhub.describe("ZZZNEW")
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2


@pytest.mark.parametrize("how", ["502", "timeout", "empty", "429"])
async def test_with_no_list_in_hand_the_failure_is_raised_each_time(
    finnhub: Any, served: Served, how: str
) -> None:
    break_the_list(served, how)
    for _ in range(2):
        with pytest.raises(RateLimited if how == "429" else ProviderUnavailable):
            await finnhub.describe("ZZZT")
    assert list_requests(served) == 2
