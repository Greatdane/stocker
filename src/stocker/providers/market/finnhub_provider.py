"""Market data from Finnhub, for a user who has a key of their own.

What a key may ask for depends on its plan, and the plans change. So the provider
carries no list of what is free: ``probe`` asks once for each thing it can do and
reports what the key was let do, and only that is used.

Built from Finnhub's published API specification
(https://finnhub.io/static/swagger.json), which says:

- The key goes in the header ``X-Finnhub-Token``. Nothing here puts it in an address.
- ``/quote`` serves stocks listed in the United States, and names no currency. The
  currency a symbol is priced in is in the list of symbols, ``/stock/symbol``. (The
  ``currency`` of a company's profile is the one its accounts are filed in, which for
  a foreign company listed in New York is another.) So the list is fetched once a day
  and a symbol that is not in it is not served.
- Daily candles are adjusted for splits, and intraday ones are not: only daily history
  is offered.
- A dividend has an ``amount`` and an ``adjustedAmount``. Nothing says what the second
  is adjusted for, nor in so many words that the first is what was paid. Until someone
  with a key has compared the two around a split, ``dividends`` is not among the
  capabilities; ``get_dividends`` is here, reading ``amount``, for that day.

Its terms forbid passing its data on and allow personal use only
(https://finnhub.io/terms-of-service).

Not known: the unit of a price on a market that quotes in pence or the like. A symbol
priced in a currency that has such a unit somewhere is refused rather than guessed at,
as is one whose currency is no currency code.
"""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar
from zoneinfo import ZoneInfo

from stocker.clock import Clock
from stocker.domain.actions import split_ratio
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.minor_units import MAJORS_WITH_MINOR_UNITS, major_currency_or_none
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    InstrumentKind,
    Interval,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.base import KeyCheck, ProbeOutcome
from stocker.providers.fx import day_in, usable_rate
from stocker.providers.http import JsonClient
from stocker.providers.market import earliest_today, today_at
from stocker.providers.ratelimit import Limits, LocallyThrottled
from stocker.providers.registry import ProviderContext, ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import (
        DescribeProvider,
        DividendsProvider,
        HistoryProvider,
        Probing,
        QuoteProvider,
        SearchProvider,
        SplitsProvider,
    )

logger = logging.getLogger(__name__)

BASE = "https://finnhub.io/api/v1"
KEY_HEADER = "X-Finnhub-Token"

# Finnhub's own name for the market ``/quote`` serves, as ``/stock/symbol`` and
# ``/search`` take it.
MARKET = "US"
# How long the list of that market's symbols is used before it is fetched again.
LIST_KEPT = timedelta(hours=24)
# How long after a failed attempt to fetch it again the next one waits.
LIST_RETRY = timedelta(minutes=15)
# There is no call for many quotes: one request each, this many at a time.
IN_FLIGHT = 4

# The symbol and the stretch of days ``probe`` asks about.
PROBE_SYMBOL = "AAPL"
PROBE_DAYS = timedelta(days=30)

_EARLIEST = date(1970, 1, 1)
# Finnhub's security types, which are OpenFIGI's.
_FUND_TYPE = "ETP"
_SEARCHED_KINDS: dict[str, InstrumentKind] = {"Common Stock": "share", _FUND_TYPE: "etf"}


@dataclass(frozen=True)
class _Listing:
    name: str
    type: str
    # As the list has it: not yet known to be a currency.
    currency: str
    mic: str | None


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _moment(seconds: object) -> datetime | None:
    """A moment given in whole seconds since 1970, or None if it is none."""
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _volume(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        return None
    number = Decimal(value)
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


class FinnhubProvider:
    id: ClassVar[str] = "finnhub"
    display_name: ClassVar[str] = "Finnhub"
    requires_api_key: ClassVar[bool] = True

    def __init__(self, client: JsonClient, clock: Clock, exchanges: ExchangeTable) -> None:
        self._client = client
        self._clock = clock
        # Where a listing's exchange keeps its time zone.
        self._exchanges = exchanges
        self._listings: dict[str, _Listing] = {}
        self._listed_at: datetime | None = None
        # When the last attempt to fetch the list again failed; None once one succeeds.
        self._refresh_failed_at: datetime | None = None
        self._listing = asyncio.Lock()

    # --- asking -------------------------------------------------------------------

    async def _get(self, path: str, params: Mapping[str, str]) -> Any:
        """What Finnhub answers. A 403 is ``CapabilityNotSupported``: the key is good,
        and its plan does not include what was asked for. A 401 stays ``AuthError``."""
        try:
            return await self._client.get(f"{BASE}{path}", params)
        except AuthError as refused:
            if refused.status != 403:
                raise
            status, body = refused.status, refused.body
        missing = CapabilityNotSupported(f"{self.id}: HTTP {status}")
        missing.status, missing.body = status, body
        raise missing

    async def _listed(self) -> dict[str, _Listing]:
        """The symbols of the market, by symbol: fetched once and kept for a day.

        When the day is up and the list cannot be fetched again, whatever the reason,
        the list in hand goes on being used: what a symbol is priced in does not change
        in a day. That is logged once, and the fetch is tried again no sooner than
        every ``LIST_RETRY``. Only with no list in hand is the failure raised.
        """
        async with self._listing:
            now = self._clock.now()
            at = self._listed_at
            if at is not None and at <= now < at + LIST_KEPT:
                return self._listings
            failed = self._refresh_failed_at
            if failed is not None and failed <= now < failed + LIST_RETRY:
                return self._listings
            try:
                listings = await self._fetched_listings()
            except ProviderError as error:
                if at is None:
                    raise
                if failed is None:
                    logger.warning(
                        "%s: the list of symbols could not be fetched again (%s); "
                        "the one in hand is used until it can",
                        self.id,
                        type(error).__name__,
                    )
                self._refresh_failed_at = now
                return self._listings
            self._listings, self._listed_at, self._refresh_failed_at = listings, now, None
            return listings

    async def _fetched_listings(self) -> dict[str, _Listing]:
        body = await self._get("/stock/symbol", {"exchange": MARKET})
        listings = {}
        for row in body if isinstance(body, list) else ():
            symbol = _text(row.get("symbol")) if isinstance(row, Mapping) else ""
            if symbol:
                listings[symbol] = _Listing(
                    name=_text(row.get("description")),
                    type=_text(row.get("type")),
                    currency=_text(row.get("currency")),
                    mic=_text(row.get("mic")) or None,
                )
        if not listings:
            # Never kept: it would say for a day that nothing is listed.
            raise ProviderUnavailable(f"{self.id}: the list of symbols lists nothing")
        return listings

    async def _known(self, symbol: str) -> tuple[_Listing, str]:
        """The listing of ``symbol`` and the currency it is priced in."""
        return _priced(await self._listed(), symbol)

    # --- quotes -------------------------------------------------------------------

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        """A quote for each request: one request each, ``IN_FLIGHT`` at a time, after
        the list of symbols if it is not in hand.

        A symbol that is not listed, has no price or cannot be priced in its currency
        is ``SymbolNotSupported`` in ``failures``, and so is each symbol's own outage or
        403. Raises ``RateLimited`` or ``AuthError`` as soon as Finnhub refuses one
        request or the key, and sends nothing more.
        """
        if not requests:
            return QuoteBatch(quotes={}, failures={})
        listings = await self._listed()
        gate = asyncio.Semaphore(IN_FLIGHT)
        stopped: list[ProviderError] = []

        async def one(request: QuoteRequest) -> Quote | ProviderError:
            try:
                _, currency = _priced(listings, request.symbol)
                async with gate:
                    if stopped:
                        return stopped[0]
                    body = await self._get("/quote", {"symbol": request.symbol})
                return self._quote(request, body, currency)
            except (RateLimited, AuthError) as refused:
                # A request our own limiter held back is that request's failure only.
                if not isinstance(refused, LocallyThrottled):
                    stopped.append(refused)
                return refused
            except ProviderError as error:
                return error

        answers = await asyncio.gather(*(one(request) for request in requests))
        if stopped:
            raise stopped[0]
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request, answer in zip(requests, answers, strict=True):
            if isinstance(answer, Quote):
                quotes[request.instrument_id] = answer
            else:
                failures[request.instrument_id] = answer
        return QuoteBatch(quotes=quotes, failures=failures)

    def _quote(self, request: QuoteRequest, body: object, currency: str) -> Quote:
        fields: Mapping[str, object] = body if isinstance(body, Mapping) else {}
        price = usable_rate(fields.get("c"))
        as_of = _moment(fields.get("t"))
        if price is None or as_of is None:
            # How Finnhub answers for a symbol it has no price for: zeros.
            raise SymbolNotSupported(f"{self.id}: no price for {request.symbol}")
        return Quote(
            instrument_id=request.instrument_id,
            price=price,
            currency=currency,
            prev_close=usable_rate(fields.get("pc")),
            as_of=as_of,
            market_state=None,
            source=self.id,
        )

    # --- describe and search ------------------------------------------------------

    async def describe(self, symbol: str) -> SymbolInfo:
        """What ``symbol`` is, from the list of symbols. Raises ``SymbolNotSupported``
        if it is not listed or cannot be priced in its currency."""
        listing, currency = await self._known(symbol)
        return SymbolInfo(
            symbol=symbol,
            name=listing.name or symbol,
            kind="etf" if listing.type == _FUND_TYPE else "share",
            currency=currency,
            unit_scale=1,
            exchange_code=listing.mic,
            base_asset=None,
            source=self.id,
        )

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Up to ``limit`` shares and funds of the market that match ``query``, in
        Finnhub's order."""
        body = await self._get("/search", {"q": query, "exchange": MARKET})
        rows = body.get("result") if isinstance(body, Mapping) else None
        if not isinstance(rows, list):
            raise ProviderUnavailable(f"{self.id}: the answer is not search results")
        hits: list[SearchHit] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            symbol, name = _text(row.get("symbol")), _text(row.get("description"))
            kind = _SEARCHED_KINDS.get(_text(row.get("type")))
            if symbol and name and kind is not None:
                hits.append(
                    SearchHit(
                        symbol=symbol,
                        name=name,
                        kind=kind,
                        exchange_code=None,
                        exchange_name=None,
                        source=self.id,
                    )
                )
        return hits[: max(limit, 0)]

    # --- splits, dividends and history --------------------------------------------

    async def _dated_rows(
        self, path: str, symbol: str, since: date | None
    ) -> list[tuple[date, Mapping[str, object]]]:
        """The rows Finnhub has for ``symbol`` from ``since`` to today, with their days."""
        today = self._clock.now().astimezone(UTC).date()
        first = since or _EARLIEST
        body = await self._get(
            path, {"symbol": symbol, "from": first.isoformat(), "to": today.isoformat()}
        )
        if not isinstance(body, list):
            raise ProviderUnavailable(f"{self.id}: the answer is not a list")
        dated = []
        for row in body:
            day = day_in(row.get("date")) if isinstance(row, Mapping) else None
            if day is not None and first <= day <= today:
                dated.append((day, row))
        if len(dated) != len(body):
            logger.debug("%s: %d rows of %s left out", self.id, len(body) - len(dated), path)
        return sorted(dated, key=lambda pair: pair[0])

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        """The splits of ``symbol`` from ``since`` to today, oldest first. A row that
        is not a split of whole shares for whole shares is left out."""
        await self._known(symbol)
        splits = []
        for day, row in await self._dated_rows("/stock/split", symbol, since):
            old, new = usable_rate(row.get("fromFactor")), usable_rate(row.get("toFactor"))
            ratio = None if old is None or new is None else split_ratio(new / old)
            if ratio is None:
                logger.debug("%s: a split of %s on %s cannot be read", self.id, symbol, day)
                continue
            splits.append(
                Split(ex_date=day, ratio_from=ratio[0], ratio_to=ratio[1], source=self.id)
            )
        return splits

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        """The dividends of ``symbol`` from ``since`` to today, oldest first: Finnhub's
        ``amount``, in the currency it names. Not offered as a capability: see the
        module."""
        await self._known(symbol)
        dividends = []
        for day, row in await self._dated_rows("/stock/dividend", symbol, since):
            amount = usable_rate(row.get("amount"))
            currency = _major(_text(row.get("currency")))
            if amount is not None and currency is not None:
                dividends.append(
                    Dividend(ex_date=day, amount=amount, currency=currency, source=self.id)
                )
        return dividends

    async def get_history(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """The daily bars of ``symbol`` from ``start`` to ``end``, adjusted for splits
        by Finnhub as of today: today's date at the symbol's exchange, which is what
        ``adjusted_through`` says. Raises ``CapabilityNotSupported`` for any other
        interval: Finnhub's intraday candles are not adjusted."""
        if interval != "1d":
            raise CapabilityNotSupported(f"{self.id}: no {interval} history")
        listing, currency = await self._known(symbol)
        body = await self._get(
            "/stock/candle",
            {
                "symbol": symbol,
                "resolution": "D",
                "from": str(int(start.timestamp())),
                "to": str(int(end.timestamp())),
            },
        )
        return BarSeries(
            symbol=symbol,
            interval=interval,
            currency=currency,
            bars=tuple(bar for bar in self._bars(body) if start <= bar.ts <= end),
            adjusted_through=self._today_where_listed(listing),
            source=self.id,
        )

    def _today_where_listed(self, listing: _Listing) -> date:
        """Today's date at the exchange of ``listing``: a split happens on its day there.

        When the list names no exchange, or one the exchange table does not have, it is
        the day that has begun everywhere, so a day is never claimed before it starts.
        """
        now = self._clock.now()
        exchange = None if listing.mic is None else self._exchanges.get(listing.mic)
        if exchange is None:
            return earliest_today(now)
        # The table refuses an exchange whose zone is not known here.
        return today_at(ZoneInfo(exchange.timezone), now)

    def _bars(self, body: object) -> list[Bar]:
        """The candles as bars, oldest first, each day once. A candle without a usable
        price is left out: a gap, never a zero."""
        unreadable = ProviderUnavailable(f"{self.id}: the answer is not candles")
        if not isinstance(body, Mapping):
            raise unreadable
        if body.get("s") == "no_data":
            return []
        columns: list[list[object]] = []
        for name in "tohlcv":
            column = body.get(name)
            if not isinstance(column, list):
                raise unreadable
            columns.append(column)
        if body.get("s") != "ok" or len({len(column) for column in columns}) != 1:
            raise unreadable
        by_day: dict[datetime, Bar] = {}
        for seconds, *prices, volume in zip(*columns, strict=True):
            moment = _moment(seconds)
            if moment is None:
                raise unreadable
            open_, high, low, close = (usable_rate(price) for price in prices)
            if open_ is None or high is None or low is None or close is None:
                continue
            # A daily candle is stamped at midnight where the market is. West of
            # Greenwich, as this market is, that moment is on the same day in UTC.
            ts = datetime(moment.year, moment.month, moment.day, tzinfo=UTC)
            by_day[ts] = Bar(
                ts=ts, open=open_, high=high, low=low, close=close, volume=_volume(volume)
            )
        return [by_day[ts] for ts in sorted(by_day)]

    # --- what the key can do ------------------------------------------------------

    async def probe(self) -> frozenset[Capability]:
        """The capabilities this key was not refused: see ``check``, which also tells
        the ones that were seen to work from the ones that could not be tried.

        Only a refusal of the key (401) or of the capability (403) counts against one.
        An outage or a refusal for rate says nothing about the key, so it does not.
        """
        outcomes = (await self.check()).outcomes
        return frozenset(c for c, outcome in outcomes.items() if outcome != "refused")

    async def check(self) -> KeyCheck:
        """What one request for each capability, about ``PROBE_SYMBOL``, showed.

        ``confirmed`` when the request was answered, ``refused`` on a 403, and
        ``unchecked`` when it failed any other way, which says nothing about the key.
        Once the key itself is refused (401) nothing more is asked.
        """
        now = self._clock.now()
        days = {
            "from": (now - PROBE_DAYS).astimezone(UTC).date().isoformat(),
            "to": now.astimezone(UTC).date().isoformat(),
        }
        seconds = {
            "from": str(int((now - PROBE_DAYS).timestamp())),
            "to": str(int(now.timestamp())),
        }
        symbol = {"symbol": PROBE_SYMBOL}
        asks: dict[Capability, tuple[str, dict[str, str]]] = {
            "quote": ("/quote", symbol),
            "describe": ("/stock/symbol", {}),
            "search": ("/search", {"q": PROBE_SYMBOL, "exchange": MARKET}),
            "splits": ("/stock/split", {**symbol, **days}),
            "history_daily": ("/stock/candle", {**symbol, "resolution": "D", **seconds}),
        }
        outcomes: dict[Capability, ProbeOutcome] = {}
        for capability, (path, params) in asks.items():
            if capability not in SPEC.capabilities:
                continue
            try:
                if capability == "describe":
                    # The list itself, which is then in hand for the first quote.
                    await self._listed()
                else:
                    await self._get(path, params)
            except AuthError:
                return KeyCheck(key_refused=True, outcomes=dict.fromkeys(asks, "refused"))
            except CapabilityNotSupported:
                outcomes[capability] = "refused"
            except ProviderError as error:
                logger.debug("%s: %s could not be tried: %s", self.id, capability, error)
                outcomes[capability] = "unchecked"
            else:
                outcomes[capability] = "confirmed"
        return KeyCheck(key_refused=False, outcomes=outcomes)


def _major(code: str) -> str | None:
    """``code`` if a price can be stated in it: a currency in its major unit that no
    market quotes in a smaller one. Finnhub does not say which unit it uses there."""
    major = major_currency_or_none(code)
    return None if major is None or major in MAJORS_WITH_MINOR_UNITS else major


def _priced(listings: Mapping[str, _Listing], symbol: str) -> tuple[_Listing, str]:
    """The listing of ``symbol`` and its currency. Raises ``SymbolNotSupported`` if it
    is not listed or its currency is not one a price can be stated in."""
    listing = listings.get(symbol)
    if listing is None:
        raise SymbolNotSupported(f"{FinnhubProvider.id}: {symbol} is not listed")
    currency = _major(listing.currency)
    if currency is None:
        raise SymbolNotSupported(
            f"{FinnhubProvider.id}: the unit {symbol} is priced in is not known"
        )
    return listing, currency


def _build(context: ProviderContext) -> FinnhubProvider:
    headers = {} if context.api_key is None else {KEY_HEADER: context.api_key}
    client = JsonClient(FinnhubProvider.id, context.http, context.throttle, headers=headers)
    return FinnhubProvider(client, context.clock, context.exchanges)


SPEC = ProviderSpec(
    id=FinnhubProvider.id,
    display_name=FinnhubProvider.display_name,
    requires_api_key=FinnhubProvider.requires_api_key,
    # The most a key can be let do. ``probe`` finds what a given key is.
    capabilities=frozenset({"quote", "describe", "search", "splits", "history_daily"}),
    factory=_build,
    limits=Limits(per_minute=50, burst=10),
    # It is not built without a key, and no default chain names it.
    enabled_by_default=True,
    redistributable=False,
    terms_url="https://finnhub.io/terms-of-service",
)

if TYPE_CHECKING:

    def _fulfils_the_contract(
        provider: FinnhubProvider,
    ) -> tuple[
        QuoteProvider,
        DescribeProvider,
        SearchProvider,
        SplitsProvider,
        DividendsProvider,
        HistoryProvider,
        Probing,
    ]:
        # Type-checked proof, never run.
        return provider, provider, provider, provider, provider, provider, provider
