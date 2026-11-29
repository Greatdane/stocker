"""The gate: the one place that decides, for every path, whether a request may pass.

With no password set, every request passes, as it always did. With one set:

- ``/healthz``, ``/login``, ``/chrome/look.css`` and everything under ``/static/`` are
  open to anyone;
- under ``/api/``, a request needs an access token (``Authorization: Bearer stk_…``)
  or the cookie of a browser that is signed in, and is otherwise answered 401 in JSON;
- everything else needs that cookie. Without it, a request HTMX sent is answered 401
  with ``HX-Redirect``, whatever its method (a redirect would be followed, and the
  sign-in page swapped into a part of the page); a GET is sent to sign in, and back
  afterwards; anything else is answered 401.

It is a layer around the whole application and not a dependency of its routes, so
that an application mounted beside the routes is behind it too. It runs inside the
host and origin checks: a request for another host, or a change sent from another
website, is refused before anyone is asked who they are.

What passes is marked in its ASGI scope, under ``ACCESS_KEY``, with how it came in:
``how`` reads the mark. The password, the sign-ins and the tokens themselves are
``stocker.services.access``'s; nothing here stores, compares or logs one.

``Tries`` is what slows wrong passwords down: how many each address has lately typed.
"""

import asyncio
import logging
import re
import threading
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import text
from starlette.datastructures import State
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from stocker.i18n import _
from stocker.services import access

logger = logging.getLogger(__name__)

LOGIN_PATH = "/login"
# Open to anyone. These match exactly: "/login/" and "/healthz/x" are not open.
OPEN_PATHS = frozenset({"/healthz", LOGIN_PATH, "/chrome/look.css"})
# The one prefix. Everything under it is the static mount's, which is added before any
# router and serves files and nothing else: a path that climbs out of it
# ("/static/../holdings") is still the mount's to answer, and it answers 404.
OPEN_PREFIXES = ("/static/",)
API_PREFIX = "/api/"

# Where the mark is kept in the ASGI scope, and what it can be.
ACCESS_KEY = "stocker.access"
OPEN, SESSION, TOKEN = "open", "session", "token"
_MARKS = frozenset({OPEN, SESSION, TOKEN})
# What ``how`` answers for a request the gate has not let through.
NOT_JUDGED = ""

# An address longer than this is not carried through signing in: it goes to the first
# page instead. Longer than any page's own, shorter than what a proxy refuses.
_MAX_NEXT = 2000

# After this many wrong passwords from one address within the window, no try from it is
# judged until fewer than that many are so recent.
MAX_TRIES = 5
TRIES_WINDOW = timedelta(minutes=5)

_BEARER = "bearer"
# What a header has for space (RFC 9110's whitespace), and what one token is written
# in: the characters that are seen, with no break of any kind among them.
_SPACE_AND_TAB = " \t"
_HEADER_SPACE = re.compile(r"[ \t]+")
_ONE_TOKEN = re.compile(r"[\x21-\x7e]+")
# Policy violation, and try again later (RFC 6455, section 7.4.1; RFC 6455's registry).
_WS_REFUSED, _WS_STARTING = 1008, 1013


class Tries:
    """The wrong passwords lately typed, by the address they came from. In memory.

    A restart forgets them, and so does the right password from the same address.
    Behind a proxy every caller has the proxy's address, and they are counted together.
    Routes that judge a password run on worker threads, so every reading and writing
    here is under one lock.
    """

    def __init__(self) -> None:
        self._wrong: dict[str, list[datetime]] = {}
        self._lock = threading.Lock()
        # Held by whoever is judging a password, from asking ``allowed`` to telling
        # ``wrong``: tries sent at the same moment are then judged one after another,
        # and the sixth finds the five before it counted.
        self.judging = threading.Lock()

    def allowed(self, address: str, now: datetime) -> bool:
        """Whether a password from ``address`` is judged at ``now``. Counts nothing."""
        with self._lock:
            return len(self._recent(address, now)) < MAX_TRIES

    def wrong(self, address: str, now: datetime) -> None:
        """Count a wrong password from ``address``, typed at ``now``.

        Every other address is looked through on the way, and those whose tries have
        all aged are dropped: what is kept is then never more than the addresses that
        typed a wrong password within the window. It costs far less than the hashing
        that came before it.
        """
        with self._lock:
            for other in list(self._wrong):
                self._recent(other, now)
            self._wrong[address] = [*self._recent(address, now), now]

    def forget(self, address: str) -> None:
        """Count ``address`` from nothing again: it typed the right password."""
        with self._lock:
            self._wrong.pop(address, None)

    def held(self) -> dict[str, int]:
        """How many tries are kept for each address, as they were last looked at."""
        with self._lock:
            return {address: len(stamps) for address, stamps in self._wrong.items()}

    def _recent(self, address: str, now: datetime) -> list[datetime]:
        """The tries of ``address`` newer than the window before ``now``. The older ones
        are dropped, and the address with them when none is left."""
        stamps = [at for at in self._wrong.get(address, ()) if at > now - TRIES_WINDOW]
        if stamps:
            self._wrong[address] = stamps
        else:
            self._wrong.pop(address, None)
        return stamps


def how(request: Request) -> str:
    """How ``request`` came in: ``"open"``, ``"session"`` or ``"token"``.

    ``"open"`` is a request that needed nothing: no password is set, or the path is
    open to anyone. With a password set, a request the gate has not marked is none of
    the three, and ``NOT_JUDGED`` (the empty string) is the answer: whoever asks
    refuses it.
    """
    mark = request.scope.get(ACCESS_KEY)
    if isinstance(mark, str) and mark in _MARKS:
        return mark
    if getattr(request.app.state, "password_set", None) is False:
        return OPEN
    return NOT_JUDGED


def _is_open(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith(OPEN_PREFIXES)


def _bearer(connection: HTTPConnection) -> str | None:
    """The token of ``Authorization: Bearer …``, or None. Never read from the address.

    The header is split once, at its first run of spaces: the scheme, ``bearer`` in any
    case, then one token, with the space around it dropped. Space here is what a header
    has for one, the space and the tab, and nothing else that only looks like one.
    Anything other than the scheme and one token is no token: the scheme alone, the
    scheme run into what follows, two tokens, a token with a break in it.

    None too when the header is sent twice: neither copy is taken, so that nothing can
    be passed on one and used from the other.
    """
    values = connection.headers.getlist("authorization")
    if len(values) != 1:
        return None
    parts = _HEADER_SPACE.split(values[0].strip(_SPACE_AND_TAB), maxsplit=1)
    if len(parts) != 2 or parts[0].lower() != _BEARER:
        return None
    presented = parts[1]
    return presented if _ONE_TOKEN.fullmatch(presented) else None


def _sign_in_address(scope: Scope) -> str:
    """Where a GET without a session is sent: the sign-in page, and what was asked for
    as its ``next``, so that signing in can go back there.

    The sign-in page decides whether ``next`` is somewhere to go (``chrome.local_path``):
    here it is only carried, written so that none of it is read as part of this address.
    """
    raw: bytes | None = scope.get("raw_path")
    wanted = raw.decode("latin-1") if raw else quote(scope["path"])
    query: bytes = scope.get("query_string", b"")
    if query:
        wanted = f"{wanted}?{query.decode('latin-1')}"
    if wanted == "/" or len(wanted) > _MAX_NEXT:
        return LOGIN_PATH
    return f"{LOGIN_PATH}?next={quote(wanted, safe='')}"


def _refusal(scope: Scope, connection: HTTPConnection) -> Response:
    """What a request that may not pass is answered with. Nothing of the request is in it."""
    if scope["path"].startswith(API_PREFIX):
        return JSONResponse(
            {
                "detail": _(
                    "This needs an access token. Send one in the Authorization header, "
                    "after the word Bearer."
                )
            },
            status_code=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    signed_out = _("You are not signed in to Stocker. Sign in, then try again.")
    # Asked before the method: an HTMX GET that was redirected would have the sign-in
    # page swapped into whatever part of the page asked. HTMX follows HX-Redirect on
    # any status.
    if connection.headers.get("hx-request") == "true":
        return PlainTextResponse(signed_out, status_code=401, headers={"HX-Redirect": LOGIN_PATH})
    if scope["method"] == "GET":
        return RedirectResponse(_sign_in_address(scope), status_code=303)
    return PlainTextResponse(signed_out, status_code=401)


class AccessMiddleware:
    """Let a request through, marked with how it came in, or refuse it.

    ``state`` is the application's: ``password_set``, ``session_factory`` and ``clock``
    are put there by the lifespan. Until ``password_set`` is there, nobody is let in.
    """

    def __init__(self, app: ASGIApp, *, state: State) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        # A mark is only ever this gate's own.
        scope.pop(ACCESS_KEY, None)

        password_set: bool | None = getattr(self.state, "password_set", None)
        if password_set is None:
            # Not started, so not yet known whether there is a password: nobody passes.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": _WS_STARTING})
                return
            starting = PlainTextResponse(
                _("Stocker is still starting. Try again in a moment."), status_code=503
            )
            await starting(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        mark = await self._mark(scope["path"], connection) if password_set else OPEN
        if mark is None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": _WS_REFUSED})
                return
            await _refusal(scope, connection)(scope, receive, send)
            return
        scope[ACCESS_KEY] = mark
        await self.app(scope, receive, send)

    async def _mark(self, path: str, connection: HTTPConnection) -> str | None:
        """How a request for ``path`` comes in while a password is set, or None when it
        may not."""
        if _is_open(path):
            if path == LOGIN_PATH:
                # The one open path that wants to know: someone signed in is sent on.
                return await self._known(connection, with_token=False) or OPEN
            return OPEN
        return await self._known(connection, with_token=path.startswith(API_PREFIX))

    async def _known(self, connection: HTTPConnection, *, with_token: bool) -> str | None:
        """``SESSION`` or ``TOKEN`` for a request that shows a good one, else None.

        A request that shows neither is not looked up at all. The looking is done on a
        worker thread: no session is used on the event loop.
        """
        cookie = connection.cookies.get(access.SESSION_COOKIE)
        presented = _bearer(connection) if with_token else None
        if not cookie and presented is None:
            return None
        now: datetime = self.state.clock.now()
        return await asyncio.to_thread(self._look_up, cookie, presented, now)

    def _look_up(self, cookie: str | None, presented: str | None, now: datetime) -> str | None:
        """For a worker thread. Reads in a plain session, which never turns into a write.

        A read that became a write would fail at once whenever another writer had
        committed since it began. So a token's last use, when it is due to be noted,
        is written afterwards, by a second session.
        """
        with self.state.session_factory() as session:
            if cookie and access.session_good(session, cookie, now):
                return SESSION
            if presented is None:
                return None
            token = access.find_token(session, presented, now)
        if token is None:
            return None
        if access.stamp_due(token, now):
            self._stamp(presented, now)
        return TOKEN

    def _stamp(self, presented: str, now: datetime) -> None:
        """Note a token's use, in a transaction that holds the write lock from its start.

        The token is found again by what was presented, not by its row's number. A
        stamp that cannot be written fails no request: the token was good.
        """
        try:
            with self.state.session_factory() as session:
                session.execute(text("BEGIN IMMEDIATE"))
                access.stamp_token(session, presented, now)
                session.commit()
        except Exception as error:
            # Only the class: a database error's text repeats the statement it could
            # not run, and what it was run with.
            logger.warning(
                "The last use of an access token could not be written down (%s)",
                type(error).__name__,
            )
