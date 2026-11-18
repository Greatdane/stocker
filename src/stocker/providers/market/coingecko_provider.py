"""Prices of crypto coins from CoinGecko, for a user who has a Demo key of their own.

Its terms are part of this module's ``SPEC``, and the rest of Stocker reads them there:

- A credit, "Price data by CoinGecko" linking to its site, is shown beside every price
  that came from it.
- Its data is kept for a day at most (``storage`` is ``cache_24h``) and never written
  to price history: it has no history, split or dividend capability at all.
- It is asked for a price no more often than every five minutes
  (``quote_cache_seconds``). One request prices every coin asked for, so that is under
  nine thousand requests a month however many coins there are.

See https://www.coingecko.com/en/api_terms and, for the calls, the reference of the
Demo plan at https://docs.coingecko.com/demo/reference/simple-price (and
``search-data``, ``coins-id``, ``authentication`` beside it).

A symbol here is ``<coin id>:<currency in lower case>``, as in ``bitcoin:usd``. The
coin id is CoinGecko's own name for one coin. Tickers are not: two coins can share
one. So nothing derives a symbol from a ticker, and a search hit is only ever offered
for the user to link by hand.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote as percent_encoded

from stocker.clock import Clock
from stocker.domain.errors import (
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    SymbolNotSupported,
)
from stocker.domain.minor_units import major_currency_or_none
from stocker.domain.types import Quote, QuoteBatch, QuoteRequest, SearchHit, SymbolInfo
from stocker.providers.fx import usable_rate
from stocker.providers.http import JsonClient
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import Credit, ProviderContext, ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import DescribeProvider, QuoteProvider, SearchProvider

BASE = "https://api.coingecko.com/api/v3"
KEY_HEADER = "x-cg-demo-api-key"

# The most coins one request for prices may name, by CoinGecko's reference.
MAX_COINS = 515
# The currency a search hit is offered in. The user may link another.
SEARCH_CURRENCY = "usd"
# CoinGecko's own code, in the body of a refusal, for "not available on your plan".
_PLAN_RESTRICTED = 10005

_SEPARATOR = ":"


def _coin_and_currency(symbol: str) -> tuple[str, str]:
    """The coin id and the currency, as CoinGecko writes it, that ``symbol`` names.
    Raises ``SymbolNotSupported`` if it does not name one of each."""
    coin, found, currency = symbol.partition(_SEPARATOR)
    named = found and coin and currency and not any(c.isspace() or c == "," for c in symbol)
    if not named or currency != currency.lower() or _major(currency) is None:
        raise SymbolNotSupported(
            f"{CoinGeckoProvider.id}: {symbol!r} is not a coin id and a currency"
        )
    return coin, currency


def _major(currency: str) -> str | None:
    """The code of the currency CoinGecko calls ``currency``, or None if it is not a
    currency in its major unit."""
    return major_currency_or_none(currency.upper())


def _moment(seconds: object) -> datetime | None:
    """A moment given in whole seconds since 1970, or None if it is none."""
    if isinstance(seconds, bool) or not isinstance(seconds, Decimal | int):
        return None
    number = Decimal(seconds)
    if not number.is_finite() or number <= 0 or number != number.to_integral_value():
        return None
    try:
        return datetime.fromtimestamp(int(number), UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _plan_restricted(body: object) -> bool:
    if not isinstance(body, Mapping):
        return False
    status = body.get("status")
    codes = (
        body.get("error_code"),
        status.get("error_code") if isinstance(status, Mapping) else None,
    )
    return _PLAN_RESTRICTED in codes


class CoinGeckoProvider:
    id: ClassVar[str] = "coingecko"
    display_name: ClassVar[str] = "CoinGecko"
    # A coin that is always there, for trying a key on: one ``describe`` of it.
    probe_symbol: ClassVar[str] = "bitcoin:usd"
    requires_api_key: ClassVar[bool] = True

    def __init__(self, client: JsonClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock

    async def _get(self, path: str, params: Mapping[str, str]) -> Any:
        """What CoinGecko answers. A refusal that says the key's plan does not include
        what was asked for is ``CapabilityNotSupported``, whatever its status."""
        try:
            return await self._client.get(f"{BASE}{path}", params)
        except ProviderError as refused:
            if not _plan_restricted(refused.body):
                raise
            status, body = refused.status, refused.body
        missing = CapabilityNotSupported(f"{self.id}: HTTP {status}")
        missing.status, missing.body = status, body
        raise missing

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        """The price of each coin in its currency, as of the moment CoinGecko last
        updated it. One request for all of them, unless there are more coins than one
        request may name.

        A symbol that names no coin and currency, or that the answer has no price and
        time for, is ``SymbolNotSupported`` in ``failures``.
        """
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        wanted: dict[int, tuple[str, str]] = {}
        for request in requests:
            try:
                wanted[request.instrument_id] = _coin_and_currency(request.symbol)
            except SymbolNotSupported as error:
                failures[request.instrument_id] = error
        coins = sorted({coin for coin, _ in wanted.values()})
        currencies = ",".join(sorted({currency for _, currency in wanted.values()}))
        prices: dict[str, object] = {}
        for first in range(0, len(coins), MAX_COINS):
            body = await self._get(
                "/simple/price",
                {
                    "ids": ",".join(coins[first : first + MAX_COINS]),
                    "vs_currencies": currencies,
                    "include_last_updated_at": "true",
                    "precision": "full",
                },
            )
            if not isinstance(body, Mapping):
                raise ProviderUnavailable(f"{self.id}: the answer is not prices")
            prices.update(body)
        for instrument_id, (coin, currency) in wanted.items():
            entry = prices.get(coin)
            fields: Mapping[str, object] = entry if isinstance(entry, Mapping) else {}
            price = usable_rate(fields.get(currency))
            as_of = _moment(fields.get("last_updated_at"))
            code = _major(currency)
            if price is None or as_of is None or code is None:
                failures[instrument_id] = SymbolNotSupported(
                    f"{self.id}: no price for {coin} in {currency}"
                )
                continue
            quotes[instrument_id] = Quote(
                instrument_id=instrument_id,
                price=price,
                currency=code,
                prev_close=None,
                as_of=as_of,
                market_state=None,
                source=self.id,
            )
        return QuoteBatch(quotes=quotes, failures=failures)

    async def describe(self, symbol: str) -> SymbolInfo:
        """The coin ``symbol`` names, priced in the currency it names. Raises
        ``SymbolNotSupported`` if CoinGecko has no coin with that id."""
        coin, currency = _coin_and_currency(symbol)
        code = _major(currency)
        assert code is not None  # ``_coin_and_currency`` has checked it
        body = await self._get(
            f"/coins/{percent_encoded(coin, safe='')}",
            {
                "localization": "false",
                "tickers": "false",
                "market_data": "false",
                "sparkline": "false",
            },
        )
        name = body.get("name") if isinstance(body, Mapping) else None
        ticker = body.get("symbol") if isinstance(body, Mapping) else None
        if not isinstance(name, str) or not isinstance(ticker, str) or not name or not ticker:
            raise ProviderUnavailable(f"{self.id}: the answer is not a coin")
        return SymbolInfo(
            symbol=symbol,
            name=name,
            kind="crypto",
            currency=code,
            unit_scale=1,
            exchange_code=None,
            base_asset=ticker.upper(),
            source=self.id,
        )

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Up to ``limit`` coins that match ``query``, in CoinGecko's order, each as
        its price in ``SEARCH_CURRENCY``."""
        body = await self._get("/search", {"query": query})
        coins = body.get("coins") if isinstance(body, Mapping) else None
        if not isinstance(coins, list):
            raise ProviderUnavailable(f"{self.id}: the answer is not search results")
        hits: list[SearchHit] = []
        for coin in coins:
            if not isinstance(coin, Mapping):
                continue
            coin_id, name = coin.get("id"), coin.get("name")
            if isinstance(coin_id, str) and isinstance(name, str) and coin_id and name:
                hits.append(
                    SearchHit(
                        symbol=f"{coin_id}{_SEPARATOR}{SEARCH_CURRENCY}",
                        name=name,
                        kind="crypto",
                        exchange_code=None,
                        exchange_name=None,
                        source=self.id,
                    )
                )
        return hits[: max(limit, 0)]


def _build(context: ProviderContext) -> CoinGeckoProvider:
    headers = {} if context.api_key is None else {KEY_HEADER: context.api_key}
    client = JsonClient(CoinGeckoProvider.id, context.http, context.throttle, headers=headers)
    return CoinGeckoProvider(client, context.clock)


SPEC = ProviderSpec(
    id=CoinGeckoProvider.id,
    display_name=CoinGeckoProvider.display_name,
    requires_api_key=CoinGeckoProvider.requires_api_key,
    capabilities=frozenset({"quote", "describe", "search"}),
    factory=_build,
    # Far under the Demo plan's stated 100 calls a minute: every request counts
    # against the month's allowance too, a failed one included.
    limits=Limits(per_minute=10, burst=5),
    credit=Credit("Price data by CoinGecko", "https://www.coingecko.com", "beside_prices"),
    storage="cache_24h",
    redistributable=False,
    terms_url="https://www.coingecko.com/en/api_terms",
    quote_cache_seconds=300,
)

if TYPE_CHECKING:

    def _fulfils_the_contract(
        provider: CoinGeckoProvider,
    ) -> tuple[QuoteProvider, DescribeProvider, SearchProvider]:
        # Type-checked proof, never run.
        return provider, provider, provider
