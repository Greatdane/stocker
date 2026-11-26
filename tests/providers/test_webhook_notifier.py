import json
import logging

import httpx
import pytest

from stocker.domain.errors import DeliveryError
from stocker.providers.base import Notifier
from stocker.providers.notify.webhook_notifier import WebhookNotifier, valid_webhook_address

ADDRESS = "https://ha.example/api/webhook/s3cr3t-token"


def client(transport: httpx.MockTransport, *, follow_redirects: bool = False) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, follow_redirects=follow_redirects)


def answering(status: int, seen: list[httpx.Request], **headers: str) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, headers=headers)

    return httpx.MockTransport(handle)


def test_a_webhook_keeps_its_name_as_channel_and_its_address() -> None:
    notifier: Notifier = WebhookNotifier("house", ADDRESS, httpx.AsyncClient())
    assert notifier.channel == "house"
    assert notifier.address == ADDRESS


async def test_the_payload_is_posted_as_json() -> None:
    seen: list[httpx.Request] = []
    payload = {"event": "alert", "price": "76.40", "stock": {"symbol": "VOW3.DE"}, "note": None}
    async with client(answering(200, seen)) as http:
        await WebhookNotifier("house", ADDRESS, http).send(
            "A title", "A body", url="/stocks/1", payload=payload
        )
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == ADDRESS
    assert seen[0].headers["content-type"] == "application/json"
    assert json.loads(seen[0].content) == payload


async def test_without_a_payload_the_words_are_posted_as_a_message() -> None:
    seen: list[httpx.Request] = []
    async with client(answering(200, seen)) as http:
        notifier = WebhookNotifier("house", ADDRESS, http)
        await notifier.send("A title", "A body", url="https://stocker.example/stocks/1")
        await notifier.send("A title", "A body")
    assert json.loads(seen[0].content) == {
        "event": "message",
        "title": "A title",
        "body": "A body",
        "link": "https://stocker.example/stocks/1",
    }
    assert json.loads(seen[1].content)["link"] is None


async def test_any_answer_but_a_success_is_a_failure() -> None:
    seen: list[httpx.Request] = []
    async with client(answering(204, seen)) as http:
        await WebhookNotifier("house", ADDRESS, http).send("A title", "A body")
    for status in (301, 404, 500):
        async with client(answering(status, seen, location="https://elsewhere.example/")) as http:
            with pytest.raises(DeliveryError) as raised:
                await WebhookNotifier("house", ADDRESS, http).send("A title", "A body")
        assert str(raised.value) == f"The webhook answered {status}."
        assert raised.value.__context__ is None


async def test_a_redirect_is_not_followed() -> None:
    seen: list[httpx.Request] = []
    # Even on a client that would follow one.
    transport = answering(302, seen, location="https://elsewhere.example/hook")
    async with client(transport, follow_redirects=True) as http:
        with pytest.raises(DeliveryError, match="302"):
            await WebhookNotifier("house", ADDRESS, http).send("A title", "A body")
    assert [str(request.url) for request in seen] == [ADDRESS]


async def test_a_webhook_that_cannot_be_reached_says_only_what_kind_of_error_it_was(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not connect to {request.url}", request=request)

    caplog.set_level(logging.DEBUG)
    async with client(httpx.MockTransport(refuse)) as http:
        with pytest.raises(DeliveryError) as raised:
            await WebhookNotifier("house", ADDRESS, http).send("A title", "A body")
    assert str(raised.value) == "The webhook could not be reached (ConnectError)."
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert "s3cr3t" not in caplog.text and "ha.example" not in caplog.text


async def test_a_request_is_never_logged_with_its_address(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[httpx.Request] = []
    caplog.set_level(logging.DEBUG)
    # As in an app where nothing else has switched httpx's log of requests off yet:
    # the filter is one for the whole process, and an earlier test may have added it.
    httpx_log = logging.getLogger("httpx")
    before = list(httpx_log.filters)
    httpx_log.filters.clear()
    try:
        async with client(answering(200, seen)) as http:
            await WebhookNotifier("house", ADDRESS, http).send("A title", "A body")
    finally:
        httpx_log.filters[:] = before
    assert len(seen) == 1
    assert "s3cr3t" not in caplog.text and "ha.example" not in caplog.text


async def test_an_address_that_is_not_a_plain_web_address_is_never_sent_to() -> None:
    seen: list[httpx.Request] = []
    async with client(answering(200, seen)) as http:
        with pytest.raises(DeliveryError) as raised:
            await WebhookNotifier("house", "https://user:pw@ha.example/x", http).send("T", "B")
    assert seen == []
    assert "pw" not in str(raised.value) and "ha.example" not in str(raised.value)


@pytest.mark.parametrize(
    "address",
    ["http://nas.local:8123/api/webhook/abc", "https://ha.example/hook?x=1", "HTTPS://ha.example"],
)
def test_a_plain_web_address_is_accepted(address: str) -> None:
    assert valid_webhook_address(address)


@pytest.mark.parametrize(
    "address",
    [
        "ftp://x",
        "https://",
        "https://user:pw@host/x",
        "https://user@host/x",
        "javascript:alert(1)",
        "host/path",
        "",
        "https://host:port/x",
        "https://ha.example/a b",
        "https://[half/x",
    ],
)
def test_an_address_that_is_not_a_plain_web_address_is_refused(address: str) -> None:
    assert not valid_webhook_address(address)
