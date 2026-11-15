"""Quotes, symbol descriptions, search, price history, splits, dividends and exchange
rates from Yahoo, through the yfinance library.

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

Price history is yfinance's ``Ticker.history``, asked for with the splits worked
in and the dividends not: the ``Close`` column, never ``Adj Close``. Splits and
dividends are its ``Ticker.actions``, one download for both. yfinance hides
what goes wrong in either, a refusal excepted: for an answer that never came it
hands back the same nothing as for a symbol Yahoo does not know. So when nothing
came, not even the currency, Yahoo is asked what the symbol is, and the answer
to that says which of the two it was (``_no_chart_came``).

Yahoo divides a dividend by every split since, as of the day it is asked. A
dividend leaves here as it was paid: the same download holds every split, and
the division is undone (``_actions_in``).

An exchange rate is the price of a currency pair, which Yahoo lists as a symbol
like any other: ``stocker.providers.fx.yfinance_fx`` reads it through the quotes
and the history here.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import partial
from itertools import batched
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn
from zoneinfo import ZoneInfo

from stocker.clock import Clock
from stocker.domain.actions import split_ratio
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.minor_units import to_major
from stocker.domain.types import (
    Bar,
    BarSeries,
    Dividend,
    ExtendedSession,
    InstrumentKind,
    Interval,
    MarketState,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.fx.yfinance_fx import YFinanceFx
from stocker.providers.market.yahoo_numbers import (
    amount_before_splits,
    currency_code,
    history_price,
    positive_decimal,
    stated_amount,
    stated_price,
    utc_moment,
    without_float_noise,
)
from stocker.providers.ratelimit import Limits, Throttle
from stocker.providers.registry import ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import (
        DividendsProvider,
        FxHistoricalProvider,
        FxLiveProvider,
        HistoryProvider,
        MarketDataProvider,
        SearchProvider,
        SplitsProvider,
    )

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

# Yahoo serves bars shorter than a day for about its last sixty days and no further back.
INTRADAY_REACH = timedelta(days=59)
# How long the splits and dividends downloaded for a symbol are kept, so that asking for
# the one and then the other costs one request.
ACTIONS_KEPT = timedelta(minutes=5)

_DAILY: Interval = "1d"
_ONE_DAY = timedelta(days=1)
# The range yfinance asks Yahoo for when it is asked for metadata and has none: a
# request it makes of its own accord. The one ``fast_info`` makes for a price names
# another, a year.
_RANGE_YFINANCE_ASKS_FOR_ITSELF = "5d"
# yfinance takes a start or an end at the first second of 1970 for none at all.
_DAY_YFINANCE_MISREADS = date(1970, 1, 1)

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


class _NoChartCame(Exception):
    """A chart download left nothing behind for a symbol: no currency and no time.

    yfinance leaves the same nothing for a symbol Yahoo does not know and for an answer
    that got lost, so this says neither.
    """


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


def _fetch_info(symbol: str) -> Mapping[str, Any]:
    """Read Yahoo's description of ``symbol`` the slow way: two requests or more. Blocking."""
    import yfinance

    info: Mapping[str, Any] = yfinance.Ticker(symbol).info
    return info


def _forget_fetched_answers() -> None:
    """Have yfinance drop the answers it keeps to requests it has already made.

    It keeps the answer to a search, and to a request for history that ends in the
    past, for as long as the process runs, so the same request would be answered from
    memory for ever: an empty answer or an error page as well as a good one. If a later
    yfinance keeps nothing, or keeps it somewhere else, there is nothing to drop here
    and the request is made all the same.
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


class _FrameChanged(Exception):
    """What yfinance handed back is not laid out the way it is read here."""


# Whether this process has already said that a frame from yfinance could not be read.
_frame_warned = False


def _warn_of_changed_frame_once(changed: _FrameChanged) -> None:
    global _frame_warned
    if _frame_warned:
        return
    _frame_warned = True
    logger.warning(
        "What yfinance handed back for a price history or for splits and dividends could "
        "not be read (%s): Yahoo is reported as unavailable for these until it can. The "
        "installed yfinance may have changed.",
        changed,
    )


@dataclass(frozen=True)
class _ChartRows:
    """A price history as yfinance handed it over, taken apart."""

    # For each bar: when it starts, then its open, high, low, close and volume.
    rows: list[tuple[object, ...]]
    # From the metadata that came with it. All are missing when nothing came.
    currency: object
    price_hint: object
    # The name of the exchange's time zone.
    zone: object


@dataclass(frozen=True)
class _ActionRows:
    """The splits and dividends of a symbol as yfinance handed them over, taken apart."""

    # For each day something happened: the day, the dividend, the currency Yahoo says
    # that dividend is in when it is not the one prices are in, and the split.
    rows: list[tuple[object, ...]]
    currency: object


def _column(frame: Any, name: str) -> list[object]:
    """One column of a frame from yfinance, or as many times None if it has none such."""
    if name in frame.columns:
        return list(frame[name])
    return [None] * len(frame.index)


def _taken_apart(
    frame: Any, metadata: Mapping[str, Any], columns: Sequence[str], needed: str | None
) -> tuple[list[tuple[object, ...]], Mapping[str, Any]]:
    """The rows of a frame yfinance handed back, each its time and then ``columns``,
    and the metadata that came with that same download: none, if none did.

    When a download leaves no metadata, asking yfinance for it makes it send a
    request of its own, for the last few days. If that one is answered there is a
    currency although nothing came of what was asked. It is told by the ``range``
    it names: a download made here asks for days by their dates, and names none.
    Metadata beside an empty frame that names a range is therefore not this
    download's, and is not believed.

    Raises ``_FrameChanged`` if the frame is not laid out as it is read here: it
    cannot be taken apart, a row has no time with a zone, or there are rows and
    no column ``needed``.
    """
    try:
        times = list(frame.index)
        if times and needed is not None and needed not in frame.columns:
            raise _FrameChanged(f"no column {needed}")
        rows = list(zip(times, *(_column(frame, name) for name in columns), strict=True))
        if not rows and _text(metadata.get("range")):
            metadata = {}
        came_with = {
            name: metadata.get(name) for name in ("currency", "priceHint", "exchangeTimezoneName")
        }
    except _FrameChanged:
        raise
    except Exception as error:
        raise _FrameChanged(f"{type(error).__name__}: {error}") from error
    for when in times:
        if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
            raise _FrameChanged("a row without a time in a time zone")
    return rows, came_with


def _fetch_history(symbol: str, interval: Interval, start: object, end: object) -> _ChartRows:
    """Read the bars of ``symbol`` from ``start`` up to ``end`` from Yahoo. Blocking.

    One download, and the metadata is what came with that same answer. The prices
    are as they were traded, divided by every split since and by nothing else:
    ``auto_adjust`` would work the dividends in as well. For a symbol Yahoo does not
    know, and for an answer that did not come, there are no rows and no currency.
    A refusal is raised, and ``_FrameChanged`` for a frame that cannot be read.
    """
    import yfinance

    _forget_fetched_answers()
    ticker = yfinance.Ticker(symbol)
    frame = ticker.history(
        start=start,
        end=end,
        interval=interval,
        auto_adjust=False,
        actions=False,
        prepost=False,
        repair=False,
    )
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    rows, came_with = _taken_apart(
        frame, metadata, ("Open", "High", "Low", "Close", "Volume"), needed="Close"
    )
    return _ChartRows(
        rows=rows,
        currency=came_with["currency"],
        price_hint=came_with["priceHint"],
        zone=came_with["exchangeTimezoneName"],
    )


def _fetch_actions(symbol: str) -> _ActionRows:
    """Read every split and dividend of ``symbol`` from Yahoo. Blocking.

    One download for both, and the metadata is what came with that same answer.
    What is missing and what is raised are as in ``_fetch_history``.
    """
    import yfinance

    _forget_fetched_answers()
    ticker = yfinance.Ticker(symbol)
    frame = ticker.actions
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    # No column is needed: one in which nothing ever happened is left out by yfinance.
    rows, came_with = _taken_apart(
        frame, metadata, ("Dividends", "Dividends FX", "Stock Splits"), needed=None
    )
    return _ActionRows(rows=rows, currency=came_with["currency"])


def _whole_days(start: datetime, end: datetime) -> tuple[date, date]:
    """The days to ask yfinance for so that every daily bar from ``start`` to ``end`` comes.

    A daily bar is known by its calendar day at its own exchange, and yfinance takes
    a day to start at that exchange's midnight and stops before the last one it is
    given. Asked with moments instead, an exchange east of Greenwich would lose its
    first day: its day begins before the same day does in UTC.
    """
    first = start.astimezone(UTC).date()
    beyond = end.astimezone(UTC).date() + _ONE_DAY
    if first == _DAY_YFINANCE_MISREADS:
        first -= _ONE_DAY
    if beyond == _DAY_YFINANCE_MISREADS:
        beyond += _ONE_DAY
    return first, beyond


def _exchange_day(what: str, when: object) -> tuple[date, tzinfo]:
    """The calendar day ``when`` falls on at its own exchange, and that exchange's zone.

    Raises ``ProviderUnavailable`` if ``when`` is not a time with a zone: yfinance
    gives every row one, so an answer without is not one that can be read.
    """
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise ProviderUnavailable(f"{what}: a row came without a time that can be read")
    return date(when.year, when.month, when.day), when.tzinfo


def _exchange_zone(chart: _ChartRows) -> tzinfo | None:
    """The time zone of the exchange a price history is from, or None if it names none."""
    for when, *_values in chart.rows:
        if isinstance(when, datetime) and when.tzinfo is not None:
            return when.tzinfo
    name = _text(chart.zone)
    if name is None:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        # No such zone here, or no name of one at all.
        return None


# The zone in which a calendar day begins last of all.
_LAST_ZONE = timezone(timedelta(hours=-12))


def _earliest_today(now: datetime) -> date:
    """Today's date where it is earliest: the day that has begun at every exchange."""
    return now.astimezone(_LAST_ZONE).date()


def _is_a_split(value: object) -> bool:
    """Whether Yahoo's ``value`` for a day says that a share was split on it."""
    sent = positive_decimal(value)
    return sent is not None and sent != 1


def _whole_number(value: object) -> int | None:
    """A volume from Yahoo, or None if it is not a count of anything."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


def _bar(
    ts: datetime, values: Sequence[object], price_hint: object, currency: str, scale: int
) -> Bar | None:
    """The bar in one row of a price history, or None if the row has no close.

    ``values`` are its open, high, low, close and volume, the prices in the quoted
    unit: ``scale`` of those make one of ``currency``. A day without a close is a
    gap, and is never made up. An open, high or low that is missing is the close,
    and the high and the low are never inside the open and the close.
    """

    def price(value: object) -> Decimal | None:
        read = history_price(value, price_hint, currency)
        return read if read is None or scale == 1 else read / scale

    opened, high, low, closed, volume = values
    close = price(closed)
    if close is None:
        return None
    open_ = price(opened) or close
    return Bar(
        ts=ts,
        open=open_,
        high=max(price(high) or close, open_, close),
        low=min(price(low) or close, open_, close),
        close=close,
        volume=_whole_number(volume),
    )


@dataclass(frozen=True)
class _Actions:
    """Every split and dividend of a symbol, each kind by its day."""

    splits: tuple[Split, ...]
    dividends: tuple[Dividend, ...]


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


class YFinanceProvider(YFinanceFx):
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
        # The splits and dividends last downloaded for a symbol, and when.
        self._actions: dict[str, tuple[datetime, _Actions]] = {}
        # Held while those of a symbol are downloaded, so that two who ask share one download.
        self._actions_locks: dict[str, asyncio.Lock] = {}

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

    def _fx_symbol(self, base: str, quote: str) -> str:
        """How Yahoo writes the pair that prices one ``base`` in ``quote``."""
        return f"{base}{quote}{_FX_MARK}"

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
        what = symbols[0] if len(symbols) == 1 else f"{len(symbols)} symbols"
        # yfinance is synchronous, and slow to load: both steps are for a worker thread.
        try:
            send = await asyncio.to_thread(_batched_call, symbols)
        except _BatchCallChanged:
            raise
        except Exception as error:
            # yfinance could not be loaded, or could not set up its session. That says
            # nothing of the call having changed, and nothing was sent.
            raise _unavailable(what, error) from error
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

    async def _download[Answer](self, what: str, fetch: Callable[[], Answer]) -> Answer:
        """Take a turn, then run ``fetch``, a blocking download about ``what``, in a
        worker thread.

        Raises ``RateLimited`` if Yahoo refuses and ``ProviderUnavailable`` for
        anything else that is raised. Never "no such symbol": of a symbol Yahoo does
        not know, yfinance raises nothing in these downloads. An answer that came and
        could not be read is unavailable too, and the first of those in a process is
        a warning: waiting does not mend it.
        """
        from yfinance.exceptions import YFRateLimitError

        await self._wait_my_turn()
        try:
            return await asyncio.to_thread(fetch)
        except YFRateLimitError as error:
            raise RateLimited(self.id) from error
        except _FrameChanged as changed:
            _warn_of_changed_frame_once(changed)
            raise _unavailable(what, changed) from changed
        except Exception as error:
            raise _unavailable(what, error) from error

    async def _no_chart_came(self, symbol: str) -> NoReturn:
        """Raise the reason no chart of ``symbol`` came, not even its currency.

        yfinance does not say. Either Yahoo does not know the symbol or the answer
        got lost, and the second must never pass for the first, nor for a symbol
        with no history. So Yahoo is asked what the symbol is. That raises
        ``SymbolNotSupported`` if it does not know it, and ``RateLimited`` or
        ``ProviderUnavailable`` if it cannot be asked now. If Yahoo knows the
        symbol, its chart should have come: that is ``ProviderUnavailable`` too.
        """
        await self.describe(symbol)
        raise ProviderUnavailable(f"{symbol}: Yahoo knows it, and no chart of it came")

    def _today_at(self, zone: tzinfo, now: datetime) -> date:
        """The latest calendar day that can have begun at an exchange in ``zone``."""
        return (now + MAX_AHEAD_OF_CLOCK).astimezone(zone).date()

    async def get_history(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """The bars of ``symbol`` from ``start`` to ``end``, for one request to Yahoo.

        Prices are adjusted for every split up to ``adjusted_through``, which is
        today's date at the symbol's exchange, and for no dividend. A bar
        without a usable close is left out: a gap, never a zero. A daily bar is
        timed at midnight UTC of its own calendar day at its exchange, any other at
        its start. Bars shorter than a day reach back ``INTRADAY_REACH`` and no
        further: an earlier ``start`` is moved up to that.

        Empty when Yahoo knows the symbol and has no bars in those days. Raises
        ``SymbolNotSupported`` if it does not know the symbol or prices it in a
        currency Stocker does not handle, ``RateLimited`` if it refuses and
        ``ProviderUnavailable`` if no answer came.
        """
        now = self._clock.now()
        if interval != _DAILY:
            start = max(start, now - INTRADAY_REACH)
        if start > end:
            # Nothing lies between them, so no chart is asked for. A series still names
            # its currency, and that is asked: one request, which also tells whether
            # Yahoo knows the symbol.
            info = await self.describe(symbol)
            return self._series(symbol, interval, info.currency, {}, _earliest_today(now))
        asked: tuple[object, object] = (start, end)
        if interval == _DAILY:
            asked = _whole_days(start, end)
        chart = await self._download(symbol, partial(_fetch_history, symbol, interval, *asked))
        if chart.currency is None:
            await self._no_chart_came(symbol)
        quoted_currency = currency_code(chart.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(symbol)
        currency, _one, scale = to_major(quoted_currency, Decimal(1))
        bars: dict[datetime, Bar] = {}
        for when, *values in chart.rows:
            ts = self._bar_time(symbol, interval, when, now)
            if ts is None or not start <= ts <= end or ts in bars:
                continue
            bar = _bar(ts, values, chart.price_hint, currency, scale)
            if bar is not None:
                bars[ts] = bar
        zone = _exchange_zone(chart)
        # The same day a split is counted as having happened by, in ``_actions_in``.
        today = _earliest_today(now) if zone is None else self._today_at(zone, now)
        return self._series(symbol, interval, currency, bars, today)

    def _series(
        self,
        symbol: str,
        interval: Interval,
        currency: str,
        bars: Mapping[datetime, Bar],
        today: date,
    ) -> BarSeries:
        return BarSeries(
            symbol=symbol,
            interval=interval,
            currency=currency,
            bars=tuple(bars[ts] for ts in sorted(bars)),
            # Yahoo's chart is adjusted for every split up to the moment it is fetched,
            # and a split happens on its day at the exchange.
            adjusted_through=today,
            source=self.id,
        )

    def _bar_time(
        self, symbol: str, interval: Interval, when: object, now: datetime
    ) -> datetime | None:
        """The ``ts`` of the bar yfinance times at ``when``, or None for a bar that our
        clock says cannot have begun yet.

        Raises ``ProviderUnavailable`` if ``when`` is not a time with a zone.
        """
        day, zone = _exchange_day(symbol, when)
        if interval == _DAILY:
            if day > self._today_at(zone, now):
                return None
            return datetime(day.year, day.month, day.day, tzinfo=UTC)
        moment = utc_moment(when)
        if moment is None or moment > now + MAX_AHEAD_OF_CLOCK:
            return None
        return moment

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        """The splits of ``symbol`` with an ex-date on or after ``since``, the earliest
        first. They and its dividends are one request to Yahoo, kept ``ACTIONS_KEPT``.

        Raises as ``get_history`` does.
        """
        actions = await self._actions_of(symbol)
        return [split for split in actions.splits if since is None or split.ex_date >= since]

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        """The dividends of ``symbol`` with an ex-date on or after ``since``, the earliest
        first. They and its splits are one request to Yahoo, kept ``ACTIONS_KEPT``.

        An amount is what was paid for one share on the ex-date, as shares were
        counted then: it is not adjusted for the splits since. Yahoo states it
        divided by them, and that is undone with the splits of the same download. A
        dividend from before a split whose ratio could not be trusted cannot be
        restored, and is left out. Raises as ``get_history`` does.
        """
        actions = await self._actions_of(symbol)
        return [paid for paid in actions.dividends if since is None or paid.ex_date >= since]

    def _still_kept(self, fetched_at: datetime, now: datetime) -> bool:
        # The first half is for a clock that was set back: nothing is kept for longer.
        return timedelta(0) <= now - fetched_at < ACTIONS_KEPT

    async def _actions_of(self, symbol: str) -> _Actions:
        """Every split and dividend of ``symbol`` that has happened, downloaded now or
        within the last ``ACTIONS_KEPT``. An answer that failed is not kept."""
        async with self._actions_locks.setdefault(symbol, asyncio.Lock()):
            now = self._clock.now()
            kept = self._actions.get(symbol)
            if kept is not None and self._still_kept(kept[0], now):
                return kept[1]
            try:
                rows = await self._download(symbol, partial(_fetch_actions, symbol))
                actions = await self._actions_in(symbol, rows, now)
                self._actions[symbol] = (now, actions)
            finally:
                # Nothing is held for a symbol nobody is asking about any more.
                self._actions = {
                    name: (at, answer)
                    for name, (at, answer) in self._actions.items()
                    if self._still_kept(at, now)
                }
                self._actions_locks = {
                    name: lock
                    for name, lock in self._actions_locks.items()
                    if lock.locked() or name in self._actions
                }
            return actions

    async def _actions_in(self, symbol: str, answer: _ActionRows, now: datetime) -> _Actions:
        """The splits and dividends in what yfinance handed over, those that have
        happened by today at the exchange.

        Yahoo states a dividend divided by every split with an ex-date on that
        dividend's own day or later. (On the same day too: where a share splits on
        the day it goes ex-dividend, Yahoo gives a fifth of what was paid on a
        five-for-one.) Each dividend is multiplied back by exactly those splits.

        That holds once a split's day is over, and an amount out by the ratio of a
        split must never leave here. So, by a split's ex-date and today at the
        exchange (by the clock as it stands):

        - before today: Yahoo has divided by it, and it is undone;
        - after today (a split announced, or one listed a few minutes early): Yahoo
          has divided nothing by it yet, and it is left out of the sum altogether;
        - today: nobody can tell whether Yahoo has divided yet. The dividends up to
          and on that day are withheld from this answer, and are in tomorrow's, as
          paid.

        The split itself is listed by its own rule in all three.
        """
        if answer.currency is None:
            await self._no_chart_came(symbol)
        quoted_currency = currency_code(answer.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(symbol)
        happened: list[tuple[date, object, object, object]] = []
        # Today at the exchange by our clock as it stands, with nothing allowed for a
        # clock that is slow: this is not about believing a time, but about whether
        # Yahoo has had a split's whole day to work it in.
        today: date | None = None
        for when, amount, own_currency, ratio in answer.rows:
            day, zone = _exchange_day(symbol, when)
            today = now.astimezone(zone).date()
            if day > self._today_at(zone, now):
                # Announced, and not yet happened: nothing is adjusted for it.
                continue
            happened.append((day, amount, own_currency, ratio))

        splits: list[Split] = []
        # The day of the latest split whose ratio could not be trusted.
        unknown_through: date | None = None
        # Today, if a split is listed for today: the one day nobody can tell.
        pending_through: date | None = None
        for day, _amount, _own_currency, value in happened:
            if day == today and _is_a_split(value):
                pending_through = day
            ratio = split_ratio(value)
            if ratio is not None:
                splits.append(
                    Split(ex_date=day, ratio_from=ratio[0], ratio_to=ratio[1], source=self.id)
                )
            elif _is_a_split(value):
                logger.warning(
                    "Yahoo gives a split of %s on %s as %s new shares for each old one, which "
                    "is not the ratio of two whole numbers: it is left out.",
                    symbol,
                    day,
                    value,
                )
                if today is not None and day < today:
                    unknown_through = day if unknown_through is None else max(unknown_through, day)

        dividends: list[Dividend] = []
        not_restored = 0
        withheld = 0
        for day, value, own_currency, _ratio in happened:
            stated = stated_amount(value)
            if stated is None:
                continue
            if pending_through is not None and day <= pending_through:
                withheld += 1
                continue
            if unknown_through is not None and day <= unknown_through:
                not_restored += 1
                continue
            splits_since = Fraction(1)
            for split in splits:
                if today is not None and day <= split.ex_date < today:
                    splits_since *= Fraction(split.ratio_to, split.ratio_from)
            paid = self._dividend(
                symbol,
                day,
                amount_before_splits(stated, splits_since),
                _text(own_currency) or quoted_currency,
            )
            if paid is not None:
                dividends.append(paid)
        if withheld:
            logger.debug(
                "%d dividends of %s up to %s are withheld for today: a split is listed for "
                "today, and Yahoo may or may not have divided them by it yet.",
                withheld,
                symbol,
                pending_through,
            )
        if not_restored:
            logger.warning(
                "%d dividends of %s up to %s are left out: Yahoo states them divided by a "
                "split whose ratio could not be trusted, so what was paid cannot be told.",
                not_restored,
                symbol,
                unknown_through,
            )
        return _Actions(
            splits=tuple(sorted(splits, key=lambda split: split.ex_date)),
            dividends=tuple(sorted(dividends, key=lambda paid: paid.ex_date)),
        )

    def _dividend(
        self, symbol: str, day: date, amount: Decimal, quoted_currency: str
    ) -> Dividend | None:
        """The dividend of ``amount`` for each share, in the quoted unit it is said to be
        in, or None if its currency cannot be told."""
        if currency_code(quoted_currency) is None:
            logger.warning(
                "Yahoo gives a dividend of %s on %s in a currency Stocker cannot price in: "
                "it is left out.",
                symbol,
                day,
            )
            return None
        currency, in_major, _scale = to_major(quoted_currency, amount)
        return Dividend(ex_date=day, amount=in_major, currency=currency, source=self.id)


SPEC = ProviderSpec(
    id=YFinanceProvider.id,
    display_name=YFinanceProvider.display_name,
    requires_api_key=YFinanceProvider.requires_api_key,
    capabilities=frozenset(
        {
            "quote",
            "describe",
            "search",
            "history_daily",
            "history_intraday",
            "splits",
            "dividends",
            "fx_live",
            "fx_historical",
        }
    ),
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
    _history: HistoryProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _splits: SplitsProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _dividends: DividendsProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _fx_live: FxLiveProvider = YFinanceProvider(SystemClock(), batch_size=1)
    _fx_historical: FxHistoricalProvider = YFinanceProvider(SystemClock(), batch_size=1)
