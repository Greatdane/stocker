"""One way of asking a web service for JSON, shared by every provider that speaks HTTP.

It takes the provider's turn at the rate limiter, sends one request, and says what
went wrong in the provider errors everything else understands. A number in an answer
arrives as a ``Decimal`` read from the text the service sent, never as a float.

An address may carry a key in its query, and a header may be one. So an error's
message is the provider's id and the HTTP status, or the class of what was raised, and
nothing else: no address, no header, no part of the body. The error httpx raised is not
kept on ours either, because its text may name the address. The status and the body
are on the error as attributes, for the provider that has to look at them.

httpx itself logs every request it sends, with the whole address. From the first
client made here on, that line of its log is dropped, wherever the request came from.
"""

import json
import logging
import math
from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx

from stocker.domain.errors import (
    AuthError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers.ratelimit import Throttle

logger = logging.getLogger(__name__)

_NOT_JSON: Any = object()


def _no_addresses(record: logging.LogRecord) -> bool:
    """Whether a record of httpx's log may be kept: a warning or worse. What it logs
    below that is each request with its address, query and all."""
    return record.levelno >= logging.WARNING


def keep_addresses_out_of_the_log() -> None:
    """Have httpx log no request: it logs each with its whole address."""
    # The same function every time, so it is added once however often this is called.
    logging.getLogger("httpx").addFilter(_no_addresses)


def _parsed(response: httpx.Response) -> Any:
    """The body as JSON with every number that is not whole a ``Decimal``, or
    ``_NOT_JSON``."""
    try:
        # ``parse_constant`` is for NaN and the infinities, which Python reads although
        # JSON has no word for them: not floats either, and not finite, so refused later.
        return json.loads(response.text, parse_float=Decimal, parse_constant=Decimal)
    except (ValueError, RecursionError):
        return _NOT_JSON


def _retry_after(response: httpx.Response) -> timedelta | None:
    """How long the service said to stay away, when it said so in seconds."""
    stated = response.headers.get("Retry-After")
    if stated is None:
        return None
    try:
        seconds = float(stated)
    except ValueError:
        # A date, which HTTP also allows, or nothing that can be read.
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    try:
        return timedelta(seconds=seconds)
    except OverflowError:
        return None


class JsonClient:
    """Asks one provider's service for JSON."""

    def __init__(
        self,
        provider_id: str,
        http: httpx.AsyncClient,
        throttle: Throttle,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> None:
        keep_addresses_out_of_the_log()
        self._provider_id = provider_id
        self._http = http
        # Awaited once before each request.
        self._throttle = throttle
        # Sent with every request. May hold a key: never logged, never in an error.
        self._headers = dict(headers or {})
        self._timeout = timeout

    async def get(self, url: str, params: Mapping[str, str] | None = None) -> Any:
        """The JSON the service answers a GET of ``url`` with, for one turn and one
        request.

        Raises ``RateLimited`` for a 429, with ``retry_after`` when the service names a
        number of seconds; ``AuthError`` for a 401 or 403; ``SymbolNotSupported`` for a
        404; and ``ProviderUnavailable`` for any other status but 200, a timeout, a
        failure to connect, and a body that is not JSON. Each carries ``status`` and
        ``body`` (the JSON, or None), which are None when no answer came. A redirect is
        not followed. Whatever the throttle raises is passed on, and nothing is sent.
        """
        await self._throttle()
        failure: str | None = None
        try:
            response = await self._http.get(
                url,
                params=params,
                headers=self._headers,
                timeout=self._timeout,
                follow_redirects=False,
            )
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            failure = type(error).__name__
        if failure is not None:
            # Raised out here, so that what httpx raised does not travel with it.
            logger.debug("%s did not answer: %s", self._provider_id, failure)
            raise ProviderUnavailable(f"{self._provider_id}: {failure}")

        status = response.status_code
        body = _parsed(response)
        if status == httpx.codes.OK and body is not _NOT_JSON:
            return body

        what = f"{self._provider_id}: HTTP {status}"
        refused: ProviderError
        if status == httpx.codes.OK:
            refused = ProviderUnavailable(f"{what}, and the body is not JSON")
        elif status == httpx.codes.TOO_MANY_REQUESTS:
            refused = RateLimited(what, retry_after=_retry_after(response))
        elif status in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
            refused = AuthError(what)
        elif status == httpx.codes.NOT_FOUND:
            refused = SymbolNotSupported(what)
        else:
            refused = ProviderUnavailable(what)
        refused.status = status
        refused.body = None if body is _NOT_JSON else body
        logger.debug("%s", refused)
        raise refused
