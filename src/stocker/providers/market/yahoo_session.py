"""yfinance is imported only when a request is made: it is slow to load, and
nothing that merely imports this module should pay for it.
"""

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar

from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)

if TYPE_CHECKING:
    from stocker.clock import Clock
    from stocker.providers.ratelimit import Throttle

# The name the provider logged under when it was one module. All of its modules log here.
logger = logging.getLogger("stocker.providers.market.yfinance_provider")

# When Yahoo answers the batched call this many times running with a client error (HTTP
# 4xx, other than 429), it is not down: the request is wrong for it, so the call counts
# as changed and prices are asked for the other way.
CLIENT_ERRORS_BEFORE_FALLBACK = 3
# From then on the batched call is tried again no more often than this, until it works.
BATCH_PROBE_INTERVAL = timedelta(minutes=30)

_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_CLIENT_ERRORS = range(400, 500)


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


# How Yahoo marks a currency pair: GBPJPY=X, or JPY=X for a pair that starts with the dollar.
_FX_MARK = "=X"
_FX_UNNAMED_BASE = "USD"
_CURRENCY_LENGTH = 3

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


class YahooSession:
    """What every half of ``YFinanceProvider`` asks Yahoo through. That is the only class
    this is for: it supplies everything named under ``TYPE_CHECKING`` below."""

    if TYPE_CHECKING:
        id: ClassVar[str]
        _clock: Clock
        _throttle: Throttle | None
        _client_errors: int
        _probe_batch_at: datetime | None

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
