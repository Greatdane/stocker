"""The Access section of Settings: access tokens made, named, listed and deleted.

A token is in one answer only, the one to the request that made it. The token of the
plan's worked number (H3) is made by giving the service A's for its random characters.
"""

import logging
import re
from collections.abc import AsyncIterator
from datetime import timedelta
from html import unescape

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from test_access import H3_DIGEST
from test_access_gate import BEGUN, PLAIN, At, bearer, browser, make_token, sign_in

from stocker.config import Settings
from stocker.db.models import ApiToken
from stocker.main import create_app
from stocker.services import access, user_settings

HX = {"HX-Request": "true"}
TOKENS = "/settings/tokens"
# A token as one is written: the prefix and 43 characters of a URL-safe alphabet.
WRITTEN = re.compile(r"stk_[A-Za-z0-9_-]{43}")
# H3: the token whose random characters are all A.
ALL_A = "stk_" + "A" * 43
COPY_NOW = "Copy it now. It is not shown again."
OPEN_TO_ALL = (
    "The address answers anyone on your network until a password is set. "
    "A token made now is ready for then."
)
NAME_IT = "Give the token a name, so you can tell it from the others."
# What a refused request carried, that no answer may repeat.
SENT_NAME = "holiday-snaps-of-nowhere.txt"
SENT_BYTES = b"what-the-file-held-inside-it"
SENT_VALUE = "a-value-nobody-should-see-again"


@pytest.fixture
async def locked_app(settings: Settings) -> AsyncIterator[FastAPI]:
    """The application with a password set, started."""
    app = create_app(settings.model_copy(update={"password": PLAIN}))
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def locked(locked_app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with browser(locked_app) as c:
        yield c


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def section(html: str) -> str:
    """The Access section of the whole page, to where it closes."""
    assert '<section id="access"' in html
    return html.split('<section id="access"', 1)[1].split("</section>", 1)[0]


def shown_in(html: str) -> str:
    """The one token an answer shows. None, or two different ones, fails the test."""
    found = set(WRITTEN.findall(html))
    assert len(found) == 1, f"{len(found)} tokens are shown"
    return found.pop()


def stored(app: FastAPI) -> list[ApiToken]:
    with app.state.session_factory() as session:
        return list(session.query(ApiToken).order_by(ApiToken.id))


# --- making one -----------------------------------------------------------------------------


async def test_a_new_token_is_shown_once_and_never_again(client: AsyncClient, app: FastAPI) -> None:
    r = await client.post(TOKENS, data={"name": "Home script"}, headers=HX)
    assert r.status_code == 200
    token = shown_in(r.text)
    said = text_of(r.text)
    assert COPY_NOW in said
    # Whole, and once more in the line that shows its use.
    assert f"Authorization: Bearer {token}" in said
    assert r.text.count(token) == 2
    # What is stored is not the token, and the token is what was stored.
    (row,) = stored(app)
    assert row.name == "Home script" and row.hint == token[-4:]
    assert row.token_hash == access._sha256(token) and token not in row.token_hash

    for headers in ({}, HX):
        page = (await client.get("/settings", headers=headers)).text
        assert WRITTEN.search(page) is None and "stk_" not in page
        assert COPY_NOW not in text_of(page)
        assert "Home script" in page
    # Making another shows the other, and not the first again.
    r = await client.post(TOKENS, data={"name": "Another"}, headers=HX)
    assert shown_in(r.text) != token and token not in r.text


async def test_the_answer_that_shows_a_token_is_not_stored_by_the_browser(
    client: AsyncClient,
) -> None:
    for headers in ({}, HX):
        r = await client.post(TOKENS, data={"name": "Home script"}, headers=headers)
        assert r.status_code == 200 and WRITTEN.search(r.text)
        assert r.headers["Cache-Control"] == "no-store"
    # A refusal says so too: nothing of this address is for keeping.
    r = await client.post(TOKENS, data={"name": ""}, headers=HX)
    assert r.status_code == 422 and r.headers["Cache-Control"] == "no-store"


async def test_without_htmx_the_token_is_in_the_whole_page_and_no_address_holds_it(
    client: AsyncClient,
) -> None:
    r = await client.post(TOKENS, data={"name": "Home script"})
    # The page itself, not a redirect: an address to go to could not show it once.
    assert r.status_code == 200 and "location" not in r.headers
    assert "<html" in r.text and '<section id="look"' in r.text
    token = shown_in(section(r.text))
    assert r.text.count(token) == 2
    # With HTMX, the answer is the section and no more.
    r = await client.post(TOKENS, data={"name": "Another"}, headers=HX)
    assert "<html" not in r.text and 'id="access-panel"' in r.text


async def test_the_list_shows_a_name_and_four_characters(
    client: AsyncClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H3: 4 + 43 characters, kept as their SHA-256, shown afterwards as ``…AAAA``."""
    app.state.clock = At(BEGUN)
    monkeypatch.setattr(access.secrets, "token_urlsafe", lambda _bytes: "A" * 43)
    r = await client.post(TOKENS, data={"name": "  Home script  "}, headers=HX)
    assert shown_in(r.text) == ALL_A and len(ALL_A) == 47
    (row,) = stored(app)
    assert row.token_hash == H3_DIGEST and row.name == "Home script"

    said = text_of(section((await client.get("/settings")).text))
    assert "Home script" in said and "…AAAA" in said
    assert "Made 4 Mar 2026, 14:40 UTC" in said
    assert "Never used" in said
    assert "AAAAA" not in said


async def test_the_list_says_when_a_token_was_last_used_in_the_settings_time_zone(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    clock = At(BEGUN)
    locked_app.state.clock = clock
    with locked_app.state.session_factory.begin() as session:
        user_settings.set_time_zone(session, "Asia/Tokyo")
    signed_in = sign_in(locked_app)
    r = await locked.post(TOKENS, data={"name": "Home script"}, headers={**HX, **signed_in})
    token = shown_in(r.text)
    said = text_of(r.text)
    # H6: 14:40 UTC is 23:40 in Tokyo.
    assert "Made 4 Mar 2026, 23:40" in said and "Never used" in said

    clock.at = BEGUN + timedelta(hours=1)
    assert (await locked.get("/api/v1/notifications", headers=bearer(token))).status_code == 200
    said = text_of(section((await locked.get("/settings", headers=signed_in)).text))
    assert "Last used 5 Mar 2026, 00:40" in said and "Never used" not in said


async def test_tokens_are_listed_oldest_first(client: AsyncClient, app: FastAPI) -> None:
    for name in ("First made", "Second made", "Third made"):
        make_token(app, name)
    said = text_of(section((await client.get("/settings")).text))
    assert said.index("First made") < said.index("Second made") < said.index("Third made")


async def test_with_no_token_the_list_says_so(client: AsyncClient, app: FastAPI) -> None:
    said = text_of(section((await client.get("/settings")).text))
    assert "No tokens yet." in said
    make_token(app)
    said = text_of(section((await client.get("/settings")).text))
    assert "No tokens yet." not in said


# --- a name that is refused -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "sentence"),
    [
        ({}, NAME_IT),
        ({"name": ""}, NAME_IT),
        ({"name": "   "}, NAME_IT),
        ({"name": "n" * 61}, "A token's name can be 60 characters at most."),
    ],
)
async def test_a_name_that_is_refused_is_said_beside_the_field(
    client: AsyncClient, app: FastAPI, typed: dict[str, str], sentence: str
) -> None:
    for headers in ({}, HX):
        r = await client.post(TOKENS, data=typed, headers=headers)
        assert r.status_code == 422
        assert sentence in text_of(r.text)
        assert 'aria-invalid="true"' in r.text and 'id="token-name-error"' in r.text
        assert WRITTEN.search(r.text) is None
    assert stored(app) == []


async def test_a_name_of_sixty_characters_is_taken(client: AsyncClient, app: FastAPI) -> None:
    r = await client.post(TOKENS, data={"name": "n" * 60}, headers=HX)
    assert r.status_code == 200 and len(stored(app)) == 1


async def test_a_name_sent_twice_is_neither(client: AsyncClient, app: FastAPI) -> None:
    r = await client.post(
        TOKENS,
        content="name=One&name=Two",
        headers={**HX, "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code in (200, 422)
    # Whichever FastAPI reads, one token at most is made, with one of the names.
    assert [row.name for row in stored(app)] in ([], ["One"], ["Two"])


async def test_the_twenty_first_token_is_refused(client: AsyncClient, app: FastAPI) -> None:
    for number in range(access.MAX_TOKENS):
        make_token(app, f"Script {number}")
    page = (await client.get("/settings")).text
    r = await client.post(TOKENS, data={"name": "One too many"}, headers=HX)
    assert r.status_code == 422
    assert "There are 20 tokens already, and that is the most there can be." in text_of(r.text)
    assert WRITTEN.search(r.text) is None
    assert len(stored(app)) == access.MAX_TOKENS
    assert "One too many" not in section(page)


async def test_a_name_is_shown_as_text(client: AsyncClient) -> None:
    name = "<script>alert(1)</script>"
    r = await client.post(TOKENS, data={"name": name}, headers=HX)
    assert r.status_code == 200
    for html in (r.text, section((await client.get("/settings")).text)):
        assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html


async def test_a_refused_name_is_shown_as_text(client: AsyncClient) -> None:
    name = '"><b>' + "n" * 60
    r = await client.post(TOKENS, data={"name": name}, headers=HX)
    assert r.status_code == 422 and "<b>" not in r.text and "&lt;b&gt;" in r.text


# --- deleting one ---------------------------------------------------------------------------


async def test_a_token_is_deleted_from_the_list(client: AsyncClient, app: FastAPI) -> None:
    kept, _ = make_token(app, "Kept")
    gone, _ = make_token(app, "Let go")
    page = section((await client.get("/settings")).text)
    assert f'hx-delete="{TOKENS}/{gone}"' in page and "hx-confirm=" in page

    r = await client.delete(f"{TOKENS}/{gone}", headers=HX)
    assert r.status_code == 200 and r.headers["Cache-Control"] == "no-store"
    assert 'id="access-panel"' in r.text
    assert "Kept" in r.text and "Let go" not in r.text
    assert [row.id for row in stored(app)] == [kept]
    # The last one deleted leaves the empty list, said.
    r = await client.delete(f"{TOKENS}/{kept}", headers=HX)
    assert r.status_code == 200 and "No tokens yet." in text_of(r.text)


@pytest.mark.parametrize("token_id", ["999", "0", "-1", "abc", "1.0", "1e3", "\uff11", "01", "+1"])
async def test_deleting_what_is_no_token_is_404_and_deletes_nothing(
    client: AsyncClient, app: FastAPI, token_id: str
) -> None:
    make_token(app)
    r = await client.delete(f"{TOKENS}/{token_id}", headers=HX)
    assert r.status_code == 404
    assert len(stored(app)) == 1


async def test_a_token_deleted_twice_is_404_the_second_time(
    client: AsyncClient, app: FastAPI
) -> None:
    token_id, _ = make_token(app)
    assert (await client.delete(f"{TOKENS}/{token_id}", headers=HX)).status_code == 200
    assert (await client.delete(f"{TOKENS}/{token_id}", headers=HX)).status_code == 404


# --- what the section says of the password ---------------------------------------------------


async def test_with_no_password_the_section_says_who_the_address_answers(
    client: AsyncClient,
) -> None:
    said = text_of(section((await client.get("/settings")).text))
    assert OPEN_TO_ALL in said
    assert "No password is set." in said
    # How to set one: the two variables, the command, and a restart.
    for word in ("STOCKER_PASSWORD", "STOCKER_PASSWORD_HASH", "stocker password hash"):
        assert word in said
    assert "start stocker again" in said


async def test_with_a_password_the_section_says_so(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    signed_in = sign_in(locked_app)
    said = text_of(section((await locked.get("/settings", headers=signed_in)).text))
    assert "A password is set." in said
    assert OPEN_TO_ALL not in said and "No password is set." not in said
    assert "STOCKER_PASSWORD" in said and "stocker password hash" in said
    # Nothing of the password itself, nor of its hash.
    assert PLAIN not in said and "scrypt" not in said


async def test_the_section_is_on_the_page_and_in_its_list(client: AsyncClient) -> None:
    page = (await client.get("/settings")).text
    assert '<a href="#access">Access</a>' in page
    assert '<h2 id="access-title">Access</h2>' in page


# --- who may make and delete one ------------------------------------------------------------


async def test_only_someone_signed_in_makes_or_deletes_a_token(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    token_id, token = make_token(locked_app, "Already there")
    # Nobody, and a token: a token opens the API and nothing else.
    for headers in ({}, bearer(token)):
        r = await locked.post(TOKENS, data={"name": "Sneaked in"}, headers={**HX, **headers})
        assert r.status_code == 401 and WRITTEN.search(r.text) is None
        r = await locked.delete(f"{TOKENS}/{token_id}", headers={**HX, **headers})
        assert r.status_code == 401
    assert [row.name for row in stored(locked_app)] == ["Already there"]

    signed_in = sign_in(locked_app)
    r = await locked.post(TOKENS, data={"name": "Mine"}, headers={**HX, **signed_in})
    assert r.status_code == 200
    made = shown_in(r.text)
    assert (await locked.get("/api/v1/notifications", headers=bearer(made))).status_code == 200


async def test_a_token_from_another_website_is_not_made(app: FastAPI) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as elsewhere:
        r = await elsewhere.post(
            TOKENS, data={"name": "Theirs"}, headers={"Origin": "http://evil.example"}
        )
        assert r.status_code == 403
    assert stored(app) == []


async def test_a_token_is_in_no_log_line(
    client: AsyncClient, app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    r = await client.post(TOKENS, data={"name": "Home script"}, headers=HX)
    token = shown_in(r.text)
    token_id = stored(app)[0].id
    await client.get("/settings")
    await client.delete(f"{TOKENS}/{token_id}", headers=HX)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert token not in logged and token[4:] not in logged


# --- ruling 170: what FastAPI itself refuses repeats nothing that was sent -------------------


async def test_a_file_sent_as_the_name_is_refused_and_nothing_of_it_is_repeated(
    client: AsyncClient, app: FastAPI
) -> None:
    r = await client.post(TOKENS, files={"name": (SENT_NAME, SENT_BYTES, "text/plain")}, headers=HX)
    assert r.status_code == 422
    assert SENT_NAME not in r.text and SENT_BYTES.decode() not in r.text
    assert "text/plain" not in r.text and "UploadFile" not in r.text
    assert stored(app) == []
    # What was wrong is still said, and where.
    (error,) = r.json()["detail"]
    assert sorted(error) == ["loc", "msg", "type"]
    assert error["loc"] == ["body", "name"]


async def test_a_body_with_a_field_missing_is_refused_and_nothing_of_it_is_repeated(
    client: AsyncClient, app: FastAPI
) -> None:
    class Sent(BaseModel):
        key: str
        other: int

    async def taken(sent: Sent) -> dict[str, bool]:
        return {"taken": True}

    app.add_api_route("/taken", taken, methods=["POST"])
    r = await client.post("/taken", json={"key": SENT_VALUE})
    assert r.status_code == 422
    assert SENT_VALUE not in r.text and "input" not in r.text
    (error,) = r.json()["detail"]
    assert sorted(error) == ["loc", "msg", "type"]
    assert error["loc"] == ["body", "other"] and error["type"] == "missing"
    # A value of the wrong kind is not repeated either, nor what it was measured against.
    r = await client.post("/taken", json={"key": SENT_VALUE, "other": SENT_VALUE + "-too"})
    assert r.status_code == 422 and SENT_VALUE not in r.text
    assert all(sorted(error) == ["loc", "msg", "type"] for error in r.json()["detail"])
    # A body that is no JSON at all.
    r = await client.post(
        "/taken", content=SENT_VALUE, headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 422 and SENT_VALUE not in r.text and "ctx" not in r.text


async def test_what_the_api_refuses_to_read_is_not_repeated(client: AsyncClient) -> None:
    r = await client.get("/api/v1/notifications", params={"since": SENT_VALUE})
    assert r.status_code == 422 and SENT_VALUE not in r.text
    (error,) = r.json()["detail"]
    assert error["loc"] == ["query", "since"] and sorted(error) == ["loc", "msg", "type"]
