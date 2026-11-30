"""Signing in and out: the page, the cookie, wrong tries slowed, and where ``next`` goes.

The times of the session that runs out are the plan's worked numbers (H4), and those of
the wrong tries are H5.
"""

import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from test_access_gate import BEGUN, LAST_GOOD, PLAIN, RUN_OUT, At, browser, sign_in

from stocker.config import Settings
from stocker.db.models import SignIn
from stocker.main import create_app
from stocker.services import access
from stocker.web import routes_access
from stocker.web.access import MAX_TRIES, TRIES_WINDOW, Tries

# Not the password. Long enough to be one, so that only its being wrong refuses it.
NOT_IT = "battery staple"
ALSO_NOT_IT = "tr0ubadour and 3"
COOKIE = access.SESSION_COOKIE
WRONG = "That is not the password."
TOO_MANY = "Too many wrong passwords. Wait a few minutes, then try again."
# H5: five wrong tries ten seconds apart, the first at 14:40:00.
FIRST_TRY = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
STILL_HELD = datetime(2026, 3, 4, 14, 40, 50, tzinfo=UTC)
LET_GO = datetime(2026, 3, 4, 14, 45, tzinfo=UTC)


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


@pytest.fixture
def clock(locked_app: FastAPI) -> At:
    """The locked application's clock, set to when the session of H4 begins."""
    at = At(BEGUN)
    locked_app.state.clock = at
    return at


def from_address(app: FastAPI, address: str) -> AsyncClient:
    """A browser at another address on the network."""
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 50000)),
        base_url="http://localhost",
        headers={"Origin": "http://localhost"},
    )


async def typed(client: AsyncClient, password: str, **more: str) -> Response:
    """Send the sign-in form. The client keeps no cookie of the answer: a test that
    is signed in says so, by sending the cookie itself."""
    r = await client.post("/login", data={"password": password, **more})
    client.cookies.clear()
    return r


def cookie_of(r: Response) -> str:
    """The session cookie's value in what was answered. No cookie fails the test."""
    found = re.search(rf"{COOKIE}=([^;]+)", r.headers.get("set-cookie", ""))
    assert found is not None, "no session cookie was set"
    return found.group(1)


def sign_ins(app: FastAPI) -> int:
    with app.state.session_factory() as session:
        return session.query(SignIn).count()


# --- the page ---------------------------------------------------------------------------------


async def test_the_sign_in_page_is_a_page_of_its_own(locked: AsyncClient) -> None:
    r = await locked.get("/login")
    assert r.status_code == 200
    html = r.text
    assert re.search(
        r'<input [^>]*name="password"[^>]*type="password"[^>]*autocomplete="current-password"',
        html,
    )
    assert "autofocus" in html
    assert '<form class="form" method="post" action="/login"' in html
    assert html.count("<input") == 2  # the password, and where to go afterwards
    assert html.index('href="/static/css/app.css"') < html.index('href="/chrome/look.css"')
    assert "stocker is not financial or tax advice and never places trades." in html
    # Nothing that loads itself: each would be refused, and send the page to sign in again.
    for refused in ("hx-get", "/notifications/bell", "/chrome/markets", "/chrome/banners", "<nav"):
        assert refused not in html, refused
    assert "<script" not in html
    assert r.headers["cache-control"] == "no-store"


async def test_the_page_carries_where_to_go_afterwards(locked: AsyncClient) -> None:
    r = await locked.get("/login", params={"next": "/holdings?by=currency"})
    assert '<input type="hidden" name="next" value="/holdings?by=currency">' in r.text
    r = await locked.get("/login", params={"next": "https://evil.example/"})
    assert "evil.example" not in r.text
    assert '<input type="hidden" name="next" value="/">' in r.text


async def test_someone_signed_in_is_sent_on_from_the_sign_in_page(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    signed_in = sign_in(locked_app)
    r = await locked.get("/login", params={"next": "/alerts"}, headers=signed_in)
    assert r.status_code == 303 and r.headers["location"] == "/alerts"
    r = await locked.get("/login", headers=signed_in)
    assert r.status_code == 303 and r.headers["location"] == "/"


async def test_with_no_password_there_is_nothing_to_sign_in_to(client: AsyncClient) -> None:
    r = await client.get("/login", params={"next": "/alerts"})
    assert r.status_code == 303 and r.headers["location"] == "/alerts"
    r = await typed(client, PLAIN, next="/holdings")
    assert r.status_code == 303 and r.headers["location"] == "/holdings"
    assert "set-cookie" not in r.headers
    r = await client.post("/logout")
    assert r.status_code == 303 and r.headers["location"] == "/"


async def test_sign_out_is_offered_only_when_there_is_a_password(
    client: AsyncClient, locked: AsyncClient, locked_app: FastAPI
) -> None:
    button = '<form class="signout" method="post" action="/logout">'
    assert button not in (await client.get("/alerts")).text
    html = (await locked.get("/alerts", headers=sign_in(locked_app))).text
    assert button in html
    assert "Sign out" in html


# --- the right password -------------------------------------------------------------------------


async def test_the_right_password_signs_in_with_the_cookie_as_decided(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    r = await typed(locked, PLAIN, next="/holdings?by=currency")
    assert r.status_code == 303
    assert r.headers["location"] == "/holdings?by=currency"
    c = r.headers["set-cookie"]
    assert c.startswith(f"{COOKIE}=")
    assert "HttpOnly" in c
    assert "SameSite=lax" in c.replace("Lax", "lax")
    assert "Max-Age=2592000" in c
    assert "Path=/" in c
    assert "Secure" not in c
    assert "Domain" not in c
    # The cookie opens the pages, and only its hash is kept.
    value = cookie_of(r)
    assert (await locked.get("/holdings", headers={"Cookie": f"{COOKIE}={value}"})).status_code == (
        200
    )
    with locked_app.state.session_factory() as session:
        kept = [row.token_hash for row in session.query(SignIn)]
    assert len(kept) == 1 and value not in kept[0]


async def test_the_cookie_lasts_as_many_days_as_the_setting_says(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"password": PLAIN, "session_days": 7}))
    async with app.router.lifespan_context(app), browser(app) as c:
        r = await typed(c, PLAIN)
    assert "Max-Age=604800" in r.headers["set-cookie"]


async def test_the_cookie_is_secure_over_https_or_through_the_https_public_address(
    settings: Settings,
) -> None:
    """Ruling 135: never for the address on the home network beside a public one."""
    app = create_app(
        settings.model_copy(
            update={
                "password": PLAIN,
                "public_url": "https://stocks.example.net",
                "allowed_hosts": ["stocks.example.net"],
            }
        )
    )
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)

        async def signed_in_through(base_url: str, host: str | None = None) -> str:
            headers = {"Origin": base_url} | ({"Host": host} if host else {})
            async with AsyncClient(transport=transport, base_url=base_url, headers=headers) as c:
                r = await typed(c, PLAIN)
            assert r.status_code == 303, base_url
            return r.headers["set-cookie"]

        # A proxy that ends TLS: this application sees http, and the public host.
        assert "; Secure" in await signed_in_through("http://stocks.example.net")
        assert "; Secure" in await signed_in_through("http://STOCKS.example.net:80")
        assert "Secure" not in await signed_in_through("http://192.168.1.20:8080")
        assert "Secure" not in await signed_in_through("http://localhost")
        # Asked over https itself, whatever the host.
        assert "; Secure" in await signed_in_through("https://192.168.1.20")


async def test_a_public_address_that_is_not_https_makes_no_cookie_secure(
    settings: Settings,
) -> None:
    app = create_app(
        settings.model_copy(
            update={
                "password": PLAIN,
                "public_url": "http://stocks.example.net",
                "allowed_hosts": ["stocks.example.net"],
            }
        )
    )
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://stocks.example.net",
            headers={"Origin": "http://stocks.example.net"},
        ) as c,
    ):
        r = await typed(c, PLAIN)
    assert r.status_code == 303 and "Secure" not in r.headers["set-cookie"]


# --- the wrong password -------------------------------------------------------------------------


async def test_a_wrong_password_is_401_and_the_field_comes_back_empty(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    r = await typed(locked, NOT_IT, next="/alerts")
    assert r.status_code == 401
    assert WRONG in r.text
    assert NOT_IT not in r.text
    assert "set-cookie" not in r.headers
    assert 'value="' + NOT_IT not in r.text
    field = re.search(r'<input [^>]*name="password"[^>]*>', r.text)
    assert field is not None and "value=" not in field.group(0)
    assert 'aria-invalid="true"' in field.group(0)
    # Where to go afterwards is kept for the next try.
    assert '<input type="hidden" name="next" value="/alerts">' in r.text
    assert r.headers["cache-control"] == "no-store"
    assert sign_ins(locked_app) == 0


@pytest.mark.parametrize(
    "sent",
    [
        {},
        {"content": b"", "headers": {"Content-Type": "application/x-www-form-urlencoded"}},
        {"content": b"password=battery+staple&password=tr0ubadour+and+3"},
        {"content": b"passwor=battery+staple"},
        {"content": b"password[]=battery+staple&password[a]=tr0ubadour+and+3"},
        {"content": b'{"password": "battery staple"}', "headers": {"Content-Type": "text/json"}},
        {"files": {"password": ("battery staple", b"tr0ubadour and 3")}},
        {"content": b"\xff\xfe=battery+staple&password=%ff%fe"},
    ],
    ids=["nothing", "empty", "twice", "misnamed", "bracketed", "json", "a file", "not text"],
)
async def test_a_form_that_cannot_be_read_sends_nothing_back(
    locked: AsyncClient, sent: dict[str, Any]
) -> None:
    """Ruling 151: no answer of the validation's own, which would repeat what was sent."""
    headers = {"Content-Type": "application/x-www-form-urlencoded"} if "content" in sent else {}
    r = await locked.post("/login", **{"headers": headers, **sent})
    assert r.status_code == 401
    assert WRONG in r.text
    for sent_text in (NOT_IT, ALSO_NOT_IT, "battery", "tr0ubadour"):
        assert sent_text not in r.text
    assert "set-cookie" not in r.headers


async def test_a_password_sent_twice_is_neither_of_them(locked: AsyncClient) -> None:
    """Nothing is picked from two: what one reader of the form takes, another may not."""
    urlencoded = {"Content-Type": "application/x-www-form-urlencoded"}
    for body in (
        b"password=battery+staple&password=correct+horse",
        b"password=correct+horse&password=battery+staple",
        b"password=correct+horse&password=correct+horse",
    ):
        r = await locked.post("/login", content=body, headers=urlencoded)
        assert r.status_code == 401, body
        assert "set-cookie" not in r.headers
    # Where to go, sent twice, is nowhere: the first page.
    r = await locked.post(
        "/login", content=b"password=correct+horse&next=/alerts&next=/holdings", headers=urlencoded
    )
    assert r.status_code == 303 and r.headers["location"] == "/"
    locked.cookies.clear()


async def test_only_a_form_as_a_browser_sends_it_is_read(
    locked: AsyncClient, locked_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anyone may send to the sign-in page, so little is read there: not a file, not
    another kind of body, and not a form longer than the form can be."""
    judged: list[str] = []
    monkeypatch.setattr(access, "password_is", lambda session, given: bool(judged.append(given)))
    urlencoded = {"Content-Type": "application/x-www-form-urlencoded"}
    right = b"password=correct+horse"
    for sent in (
        {"files": {"upload": ("a.txt", b"a")}, "data": {"password": PLAIN}},
        {"content": right, "headers": {"Content-Type": "text/plain"}},
        {"content": right},
        {"content": right + b"&filler=" + b"a" * 40_000, "headers": urlencoded},
        {"content": right + b"&a=1" * 20, "headers": urlencoded},
    ):
        r = await locked.post("/login", **sent)  # type: ignore[arg-type]
        assert r.status_code == 401 and WRONG in r.text
    assert judged == []
    # Each was a wrong try all the same. Counted from nothing again, and with the kind
    # of form said as a browser may say it, the password is read.
    assert locked_app.state.tries.held() == {"127.0.0.1": 5}
    locked_app.state.tries.forget("127.0.0.1")
    r = await locked.post(
        "/login",
        content=right,
        headers={"Content-Type": "Application/X-WWW-Form-Urlencoded; charset=UTF-8"},
    )
    assert judged == [PLAIN]


async def test_a_password_too_long_to_be_one_is_not_hashed(
    locked: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashing takes time and memory by the length of what is hashed."""
    judged: list[int] = []
    password_is = access.password_is

    def counted(session: Any, given: str) -> bool:
        judged.append(len(given))
        return password_is(session, given)

    monkeypatch.setattr(access, "password_is", counted)
    assert (await typed(locked, "a" * routes_access.MAX_TYPED)).status_code == 401
    assert judged == [routes_access.MAX_TYPED]
    r = await typed(locked, "a" * (routes_access.MAX_TYPED + 1))
    assert r.status_code == 401 and WRONG in r.text
    assert judged == [routes_access.MAX_TYPED]
    assert routes_access.MAX_TYPED == 1024


async def test_the_password_is_judged_outside_the_write_lock(
    locked: AsyncClient, locked_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hashing takes a moment: no other writer waits for it."""
    password_is = access.password_is

    def while_another_writes(session: Any, given: str) -> bool:
        assert not session.in_transaction()
        with locked_app.state.session_factory.begin() as other:
            access.end_all_sessions(other)
        return password_is(session, given)

    monkeypatch.setattr(access, "password_is", while_another_writes)
    assert (await typed(locked, PLAIN)).status_code == 303
    assert sign_ins(locked_app) == 1


# --- wrong tries, slowed ------------------------------------------------------------------------


def test_tries_are_counted_by_address_within_the_window() -> None:
    assert MAX_TRIES == 5 and timedelta(minutes=5) == TRIES_WINDOW
    tries = Tries()
    for seconds in (0, 10, 20, 30):
        assert tries.allowed("a", FIRST_TRY + timedelta(seconds=seconds))
        tries.wrong("a", FIRST_TRY + timedelta(seconds=seconds))
    assert tries.allowed("a", FIRST_TRY + timedelta(seconds=40))
    tries.wrong("a", FIRST_TRY + timedelta(seconds=40))
    assert not tries.allowed("a", STILL_HELD)
    assert tries.allowed("b", STILL_HELD)
    # H5: at 14:45:00 the first try is not newer than 14:40:00, so four are left.
    assert not tries.allowed("a", LET_GO - timedelta(microseconds=1))
    assert tries.allowed("a", LET_GO)
    tries.wrong("a", LET_GO)
    assert not tries.allowed("a", LET_GO)
    tries.forget("a")
    assert tries.allowed("a", LET_GO)
    tries.forget("never seen")


def test_tries_keep_nothing_older_than_the_window() -> None:
    """Ruling 156: an address's old stamps go on every call, and the address with them."""
    tries = Tries()
    tries.wrong("a", FIRST_TRY)
    tries.wrong("a", FIRST_TRY + timedelta(seconds=10))
    tries.wrong("b", FIRST_TRY)
    assert tries.held() == {"a": 2, "b": 1}
    assert tries.allowed("a", LET_GO)
    assert tries.held() == {"a": 1, "b": 1}
    assert tries.allowed("a", LET_GO + timedelta(seconds=10))
    assert tries.held() == {"b": 1}
    tries.wrong("c", LET_GO)
    # Whoever tries wrongly sweeps out every address that has waited its time.
    assert tries.held() == {"c": 1}


async def test_five_wrong_tries_and_the_sixth_is_not_judged(
    locked: AsyncClient, locked_app: FastAPI, clock: At, monkeypatch: pytest.MonkeyPatch
) -> None:
    """H5, both times."""
    judged: list[datetime] = []
    password_is = access.password_is

    def counted(session: Any, given: str) -> bool:
        judged.append(clock.at)
        return password_is(session, given)

    monkeypatch.setattr(access, "password_is", counted)
    for seconds in (0, 10, 20, 30, 40):
        clock.at = FIRST_TRY + timedelta(seconds=seconds)
        r = await typed(locked, NOT_IT)
        assert r.status_code == 401 and WRONG in r.text, seconds
    assert len(judged) == 5

    clock.at = STILL_HELD
    r = await typed(locked, PLAIN, next="/alerts")
    assert r.status_code == 429
    assert TOO_MANY in r.text and WRONG not in r.text
    assert "set-cookie" not in r.headers and PLAIN not in r.text
    assert '<input type="hidden" name="next" value="/alerts">' in r.text
    assert len(judged) == 5
    # Ruling 156: a try that was not judged is not counted. However many there are,
    # the address is let go when the judged ones have aged.
    clock.at = LET_GO - timedelta(seconds=1)
    for _again in range(3):
        assert (await typed(locked, NOT_IT)).status_code == 429
    assert len(judged) == 5
    assert sign_ins(locked_app) == 0

    clock.at = LET_GO
    r = await typed(locked, PLAIN, next="/alerts")
    assert r.status_code == 303 and r.headers["location"] == "/alerts"
    assert len(judged) == 6
    assert sign_ins(locked_app) == 1
    # The right password clears the address: five more wrong ones are each judged.
    for _again in range(5):
        assert (await typed(locked, NOT_IT)).status_code == 401
    assert (await typed(locked, NOT_IT)).status_code == 429


async def test_one_address_waiting_does_not_hold_up_another(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    async with (
        from_address(locked_app, "192.168.1.7") as one,
        from_address(locked_app, "192.168.1.8") as another,
    ):
        for _again in range(MAX_TRIES):
            assert (await typed(one, NOT_IT)).status_code == 401
        assert (await typed(one, PLAIN)).status_code == 429
        assert (await typed(another, NOT_IT)).status_code == 401
        assert (await typed(another, PLAIN)).status_code == 303
        # Signing in elsewhere lets nobody else go.
        assert (await typed(one, PLAIN)).status_code == 429
    # The sign-in page itself is still shown to whoever waits.
    assert (await locked.get("/login")).status_code == 200


# --- where next goes ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "wanted",
    [
        "//evil.example",
        "https://evil.example",
        "http://evil.example/holdings",
        "/\\evil",
        "\\\\evil.example",
        "/holdings//evil.example",
        "javascript:alert(1)",
        "evil.example",
        "/\tevil",
        "/alerts\r\nSet-Cookie: a=b",
        " /alerts",
        "",
        "/login",
        "/login?next=/login",
        "/logout",
    ],
)
async def test_next_is_only_ever_a_path_here(
    locked: AsyncClient, locked_app: FastAPI, wanted: str
) -> None:
    r = await typed(locked, PLAIN, next=wanted)
    assert r.status_code == 303 and r.headers["location"] == "/"
    r = await locked.get("/login", params={"next": wanted}, headers=sign_in(locked_app))
    assert r.status_code == 303 and r.headers["location"] == "/"
    r = await locked.get("/login", params={"next": wanted})
    assert '<input type="hidden" name="next" value="/">' in r.text


async def test_the_gates_own_next_brings_the_browser_back(locked: AsyncClient) -> None:
    """What the gate wrote into the address is what signing in goes to."""
    asked = "/stocks/1?range=1y&note=a%20b%26c"
    sent_to = (await locked.get(asked)).headers["location"]
    page = await locked.get(sent_to)
    assert page.status_code == 200
    hidden = re.search(r'name="next" value="([^"]*)"', page.text)
    assert hidden is not None
    carried = hidden.group(1).replace("&amp;", "&")
    assert carried == asked
    r = await typed(locked, PLAIN, next=carried)
    assert r.headers["location"] == asked


async def test_where_the_person_was_is_where_signing_in_goes_back_to(locked: AsyncClient) -> None:
    """W-2 and W-3: what the gate makes of ``HX-Current-URL`` and of ``Referer``, followed."""
    was = "/watchlists?list=2&note=a%20b%26c"
    here = f"http://localhost{was}"
    by_htmx = await locked.get(
        "/notifications/bell", headers={"HX-Request": "true", "HX-Current-URL": here}
    )
    by_form = await locked.post("/import", headers={"Referer": here})
    link = re.search(r'<a class="btn" href="([^"]*)"', by_form.text)
    assert link is not None
    assert by_htmx.headers["HX-Redirect"] == link[1].replace("&amp;", "&")
    page = await locked.get(by_htmx.headers["HX-Redirect"])
    assert page.status_code == 200
    hidden = re.search(r'name="next" value="([^"]*)"', page.text)
    assert hidden is not None
    carried = hidden.group(1).replace("&amp;", "&")
    assert carried == was
    r = await typed(locked, PLAIN, next=carried)
    assert r.headers["location"] == was


@pytest.mark.parametrize("was", ["/login", "/login?next=/alerts", "/logout"])
async def test_signing_in_never_goes_back_to_signing_in(locked: AsyncClient, was: str) -> None:
    """The sign-in page's own address, should a request ever name it as where it was."""
    r = await locked.get(
        "/notifications/bell",
        headers={"HX-Request": "true", "HX-Current-URL": f"http://localhost{was}"},
    )
    page = await locked.get(r.headers["HX-Redirect"])
    assert '<input type="hidden" name="next" value="/">' in page.text


# --- signing out, and running out ---------------------------------------------------------------


async def test_signing_out_ends_the_session_for_good(
    locked: AsyncClient, locked_app: FastAPI
) -> None:
    value = cookie_of(await typed(locked, PLAIN))
    other = sign_in(locked_app)
    mine = {"Cookie": f"{COOKIE}={value}"}
    assert (await locked.get("/alerts", headers=mine)).status_code == 200

    r = await locked.post("/logout", headers=mine)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    cleared = r.headers["set-cookie"]
    assert cleared.startswith(f'{COOKIE}=""') or cleared.startswith(f"{COOKIE}=;")
    assert "Max-Age=0" in cleared and "Path=/" in cleared and "HttpOnly" in cleared
    # The old cookie's value is good no longer, whoever still has it.
    r = await locked.get("/alerts", headers=mine)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert (await locked.post("/logout", headers=mine)).status_code == 401
    # Another browser stays signed in.
    assert (await locked.get("/alerts", headers=other)).status_code == 200
    assert sign_ins(locked_app) == 1


async def test_signing_out_without_a_session_is_refused_by_the_gate(locked: AsyncClient) -> None:
    """Ruling 157."""
    assert (await locked.post("/logout")).status_code == 401
    assert (await locked.get("/logout")).status_code == 303


async def test_a_session_past_its_days_is_asked_to_sign_in_again(
    locked: AsyncClient, clock: At
) -> None:
    """H4: begun 4 March 14:40 for 30 days, good at 3 April 14:39:59, gone at 14:40:00."""
    mine = {"Cookie": f"{COOKIE}={cookie_of(await typed(locked, PLAIN))}"}
    clock.at = LAST_GOOD
    assert (await locked.get("/alerts", headers=mine)).status_code == 200
    clock.at = RUN_OUT
    r = await locked.get("/alerts", headers=mine)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=%2Falerts"
    # The sign-in page is shown, not skipped, and signing in again works.
    assert (await locked.get(r.headers["location"], headers=mine)).status_code == 200
    again = await locked.post("/login", data={"password": PLAIN, "next": "/alerts"}, headers=mine)
    assert again.status_code == 303 and again.headers["location"] == "/alerts"
    assert cookie_of(again) != mine["Cookie"].split("=", 1)[1]


# --- nothing said that should not be ------------------------------------------------------------


async def test_the_password_is_in_no_log_line_and_no_answer(
    locked: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    answers = [
        await typed(locked, NOT_IT, next="/alerts"),
        await typed(locked, PLAIN, next="/alerts"),
    ]
    value = cookie_of(answers[1])
    mine = {"Cookie": f"{COOKIE}={value}"}
    answers += [
        await locked.get("/login", headers=mine),
        await locked.post("/logout", headers=mine),
    ]
    for _again in range(MAX_TRIES):
        answers.append(await typed(locked, NOT_IT))
    answers.append(await typed(locked, PLAIN))
    assert answers[-1].status_code == 429
    logged = "\n".join(record.getMessage() for record in caplog.records) + caplog.text
    for said in (PLAIN, NOT_IT, value):
        assert said not in logged
        for r in answers:
            assert said not in r.text
            assert said not in r.headers.get("location", "")
    # The owner is told that someone tried, and from where.
    assert "wrong password" in logged and "127.0.0.1" in logged
