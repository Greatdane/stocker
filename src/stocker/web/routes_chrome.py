"""What every page loads for itself, beside its own content: its colours, the markets
row, the banners and the display-currency switch."""

import asyncio
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from stocker.i18n import _
from stocker.providers.health import Health
from stocker.services import user_settings
from stocker.web import chrome
from stocker.web.look import look_css
from stocker.web.pages import data_of, is_htmx, locale_of, render, see_other, writing

router = APIRouter()


@router.get("/chrome/look.css")
def look(request: Request) -> Response:
    """The colours chosen in the settings, as a stylesheet linked after the main one."""
    with request.app.state.session_factory() as session:
        css = look_css(user_settings.theme(session), user_settings.up_is_red(session))
    # Asked for again with every page, so a change of setting shows on the next one.
    return Response(css, media_type="text/css", headers={"Cache-Control": "no-cache"})


# --- the markets row -----------------------------------------------------------------------


def _markets(request: Request) -> list[chrome.Market]:
    """For a worker thread: it reads the database, and a calendar's first reading is slow."""
    data = data_of(request)
    with request.app.state.session_factory() as session:
        mics = chrome.followed_mics(session)
    now = data.clock.now()
    statuses = [data.calendars.status(mic, now) for mic in mics]
    return chrome.markets(statuses, data.exchanges, now, locale=locale_of(request))


@router.get("/chrome/markets")
async def markets(request: Request) -> HTMLResponse:
    """Each followed exchange, open or not, and how long until that changes."""
    return render(request, "_markets.html", markets=await asyncio.to_thread(_markets, request))


# --- the banners ---------------------------------------------------------------------------


def _health_in_use(request: Request) -> dict[str, Health]:
    """The health of each provider that is switched on. Read on the event loop, which is
    where the board is written."""
    data = data_of(request)
    return {
        provider_id: health
        for provider_id, health in data.health.snapshot().items()
        if data.router.provider(provider_id) is not None
    }


def _banners(request: Request, health: dict[str, Health]) -> HTMLResponse:
    names = data_of(request).router.display_name
    with request.app.state.session_factory() as session:
        said = chrome.banners(session, health, names, locale=locale_of(request))
    return render(request, "_banners.html", banners=said)


@router.get("/chrome/banners")
async def banners(request: Request) -> HTMLResponse:
    """A source that is not answering, and any split applied since the owner last looked."""
    return await asyncio.to_thread(_banners, request, _health_in_use(request))


def _splits_seen(request: Request, health: dict[str, Health]) -> Response:
    with writing(request) as session:
        chrome.mark_splits_seen(session, request.app.state.clock.now())
    if is_htmx(request):
        return _banners(request, health)
    return see_other(chrome.HOME)


@router.post("/banners/splits/seen")
async def splits_seen(request: Request) -> Response:
    """ "Got it": the split notices leave the banner. They stay under the bell, read."""
    return await asyncio.to_thread(_splits_seen, request, _health_in_use(request))


# --- the display currency ------------------------------------------------------------------


def _switch(
    request: Request,
    next_path: str,
    status_code: int = 200,
    error: str | None = None,
    typed: str = "",
) -> HTMLResponse:
    with request.app.state.session_factory() as session:
        current, others = chrome.currency_options(session)
    return render(
        request,
        "_currency_switch.html",
        status_code=status_code,
        current=current,
        others=others,
        next=next_path,
        error=error,
        typed=typed,
    )


def _page_asked_from(request: Request) -> str:
    """The path, and what was asked of it, of the page HTMX says it is loading this into."""
    try:
        parts = urlsplit(request.headers.get("HX-Current-URL", ""))
    except ValueError:
        return chrome.HOME
    return chrome.local_path(f"{parts.path}?{parts.query}" if parts.query else parts.path)


@router.get("/chrome/currency")
def currency(request: Request) -> HTMLResponse:
    """The switch, which comes back to the page it was loaded into."""
    return _switch(request, _page_asked_from(request))


@router.post("/display-currency")
def set_display_currency(
    request: Request,
    currency: Annotated[str, Form()] = "",
    other: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",
) -> Response:
    """Show every total in another currency from now on, and go back to the page."""
    # The list's last entry has no code: it stands for the one typed beside it.
    code = currency or other.strip()
    next_path = chrome.local_path(next)
    try:
        with writing(request) as session:
            user_settings.set_display_currency(session, code)
    except ValueError:
        if code:
            error = _(
                "{code} is not a currency figures can be shown in. Write a code like GBP or JPY."
            ).format(code=code)
        else:
            error = _("Write a currency code like GBP or JPY.")
        return _switch(request, next_path, status_code=422, error=error, typed=code)
    if is_htmx(request):
        # Every figure on the page changes, so the whole page is asked for again. A
        # redirect would be followed by HTMX and the page put where the switch is.
        return Response(status_code=204, headers={"HX-Redirect": next_path})
    return see_other(next_path)
