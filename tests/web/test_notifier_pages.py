import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from decimal import Decimal
from html import unescape
from typing import Any

import apprise
import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.models import NotificationLog, Notifier, NotifierKind
from stocker.domain.errors import DeliveryError
from stocker.providers.base import Notifier as Sender
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.secrets import unseal
from stocker.services import outbox
from stocker.services.alert_dispatch import record_fire
from stocker.services.alert_eval import Fire
from stocker.services.outbox import Sent, deliver_due_once, saved_notifiers

HTMX = {"HX-Request": "true"}
NTFY = {
    "name": "Kitchen tablet",
    "kind": "ntfy",
    "server": "https://ntfy.sh",
    "topic": "my-secret-topic",
}


def stored_notifiers(db: sessionmaker[Session]) -> list[Notifier]:
    with db() as session:
        return list(session.scalars(select(Notifier).order_by(Notifier.id)))


def stored_addresses(db: sessionmaker[Session], settings: Settings) -> list[str]:
    return [unseal(row.address_sealed, settings) for row in stored_notifiers(db)]


async def test_page_lists_the_three_kinds(client: AsyncClient) -> None:
    r = await client.get("/settings/notifications")
    assert r.status_code == 200
    for value in ('value="ntfy"', 'value="email"', 'value="apprise"', "https://ntfy.sh"):
        assert value in r.text


async def test_notifier_address_is_never_shown_again(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    r = await client.post("/settings/notifiers", data=NTFY)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings/notifications"
    page = (await client.get("/settings/notifications")).text
    assert "Kitchen tablet" in page and "my-secret-topic" not in page and "ntfys://…" in page

    (row,) = stored_notifiers(db)
    assert (row.kind, row.name, row.enabled, row.user_id) == ("apprise", "Kitchen tablet", True, 1)
    assert stored_addresses(db, settings) == ["ntfys://ntfy.sh/my-secret-topic"]


async def test_saved_response_over_htmx_does_not_show_the_address(client: AsyncClient) -> None:
    r = await client.post("/settings/notifiers", data=NTFY, headers=HTMX)
    assert r.status_code == 200
    assert "<html" not in r.text
    assert "Kitchen tablet" in r.text and "my-secret-topic" not in r.text and "ntfys://…" in r.text


async def test_ntfy_over_plain_http_keeps_its_port(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    await client.post(
        "/settings/notifiers", data={**NTFY, "server": "http://ntfy.lan:8090/", "topic": "stocks"}
    )
    assert stored_addresses(db, settings) == ["ntfy://ntfy.lan:8090/stocks"]


@pytest.mark.parametrize(
    "fields",
    [
        {"server": "ntfy.sh"},
        {"server": "ftp://ntfy.sh"},
        {"server": "https://user:pw@ntfy.sh"},
        {"server": "https://ntfy.sh/some/path"},
        {"server": ""},
        {"topic": ""},
        {"topic": "has space"},
        {"topic": "a/b"},
        {"topic": "x?y=1"},
        {"name": "  "},
        {"name": "in_app"},
        {"name": "n" * 61},
        {"kind": "carrier-pigeon"},
    ],
)
async def test_bad_ntfy_details_are_refused(
    client: AsyncClient, db: sessionmaker[Session], fields: dict[str, str]
) -> None:
    r = await client.post("/settings/notifiers", data={**NTFY, **fields})
    assert r.status_code == 422
    assert "my-secret-topic" not in r.text
    assert stored_notifiers(db) == []


async def test_email_becomes_an_address_apprise_reads_back(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    r = await client.post(
        "/settings/notifiers",
        data={
            "name": "Mail",
            "kind": "email",
            "smtp_host": "smtp.example.org",
            "smtp_port": "587",
            "smtp_user": "owner@example.org",
            "smtp_password": "p@ss/w:rd?&x",
            "email_from": "stocker@example.org",
            "email_to": "owner+alerts@example.org",
        },
    )
    assert r.status_code == 303
    page = (await client.get("/settings/notifications")).text
    assert "mailtos://…" in page
    for secret in ("p@ss", "owner@example.org", "smtp.example.org"):
        assert secret not in page

    (address,) = stored_addresses(db, settings)
    plugin: Any = apprise.Apprise.instantiate(address)
    assert plugin is not None
    assert plugin.smtp_host == "smtp.example.org"
    assert plugin.port == 587
    assert plugin.user == "owner@example.org"
    assert plugin.password == "p@ss/w:rd?&x"
    assert plugin.from_addr[1] == "stocker@example.org"
    assert [email for _name, email in plugin.targets] == ["owner+alerts@example.org"]
    assert plugin.secure_mode == "starttls"


@pytest.mark.parametrize(
    "fields",
    [
        {"smtp_host": ""},
        {"smtp_host": "smtp example"},
        {"smtp_port": "0"},
        {"smtp_port": "70000"},
        {"smtp_port": "abc"},
        {"smtp_user": ""},
        {"smtp_password": ""},
        {"email_from": "nobody"},
        {"email_to": ""},
    ],
)
async def test_bad_email_details_are_refused(
    client: AsyncClient, db: sessionmaker[Session], fields: dict[str, str]
) -> None:
    good = {
        "name": "Mail",
        "kind": "email",
        "smtp_host": "smtp.example.org",
        "smtp_port": "465",
        "smtp_user": "owner",
        "smtp_password": "correct-horse",
        "email_from": "stocker@example.org",
        "email_to": "owner@example.org",
    }
    r = await client.post("/settings/notifiers", data={**good, **fields})
    assert r.status_code == 422
    assert "correct-horse" not in r.text
    assert stored_notifiers(db) == []


async def test_raw_apprise_address_is_saved(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    r = await client.post(
        "/settings/notifiers",
        data={"name": "Chat", "kind": "apprise", "address": " json://chat.lan/hook-abc "},
    )
    assert r.status_code == 303
    assert stored_addresses(db, settings) == ["json://chat.lan/hook-abc"]


async def test_bad_apprise_address_is_refused(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/settings/notifiers",
        data={"name": "Chat", "kind": "apprise", "address": "nonsense://hook-abc"},
    )
    assert r.status_code == 422
    assert "hook-abc" not in r.text
    assert "Chat" in r.text
    assert stored_notifiers(db) == []


async def test_send_test_reports_delivery_and_logs_nothing(
    client: AsyncClient, db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str | None, str, str]] = []

    async def send(
        self: AppriseNotifier,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        sent.append((self.address, title, body))

    monkeypatch.setattr(AppriseNotifier, "send", send)
    await client.post("/settings/notifiers", data=NTFY)
    (row,) = stored_notifiers(db)

    r = await client.post(f"/settings/notifiers/{row.id}/test", headers=HTMX)
    assert r.status_code == 200
    assert "<html" not in r.text
    assert "Delivered." in r.text
    assert [(address, body) for address, _title, body in sent] == [
        ("ntfys://ntfy.sh/my-secret-topic", "This is a test from stocker.")
    ]
    with db() as session:
        assert session.scalars(select(NotificationLog)).all() == []


async def test_send_test_reports_failure_without_the_address(
    client: AsyncClient, db: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def send(
        self: AppriseNotifier,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        raise DeliveryError(f"Could not post to {self.address} (ntfy.sh/my-secret-topic)")

    monkeypatch.setattr(AppriseNotifier, "send", send)
    await client.post("/settings/notifiers", data=NTFY)
    (row,) = stored_notifiers(db)

    for headers in (HTMX, {}):
        r = await client.post(f"/settings/notifiers/{row.id}/test", headers=headers)
        assert r.status_code == 200
        page = unescape(r.text)
        assert "Could not post to ntfys://…" in page
        assert "my-secret-topic" not in page


async def test_send_test_to_a_notifier_that_is_gone_is_a_404(client: AsyncClient) -> None:
    assert (await client.post("/settings/notifiers/999/test")).status_code == 404
    assert (await client.delete("/settings/notifiers/999")).status_code == 404


async def test_delete_notifier_sticks(client: AsyncClient, db: sessionmaker[Session]) -> None:
    await client.post("/settings/notifiers", data=NTFY)
    (row,) = stored_notifiers(db)

    r = await client.delete(f"/settings/notifiers/{row.id}")
    assert r.status_code == 200
    assert r.text == ""
    assert "Kitchen tablet" not in (await client.get("/settings/notifications")).text
    assert stored_notifiers(db) == []


async def test_notifier_name_is_escaped(client: AsyncClient) -> None:
    await client.post("/settings/notifiers", data={**NTFY, "name": "<i>Phone</i>"})
    page = (await client.get("/settings/notifications")).text
    assert "<i>Phone</i>" not in page
    assert "&lt;i&gt;Phone&lt;/i&gt;" in page


# --- Telegram and the webhook --------------------------------------------------------------

TOKEN = "123456789:" + "A" * 35
TELEGRAM = {"name": "Phone", "kind": "telegram", "bot_token": TOKEN, "chat_id": "-1001234567890"}
HOOK = "https://ha.example/api/webhook/s3cr3t-t0ken?key=qu3ry"
WEBHOOK = {"name": "House", "kind": "webhook", "address": HOOK}
# No part of a webhook's address may be seen anywhere once it is typed.
HOOK_PARTS = ("s3cr3t", "ha.example", "qu3ry")
Handler = Callable[[httpx.Request], httpx.Response]


def recording(data: DataLayer, monkeypatch: pytest.MonkeyPatch, handler: Handler) -> None:
    """Have "Send a test" post to ``handler`` instead of the network."""
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def build(kind: NotifierKind, name: str, address: str) -> Sender:
        return outbox.build_notifier(kind, name, address, http)

    monkeypatch.setattr(data, "build_notifier", build)


async def test_page_lists_telegram_and_the_webhook(client: AsyncClient) -> None:
    page = unescape((await client.get("/settings/notifications")).text)
    for value in ('value="telegram"', 'value="webhook"', 'name="bot_token" type="password"'):
        assert value in page
    assert "Bot token" in page and "Chat ID" in page
    assert (
        "stocker sends a JSON message to this address when an alert fires. "
        "The address is stored as a secret."
    ) in page


async def test_a_telegram_form_builds_the_address_and_never_shows_the_token_again(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    r = await client.post("/settings/notifiers", data=TELEGRAM, headers=HTMX)
    assert r.status_code == 200
    (row,) = stored_notifiers(db)
    assert row.kind == "apprise"
    assert (
        unseal(row.address_sealed, settings) == "tgram://123456789:" + "A" * 35 + "/-1001234567890"
    )
    assert "A" * 35 not in r.text and "tgram://…" in r.text
    assert "1001234567890" not in r.text
    page = (await client.get("/settings/notifications")).text
    assert "A" * 35 not in page and "1001234567890" not in page and "tgram://…" in page
    assert "A" * 35 not in caplog.text


async def test_a_telegram_chat_can_be_a_name(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    r = await client.post("/settings/notifiers", data={**TELEGRAM, "chat_id": " @my_channel "})
    assert r.status_code == 303
    assert stored_addresses(db, settings) == [f"tgram://{TOKEN}/@my_channel"]


async def test_a_webhook_is_stored_as_a_webhook(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    r = await client.post("/settings/notifiers", data=WEBHOOK, headers=HTMX)
    assert r.status_code == 200
    (row,) = stored_notifiers(db)
    assert (row.kind, row.name, row.enabled) == ("webhook", "House", True)
    assert stored_addresses(db, settings) == [HOOK]
    page = (await client.get("/settings/notifications")).text
    for text in (r.text, page):
        assert "https://…" in text
        for part in HOOK_PARTS:
            assert part not in text
    for part in HOOK_PARTS:
        assert part not in caplog.text


async def test_a_webhook_address_is_not_taken_for_an_apprise_one(
    client: AsyncClient, db: sessionmaker[Session], settings: Settings
) -> None:
    # Both fields are named "address"; a browser with no script sends both.
    r = await client.post(
        "/settings/notifiers",
        content=str(
            httpx.QueryParams(
                [("name", "House"), ("kind", "webhook"), ("address", HOOK), ("address", "")]
            )
        ),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 303
    assert [row.kind for row in stored_notifiers(db)] == ["webhook"]
    assert stored_addresses(db, settings) == [HOOK]


@pytest.mark.parametrize(
    ("kind", "field", "value", "sentence"),
    [
        ("telegram", "bot_token", "abc", "Enter the bot token BotFather gave you."),
        ("telegram", "bot_token", "", "Enter the bot token BotFather gave you."),
        ("telegram", "bot_token", TOKEN + "/x", "Enter the bot token BotFather gave you."),
        (
            "telegram",
            "chat_id",
            "me",
            "Enter the chat's ID: a number, or a name starting with @.",
        ),
        (
            "telegram",
            "chat_id",
            "12/3",
            "Enter the chat's ID: a number, or a name starting with @.",
        ),
        ("webhook", "address", "ftp://x", "Enter a web address starting with http:// or https://."),
        (
            "webhook",
            "address",
            "https://u:p@h/x",
            "Enter a web address starting with http:// or https://.",
        ),
        ("webhook", "address", "", "Enter a web address starting with http:// or https://."),
        (
            "pigeon",
            "address",
            "https://h/x",
            "Choose ntfy, email, Telegram, a webhook or another Apprise address.",
        ),
    ],
)
async def test_what_is_refused_beside_its_field(
    client: AsyncClient,
    db: sessionmaker[Session],
    kind: str,
    field: str,
    value: str,
    sentence: str,
) -> None:
    good = {**TELEGRAM, "address": HOOK, "kind": kind}
    r = await client.post("/settings/notifiers", data={**good, field: value}, headers=HTMX)
    assert r.status_code == 422
    page = unescape(r.text)
    assert sentence in page
    if kind != "pigeon":
        # Beside the field: the field names the sentence as its description.
        described = {"bot_token": "notifier-bot-token", "chat_id": "notifier-chat-id"}.get(
            field, "notifier-webhook"
        )
        assert f'<p class="error" id="{described}-error">{sentence}</p>' in page
        assert f'value="{kind}" x-model="kind" checked' in page
    # Neither the token nor the address comes back, right or wrong.
    assert "A" * 35 not in page
    for part in (*HOOK_PARTS, "u:p@h", "ftp://x"):
        assert part not in page
    assert stored_notifiers(db) == []


async def test_send_a_test_posts_the_test_message_to_a_webhook(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    posted: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append((request.method, str(request.url), json.loads(request.content)))
        return httpx.Response(204)

    recording(data, monkeypatch, handler)
    await client.post("/settings/notifiers", data=WEBHOOK)
    (row,) = stored_notifiers(db)

    r = await client.post(f"/settings/notifiers/{row.id}/test", headers=HTMX)
    assert r.status_code == 200
    assert "<html" not in r.text and "Delivered." in r.text
    assert posted == [
        (
            "POST",
            HOOK,
            {
                "event": "test",
                "title": "Test from stocker",
                "body": "This is a test from stocker.",
                "link": None,
            },
        )
    ]
    with db() as session:
        assert session.scalars(select(NotificationLog)).all() == []
    for part in HOOK_PARTS:
        assert part not in r.text and part not in caplog.text


async def test_a_failed_test_shows_no_part_of_the_address(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    answers: list[Handler] = [
        lambda request: httpx.Response(500, text=str(request.url)),
        lambda request: httpx.Response(302, headers={"Location": str(request.url)}),
    ]

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not reach {request.url}", request=request)

    answers.append(refuse)
    await client.post("/settings/notifiers", data=WEBHOOK)
    (row,) = stored_notifiers(db)
    said = (
        "The webhook answered 500.",
        "The webhook answered 302.",
        "The webhook could not be reached (ConnectError).",
    )
    for answer, sentence in zip(answers, said, strict=True):
        recording(data, monkeypatch, answer)
        for headers in (HTMX, {}):
            r = await client.post(f"/settings/notifiers/{row.id}/test", headers=headers)
            assert r.status_code == 200
            page = unescape(r.text)
            assert sentence in page and "result-failed" in page and "https://…" in page
            for part in HOOK_PARTS:
                assert part not in page
    for part in HOOK_PARTS:
        assert part not in caplog.text


async def test_a_failed_telegram_test_shows_no_part_of_the_token(
    client: AsyncClient,
    db: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def send(
        self: AppriseNotifier,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        # A push is sent the words alone.
        assert payload is None
        raise DeliveryError(f"Could not post to {self.address}")

    monkeypatch.setattr(AppriseNotifier, "send", send)
    await client.post("/settings/notifiers", data=TELEGRAM)
    (row,) = stored_notifiers(db)
    r = await client.post(f"/settings/notifiers/{row.id}/test", headers=HTMX)
    page = unescape(r.text)
    assert "Could not post to tgram://…" in page
    assert "A" * 35 not in page and "1001234567890" not in page
    assert "A" * 35 not in caplog.text


async def test_a_test_that_is_never_answered_is_given_up(
    client: AsyncClient,
    db: sessionmaker[Session],
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def send(self: AppriseNotifier, title: str, body: str, **more: object) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(AppriseNotifier, "send", send)
    monkeypatch.setattr(
        app.state, "settings", app.state.settings.model_copy(update={"notify_timeout_seconds": 0})
    )
    await client.post("/settings/notifiers", data=NTFY)
    (row,) = stored_notifiers(db)
    r = await client.post(f"/settings/notifiers/{row.id}/test", headers=HTMX)
    assert r.status_code == 200
    assert "It did not answer in time." in r.text and "result-failed" in r.text


async def test_an_id_that_is_none_is_a_404(client: AsyncClient) -> None:
    for typed in ("1" * 10, "x", "-1", "9" * 400):
        assert (await client.post(f"/settings/notifiers/{typed}/test")).status_code == 404
        assert (await client.delete(f"/settings/notifiers/{typed}")).status_code == 404


def fire_alert(app: FastAPI, db: sessionmaker[Session], alert_id: int) -> None:
    now = app.state.clock.now()
    fire = Fire(
        alert_id=alert_id,
        direction="rises_to",
        threshold=Decimal("76"),
        price=Decimal("76.40"),
        cause="target_reached",
        source="fake",
        as_of=now,
    )
    with db() as session:
        record_fire(session, fire, now, "en_GB", source_name="Fake")


async def test_a_fire_reaches_a_saved_webhook_with_its_payload(
    client: AsyncClient,
    app: FastAPI,
    db: sessionmaker[Session],
    data: DataLayer,
    settings: Settings,
    add_alert: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[tuple[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200)

    await client.post("/settings/notifiers", data=WEBHOOK)
    # Ruling 123: the saved notifiers, over a transport that records.
    monkeypatch.setattr(
        data,
        "notifier_for",
        saved_notifiers(db, settings, httpx.AsyncClient(transport=httpx.MockTransport(handler))),
    )
    fire_alert(app, db, add_alert(threshold="76"))

    sent = await deliver_due_once(db, settings, app.state.clock, resolve=data.notifier_for)
    assert sent == Sent(1, 0, 0)
    ((address, payload),) = posted
    assert address == HOOK
    assert (payload["event"], payload["cause"], payload["price"], payload["target"]) == (
        "alert",
        "target_reached",
        "76.40",
        "76",
    )
    assert payload["stock"]["symbol"] == "VOW3.DE" and payload["link"] == "/stocks/1"


async def test_a_webhook_that_fails_leaves_no_part_of_its_address_anywhere(
    client: AsyncClient,
    app: FastAPI,
    db: sessionmaker[Session],
    data: DataLayer,
    settings: Settings,
    add_alert: Callable[..., int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await client.post("/settings/notifiers", data=WEBHOOK)
    monkeypatch.setattr(
        data,
        "notifier_for",
        saved_notifiers(
            db,
            settings,
            httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(500, text=str(request.url))
                )
            ),
        ),
    )
    fire_alert(app, db, add_alert(threshold="76"))
    assert await deliver_due_once(db, settings, app.state.clock, resolve=data.notifier_for) == Sent(
        0, 1, 0
    )

    with db() as session:
        errors = [row.error for row in session.scalars(select(NotificationLog)) if row.error]
    assert errors == ["DeliveryError: The webhook answered 500."]
    seen = [
        (await client.get(path)).text
        for path in ("/notifications/log", "/api/v1/notifications", "/settings/notifications")
    ]
    assert "The webhook answered 500." in unescape(seen[0])
    for part in HOOK_PARTS:
        assert part not in caplog.text
        for text in seen:
            assert part not in text


async def test_deleting_a_notifier_leaves_its_log_and_gives_up_what_waits(
    client: AsyncClient,
    app: FastAPI,
    db: sessionmaker[Session],
    data: DataLayer,
    settings: Settings,
    add_alert: Callable[..., int],
) -> None:
    await client.post("/settings/notifiers", data=WEBHOOK)
    (saved,) = stored_notifiers(db)
    fire_alert(app, db, add_alert(threshold="76"))

    assert (await client.delete(f"/settings/notifiers/{saved.id}")).status_code == 200
    assert stored_notifiers(db) == []
    with db() as session:
        assert len(session.scalars(select(NotificationLog)).all()) == 2

    sent = await deliver_due_once(db, settings, app.state.clock, resolve=data.notifier_for)
    assert sent == Sent(0, 0, 1)
    with db() as session:
        (waiting,) = session.scalars(
            select(NotificationLog).where(NotificationLog.channel == "House")
        )
        assert waiting.next_attempt_at is None and not waiting.delivered
        assert waiting.error == "The place this was to be sent to is gone."


@pytest.mark.parametrize(
    ("kind", "described"), [("webhook", "notifier-webhook"), ("apprise", "notifier-address")]
)
async def test_two_addresses_that_differ_are_not_guessed_between(
    client: AsyncClient, db: sessionmaker[Session], kind: str, described: str
) -> None:
    r = await client.post(
        "/settings/notifiers",
        content=str(
            httpx.QueryParams(
                [
                    ("name", "House"),
                    ("kind", kind),
                    ("address", HOOK),
                    ("address", "json://chat.lan/hook-abc"),
                ]
            )
        ),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 422
    page = unescape(r.text)
    assert f'<p class="error" id="{described}-error">Fill in one address only.</p>' in page
    assert "Enter a web address" not in page and "Apprise doesn't know" not in page
    for part in (*HOOK_PARTS, "hook-abc"):
        assert part not in page
    assert stored_notifiers(db) == []


@pytest.mark.parametrize(
    ("kind", "described", "start"),
    [
        ("webhook", "notifier-webhook", "https://ha.example/s3cr3t/"),
        ("apprise", "notifier-address", "json://ha.example/s3cr3t/"),
    ],
)
async def test_an_address_too_long_to_keep_is_refused(
    client: AsyncClient,
    db: sessionmaker[Session],
    settings: Settings,
    kind: str,
    described: str,
    start: str,
) -> None:
    longest = start + "a" * (2048 - len(start))
    r = await client.post(
        "/settings/notifiers", data={"name": "House", "kind": kind, "address": longest + "a"}
    )
    assert r.status_code == 422
    page = unescape(r.text)
    assert (
        f'<p class="error" id="{described}-error">'
        "Keep the address to 2,048 characters or fewer.</p>"
    ) in page
    assert "s3cr3t" not in page and "ha.example" not in page
    assert stored_notifiers(db) == []

    r = await client.post(
        "/settings/notifiers", data={"name": "House", "kind": kind, "address": longest}
    )
    assert r.status_code == 303
    assert stored_addresses(db, settings) == [longest]
