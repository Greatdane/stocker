"""The CoinGecko provider, against a made-up service: no test reaches the network.

Every coin, name and number here is invented. The bodies have the shape of the
answers in CoinGecko's reference for its Demo plan.
"""

import json
import logging
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fx_stubs import FixedClock, Served

from stocker.config import Settings
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import QuoteRequest
from stocker.providers.market.coingecko_provider import MAX_COINS, SPEC, CoinGeckoProvider
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import Credit, ProviderContext, load_registry
from stocker.services.provider_config import DEFAULT_CHAINS

# Made up. It must never be seen in an address, an error or the log.
KEY = "test-key-not-real"

UPDATED = 1794578400  # 13 November 2026, 14:00 UTC
PRICES = json.dumps(
    {
        "madeupcoin": {"usd": 12.34, "last_updated_at": UPDATED},
        "othercoin": {"eur": 0.00000433, "last_updated_at": UPDATED},
    }
)


@pytest.fixture
def served() -> Served:
    service = Served()
    service.answer("/simple/price", PRICES)
    return service


@pytest.fixture
def coingecko(served: Served, tmp_path: Path) -> Any:
    return SPEC.factory(
        ProviderContext(
            settings=Settings(data_dir=tmp_path),
            clock=FixedClock(),
            throttle=served.throttle,
            http=served.http(),
            api_key=KEY,
            exchanges=load_exchange_table(),
        )
    )


def ask_for(*symbols: str) -> list[QuoteRequest]:
    return [QuoteRequest(instrument_id=i, symbol=s) for i, s in enumerate(symbols, start=1)]


async def test_many_coins_cost_one_request(coingecko: Any, served: Served) -> None:
    batch = await coingecko.get_quotes(ask_for("madeupcoin:usd", "othercoin:eur"))
    assert batch.failures == {}
    assert batch.quotes[1].price == Decimal("12.34") and batch.quotes[1].currency == "USD"
    assert batch.quotes[2].price == Decimal("0.00000433") and batch.quotes[2].source == "coingecko"
    assert batch.quotes[2].currency == "EUR"
    assert batch.quotes[1].as_of == datetime.fromtimestamp(UPDATED, UTC)
    assert batch.quotes[1].prev_close is None and batch.quotes[1].market_state is None
    assert len(served.requests) == 1
    url = served.requests[0].url
    assert (url.host, url.path) == ("api.coingecko.com", "/api/v3/simple/price")
    assert dict(url.params) == {
        "ids": "madeupcoin,othercoin",
        "vs_currencies": "eur,usd",
        "include_last_updated_at": "true",
        "precision": "full",
    }


async def test_one_coin_asked_for_twice_is_named_once(coingecko: Any, served: Served) -> None:
    batch = await coingecko.get_quotes(ask_for("madeupcoin:usd", "madeupcoin:usd"))
    assert set(batch.quotes) == {1, 2}
    assert served.requests[0].url.params["ids"] == "madeupcoin"


async def test_more_coins_than_one_request_may_name_are_asked_for_in_parts(
    coingecko: Any, served: Served
) -> None:
    coins = [f"coin{i}" for i in range(MAX_COINS + 1)]
    served.answer(
        "/simple/price",
        json.dumps({coin: {"usd": 2, "last_updated_at": UPDATED} for coin in coins}),
    )
    batch = await coingecko.get_quotes(ask_for(*(f"{coin}:usd" for coin in coins)))
    assert len(batch.quotes) == MAX_COINS + 1
    assert [len(r.url.params["ids"].split(",")) for r in served.requests] == [MAX_COINS, 1]


async def test_missing_coin_or_currency_is_unsupported(coingecko: Any, served: Served) -> None:
    batch = await coingecko.get_quotes(
        ask_for("madeupcoin:usd", "nosuchcoin:usd", "madeupcoin:eur", "othercoin:eur")
    )
    assert set(batch.quotes) == {1, 4}
    assert isinstance(batch.failures[2], SymbolNotSupported)
    assert isinstance(batch.failures[3], SymbolNotSupported)


@pytest.mark.parametrize(
    "entry",
    [
        '{"usd": 0, "last_updated_at": 1794578400}',
        '{"usd": null, "last_updated_at": 1794578400}',
        '{"usd": "12.34", "last_updated_at": 1794578400}',
        '{"usd": -2.5, "last_updated_at": 1794578400}',
        '{"usd": 12.34}',
        '{"usd": 12.34, "last_updated_at": 0}',
        '{"usd": 12.34, "last_updated_at": null}',
        '{"usd": 12.34, "last_updated_at": 1794578400.5}',
        "[]",
    ],
)
async def test_a_price_without_a_number_or_a_time_is_no_quote(
    coingecko: Any, served: Served, entry: str
) -> None:
    served.answer("/simple/price", f'{{"madeupcoin": {entry}}}')
    batch = await coingecko.get_quotes(ask_for("madeupcoin:usd"))
    assert batch.quotes == {}
    assert isinstance(batch.failures[1], SymbolNotSupported)


async def test_a_time_written_as_a_number_with_a_point_is_read(
    coingecko: Any, served: Served
) -> None:
    served.answer(
        "/simple/price", f'{{"madeupcoin": {{"usd": 3, "last_updated_at": {UPDATED}.0}}}}'
    )
    quote = (await coingecko.get_quotes(ask_for("madeupcoin:usd"))).quotes[1]
    assert quote.as_of == datetime.fromtimestamp(UPDATED, UTC)
    assert isinstance(quote.price, Decimal) and quote.price == 3


@pytest.mark.parametrize(
    "symbol",
    [
        "madeupcoin",
        "madeupcoin:",
        ":usd",
        "madeupcoin:usd:eur",
        "madeupcoin:USD",
        "madeupcoin:gbx",
        "madeupcoin:zzz",
        "made,upcoin:usd",
        "made upcoin:usd",
        "MADEUP-USD",
    ],
)
async def test_symbol_without_a_currency_part_is_unsupported(
    coingecko: Any, served: Served, symbol: str
) -> None:
    batch = await coingecko.get_quotes(ask_for(symbol))
    assert isinstance(batch.failures[1], SymbolNotSupported)
    with pytest.raises(SymbolNotSupported):
        await coingecko.describe(symbol)
    # Nothing is asked about a symbol that names no coin and currency.
    assert served.requests == []


async def test_nothing_asked_for_asks_nobody(coingecko: Any, served: Served) -> None:
    batch = await coingecko.get_quotes([])
    assert (batch.quotes, batch.failures) == ({}, {})
    assert served.requests == []


async def test_the_key_travels_in_the_demo_header(
    coingecko: Any, served: Served, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await coingecko.get_quotes(ask_for("madeupcoin:usd"))
    served.answer("/search", "{}", status=500)
    with pytest.raises(ProviderUnavailable) as raised:
        await coingecko.search("made-up")
    for request in served.requests:
        assert request.headers["x-cg-demo-api-key"] == KEY
        assert KEY not in str(request.url)
        assert "x_cg_demo_api_key" not in request.url.params
    error = raised.value
    assert KEY not in f"{error} {error!r} {error.__cause__!r} {error.__context__!r}"
    assert KEY not in caplog.text
    assert KEY not in f"{coingecko!r} {vars(coingecko)!r}"


@pytest.mark.parametrize(
    "body",
    [
        '{"status":{"error_code":10005,"error_message":"made-up: not on this plan"}}',
        '{"error_code":10005,"error_message":"made-up: not on this plan"}',
    ],
)
@pytest.mark.parametrize("status", [401, 403, 400])
async def test_plan_restricted_is_a_missing_capability(
    coingecko: Any, served: Served, body: str, status: int
) -> None:
    served.everything = httpx.Response(status, content=body.encode())
    for call in (
        coingecko.get_quotes(ask_for("madeupcoin:usd")),
        coingecko.search("made-up"),
        coingecko.describe("madeupcoin:usd"),
    ):
        with pytest.raises(CapabilityNotSupported) as missing:
            await call
        assert str(missing.value) == f"coingecko: HTTP {status}"
        assert missing.value.status == status


async def test_other_refusals_stay_what_they_are(coingecko: Any, served: Served) -> None:
    served.everything = httpx.Response(401, content=b'{"status":{"error_code":10002}}')
    with pytest.raises(AuthError):
        await coingecko.get_quotes(ask_for("madeupcoin:usd"))
    served.refuse(retry_after="60")
    with pytest.raises(RateLimited):
        await coingecko.get_quotes(ask_for("madeupcoin:usd"))
    served.everything = None
    served.error = httpx.ConnectError("no route to the made-up host")
    with pytest.raises(ProviderUnavailable):
        await coingecko.get_quotes(ask_for("madeupcoin:usd"))
    served.error = None
    served.answer("/simple/price", "[]")
    with pytest.raises(ProviderUnavailable):
        await coingecko.get_quotes(ask_for("madeupcoin:usd"))


async def test_search_and_describe(coingecko: Any, served: Served) -> None:
    served.answer(
        "/search",
        json.dumps(
            {
                "coins": [
                    {"id": "madeupcoin", "name": "Made-up Coin", "symbol": "MUC"},
                    {"id": "madeupcoin-2", "name": "Made-up Coin Two", "symbol": "MUC"},
                    {"id": "", "name": "No id", "symbol": "NID"},
                    {"id": "noname", "symbol": "NNM"},
                    "not a coin",
                ],
                "exchanges": [{"id": "made_up_exchange", "name": "Made-up Exchange"}],
                "icos": [],
                "categories": [],
                "nfts": [],
            }
        ),
    )
    hits = await coingecko.search("made-up")
    assert [hit.model_dump() for hit in hits] == [
        {
            "symbol": f"{coin}:usd",
            "name": name,
            "kind": "crypto",
            "exchange_code": None,
            "exchange_name": None,
            "source": "coingecko",
        }
        for coin, name in (("madeupcoin", "Made-up Coin"), ("madeupcoin-2", "Made-up Coin Two"))
    ]
    assert served.requests[-1].url.params["query"] == "made-up"
    assert len(await coingecko.search("made-up", limit=1)) == 1
    served.answer("/search", '{"exchanges":[]}')
    with pytest.raises(ProviderUnavailable):
        await coingecko.search("made-up")

    served.answer(
        "/coins/madeupcoin", '{"id":"madeupcoin","symbol":"muc","name":"Made-up Coin","links":{}}'
    )
    info = await coingecko.describe("madeupcoin:eur")
    assert info.model_dump() == {
        "symbol": "madeupcoin:eur",
        "name": "Made-up Coin",
        "kind": "crypto",
        "currency": "EUR",
        "unit_scale": 1,
        "exchange_code": None,
        "base_asset": "MUC",
        "source": "coingecko",
    }
    asked = served.requests[-1].url
    assert asked.path == "/api/v3/coins/madeupcoin"
    assert dict(asked.params) == {
        "localization": "false",
        "tickers": "false",
        "market_data": "false",
        "sparkline": "false",
    }

    with pytest.raises(SymbolNotSupported):
        await coingecko.describe("nosuchcoin:eur")  # the made-up service answers 404
    served.answer("/coins/namelesscoin", '{"id":"namelesscoin","symbol":"nmc"}')
    with pytest.raises(ProviderUnavailable):
        await coingecko.describe("namelesscoin:eur")


async def test_a_coin_id_cannot_reach_another_address(coingecko: Any, served: Served) -> None:
    served.answer("/coins/", '{"id":"x","symbol":"x","name":"X"}')
    await coingecko.describe("../simple/price?ids=x#:usd")
    assert served.requests[-1].url.raw_path.startswith(b"/api/v3/coins/..%2Fsimple%2Fprice%3F")


def test_coingecko_terms_are_on_its_spec() -> None:
    spec = load_registry().get("coingecko")
    assert spec is SPEC
    assert spec.storage == "cache_24h" and spec.quote_cache_seconds == 300 and spec.requires_api_key
    assert spec.credit == Credit(
        "Price data by CoinGecko", "https://www.coingecko.com", "beside_prices"
    )
    unoffered = {"history_daily", "history_intraday", "splits", "dividends", "fundamentals"}
    assert not unoffered & spec.capabilities
    assert spec.capabilities == {"quote", "describe", "search"}
    assert spec.limits == Limits(per_minute=10, burst=5)
    assert spec.terms_url == "https://www.coingecko.com/en/api_terms"
    assert spec.display_name == "CoinGecko"
    assert spec.redistributable is False
    assert (CoinGeckoProvider.id, CoinGeckoProvider.requires_api_key) == ("coingecko", True)
    for method in (
        "get_history",
        "get_splits",
        "get_dividends",
        "get_fundamentals",
        "get_rates",
        "get_historical",
    ):
        assert not hasattr(CoinGeckoProvider, method)


def test_coingecko_is_in_no_default_chain() -> None:
    for chain in DEFAULT_CHAINS.values():
        assert not {"coingecko", "finnhub", "open_er_api"} & set(chain)


def test_no_coin_is_guessed_from_a_ticker() -> None:
    # Two coins can share a ticker. Nothing can turn an instrument's ticker into a
    # CoinGecko symbol: neither the spec's formats nor the table of exchanges has one.
    assert dict(SPEC.pseudo_formats) == {}
    table = load_exchange_table()
    assert all("coingecko" not in exchange.symbols for exchange in table.all())
