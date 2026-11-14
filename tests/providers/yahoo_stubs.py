"""Stand-ins for the three ways the Yahoo provider reads yfinance.

Nothing here touches the network and every value a test puts in is made up.

``StubYahoo`` answers ``YfData.get_raw_json``, the call that prices many
symbols in one request. Its answer has the shape of Yahoo's: ``{"quoteResponse":
{"result": [...], "error": None}}``, one dict for each symbol it knows, and a
symbol it does not know simply left out.

``Stub`` answers ``yfinance.Ticker`` and has the shape of yfinance 1.x:
``Ticker(symbol).fast_info.last_price`` fetches (and so can raise) when read,
``Ticker(symbol).get_history_metadata()`` is the chart metadata that fetch
left behind (``currency``, ``priceHint``, ``regularMarketTime`` and, usually,
``regularMarketPrice``), and ``Ticker(symbol).info`` is a plain dict. An
unknown symbol raises ``KeyError`` from ``fast_info`` and has an ``info`` with
no ``quoteType``. ``regularMarketTime`` in the chart metadata is a pandas
``Timestamp`` in the exchange's time zone, which is what yfinance makes of
the seconds Yahoo sends.

``StubSearch`` answers ``yfinance.Search``: ``Search(query, ...).quotes`` is a
list of dicts with ``symbol``, ``quoteType``, ``exchange``, ``exchDisp``,
``shortname`` and, for some, ``longname``. The request is made when the object
is built, so that is where it raises. ``Search(...).response`` is the whole body
Yahoo sent, parsed. yfinance 1.8.0 does not raise for a body it cannot use: of
one that is not JSON it keeps ``{}``, of one without ``quotes`` it keeps what
came, and ``quotes`` is ``[]`` either way.
"""

import threading
import time
from typing import Any

import curl_cffi.requests.exceptions as curl_errors
import pandas as pd
import pytest
import yfinance
from yfinance.data import YfData

# When the made-up prices were traded: seconds since 1970, as Yahoo writes a time.
TRADED = 1794578400
CHART_TRADED = 1794574800

_NOT_SET: Any = object()


def chart_time(seconds: int = CHART_TRADED, zone: str = "Europe/London") -> pd.Timestamp:
    """A time as yfinance gives it in chart metadata: a Timestamp in the exchange's zone."""
    return pd.Timestamp(seconds, unit="s", tz="UTC").tz_convert(zone)


class _Answered:
    def __init__(self, status: int) -> None:
        self.status_code = status


def http_error(status: int) -> Exception:
    """What yfinance's HTTP client raises when Yahoo answers with an error status."""
    return curl_errors.HTTPError(f"HTTP Error {status}: ", 0, _Answered(status))


def from_the_session(error: Exception) -> Exception:
    """``error`` as it is when raised inside yfinance's session code (``yfinance.data``),
    where cookies, consent pages and crumbs are handled."""
    scope: dict[str, Any] = {"__name__": "yfinance.data"}
    exec("def read_the_consent_page(error):\n    raise error", scope)
    try:
        scope["read_the_consent_page"](error)
    except Exception as raised:
        return raised
    raise AssertionError("nothing was raised")


class StubYahoo:
    """What the stubbed batched call answers, and a record of how it was used."""

    def __init__(self) -> None:
        self.results: dict[str, dict[str, Any]] = {}
        # A symbol Yahoo answers under another spelling -> that spelling.
        self.renamed: dict[str, str] = {}
        # Raised by every call, when set.
        self.error: Exception | None = None
        # Returned whole by every call, when set, whatever was asked.
        self.answer: Any = _NOT_SET
        self.requests = 0
        self.urls: list[str] = []
        self.params: list[dict[str, Any]] = []
        self._monkeypatch: pytest.MonkeyPatch | None = None

    def add(self, symbol: str, **fields: Any) -> None:
        """Make Yahoo know ``symbol``, with ``fields`` as its quote."""
        self.results[symbol] = {"symbol": symbol, **fields}

    def rename(self, asked: str, answered: str) -> None:
        """Make Yahoo answer for ``asked`` with the row it has as ``answered``."""
        self.renamed[asked] = answered

    def asked(self) -> list[list[str]]:
        """The symbols of each request, in the order the requests were made."""
        return [params["symbols"].split(",") for params in self.params]

    def get_raw_json(self, url: str, params: Any = None, timeout: int = 30) -> Any:
        self.requests += 1
        self.urls.append(url)
        self.params.append(dict(params))
        if self.error is not None:
            raise self.error
        if self.answer is not _NOT_SET:
            return self.answer
        wanted = [self.renamed.get(s, s) for s in params["symbols"].split(",")]
        # Yahoo answers in capitals whatever it was asked in.
        rows = [self.results.get(s) or self.results.get(s.upper()) for s in wanted]
        found = [row for row in rows if row is not None]
        return {"quoteResponse": {"result": found, "error": None}}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def get_raw_json(_data: YfData, url: str, params: Any = None, timeout: int = 30) -> Any:
            return self.get_raw_json(url, params, timeout)

        self._monkeypatch = monkeypatch
        monkeypatch.setattr(YfData, "get_raw_json", get_raw_json, raising=False)

    def remove(self) -> None:
        """Take the call out of yfinance, as an upgrade that renames it would."""
        assert self._monkeypatch is not None
        self._monkeypatch.delattr(YfData, "get_raw_json")

    def restore(self) -> None:
        """Put the call back after ``remove``."""
        assert self._monkeypatch is not None
        self.install(self._monkeypatch)


class StubSearch:
    """What the stubbed ``yfinance.Search`` finds, and a record of how it was used."""

    def __init__(self) -> None:
        self.answers: dict[str, list[Any]] = {}
        # Raised by every search, when set.
        self.error: Exception | None = None
        # Returned as ``quotes`` by every search, when set, whatever was asked.
        self.quotes: Any = _NOT_SET
        # The whole body every search is answered with, when set, as yfinance keeps it:
        # ``{}`` is what it keeps of a body that was not JSON.
        self.body: Any = _NOT_SET
        # A later yfinance whose search no longer keeps the body it was sent.
        self.keeps_response = True
        # The query and the keyword arguments of each search, in order.
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # How many searches had been made each time yfinance was told to forget its answers.
        self.forgotten_before: list[int] = []

    def answer(self, query: str, quotes: list[Any]) -> None:
        """Make a search for exactly ``query`` find ``quotes``."""
        self.answers[query] = quotes

    @property
    def requests(self) -> int:
        return len(self.calls)

    def search(self, query: str, **options: Any) -> "_Found":
        self.calls.append((query, options))
        if self.error is not None:
            raise self.error
        if self.body is not _NOT_SET:
            body = self.body
        elif self.quotes is not _NOT_SET:
            body = {"count": 0, "quotes": self.quotes, "news": [], "lists": []}
        else:
            # Yahoo sends no more than it was asked for.
            quotes = self.answers.get(query, [])[: options.get("max_results", 8)]
            body = {"count": len(quotes), "quotes": quotes, "news": [], "lists": []}
        return _Found(body) if self.keeps_response else _FoundWithoutResponse(body)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(yfinance, "Search", self.search)
        # yfinance keeps what it fetched for a search; the provider has it forgotten.
        monkeypatch.setattr(YfData.cache_get, "cache_clear", self._forget)

    def _forget(self) -> None:
        self.forgotten_before.append(self.requests)


class _FoundWithoutResponse:
    def __init__(self, body: Any) -> None:
        # As yfinance reads them out of the body: nothing, when there is no such part.
        self.quotes = body.get("quotes", [])


class _Found(_FoundWithoutResponse):
    def __init__(self, body: Any) -> None:
        super().__init__(body)
        self.response = body


class StubFastInfo:
    def __init__(self, stub: "Stub", symbol: str) -> None:
        self._stub = stub
        self._symbol = symbol

    def _read(self, field: str) -> Any:
        with self._stub.fetching():
            error = self._stub.errors.get(self._symbol)
            if error is not None:
                raise error
            if self._symbol not in self._stub.fast:
                raise KeyError(field)
            return self._stub.fast[self._symbol][field]

    @property
    def last_price(self) -> Any:
        return self._read("last_price")

    @property
    def previous_close(self) -> Any:
        # A second download in the real library.
        raise AssertionError("the previous close must not be fetched")


class StubTicker:
    def __init__(self, stub: "Stub", symbol: str) -> None:
        self._stub = stub
        self._symbol = symbol

    @property
    def fast_info(self) -> StubFastInfo:
        return StubFastInfo(self._stub, self._symbol)

    def get_history_metadata(self) -> dict[str, Any]:
        self._stub.metadata_reads.append(self._symbol)
        return self._stub.metadata.get(self._symbol, {})

    @property
    def info(self) -> dict[str, Any]:
        self._stub.info_reads.append(self._symbol)
        error = self._stub.info_errors.get(self._symbol) or self._stub.errors.get(self._symbol)
        if error is not None:
            raise error
        return self._stub.infos.get(self._symbol, {"trailingPegRatio": None})


class Stub:
    """What the stubbed ``yfinance.Ticker`` answers, and a record of how it was used."""

    def __init__(self) -> None:
        self.fast: dict[str, dict[str, Any]] = {}
        self.metadata: dict[str, dict[str, Any]] = {}
        self.metadata_reads: list[str] = []
        self.infos: dict[str, dict[str, Any]] = {}
        self.info_reads: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.info_errors: dict[str, Exception] = {}
        self.fetch_seconds = 0.0
        self.most_in_flight = 0
        self._in_flight = 0
        self._lock = threading.Lock()

    def add(
        self,
        symbol: str,
        *,
        last_price: Any,
        currency: Any,
        price_hint: Any = 2,
        market_price: Any = None,
        market_time: Any = _NOT_SET,
    ) -> None:
        """Make ``symbol`` quote at ``last_price``.

        ``market_price`` is the metadata's ``regularMarketPrice``; when it is
        None the metadata has none, and the provider is left with ``last_price``.
        ``market_time`` is its ``regularMarketTime``.
        """
        if market_time is _NOT_SET:
            market_time = chart_time()
        self.fast[symbol] = {"last_price": last_price}
        metadata = {
            "currency": currency,
            "priceHint": price_hint,
            "regularMarketTime": market_time,
        }
        if market_price is not None:
            metadata["regularMarketPrice"] = market_price
        self.metadata[symbol] = {k: v for k, v in metadata.items() if v is not None}

    def add_info(self, symbol: str, **info: Any) -> None:
        self.infos[symbol] = info

    def fail(self, symbol: str, error: Exception) -> None:
        """Make everything asked about ``symbol`` raise ``error``."""
        self.errors[symbol] = error

    def fail_info(self, symbol: str, error: Exception) -> None:
        """Make only the description of ``symbol`` raise ``error``; its price still answers."""
        self.info_errors[symbol] = error

    def ticker(self, symbol: str) -> StubTicker:
        return StubTicker(self, symbol)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(yfinance, "Ticker", self.ticker)

    def fetching(self) -> "_Fetch":
        return _Fetch(self)


class _Fetch:
    def __init__(self, stub: Stub) -> None:
        self._stub = stub

    def __enter__(self) -> None:
        with self._stub._lock:
            self._stub._in_flight += 1
            self._stub.most_in_flight = max(self._stub.most_in_flight, self._stub._in_flight)
        time.sleep(self._stub.fetch_seconds)

    def __exit__(self, *exc: object) -> None:
        with self._stub._lock:
            self._stub._in_flight -= 1
