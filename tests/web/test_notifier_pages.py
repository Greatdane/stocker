from collections.abc import Mapping
from html import unescape
from typing import Any

import apprise
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import NotificationLog, Notifier
from stocker.domain.errors import DeliveryError
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.secrets import unseal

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
