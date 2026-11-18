"""Quotes are asked for many symbols in one request. yfinance has no public call
for that, so the one its own ``Ticker.info`` makes is used (``_batched_call``).
That call is internal to yfinance and may change with any release, so there
is a second way: when the call is missing or answers in a shape it did not
have, the same symbols are asked one by one through the price chart, as
before, and a warning says so once. A refusal or an outage is neither: asking
again symbol by symbol would only send more requests into it. Whatever the
call raises once it is made is therefore an outage, even an error that looks
like a mistake in yfinance: its code for cookies and consent pages raises
those when Yahoo answers oddly. The one exception is Yahoo saying, several
times running, that the request itself is wrong (see ``_batch_rows``).
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import batched
from typing import TYPE_CHECKING, Any

from stocker.domain.errors import ProviderError, ProviderUnavailable, SymbolNotSupported
from stocker.domain.minor_units import to_major
from stocker.domain.types import (
    ExtendedSession,
    MarketState,
    Quote,
    QuoteBatch,
    QuoteRequest,
)
from stocker.providers.market import MAX_AHEAD_OF_CLOCK
from stocker.providers.market.yahoo_numbers import (
    currency_code,
    positive_decimal,
    stated_price,
    utc_moment,
    without_float_noise,
)
from stocker.providers.market.yahoo_session import (
    YahooSession,
    _BatchCallChanged,
    _classify,
    _row_for,
    _text,
    _warn_of_fallback_once,
)

# How many symbols may be asked of Yahoo at the same time, when each is its own request.
MAX_IN_FLIGHT = 4

# The range yfinance asks Yahoo for when it is asked for metadata and has none: a
# request it makes of its own accord. The one ``fast_info`` makes for a price names
# another, a year.
_RANGE_YFINANCE_ASKS_FOR_ITSELF = "5d"

# Yahoo's ``marketState`` -> ours. A state that is not listed is not known.
MARKET_STATES: dict[str, MarketState] = {
    "REGULAR": "regular",
    "PRE": "pre",
    "POST": "post",
    "PREPRE": "closed",
    "POSTPOST": "closed",
    "CLOSED": "closed",
}

# Yahoo's ``marketState`` -> where the latest price from outside the regular session is:
# the field with the price, the field with its time, and the session it was traded in.
# Before the open that is the pre-market; from the close until then, the after-hours.
_AFTER_HOURS: tuple[str, str, ExtendedSession] = ("postMarketPrice", "postMarketTime", "post")
EXTENDED_FIELDS: dict[str, tuple[str, str, ExtendedSession]] = {
    "PRE": ("preMarketPrice", "preMarketTime", "pre"),
    "POST": _AFTER_HOURS,
    "POSTPOST": _AFTER_HOURS,
    "PREPRE": _AFTER_HOURS,
    "CLOSED": _AFTER_HOURS,
}


class _NoChartCame(Exception):
    """A chart download left nothing behind for a symbol: no currency and no time.

    yfinance leaves the same nothing for a symbol Yahoo does not know and for an answer
    that got lost, so this says neither.
    """


@dataclass(frozen=True)
class _QuoteFields:
    """What Yahoo said about a symbol, as it came."""

    # The last close of the price history: a float32 widened to double.
    last_price: object
    # ``regularMarketPrice`` from the chart metadata: the price as Yahoo states it.
    market_price: object
    # ``priceHint``: how many decimal places Yahoo shows the price with.
    price_hint: object
    currency: object
    # ``regularMarketTime`` from the chart metadata: when that price was traded.
    market_time: object


def _fetch_quote_fields(symbol: str) -> _QuoteFields:
    """Read the latest price of ``symbol`` and its currency from Yahoo. Blocking.

    One download: reading ``last_price`` fetches the price history and raises
    if Yahoo refuses or does not know the symbol, and the metadata then read
    is what came with that same answer. The previous close is not read: it
    costs a second download.

    If that download left no metadata, reading it makes yfinance send a request
    of its own (see ``_taken_apart``). What that brings is not an answer to what
    was asked here, and nothing is built from it: no field is filled.
    """
    import yfinance

    ticker = yfinance.Ticker(symbol)
    last_price = ticker.fast_info.last_price
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    if _text(metadata.get("range")) == _RANGE_YFINANCE_ASKS_FOR_ITSELF:
        last_price, metadata = None, {}
    return _QuoteFields(
        last_price=last_price,
        market_price=metadata.get("regularMarketPrice"),
        price_hint=metadata.get("priceHint"),
        currency=metadata.get("currency"),
        market_time=metadata.get("regularMarketTime"),
    )


class YahooQuotes(YahooSession):
    """The quotes half of ``YFinanceProvider``, which is the only class this is for: it
    supplies everything named under ``TYPE_CHECKING`` below."""

    if TYPE_CHECKING:
        _batch_size: int
        _chart_asked: int

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        """The latest price of each request, with one request to Yahoo for every
        ``batch_size`` of them.

        Raises ``RateLimited`` if Yahoo refuses a request and ``ProviderUnavailable``
        if it cannot be reached: neither says anything about one symbol. One refused
        or unreachable slice fails the whole call, and what earlier slices answered
        is dropped; the router slices by the same size, so it sends one slice a call.
        """
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for some in batched(requests, self._batch_size):
            batch = await self._some_quotes(some)
            quotes.update(batch.quotes)
            failures.update(batch.failures)
        return QuoteBatch(quotes=quotes, failures=failures)

    async def _some_quotes(self, requests: Sequence[QuoteRequest]) -> QuoteBatch:
        symbols = list(dict.fromkeys(request.symbol for request in requests))
        try:
            by_symbol = await self._batch_rows(symbols)
        except _BatchCallChanged as changed:
            _warn_of_fallback_once(changed)
            return await self._chart_quotes(requests)
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request in requests:
            found = _row_for(by_symbol, request.symbol)
            try:
                if found is None:
                    raise SymbolNotSupported(request.symbol)
                quotes[request.instrument_id] = self._quote_from(request, found)
            except ProviderError as error:
                failures[request.instrument_id] = error
        return QuoteBatch(quotes=quotes, failures=failures)

    def _quote_from(self, request: QuoteRequest, row: Mapping[str, Any]) -> Quote:
        """The quote in one row of Yahoo's answer.

        A number in a row is exact as a rule and is kept as written; one that shows
        float noise all the same is rounded as a chart price is.
        """
        quoted_currency = currency_code(row.get("currency"))
        if quoted_currency is None:
            raise SymbolNotSupported(request.symbol)
        currency, _one, scale = to_major(quoted_currency, Decimal(1))
        hint = row.get("priceHint")
        price = stated_price(row.get("regularMarketPrice"), hint, currency)
        if price is None:
            raise SymbolNotSupported(request.symbol)
        as_of = self._believable_moment(row.get("regularMarketTime"))
        if as_of is None:
            # A price of unknown age must never fire an alert, so it is no quote at all.
            raise ProviderUnavailable(f"{request.symbol}: no usable time came with the price")
        prev_close = stated_price(row.get("regularMarketPreviousClose"), hint, currency)
        state = _text(row.get("marketState")) or ""
        extended_price = extended_as_of = extended_session = None
        if state in EXTENDED_FIELDS:
            price_field, time_field, session = EXTENDED_FIELDS[state]
            traded = stated_price(row.get(price_field), hint, currency)
            traded_at = self._believable_moment(row.get(time_field))
            # Shown only with its time, and only if it is the later price: Yahoo keeps
            # the last session's price in these fields after the regular one has moved on.
            if traded is not None and traded_at is not None and traded_at > as_of:
                extended_price = traded / scale
                extended_as_of = traded_at
                extended_session = session
        return Quote(
            instrument_id=request.instrument_id,
            price=price / scale,
            currency=currency,
            prev_close=None if prev_close is None else prev_close / scale,
            as_of=as_of,
            market_state=MARKET_STATES.get(state),
            source=self.id,
            extended_price=extended_price,
            extended_as_of=extended_as_of,
            extended_session=extended_session,
        )

    def _believable_moment(self, value: object) -> datetime | None:
        """The moment Yahoo gives as the time of a price, or None if it gives none or
        one that our clock has not reached."""
        moment = utc_moment(value)
        if moment is None or moment > self._clock.now() + MAX_AHEAD_OF_CLOCK:
            return None
        return moment

    async def _chart_quotes(self, requests: Sequence[QuoteRequest]) -> QuoteBatch:
        """The same prices, one request for each symbol: the way round the batched call.

        The throttle lets only so many requests through in one call, the first to ask.
        So each call starts where the last one stopped being let through, and over
        successive calls for the same symbols every one of them is priced.

        yfinance hides an outage in this download: a symbol Yahoo does not know and
        an answer that got lost both leave nothing, and nothing here tells them apart
        (asking what the symbol is would cost a turn for each, and on this path that
        question hides an error page the same way). So "nothing came" means the symbol
        is unknown only if a price came for another symbol of the same call, which
        shows Yahoo was answering. If none did, it is ``ProviderUnavailable`` for each
        of them: an outage must not pass for a list of unknown symbols.
        """
        in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)
        sent = 0

        async def fetch(request: QuoteRequest) -> Quote | ProviderError | None:
            """The quote, why there is none, or None if nothing came to say why."""
            nonlocal sent
            async with in_flight:
                try:
                    await self._wait_my_turn()
                    sent += 1
                    return await self._chart_quote(request)
                except _NoChartCame:
                    return None
                except ProviderError as error:
                    return error
                except Exception as error:
                    classified = _classify(request.symbol, error)
                    # yfinance raises for data that is missing: nothing came, again.
                    return None if isinstance(classified, SymbolNotSupported) else classified

        start = self._chart_asked % len(requests)
        in_turn = [*requests[start:], *requests[:start]]
        answers = await asyncio.gather(*(fetch(request) for request in in_turn))
        self._chart_asked += sent
        results = [*answers[len(requests) - start :], *answers[: len(requests) - start]]
        yahoo_answered = any(isinstance(answer, Quote) for answer in answers)
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request, result in zip(requests, results, strict=True):
            if isinstance(result, Quote):
                quotes[request.instrument_id] = result
            elif result is not None:
                failures[request.instrument_id] = result
            elif yahoo_answered:
                failures[request.instrument_id] = SymbolNotSupported(request.symbol)
            else:
                failures[request.instrument_id] = ProviderUnavailable(
                    f"{request.symbol}: no chart came, nor a price for any symbol asked with it"
                )
        return QuoteBatch(quotes=quotes, failures=failures)

    async def _chart_quote(self, request: QuoteRequest) -> Quote:
        fields = await asyncio.to_thread(_fetch_quote_fields, request.symbol)
        if fields.currency is None and fields.market_time is None:
            raise _NoChartCame(request.symbol)
        quoted_currency = currency_code(fields.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(request.symbol)
        currency, _one, scale = to_major(quoted_currency, Decimal(1))
        # The price as Yahoo states it, when it does; else the chart's, with its noise removed.
        price = positive_decimal(fields.market_price)
        if price is None:
            chart_price = positive_decimal(fields.last_price)
            if chart_price is not None:
                price = without_float_noise(chart_price, fields.price_hint, currency)
        if price is None:
            raise SymbolNotSupported(request.symbol)
        as_of = self._believable_moment(fields.market_time)
        if as_of is None:
            raise ProviderUnavailable(f"{request.symbol}: no usable time came with the price")
        return Quote(
            instrument_id=request.instrument_id,
            price=price / scale,
            currency=currency,
            # Not fetched on this path: see ``_fetch_quote_fields``.
            prev_close=None,
            as_of=as_of,
            market_state=None,
            source=self.id,
        )
