"""Host and origin checks, and the security headers every response carries.

Stocker has no login unless a password is set, and trusts its network, so any page
open in the owner's browser could otherwise reach it: by DNS rebinding (a public
name that resolves to this machine) to read data, or by a cross-site form or fetch
to change it. A password takes neither check away: both run first, before the gate
(``stocker.web.access``) asks who is there.
The Host check stops the first, the Origin check the second. The headers keep
other sites from showing Stocker's pages in a frame, and browsers from
guessing content types or telling other sites where a link was followed from.

``refused_unread`` is the answer to a request FastAPI could not read, which repeats
nothing of what was sent.
"""

import re
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from typing import NamedTuple

from fastapi.exceptions import RequestValidationError
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from stocker.i18n import _

HEALTH_PATH = "/healthz"

# Set on every HTTP response, the refusals included.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SAME_SITE_FETCHES = frozenset({"same-origin", "none"})
_DEFAULT_PORTS = {"http": 80, "https": 443}
_HOME_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")
_HOME_NETWORKS: tuple[IPv4Network | IPv6Network, ...] = (
    IPv4Network("127.0.0.0/8"),  # loopback
    IPv4Network("10.0.0.0/8"),  # RFC 1918
    IPv4Network("172.16.0.0/12"),  # RFC 1918
    IPv4Network("192.168.0.0/16"),  # RFC 1918
    IPv4Network("169.254.0.0/16"),  # link-local
    IPv4Network("100.64.0.0/10"),  # carrier-grade NAT, used by overlay networks
    IPv6Network("::1/128"),  # loopback
    IPv6Network("fc00::/7"),  # unique-local
    IPv6Network("fe80::/10"),  # link-local
)

_HOST_PORT = re.compile(
    r"(?:\[(?P<v6>[0-9a-f:.]+)\]|(?P<name>[a-z0-9._-]+))(?::(?P<port>[0-9]{1,5}))?", re.ASCII
)
_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?", re.ASCII)
# A browser reads a name whose last label is a number as an IPv4 address.
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*", re.ASCII)
_MAX_NAME_LENGTH = 253


class _HostPort(NamedTuple):
    """A parsed ``host[:port]``. ``host`` is a lower-case name or an IP address."""

    host: str | IPv4Address | IPv6Address
    port: int | None


def _parse_host_port(value: str) -> _HostPort | None:
    """Read ``host[:port]``, or return ``None`` when ``value`` is anything else."""
    match = _HOST_PORT.fullmatch(value.lower())
    if match is None:
        return None
    port = int(match["port"]) if match["port"] else None
    if port is not None and port > 65535:
        return None
    if match["v6"] is not None:
        try:
            v6 = IPv6Address(match["v6"])
        except ValueError:
            return None
        # ::ffff:192.168.1.20 is 192.168.1.20 reached over IPv6.
        return _HostPort(v6.ipv4_mapped or v6, port)
    name = match["name"].removesuffix(".")
    labels = name.split(".")
    if len(name) > _MAX_NAME_LENGTH or not all(_LABEL.fullmatch(label) for label in labels):
        return None
    if _NUMBER.fullmatch(labels[-1]):
        try:
            return _HostPort(IPv4Address(name), port)
        except ValueError:
            return None
    return _HostPort(name, port)


def _listed(host: str | IPv4Address | IPv6Address, extra: list[str]) -> bool:
    for raw in extra:
        entry = raw.strip().lower()
        if isinstance(host, str):
            if entry.startswith("."):
                if len(entry) > 1 and host.endswith(entry):
                    return True
            elif entry and host == entry.removesuffix("."):
                return True
        else:
            try:
                listed_address = ip_address(entry.removeprefix("[").removesuffix("]"))
            except ValueError:
                continue
            if host == listed_address:
                return True
    return False


def host_allowed(host_header: str, extra: list[str]) -> bool:
    """Whether a ``Host`` header names this machine on a home network.

    The port is ignored and case does not matter. ``extra`` lists further names
    to accept; an entry starting with ``.`` accepts every subdomain of it.
    """
    parsed = _parse_host_port(host_header)
    if parsed is None:
        return False
    host = parsed.host
    if _listed(host, extra):
        return True
    if isinstance(host, str):
        return "." not in host or host.endswith(_HOME_SUFFIXES)
    return any(host in network for network in _HOME_NETWORKS)


def _origin_matches_host(origin: str, host_header: str) -> bool:
    """Whether an ``Origin`` header names the same host and port as the ``Host`` header.

    A ``Host`` without a port is on the default port of the origin's scheme: the
    scheme this app sees is not the browser's when a proxy in front ends TLS.
    """
    scheme, separator, rest = origin.lower().partition("://")
    default_port = _DEFAULT_PORTS.get(scheme)
    if not separator or default_port is None:
        return False
    origin_host = _parse_host_port(rest)
    request_host = _parse_host_port(host_header)
    if origin_host is None or request_host is None:
        return False
    return origin_host.host == request_host.host and (origin_host.port or default_port) == (
        request_host.port or default_port
    )


def _header(scope: Scope, name: bytes) -> str | None:
    """The value of a request header, or ``None`` when it is absent.

    A header sent more than once comes back joined with commas, as HTTP reads
    it, so that no check can be passed by one copy and used from another.
    """
    values = [value.decode("latin-1") for key, value in scope["headers"] if key == name]
    return ", ".join(values) if values else None


def _with_security_headers(send: Send) -> Send:
    """A ``send`` that puts the security headers on the response passing through it."""

    async def send_with_headers(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = MutableHeaders(scope=message)
            for name, value in SECURITY_HEADERS.items():
                headers[name] = value
        await send(message)

    return send_with_headers


class HostOriginMiddleware:
    """Refuse requests for a host this app does not answer to, and cross-site changes.

    Every HTTP response, whoever wrote it, leaves with the security headers.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: list[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host = _header(scope, b"host") or ""
        if scope["type"] == "websocket":
            if host_allowed(host, self.allowed_hosts):
                await self.app(scope, receive, send)
            else:
                await send({"type": "websocket.close", "code": 1008})
            return

        send = _with_security_headers(send)
        if scope["path"] != HEALTH_PATH and not host_allowed(host, self.allowed_hosts):
            refusal = PlainTextResponse(
                _(
                    "Stocker does not answer to this address. To use it, add the host name "
                    "to STOCKER_ALLOWED_HOSTS and restart Stocker."
                ),
                status_code=400,
            )
            await refusal(scope, receive, send)
            return

        if scope["method"] in _STATE_CHANGING_METHODS and not self._same_site(scope, host):
            refusal = PlainTextResponse(
                _("Stocker refused this change because it was sent from another website."),
                status_code=403,
            )
            await refusal(scope, receive, send)
            return

        await self.app(scope, receive, send)

    @staticmethod
    def _same_site(scope: Scope, host: str) -> bool:
        origin = _header(scope, b"origin")
        if origin is not None:
            return _origin_matches_host(origin, host)
        fetch_site = _header(scope, b"sec-fetch-site")
        # Neither header: not a browser, so no other website is behind the request.
        return fetch_site is None or fetch_site in _SAME_SITE_FETCHES


async def refused_unread(_request: Request, error: Exception) -> JSONResponse:
    """What FastAPI could not read of a request, said without repeating any of it.

    FastAPI's own answer lists, for each thing it could not read, what was sent for
    it (``input``) and what it was measured against (``ctx``): a whole JSON body, a
    file's name and headers. Whatever was sent may be a secret, so neither is in this
    answer: only where the mistake is, its kind, and the sentence about it.

    A route that refuses a form itself, with its own page, never comes here.
    """
    assert isinstance(error, RequestValidationError)
    detail = [
        {
            "type": str(one.get("type", "")),
            "loc": [part if isinstance(part, int) else str(part) for part in one.get("loc", ())],
            "msg": str(one.get("msg", "")),
        }
        for one in error.errors()
    ]
    return JSONResponse({"detail": detail}, status_code=422)
