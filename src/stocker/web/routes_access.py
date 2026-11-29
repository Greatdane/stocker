"""Signing in and out, for a stocker that has a password.

The gate (``stocker.web.access``) decides who may pass; these pages are how a browser
comes to be someone who may. With no password set there is nothing to sign in to, and
each of them sends the browser on.

The password typed is judged and then let go of: it is never logged, never sent back,
and never kept. Wrong ones are slowed down by the address they come from.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Annotated, Literal, TypedDict
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from stocker.i18n import _
from stocker.services import access
from stocker.web import chrome
from stocker.web.access import LOGIN_PATH, SESSION, how
from stocker.web.pages import render, see_other, writing

logger = logging.getLogger(__name__)

router = APIRouter()

LOGOUT_PATH = "/logout"
# Nothing longer is hashed: hashing takes time and memory by the length of what it is
# given. Longer than any password, and one this long or shorter is judged as it is.
MAX_TYPED = 1024
# How a browser sends the form, and the most of it that is read: room for the longest
# password and the longest address, each letter written as nine.
_FORM = "application/x-www-form-urlencoded"
_MAX_FORM = 32 * 1024
_MAX_FIELDS = 8
_SECONDS_IN_A_DAY = 86_400
# Never kept by a browser or anything between: the answer depends on who asks.
_NOT_KEPT = {"Cache-Control": "no-store"}


@dataclass(frozen=True)
class Typed:
    """What the sign-in form sent: the password, and where to go afterwards."""

    # Never printed: not in a log line, nor in what a failed test says.
    password: str = field(default="", repr=False)
    next: str = ""


class _Cookie(TypedDict):
    path: str
    httponly: bool
    samesite: Literal["lax"]
    secure: bool


async def _typed(request: Request) -> Typed:
    """Read the form here, and take from it only text that was sent once.

    FastAPI is not asked to read the fields: a field it cannot read as text (a file sent
    under the field's name) it refuses itself, with an answer that repeats what was
    sent. And this is the one place anyone at all may send something to: only a form
    as a browser sends this one is read, and no more of it than a password and an
    address come to. Whatever else arrives is read as nothing, and nothing is not the
    password.
    """
    kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if kind != _FORM:
        return Typed()
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_FORM:
            return Typed()
    try:
        fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=_MAX_FIELDS)
    except ValueError:
        # Not text, or more fields than this form has.
        return Typed()
    return Typed(password=_once(fields.get("password", ())), next=_once(fields.get("next", ())))


def _once(values: Sequence[str]) -> str:
    """The one value, when there is one. Neither of two is picked."""
    return values[0] if len(values) == 1 else ""


def _after(wanted: str | None) -> str:
    """Where signing in goes: ``wanted`` when it is a page of this site, else the first.

    Never the sign-in page itself, nor signing out, which is not a page.
    """
    path = chrome.local_path(wanted)
    if urlsplit(path).path in (LOGIN_PATH, LOGOUT_PATH):
        return chrome.HOME
    return path


def _page(request: Request, after: str, status_code: int = 200, error: str = "") -> Response:
    """The sign-in page. Nothing that was typed is in it."""
    response = render(request, "login.html", status_code=status_code, next=after, error=error)
    response.headers.update(_NOT_KEPT)
    return response


def _address(request: Request) -> str:
    """Where the request came from, as this application sees it."""
    return request.client.host if request.client else ""


def _secure(request: Request) -> bool:
    """Whether the cookie is only ever to be sent over https.

    When the request itself came over https; or when the public address is https and
    this request was made to that address's host, which is how one arrives through a
    proxy that ends TLS. Never for another host: a browser on the home network's plain
    address would drop the cookie, and be asked to sign in for ever.
    """
    if request.url.scheme == "https":
        return True
    public = urlsplit(request.app.state.settings.public_url or "")
    if public.scheme != "https" or not public.hostname:
        return False
    try:
        asked = urlsplit(f"//{request.headers.get('host', '')}").hostname
    except ValueError:
        return False
    return asked == public.hostname


def _cookie(request: Request) -> _Cookie:
    """What the cookie is set with, and cleared with: a browser clears only the same one."""
    return {"path": "/", "httponly": True, "samesite": "lax", "secure": _secure(request)}


def _right(request: Request, typed: str) -> bool | None:
    """Whether ``typed`` is the password, or None when this address must wait.

    One try is judged at a time, so that the count is right for the next. The hashing
    is done in a session that only reads: no other writer waits for it.
    """
    tries = request.app.state.tries
    address = _address(request)
    with tries.judging:
        now = request.app.state.clock.now()
        if not tries.allowed(address, now):
            return None
        right = False
        if 0 < len(typed) <= MAX_TYPED:
            with request.app.state.session_factory() as session:
                right = access.password_is(session, typed)
        if right:
            tries.forget(address)
        else:
            tries.wrong(address, now)
    return right


@router.get(LOGIN_PATH)
def login_page(request: Request, next: str = "") -> Response:
    """The one field. Someone signed in already, or a stocker with no password, goes on."""
    after = _after(next)
    if not request.app.state.password_set or how(request) == SESSION:
        return see_other(after)
    return _page(request, after)


@router.post(LOGIN_PATH)
def login(request: Request, typed: Annotated[Typed, Depends(_typed)]) -> Response:
    """Judge the password typed, and sign the browser in when it is the one."""
    after = _after(typed.next)
    if not request.app.state.password_set:
        return see_other(after)
    right = _right(request, typed.password)
    if right is None:
        return _page(
            request,
            after,
            status_code=429,
            error=_("Too many wrong passwords. Wait a few minutes, then try again."),
        )
    if not right:
        # Where from, and nothing of what was typed.
        logger.warning("A wrong password was typed at sign-in, from %s", _address(request))
        return _page(request, after, status_code=401, error=_("That is not the password."))
    days: int = request.app.state.settings.session_days
    with writing(request) as session:
        value = access.start_session(session, request.app.state.clock.now(), days)
    response = see_other(after)
    response.set_cookie(
        access.SESSION_COOKIE, value, max_age=days * _SECONDS_IN_A_DAY, **_cookie(request)
    )
    response.headers.update(_NOT_KEPT)
    return response


@router.post(LOGOUT_PATH)
def logout(request: Request) -> Response:
    """Sign this browser out, for good: its cookie's value opens nothing afterwards.

    With a password set, only someone signed in gets here: the gate refuses the rest.
    """
    value = request.cookies.get(access.SESSION_COOKIE)
    if value:
        with writing(request) as session:
            access.end_session(session, value)
    response = see_other(LOGIN_PATH if request.app.state.password_set else chrome.HOME)
    response.delete_cookie(access.SESSION_COOKIE, **_cookie(request))
    response.headers.update(_NOT_KEPT)
    return response
