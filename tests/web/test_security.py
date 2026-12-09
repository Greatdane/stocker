import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fastapi.routing
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from stocker.config import Settings
from stocker.db.models import ApiToken, ProviderSetting
from stocker.main import create_app
from stocker.providers.registry import load_registry
from stocker.services import access, provider_config
from stocker.web import routes_import
from stocker.web.security import HostOriginMiddleware, host_allowed

UNSAFE_METHODS = ["POST", "PUT", "PATCH", "DELETE"]


@pytest.mark.parametrize(
    "host",
    [
        "localhost:8080",
        "127.0.0.1",
        "192.168.1.20:8080",
        "10.0.0.5",
        "100.101.102.103",
        "[::1]:8080",
        "tower",
        "nas.local",
        "stocks.home.arpa",
        "LOCALHOST",
        "Nas.Local.:8080",
        "pi.lan",
        "stocks.corp.internal",
        "172.16.0.1",
        "172.31.255.254",
        "169.254.10.10",
        "127.8.8.8",
        "[fd12:3456::1]",
        "[fe80::1]:8080",
        "[::ffff:192.168.1.20]:8080",
        "[::ffff:7f00:1]",
    ],
)
def test_home_network_hosts_allowed(host: str) -> None:
    assert host_allowed(host, [])


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "8.8.8.8",
        "evil.example.com:8080",
        "",
        "172.32.0.1",
        "100.128.0.1",
        "0.0.0.0",
        "[2001:4860:4860::8888]",
        "[::ffff:8.8.8.8]",
        "[::]",
        "nas.local.example.com",
        "notlocal.xlocal",
        "local.example",
        # Numbers a browser would read as a public IPv4 address.
        "134744072",
        "0x8080808",
        "8.8.8",
    ],
)
def test_public_hosts_refused(host: str) -> None:
    assert not host_allowed(host, [])


@pytest.mark.parametrize(
    "host",
    [
        "local host",
        " localhost",
        "localhost ",
        "localhost\n",
        "localhost/path",
        "user@localhost",
        "localhost, example.com",
        "localhost,example.com",
        "localhost:",
        "localhost:http",
        "localhost:99999",
        "localhost:80:80",
        ":8080",
        "::1",
        "[::1",
        "[::1]x",
        "[localhost]",
        "[fe80::1%eth0]",
        "nas..local",
        ".local",
        "-nas.local",
        "http://localhost",
        "localhost?x",
        "localhost#x",
        "tower\\evil.example.com",
        "töwer",
        "١٢٧.0.0.1",
    ],
)
def test_malformed_host_headers_refused(host: str) -> None:
    assert not host_allowed(host, ["example.com", "localhost"])


def test_extra_hosts() -> None:
    assert host_allowed("stocks.example.com", ["stocks.example.com"])
    assert host_allowed("a.ts.example.net", [".ts.example.net"])


def test_extra_hosts_ignore_case_and_port() -> None:
    assert host_allowed("Stocks.Example.com:8443", ["stocks.EXAMPLE.com"])
    assert host_allowed("deep.a.TS.example.net", [".ts.example.net"])
    assert host_allowed("8.8.8.8:8080", ["8.8.8.8"])
    assert host_allowed("[2001:db8::1]", ["2001:db8::1"])


def test_extra_hosts_match_nothing_else() -> None:
    assert not host_allowed("example.com", ["stocks.example.com"])
    assert not host_allowed("stocks.example.com.evil.example", ["stocks.example.com"])
    assert not host_allowed("evilts.example.net", [".ts.example.net"])
    assert not host_allowed("ts.example.net.evil.example", [".ts.example.net"])
    assert not host_allowed("example.com", ["", ".", " "])


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """The usual client, with a state-changing route to aim at: the app has none yet."""

    async def change() -> dict[str, str]:
        return {"changed": "yes"}

    app.add_api_route("/change", change, methods=["GET", *UNSAFE_METHODS])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
        yield c


async def test_unknown_host_gets_400(client: AsyncClient) -> None:
    r = await client.get("/change", headers={"Host": "example.com"})
    assert r.status_code == 400
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert "STOCKER_ALLOWED_HOSTS" in r.text


async def test_known_host_reaches_the_app(client: AsyncClient) -> None:
    r = await client.get("/change", headers={"Host": "192.168.1.20:8080"})
    assert r.status_code == 200
    assert r.json() == {"changed": "yes"}


async def test_refusals_do_not_echo_the_request(client: AsyncClient) -> None:
    r = await client.get("/change", headers={"Host": "reflected.example.com"})
    assert r.status_code == 400
    assert "reflected" not in r.text
    r = await client.post("/change", headers={"Origin": "http://reflected.example"})
    assert r.status_code == 403
    assert r.headers["content-type"] == "text/plain; charset=utf-8"
    assert "reflected" not in r.text


async def test_allowed_hosts_setting_is_honoured(settings: Settings) -> None:
    configured = settings.model_copy(update={"allowed_hosts": ["stocks.example.com"]})
    app = create_app(configured)
    transport = ASGITransport(app=app)
    # Started: until it is, the gate inside the host check answers every request 503.
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=transport, base_url="http://stocks.example.com") as c,
    ):
        assert (await c.get("/nothing-here")).status_code == 404
        assert (await c.get("/nothing-here", headers={"Host": "example.com"})).status_code == 400


async def test_the_host_is_checked_before_stocker_has_started(settings: Settings) -> None:
    transport = ASGITransport(app=create_app(settings))
    async with AsyncClient(transport=transport, base_url="http://localhost") as c:
        assert (await c.get("/nothing-here", headers={"Host": "example.com"})).status_code == 400
        r = await c.get("/nothing-here")
        assert r.status_code == 503
        for name, value in SECURITY_HEADERS.items():
            assert r.headers.get_list(name) == [value], name


async def test_cross_site_post_is_refused(client: AsyncClient) -> None:
    r = await client.post("/change", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


@pytest.mark.parametrize("method", UNSAFE_METHODS)
async def test_every_state_changing_method_is_checked(client: AsyncClient, method: str) -> None:
    r = await client.request(method, "/change", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = await client.request(method, "/change", headers={"Origin": "http://localhost"})
    assert r.status_code == 200


async def test_cross_site_get_is_not_origin_checked(client: AsyncClient) -> None:
    r = await client.get(
        "/change", headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}
    )
    assert r.status_code == 200


async def test_same_origin_post_passes_the_check(client: AsyncClient) -> None:
    r = await client.post("/change", headers={"Origin": "http://localhost"})
    assert r.status_code == 200


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("localhost", "http://localhost"),
        ("localhost:80", "http://localhost"),
        ("localhost", "http://localhost:80"),
        ("localhost:8081", "http://localhost:8081"),
        ("LocalHost:8081", "HTTP://LOCALHOST:8081"),
        # Behind a proxy that ends TLS the app sees plain http, the browser https.
        ("nas.local", "https://nas.local"),
        ("nas.local:443", "https://nas.local"),
        ("nas.local:8443", "https://nas.local:8443"),
        ("[::1]:8080", "http://[::1]:8080"),
        ("[::ffff:127.0.0.1]:8080", "http://[::ffff:7f00:1]:8080"),
    ],
)
async def test_origin_matching_host_passes(client: AsyncClient, host: str, origin: str) -> None:
    r = await client.post("/change", headers={"Host": host, "Origin": origin})
    assert r.status_code == 200


@pytest.mark.parametrize(
    ("host", "origin"),
    [
        ("localhost", "http://localhost:8081"),
        ("localhost:8081", "http://localhost"),
        ("localhost:8081", "http://localhost:8082"),
        ("localhost:443", "http://localhost"),
        ("localhost:80", "https://localhost"),
        ("localhost", "http://127.0.0.1"),
        ("nas.local", "http://evil.nas.local"),
        ("localhost", "null"),
        ("localhost", ""),
        ("localhost", "localhost"),
        ("localhost", "ftp://localhost"),
        ("localhost", "http://localhost/"),
        ("localhost", "http://user@localhost"),
        ("localhost", "http://localhost http://evil.example"),
        ("localhost", "http://localhost, http://evil.example"),
    ],
)
async def test_origin_not_matching_host_is_refused(
    client: AsyncClient, host: str, origin: str
) -> None:
    r = await client.post("/change", headers={"Host": host, "Origin": origin})
    assert r.status_code == 403


async def test_fetch_metadata_cross_site_is_refused(client: AsyncClient) -> None:
    r = await client.post("/change", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403


@pytest.mark.parametrize("site", ["same-site", "", "SAME-ORIGIN", "same-origin, none"])
async def test_other_fetch_metadata_is_refused(client: AsyncClient, site: str) -> None:
    r = await client.post("/change", headers={"Sec-Fetch-Site": site})
    assert r.status_code == 403


@pytest.mark.parametrize("site", ["same-origin", "none"])
async def test_fetch_metadata_same_origin_passes(client: AsyncClient, site: str) -> None:
    r = await client.post("/change", headers={"Sec-Fetch-Site": site})
    assert r.status_code == 200


async def test_script_without_origin_is_allowed(client: AsyncClient) -> None:
    r = await client.post("/change")
    assert r.status_code == 200


async def test_unknown_host_is_refused_before_the_origin_is_looked_at(client: AsyncClient) -> None:
    r = await client.post(
        "/change", headers={"Host": "evil.example", "Origin": "http://evil.example"}
    )
    assert r.status_code == 400


async def test_healthz_ignores_host(client: AsyncClient) -> None:
    r = await client.get("/healthz", headers={"Host": "example.com"})
    assert r.status_code == 200


async def test_only_healthz_itself_ignores_host(client: AsyncClient) -> None:
    r = await client.get("/healthz/", headers={"Host": "example.com"})
    assert r.status_code == 400
    r = await client.get("/healthzz", headers={"Host": "example.com"})
    assert r.status_code == 400


# The cases below drive the middleware directly: an HTTP client cannot send two Host
# headers or open a WebSocket.

Message = dict[str, Any]


class Downstream:
    """Stands in for the application and records whether it was reached."""

    def __init__(self) -> None:
        self.scopes: list[Message] = []

    async def __call__(self, scope: Message, receive: Any, send: Any) -> None:
        self.scopes.append(scope)


async def run(scope: Message, extra: list[str] | None = None) -> tuple[Downstream, list[Message]]:
    downstream = Downstream()
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("the middleware does not read the request body")

    async def send(message: Message) -> None:
        sent.append(message)

    await HostOriginMiddleware(downstream, allowed_hosts=extra or [])(scope, receive, send)
    return downstream, sent


def http_scope(method: str, headers: list[tuple[bytes, bytes]]) -> Message:
    return {"type": "http", "method": method, "path": "/change", "headers": headers}


async def test_repeated_host_header_is_refused() -> None:
    scope = http_scope("GET", [(b"host", b"localhost"), (b"host", b"example.com")])
    downstream, sent = await run(scope)
    assert downstream.scopes == []
    assert sent[0]["status"] == 400


async def test_missing_host_header_is_refused() -> None:
    downstream, sent = await run(http_scope("GET", []))
    assert downstream.scopes == []
    assert sent[0]["status"] == 400


async def test_repeated_origin_header_is_refused() -> None:
    headers = [
        (b"host", b"localhost"),
        (b"origin", b"http://localhost"),
        (b"origin", b"http://evil.example"),
    ]
    downstream, sent = await run(http_scope("POST", headers))
    assert downstream.scopes == []
    assert sent[0]["status"] == 403


async def test_empty_origin_does_not_fall_back_to_fetch_metadata() -> None:
    headers = [(b"host", b"localhost"), (b"origin", b""), (b"sec-fetch-site", b"same-origin")]
    downstream, sent = await run(http_scope("POST", headers))
    assert downstream.scopes == []
    assert sent[0]["status"] == 403


async def test_websocket_from_unknown_host_is_closed_before_it_opens() -> None:
    scope = {"type": "websocket", "path": "/live", "headers": [(b"host", b"example.com")]}
    downstream, sent = await run(scope)
    assert downstream.scopes == []
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_websocket_from_known_host_passes_through() -> None:
    scope = {"type": "websocket", "path": "/live", "headers": [(b"host", b"nas.local:8080")]}
    downstream, sent = await run(scope)
    assert downstream.scopes == [scope]
    assert sent == []


async def test_lifespan_passes_through() -> None:
    scope = {"type": "lifespan"}
    downstream, sent = await run(scope)
    assert downstream.scopes == [scope]
    assert sent == []


SECURITY_HEADERS = {
    "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("GET", "/alerts", {}, 200),
        ("GET", "/", {}, 200),
        ("GET", "/healthz", {}, 200),
        ("GET", "/static/vendor/htmx.min.js", {}, 200),
        ("GET", "/nothing-here", {}, 404),
        ("GET", "/alerts", {"Host": "example.com"}, 400),
        ("POST", "/change", {"Origin": "http://elsewhere.example"}, 403),
        ("POST", "/change", {"Origin": "http://localhost"}, 200),
        ("DELETE", "/alerts/999", {}, 404),
    ],
)
async def test_every_response_carries_the_security_headers(
    client: AsyncClient, method: str, path: str, headers: dict[str, str], status: int
) -> None:
    r = await client.request(method, path, headers=headers)
    assert r.status_code == status
    for name, value in SECURITY_HEADERS.items():
        assert r.headers.get_list(name) == [value], name


async def test_security_headers_replace_any_the_app_set_itself(
    client: AsyncClient, app: FastAPI
) -> None:
    from starlette.responses import PlainTextResponse

    async def framed() -> PlainTextResponse:
        return PlainTextResponse("hello", headers={"X-Frame-Options": "SAMEORIGIN"})

    app.add_api_route("/framed", framed)
    r = await client.get("/framed")
    assert r.headers.get_list("x-frame-options") == ["DENY"]


def every_route(app: FastAPI) -> list[tuple[str, set[str]]]:
    """The path and the methods of each route the application answers, however it was added.

    A router added with ``include_router`` is one entry of ``app.routes`` in the FastAPI
    this runs on, and its routes are inside it: ``iter_route_contexts`` opens it, giving
    each route its whole path. An older FastAPI lists every route in ``app.routes`` itself.
    """
    opened = getattr(fastapi.routing, "iter_route_contexts", None)
    routes = app.routes if opened is None else opened(app.routes)
    return [(route.path, set(route.methods or ())) for route in routes if route.path]


async def test_every_state_changing_route_refuses_another_origin(app: FastAPI) -> None:
    """No list to keep: a route is covered by being a route."""
    aimed_at: set[tuple[str, str]] = set()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
        for template, methods in every_route(app):
            path = re.sub(r"\{[^}]+\}", "1", template)
            for method in sorted(methods & set(UNSAFE_METHODS)):
                r = await c.request(method, path, headers={"Origin": "http://evil.example"})
                assert r.status_code == 403, (method, path)
                assert "another website" in r.text, (method, path)
                aimed_at.add((method, path))
    # The routes there were when this was written, to show that the walk finds routes.
    # Later ones are found the same way and need no line here.
    assert {
        ("POST", "/alerts"),
        ("POST", "/alerts/1/1"),
        ("DELETE", "/alerts/1"),
        ("POST", "/settings/notifiers"),
        ("POST", "/settings/notifiers/1/test"),
        ("DELETE", "/settings/notifiers/1"),
        ("POST", "/notifications/read"),
    } <= aimed_at


def test_the_walk_finds_the_routes_of_an_included_router(app: FastAPI) -> None:
    found = dict(every_route(app))
    assert found["/healthz"] == {"GET"}
    assert "DELETE" in found["/alerts/{alert_id}"]
    assert "GET" in found["/chrome/look.css"]


# What is typed for a key here. Made up.
SAMPLE_VALUE = "made-up-value-1234567890"
THEN = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


# An address a DELETE is sent to, for each of the three things ``there`` looks for, in
# its order: the kept file, the access token, the source's key.
DELETED_AT = ("/import/{upload}", "/settings/tokens/{token}", "/settings/sources/{source}/key")


@pytest.mark.parametrize("path", DELETED_AT)
@pytest.mark.parametrize(
    "elsewhere", [{"Origin": "http://evil.example"}, {"Sec-Fetch-Site": "cross-site"}]
)
async def test_a_delete_from_another_site_is_refused(
    path: str, elsewhere: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W-8: a kept file, an access token and a source's key, each with a DELETE of its own."""
    for spec in load_registry().all():
        monkeypatch.delenv(provider_config.api_key_variable(spec.id), raising=False)
    # The registered sources: the made-up one has no source that takes a key.
    settings = Settings(
        data_dir=tmp_path / "data",
        provider="yfinance",
        scheduler_enabled=False,
        secret_key="a passphrase for this test",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        source = next(spec.id for spec in app.state.data.registry.all() if spec.requires_api_key)
        upload = routes_import.keep(settings.data_dir, b"symbol,date\n", THEN)
        with app.state.session_factory.begin() as session:
            token = access.create_token(session, "A script", THEN)[0].id
            provider_config.set_api_key(session, settings, source, SAMPLE_VALUE, THEN)
        kept_file = settings.data_dir / routes_import.IMPORTS / f"{upload}.csv"

        def there() -> tuple[bool, bool, bool]:
            with app.state.session_factory() as session:
                row = session.get(ProviderSetting, source)
                return (
                    kept_file.exists(),
                    session.get(ApiToken, token) is not None,
                    row is not None and row.api_key_sealed is not None,
                )

        assert there() == (True, True, True)
        aimed_at = path.format(upload=upload, token=token, source=source)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as c:
            r = await c.delete(aimed_at, headers=elsewhere)
            assert r.status_code == 403
            assert "another website" in r.text
            assert there() == (True, True, True)
            # The same address from this site is one that deletes: it was aimed right.
            r = await c.delete(aimed_at, headers={"Origin": "http://localhost"})
            assert r.status_code in (200, 204)
            # And it deleted the one it was aimed at, and neither of the other two.
            assert there() == tuple(other != path for other in DELETED_AT)
