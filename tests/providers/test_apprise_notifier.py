import logging
from typing import Any

import apprise
import pytest

from stocker.domain.errors import DeliveryError
from stocker.providers.base import Notifier
from stocker.providers.notify.apprise_notifier import AppriseNotifier, valid_apprise_address

ADDRESS = "ntfy://ntfy.example/quiet-topic"


def stub_async_notify(monkeypatch: pytest.MonkeyPatch, result: bool) -> list[dict[str, Any]]:
    """Replace Apprise's send with one that records its arguments and never touches the network."""
    calls: list[dict[str, Any]] = []

    async def async_notify(self: apprise.Apprise, *args: Any, **kwargs: Any) -> bool:
        calls.append({"urls": [server.url(privacy=False) for server in self], **kwargs})
        return result

    monkeypatch.setattr(apprise.Apprise, "async_notify", async_notify)
    return calls


def test_notifier_keeps_its_name_as_channel_and_its_address() -> None:
    notifier: Notifier = AppriseNotifier("phone", ADDRESS)
    assert notifier.channel == "phone"
    assert notifier.address == ADDRESS


async def test_apprise_sends_title_and_body_to_the_address(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_async_notify(monkeypatch, True)
    await AppriseNotifier("phone", ADDRESS).send("A title", "A body")
    assert len(calls) == 1
    assert calls[0]["title"] == "A title"
    assert calls[0]["body"] == "A body"
    assert len(calls[0]["urls"]) == 1 and "quiet-topic" in calls[0]["urls"][0]


async def test_apprise_appends_the_link_to_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = stub_async_notify(monkeypatch, True)
    await AppriseNotifier("phone", ADDRESS).send("A title", "A body", url="http://nas.example/")
    assert calls[0]["body"] == "A body\nhttp://nas.example/"


async def test_apprise_sends_the_words_whatever_payload_comes_with_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = stub_async_notify(monkeypatch, True)
    await AppriseNotifier("phone", ADDRESS).send("A title", "A body", payload={"event": "alert"})
    assert (calls[0]["title"], calls[0]["body"]) == ("A title", "A body")


async def test_apprise_failure_raises_delivery_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stub_async_notify(monkeypatch, False)
    with pytest.raises(DeliveryError) as excinfo:
        await AppriseNotifier("phone", ADDRESS).send("A title", "A body")
    assert "quiet-topic" not in str(excinfo.value)
    assert "quiet-topic" not in caplog.text


async def test_unusable_address_raises_delivery_error_without_the_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = stub_async_notify(monkeypatch, True)
    with caplog.at_level(logging.DEBUG), pytest.raises(DeliveryError) as excinfo:
        await AppriseNotifier("phone", "nosuchscheme://quiet-topic").send("A title", "A body")
    assert calls == []
    assert "quiet-topic" not in str(excinfo.value)
    assert "quiet-topic" not in caplog.text


def test_address_validation() -> None:
    assert valid_apprise_address("ntfy://ntfy.sh/topic") and not valid_apprise_address("not a url")


def test_address_validation_logs_no_address(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    with caplog.at_level(logging.DEBUG):
        assert valid_apprise_address("ntfy://ntfy.example/quiet-topic")
        assert not valid_apprise_address("nosuchscheme://quiet-topic")
    assert "quiet-topic" not in caplog.text
    captured = capsys.readouterr()
    assert "quiet-topic" not in captured.out + captured.err


LOCAL_SCHEMES = ["macosx", "windows", "dbus", "gnome", "kde", "qt", "glib", "gio", "syslog"]


@pytest.mark.parametrize("scheme", LOCAL_SCHEMES)
def test_desktop_and_local_schemes_are_refused(scheme: str) -> None:
    for address in (
        f"{scheme}://",
        f"{scheme}://localhost",
        f"{scheme.upper()}://",
        f"{scheme.capitalize()}://",
        f"  {scheme}://",
    ):
        assert not valid_apprise_address(address), address


@pytest.mark.parametrize(
    "address",
    [
        "ntfy://ntfy.example/topic",
        "mailtos://user:password@mail.example?to=me@mail.example",
        "tgram://123456789:abcdefghijklmnopqrstuvwxyzABCDEFGHI/12345678",
        "json://hooks.example/path",
    ],
)
def test_network_schemes_are_still_accepted(address: str) -> None:
    assert valid_apprise_address(address)


@pytest.mark.parametrize("scheme", LOCAL_SCHEMES)
async def test_stored_local_address_is_not_delivered_to(
    monkeypatch: pytest.MonkeyPatch, scheme: str
) -> None:
    calls = stub_async_notify(monkeypatch, True)
    with pytest.raises(DeliveryError):
        await AppriseNotifier("desk", f"{scheme}://").send("A title", "A body")
    assert calls == []
