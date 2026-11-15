"""A made-up web service for the providers that speak HTTP: no test reaches the network.

``Served`` answers through ``httpx.MockTransport``. Every body it is given is invented,
written as the text a service would send, so that a test controls how a number is spelt.
"""

from collections.abc import Mapping
from datetime import UTC, datetime

import httpx

from stocker.providers.http import JsonClient

# The providers' clock in these tests: Sunday 15 November 2026, 14:00 UTC.
NOW = datetime(2026, 11, 15, 14, 0, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


class CountingThrottle:
    def __init__(self) -> None:
        self.count = 0
        # Raised instead of letting the request through, when set.
        self.error: Exception | None = None

    async def __call__(self) -> None:
        self.count += 1
        if self.error is not None:
            raise self.error


class Served:
    """What the made-up service answers, and a record of what it was asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.throttle = CountingThrottle()
        # Raised for every request, when set: the service cannot be reached.
        self.error: Exception | None = None
        # Answered to every request, when set, whatever else is known.
        self.everything: httpx.Response | None = None
        self._answers: list[tuple[str, httpx.Response]] = []

    def answer(
        self,
        part_of_url: str,
        body: str,
        *,
        status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Answer a request whose address contains ``part_of_url`` with ``body``.

        The answer given last is looked at first.
        """
        self._answers.insert(0, (part_of_url, _response(status, body, headers)))

    def refuse(self, *, retry_after: str | None = None) -> None:
        """Answer everything from now on with a refusal for rate."""
        headers = {} if retry_after is None else {"Retry-After": retry_after}
        self.everything = _response(429, "Too Many Requests", headers)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.everything is not None:
            return self.everything
        address = str(request.url)
        for part_of_url, response in self._answers:
            if part_of_url in address:
                return response
        return _response(404, "Not Found", None)

    def addresses(self) -> list[str]:
        """The address of each request, in the order they were made."""
        return [str(request.url) for request in self.requests]

    def http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))

    def client(self, provider_id: str) -> JsonClient:
        return JsonClient(provider_id, self.http(), self.throttle)


def _response(status: int, body: str, headers: Mapping[str, str] | None) -> httpx.Response:
    return httpx.Response(status, content=body.encode(), headers=dict(headers or {}))
