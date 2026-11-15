"""The shared HTTP client, against a made-up service. Nothing here touches the network."""

import logging
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from contract import floats_in
from fx_stubs import Served

from stocker.domain.errors import (
    AuthError,
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.providers import http
from stocker.providers.http import JsonClient
from stocker.providers.ratelimit import LocallyThrottled

URL = "https://example.test/x"


@pytest.fixture
def served() -> Served:
    return Served()


async def test_numbers_arrive_as_decimals(served: Served) -> None:
    served.answer("/x", '{"rate": 191.42, "tiny": 1.5e-7, "long": 0.30000000000000004, "n": 3}')
    body = await served.client("made_up").get(URL)
    assert body == {
        "rate": Decimal("191.42"),
        "tiny": Decimal("1.5E-7"),
        "long": Decimal("0.30000000000000004"),
        "n": 3,
    }
    assert floats_in(body) == []


async def test_a_number_json_has_no_word_for_is_not_a_float_either(served: Served) -> None:
    # Python reads these three words although JSON has none of them.
    served.answer("/x", '{"a": NaN, "b": Infinity, "c": -Infinity}')
    body = await served.client("made_up").get(URL)
    assert floats_in(body) == []
    assert all(isinstance(value, Decimal) and not value.is_finite() for value in body.values())


async def test_the_request_carries_its_parameters_and_headers(served: Served) -> None:
    served.answer("/x", "{}")
    client = JsonClient("made_up", served.http(), served.throttle, headers={"X-Made-Up": "a value"})
    await client.get(URL, {"base": "GBP", "quotes": "JPY,USD"})
    (request,) = served.requests
    assert request.method == "GET"
    assert request.url.params["base"] == "GBP"
    assert request.url.params["quotes"] == "JPY,USD"
    assert request.headers["X-Made-Up"] == "a value"


@pytest.mark.parametrize(
    "status,error",
    [
        (429, RateLimited),
        (401, AuthError),
        (403, AuthError),
        (404, SymbolNotSupported),
        (500, ProviderUnavailable),
        (503, ProviderUnavailable),
        (302, ProviderUnavailable),
        (204, ProviderUnavailable),
        (400, ProviderUnavailable),
        (422, ProviderUnavailable),
    ],
)
async def test_statuses_map_to_errors(
    served: Served, status: int, error: type[ProviderError]
) -> None:
    served.answer("/x", '{"rate": 1.5}', status=status, headers={"Location": "https://b.test/"})
    with pytest.raises(ProviderError) as raised:
        await served.client("made_up").get(URL)
    assert type(raised.value) is error
    assert str(raised.value) == f"made_up: HTTP {status}"
    # A redirect is not followed: the request went to one place only.
    assert len(served.requests) == 1


async def test_an_error_carries_the_status_and_the_body(served: Served) -> None:
    served.answer("/x", '{"status": 422, "message": "made-up reason", "n": 1.5}', status=422)
    with pytest.raises(ProviderUnavailable) as raised:
        await served.client("made_up").get(URL)
    assert raised.value.status == 422
    assert raised.value.body == {"status": 422, "message": "made-up reason", "n": Decimal("1.5")}
    assert "made-up reason" not in str(raised.value)
    assert "made-up reason" not in repr(raised.value)


async def test_an_error_whose_body_is_not_json_carries_none(served: Served) -> None:
    served.answer("/x", "<html>made-up page</html>", status=404)
    with pytest.raises(SymbolNotSupported) as raised:
        await served.client("made_up").get(URL)
    assert (raised.value.status, raised.value.body) == (404, None)


async def test_an_error_that_is_no_answer_carries_neither(served: Served) -> None:
    served.error = httpx.ConnectError("made-up failure")
    with pytest.raises(ProviderUnavailable) as raised:
        await served.client("made_up").get(URL)
    assert (raised.value.status, raised.value.body) == (None, None)
    # An error from anywhere else has neither as well.
    assert (ProviderUnavailable("x").status, ProviderUnavailable("x").body) == (None, None)


async def test_retry_after_header_is_carried(served: Served) -> None:
    served.refuse(retry_after="120")
    with pytest.raises(RateLimited) as raised:
        await served.client("made_up").get(URL)
    assert raised.value.retry_after == timedelta(seconds=120)
    assert raised.value.status == 429


@pytest.mark.parametrize(
    "header", [None, "", "soon", "Wed, 21 Oct 2026 07:28:00 GMT", "-5", "nan", "inf", "1e999"]
)
async def test_a_retry_after_that_is_no_number_of_seconds_is_none(
    served: Served, header: str | None
) -> None:
    served.refuse(retry_after=header)
    with pytest.raises(RateLimited) as raised:
        await served.client("made_up").get(URL)
    assert raised.value.retry_after is None
    assert not isinstance(raised.value, LocallyThrottled)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectTimeout("made-up timeout"),
        httpx.ReadTimeout("made-up timeout"),
        httpx.ConnectError("made-up failure"),
        httpx.ReadError("made-up failure"),
        httpx.RemoteProtocolError("made-up failure"),
        httpx.TooManyRedirects("made-up failure"),
    ],
)
async def test_timeouts_and_transport_errors_are_unavailable(
    served: Served, failure: Exception
) -> None:
    served.error = failure
    with pytest.raises(ProviderUnavailable) as raised:
        await served.client("made_up").get(URL)
    assert type(raised.value) is ProviderUnavailable
    assert str(raised.value) == f"made_up: {type(failure).__name__}"


@pytest.mark.parametrize("body", ["", "<html>made-up page</html>", '{"rate": 1.5', "[" * 100_000])
async def test_a_body_that_is_not_json_is_unavailable(served: Served, body: str) -> None:
    served.answer("/x", body)
    with pytest.raises(ProviderUnavailable) as raised:
        await served.client("made_up").get(URL)
    assert type(raised.value) is ProviderUnavailable
    assert (raised.value.status, raised.value.body) == (200, None)
    assert str(raised.value) == "made_up: HTTP 200, and the body is not JSON"


async def test_a_bug_is_not_passed_off_as_an_outage(served: Served) -> None:
    served.error = ZeroDivisionError("made-up bug")
    with pytest.raises(ZeroDivisionError):
        await served.client("made_up").get(URL)


@pytest.mark.parametrize("status", [401, 404, 429, 500])
async def test_errors_never_carry_the_query_or_headers(
    served: Served, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    served.answer("/x", '{"echo": "sekret-key-0003"}', status=status)
    client = JsonClient("p", served.http(), served.throttle, headers={"X-Key": "sekret-key-0001"})
    with pytest.raises(ProviderError) as raised:
        await client.get(URL, {"token": "sekret-key-0002"})
    assert len(served.requests) == 1
    assert served.requests[0].headers["X-Key"] == "sekret-key-0001"
    for text in (str(raised.value), repr(raised.value), caplog.text):
        assert "sekret" not in text
        assert "example.test" not in text
    # Nothing that was raised on the way is left hanging on the error either.
    assert raised.value.__cause__ is None and raised.value.__context__ is None


async def test_a_failure_to_connect_never_carries_the_query_or_headers(
    served: Served, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    served.error = httpx.ConnectError("no route to example.test?token=sekret-key-0002")
    client = JsonClient("p", served.http(), served.throttle, headers={"X-Key": "sekret-key-0001"})
    with pytest.raises(ProviderUnavailable) as raised:
        await client.get(URL, {"token": "sekret-key-0002"})
    for text in (str(raised.value), repr(raised.value), caplog.text):
        assert "sekret" not in text
    # The error httpx raised names the address, so it is not kept on ours.
    assert raised.value.__cause__ is None and raised.value.__context__ is None


async def test_httpx_does_not_log_the_address_of_a_request(
    served: Served, caplog: pytest.LogCaptureFixture
) -> None:
    # httpx logs "HTTP Request: GET <the whole address>" for every request it sends.
    caplog.set_level(logging.DEBUG)
    served.answer("/x", "{}")
    await served.client("made_up").get(URL, {"token": "sekret-key-0002"})
    assert len(served.requests) == 1
    assert "sekret" not in caplog.text and "example.test" not in caplog.text
    # What httpx has to say at warning level and above still gets through.
    logging.getLogger("httpx").warning("a made-up warning")
    assert "a made-up warning" in caplog.text
    # However many clients are made, the filter is there once.
    for _ in range(3):
        served.client("made_up")
    assert logging.getLogger("httpx").filters.count(http._no_addresses) == 1


async def test_each_request_is_throttled_once(served: Served) -> None:
    served.answer("/x", "{}")
    client = served.client("made_up")
    await client.get(URL)
    assert served.throttle.count == 1
    served.everything = httpx.Response(500)
    with pytest.raises(ProviderUnavailable):
        await client.get(URL)
    assert (served.throttle.count, len(served.requests)) == (2, 2)


async def test_a_request_the_throttle_holds_back_is_not_sent(served: Served) -> None:
    held_back = LocallyThrottled("made_up: not yet", retry_after=timedelta(seconds=30))
    served.throttle.error = held_back
    with pytest.raises(LocallyThrottled) as raised:
        await served.client("made_up").get(URL)
    assert raised.value is held_back
    assert served.requests == []
