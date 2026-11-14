"""Quotes, symbol descriptions and search from Yahoo, through the yfinance library.

yfinance is imported only when a request is made: it is slow to load, and
nothing that merely imports this module should pay for it.

Quotes are asked for many symbols in one request. yfinance has no public call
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

A description is read from that same call, asked about one symbol, and its
second way is ``Ticker.info``. A search is yfinance's own public ``Search``.
What a search finds is text Yahoo wrote: it is passed on as plain strings,
for whatever shows it to escape.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.minor_units import to_major
from stocker.domain.types import (
    ExtendedSession,
    InstrumentKind,
    MarketState,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    SymbolInfo,
)
from stocker.providers.market.yahoo_numbers import (
    currency_code,
    positive_decimal,
    stated_price,
    utc_moment,
    without_float_noise,
)
from stocker.providers.ratelimit import Limits, Throttle
from stocker.providers.registry import ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import MarketDataProvider, SearchProvider

logger = logging.getLogger(__name__)

# How many symbols may be asked of Yahoo at the same time, when each is its own request.
MAX_IN_FLIGHT = 4

# A price timed further ahead of our clock than this is not believed: clocks differ by
# seconds, not by more, and a time in the future would pass for a fresh price for ever.
MAX_AHEAD_OF_CLOCK = timedelta(minutes=5)

# When Yahoo answers the batched call this many times running with a client error (HTTP
# 4xx, other than 429), it is not down: the request is wrong for it, so the call counts
# as changed and prices are asked for the other way.
CLIENT_ERRORS_BEFORE_FALLBACK = 3
# From then on the batched call is tried again no more often than this, until it works.
BATCH_PROBE_INTERVAL = timedelta(minutes=30)

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_CLIENT_ERRORS = range(400, 500)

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

# Yahoo's ``quoteType`` -> our kind. A type that is not listed is not supported.
KINDS: dict[str, InstrumentKind] = {
    "EQUITY": "share",
    "ETF": "etf",
    "MUTUALFUND": "fund",
    "CRYPTOCURRENCY": "crypto",
    "INDEX": "index",
    "CURRENCY": "fx",
}


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


class _BatchCallChanged(Exception):
    """yfinance's internal quote call is missing, or no longer answers the way it did."""


_QUOTE_PATH = "/v7/finance/quote?"


def _batched_call(symbols: Sequence[str]) -> Callable[[], Any]:
    """The request that reads what Yahoo says of each of ``symbols``, ready to be made.

    Raises ``_BatchCallChanged`` if it cannot be made as it is written here: a name
    that is gone, or an argument the call no longer takes. Nothing is sent to find
    that out. May block on the first use, which loads yfinance.
    """
    params = {"symbols": ",".join(symbols), "formatted": "false"}
    try:
        from yfinance import const, data

        getter = data.YfData(session=None).get_raw_json
        url = f"{const._QUERY1_URL_}{_QUOTE_PATH}"
        try:
            signature = inspect.signature(getter)
        except ValueError:
            # It cannot be looked at. Then the call is the only way to find out.
            pass
        else:
            signature.bind(url, params=params)
    except (AttributeError, ImportError, TypeError) as error:
        raise _BatchCallChanged(type(error).__name__) from error
    return partial(getter, url, params=params)


def _rows_in(answer: Any) -> list[Mapping[str, Any]]:
    """The quotes in Yahoo's answer to the batched call, one for each symbol it knows.

    Raises ``_BatchCallChanged`` if the answer is without the parts it had.
    """
    try:
        results = answer["quoteResponse"]["result"]
    except (KeyError, TypeError) as error:
        raise _BatchCallChanged("the answer has another shape") from error
    if not isinstance(results, list) or not all(isinstance(row, Mapping) for row in results):
        raise _BatchCallChanged("the answer is not a list of quotes")
    return results


def _http_status(error: Exception) -> int | None:
    """The HTTP status Yahoo answered with, if ``error`` is yfinance's HTTP client
    saying it answered with an error."""
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


# Whether this process has already said that the batched call is unavailable.
_fallback_warned = False


def _warn_of_fallback_once(changed: _BatchCallChanged) -> None:
    global _fallback_warned
    if _fallback_warned:
        return
    _fallback_warned = True
    logger.warning(
        "Yahoo's batched quote call is unavailable (%s): each symbol is asked for on its own "
        "until it works again, which is slower. The installed yfinance may have changed.",
        changed,
    )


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
    """
    import yfinance

    ticker = yfinance.Ticker(symbol)
    last_price = ticker.fast_info.last_price
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    return _QuoteFields(
        last_price=last_price,
        market_price=metadata.get("regularMarketPrice"),
        price_hint=metadata.get("priceHint"),
        currency=metadata.get("currency"),
        market_time=metadata.get("regularMarketTime"),
    )


def _fetch_info(symbol: str) -> Mapping[str, Any]:
    """Read Yahoo's description of ``symbol`` the slow way: two requests or more. Blocking."""
    import yfinance

    info: Mapping[str, Any] = yfinance.Ticker(symbol).info
    return info


def _forget_fetched_answers() -> None:
    """Have yfinance drop the answers it keeps to requests it has already made.

    It keeps the answer to a search for as long as the process runs, so the same search
    would be answered from memory for ever: an empty answer or an error page as well as a
    good one. If a later yfinance keeps nothing, or keeps it somewhere else, there is
    nothing to drop here and the search is made all the same.
    """
    from yfinance import data

    kept = getattr(data.YfData, "cache_get", None)
    forget = getattr(kept, "cache_clear", None)
    if callable(forget):
        forget()


class _NoSearchAnswer(Exception):
    """Yahoo answered a search with something that is not an answer to it."""


_NOT_KEPT: Any = object()


def _fetch_search(query: str, limit: int) -> object:
    """Read what Yahoo finds for ``query``, and nothing else it would send along. Blocking.

    Raises ``_NoSearchAnswer`` if what Yahoo sent is not an answer to a search.
    yfinance does not raise for that itself (it has an argument that reads as if it
    would, which it ignores): of an error page it keeps an empty body, of an error in
    JSON it keeps the error, and it reports that nothing was found. So the body it
    kept is looked at here: an answer has ``quotes``, a list, also when nothing was
    found. This reads only the one object just made and changes no setting of
    yfinance, so searches on other threads do not touch each other. If a later
    yfinance keeps no body, the two cannot be told apart and what it reports stands.
    """
    import yfinance

    _forget_fetched_answers()
    found = yfinance.Search(
        query,
        max_results=limit,
        news_count=0,
        lists_count=0,
        include_cb=False,
        recommended=0,
        enable_fuzzy_query=False,
    )
    body = getattr(found, "response", _NOT_KEPT)
    if body is not _NOT_KEPT and not (
        isinstance(body, Mapping) and isinstance(body.get("quotes"), list)
    ):
        raise _NoSearchAnswer("the answer has no list of results")
    return found.quotes


# How Yahoo marks a currency pair: GBPJPY=X, or JPY=X for a pair that starts with the dollar.
_FX_MARK = "=X"
_FX_UNNAMED_BASE = "USD"
_CURRENCY_LENGTH = 3


def _fx_base(symbol: str) -> str | None:
    """The currency a Yahoo currency-pair symbol prices, or None if it is not written as one."""
    if not symbol.endswith(_FX_MARK):
        return None
    pair = symbol.removesuffix(_FX_MARK)
    if len(pair) == _CURRENCY_LENGTH:
        return _FX_UNNAMED_BASE
    if len(pair) != 2 * _CURRENCY_LENGTH:
        return None
    return currency_code(pair[:_CURRENCY_LENGTH])


# What stands between the two sides of a crypto pair in its symbol: ZZZ-USD.
_CRYPTO_MARK = "-"


def _base_asset(kind: InstrumentKind, symbol: str, info: Mapping[str, Any]) -> str | None:
    if kind == "crypto":
        # Yahoo's own word for it when it gives one; else the symbol up to its last dash,
        # in capitals, which is how Yahoo writes it whatever it was asked in.
        named = _text(info.get("fromCurrency"))
        return named or symbol.rpartition(_CRYPTO_MARK)[0].upper() or None
    if kind == "fx":
        return _fx_base(symbol)
    return None


def _described(symbol: str, info: Mapping[str, Any], source: str) -> SymbolInfo:
    """What Yahoo's ``info`` says ``symbol`` is. The batched call and ``Ticker.info``
    name these fields alike."""
    quote_type = info.get("quoteType")
    kind = KINDS.get(quote_type) if isinstance(quote_type, str) else None
    quoted_currency = currency_code(info.get("currency"))
    if kind is None or quoted_currency is None:
        raise SymbolNotSupported(symbol)
    currency, _one, scale = to_major(quoted_currency, Decimal(1))
    return SymbolInfo(
        symbol=symbol,
        # The long name is the company's; the short one is cut off and often in capitals.
        name=_text(info.get("longName")) or _text(info.get("shortName")) or symbol,
        kind=kind,
        currency=currency,
        unit_scale=scale,
        exchange_code=_text(info.get("exchange")),
        base_asset=_base_asset(kind, symbol, info),
        source=source,
    )


def _search_hit(found: object, source: str) -> SearchHit | None:
    """One thing a search found, or None if it is of no kind Stocker handles."""
    if not isinstance(found, Mapping):
        return None
    symbol = _text(found.get("symbol"))
    quote_type = found.get("quoteType")
    kind = KINDS.get(quote_type) if isinstance(quote_type, str) else None
    if symbol is None or kind is None:
        return None
    return SearchHit(
        # Exactly as Yahoo wrote it: it is the symbol to ask Yahoo about afterwards.
        symbol=symbol,
        name=_text(found.get("longname")) or _text(found.get("shortname")) or symbol,
        kind=kind,
        exchange_code=_text(found.get("exchange")),
        exchange_name=_text(found.get("exchDisp")),
        source=source,
    )


# The yfinance module that keeps the session with Yahoo: cookies, consent, crumb, requests.
_SESSION_MODULE = "yfinance.data"


def _raised_by_the_session(error: Exception) -> bool:
    """Whether ``error`` was raised in, or below, yfinance's session code.

    Such an error is about reaching Yahoo, whatever its class: that code looks things
    up in pages Yahoo sends, and raises a ``KeyError`` when a page is not the one
    it expected.
    """
    step = error.__traceback__
    while step is not None:
        if step.tb_frame.f_globals.get("__name__") == _SESSION_MODULE:
            return True
        step = step.tb_next
    return False


def _classify(symbol: str, error: Exception) -> ProviderError:
    """Turn whatever yfinance raised for ``symbol`` into one of our errors."""
    from yfinance.exceptions import YFRateLimitError

    if isinstance(error, ProviderError):
        return error
    if isinstance(error, YFRateLimitError):
        return RateLimited(symbol)
    # yfinance answers an unknown symbol with a KeyError for the missing data,
    # or a ValueError when it mistakes the symbol for an ISIN. The same classes from
    # its session code say nothing about the symbol.
    if isinstance(error, LookupError | ValueError) and not _raised_by_the_session(error):
        return SymbolNotSupported(symbol)
    # Connection failures and timeouts are OSErrors, both the built-in ones and
    # those of yfinance's HTTP client. Anything else means Yahoo did not answer
    # in a way yfinance could read.
    return _unavailable(symbol, error)


def _spellings(symbol: str) -> list[str]:
    """How Yahoo may write ``symbol`` in an answer, the likeliest first."""
    # Yahoo answers in capitals whatever it was asked in.
    capitals = symbol.upper()
    spellings = [symbol, capitals]
    # And a pair that starts with the dollar with or without it, whichever was asked.
    if capitals.endswith(_FX_MARK):
        pair = capitals.removesuffix(_FX_MARK)
        if len(pair) == _CURRENCY_LENGTH:
            spellings.append(f"{_FX_UNNAMED_BASE}{pair}{_FX_MARK}")
        elif len(pair) == 2 * _CURRENCY_LENGTH and pair.startswith(_FX_UNNAMED_BASE):
            spellings.append(f"{pair.removeprefix(_FX_UNNAMED_BASE)}{_FX_MARK}")
    return spellings


def _row_for(by_symbol: Mapping[str, Mapping[str, Any]], symbol: str) -> Mapping[str, Any] | None:
    """The row of a batched answer that is about ``symbol``."""
    for spelling in _spellings(symbol):
        found = by_symbol.get(spelling)
        if found is not None:
            return found
    return None


def _unavailable(what: str, error: Exception) -> ProviderUnavailable:
    """The error for "Yahoo did not answer", with what was really raised left in the log."""
    logger.debug("Yahoo did not answer for %s: %s: %s", what, type(error).__name__, error)
    return ProviderUnavailable(what)


class YFinanceProvider:
    id: ClassVar[str] = "yfinance"
    display_name: ClassVar[str] = "Yahoo"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, clock: Clock, throttle: Throttle | None = None, *, batch_size: int) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size must be at least 1, not {batch_size}")
        self._clock = clock
        # Awaited once before each request for quotes.
        self._throttle = throttle
        self._batch_size = batch_size
        # Client errors (HTTP 4xx, other than 429) from the batched call since it last worked.
        self._client_errors = 0
        # Set once those were too many: when the batched call may next be tried.
        self._probe_batch_at: datetime | None = None
        # How many symbols the chart path has asked Yahoo about: where its next pass starts.
        self._chart_asked = 0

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

    async def _wait_my_turn(self) -> None:
        if self._throttle is not None:
            await self._throttle()

    async def _batch_rows(self, symbols: Sequence[str]) -> dict[str, Mapping[str, Any]]:
        """What Yahoo says of each of ``symbols`` it knows, by its symbol as Yahoo
        writes it: one turn, one request.

        Raises ``_BatchCallChanged`` when the call is broken and the same must be asked
        another way, ``RateLimited`` when Yahoo refuses, ``ProviderUnavailable`` when it
        cannot be reached.

        The call is broken when it cannot be made as we make it, which is found out
        before a turn is taken or anything sent, or when its answer has another shape.
        Everything the call raises once it is made is one of the other two, with one
        exception. A client error (HTTP 4xx, other than 429) is an outage the first
        times, but ``CLIENT_ERRORS_BEFORE_FALLBACK`` of them with no good answer in
        between mean Yahoo no longer takes this request, which waiting does not mend.
        From then the call counts as changed, and is not even made, except for one
        try every ``BATCH_PROBE_INTERVAL``; the first that works ends this.
        """
        from yfinance.exceptions import YFRateLimitError

        now = self._clock.now()
        probe_at = self._probe_batch_at
        # The second half is for a clock that was set back: the wait is never longer.
        if probe_at is not None and now < probe_at <= now + BATCH_PROBE_INTERVAL:
            raise _BatchCallChanged("Yahoo answers it with a client error")
        # yfinance is synchronous, and slow to load: both steps are for a worker thread.
        send = await asyncio.to_thread(_batched_call, symbols)
        await self._wait_my_turn()
        if probe_at is not None:
            self._probe_batch_at = now + BATCH_PROBE_INTERVAL
        try:
            answer = await asyncio.to_thread(send)
        except YFRateLimitError as error:
            raise RateLimited(self.id) from error
        except Exception as error:
            status = _http_status(error)
            if status == _HTTP_TOO_MANY_REQUESTS:
                raise RateLimited(self.id) from error
            if status in _HTTP_CLIENT_ERRORS:
                self._client_errors += 1
                if self._client_errors >= CLIENT_ERRORS_BEFORE_FALLBACK:
                    self._probe_batch_at = now + BATCH_PROBE_INTERVAL
                    raise _BatchCallChanged(
                        f"HTTP {status}, {self._client_errors} times running"
                    ) from error
            what = symbols[0] if len(symbols) == 1 else f"{len(symbols)} symbols"
            raise _unavailable(what, error) from error
        rows = _rows_in(answer)
        self._client_errors = 0
        self._probe_batch_at = None
        by_symbol: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            symbol = _text(row.get("symbol"))
            if symbol is not None:
                by_symbol.setdefault(symbol, row)
        return by_symbol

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
        """
        in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)
        sent = 0

        async def fetch(request: QuoteRequest) -> Quote | ProviderError:
            nonlocal sent
            async with in_flight:
                try:
                    await self._wait_my_turn()
                    sent += 1
                    return await self._chart_quote(request)
                except Exception as error:
                    return _classify(request.symbol, error)

        start = self._chart_asked % len(requests)
        in_turn = [*requests[start:], *requests[:start]]
        answers = await asyncio.gather(*(fetch(request) for request in in_turn))
        self._chart_asked += sent
        results = [*answers[len(requests) - start :], *answers[: len(requests) - start]]
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request, result in zip(requests, results, strict=True):
            if isinstance(result, Quote):
                quotes[request.instrument_id] = result
            else:
                failures[request.instrument_id] = result
        return QuoteBatch(quotes=quotes, failures=failures)

    async def _chart_quote(self, request: QuoteRequest) -> Quote:
        fields = await asyncio.to_thread(_fetch_quote_fields, request.symbol)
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

    async def describe(self, symbol: str) -> SymbolInfo:
        """What ``symbol`` is, for one request to Yahoo.

        Raises ``SymbolNotSupported`` if Yahoo does not know it, or says it is of a
        kind or in a currency Stocker does not handle.
        """
        try:
            by_symbol = await self._batch_rows([symbol])
        except _BatchCallChanged as changed:
            _warn_of_fallback_once(changed)
            return _described(symbol, await self._slow_info(symbol), self.id)
        found = _row_for(by_symbol, symbol)
        if found is None:
            raise SymbolNotSupported(symbol)
        return _described(symbol, found, self.id)

    async def _slow_info(self, symbol: str) -> Mapping[str, Any]:
        """The same description by ``Ticker.info``: the way round the batched call."""
        await self._wait_my_turn()
        try:
            return await asyncio.to_thread(_fetch_info, symbol)
        except Exception as error:
            raise _classify(symbol, error) from error

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        """Up to ``limit`` things Yahoo finds for ``query`` that Stocker handles, in
        Yahoo's order, for one request. A blank query finds nothing and asks nothing.

        Empty only when Yahoo answered and found nothing. Raises ``RateLimited`` if it
        refuses and ``ProviderUnavailable`` if it cannot be reached or sends something
        that is not an answer, so that another source can be asked.
        """
        from yfinance.exceptions import YFRateLimitError

        wanted = query.strip()
        if not wanted or limit < 1:
            return []
        await self._wait_my_turn()
        try:
            found = await asyncio.to_thread(_fetch_search, wanted, limit)
        except YFRateLimitError as error:
            raise RateLimited(self.id) from error
        except Exception as error:
            # Never "no such symbol", whatever was raised: no symbol was asked about.
            raise _unavailable("a search", error) from error
        if not isinstance(found, list):
            raise ProviderUnavailable("a search: the answer is not a list of results")
        hits = (_search_hit(item, self.id) for item in found)
        return [hit for hit in hits if hit is not None][:limit]


SPEC = ProviderSpec(
    id=YFinanceProvider.id,
    display_name=YFinanceProvider.display_name,
    requires_api_key=YFinanceProvider.requires_api_key,
    capabilities=frozenset({"quote", "describe", "search"}),
    factory=lambda context: YFinanceProvider(
        context.clock, context.throttle, batch_size=context.settings.quote_batch_size
    ),
    # Yahoo publishes no limit. These are kept low on purpose: the access is unofficial.
    limits=Limits(per_minute=30, burst=10),
    terms_url="https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html",
    pseudo_formats={
        "INDEX": "^{ticker}",
        "FX": "{ticker}=X",
        "CRYPTO": "{ticker}",
        "FUND": "{ticker}",
    },
)

if TYPE_CHECKING:
    from stocker.clock import SystemClock

    # Type-checked proof that the provider fulfils the contract.
    _provider: MarketDataProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _search: SearchProvider = YFinanceProvider(SystemClock(), batch_size=1)
