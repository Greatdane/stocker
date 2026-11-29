"""The Settings page: one page of sections, each its own small form.

A section is on the page once ``TEMPLATES`` names the template that fills it, and
``_read`` reads what that template prints. The forms here are the two that are plain
settings; the other sections' forms are answered by their own routes.
"""

from dataclasses import replace
from typing import Annotated, Any, get_args

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from stocker.domain.minor_units import major_currency_or_none
from stocker.i18n import _
from stocker.services import user_settings
from stocker.services.user_settings import DashboardSection, Theme
from stocker.web import chrome, routes_dashboard, routes_notifications, settings_view
from stocker.web.pages import is_htmx, render, see_other, writing
from stocker.web.settings_view import Look, Shows

router = APIRouter()

SETTINGS_PATH = "/settings"

# The template that fills each section that is on the page, by the section's id. A
# section of ``settings_view.SECTIONS`` that is not here is not on the page yet: the
# task that builds it adds its template here, and what the template prints to ``_read``.
TEMPLATES: dict[str, str] = {
    "look": "_settings_look.html",
    "shows": "_settings_shows.html",
    "notifications": "_settings_notifications.html",
    "access": "_settings_access.html",
    "install": "_settings_install.html",
}

_Typed = Annotated[str, Form()]
_Ticked = Annotated[list[str] | None, Form()]


def section_path(section_id: str) -> str:
    """Where one section of the page is."""
    return f"{SETTINGS_PATH}#{section_id}"


def sections_shown() -> list[dict[str, str]]:
    """The sections that are on the page, in its order, each with its template."""
    return [
        {"id": part.id, "title": _(part.title), "template": TEMPLATES[part.id]}
        for part in settings_view.SECTIONS
        if part.id in TEMPLATES
    ]


def _read(request: Request, given: dict[str, Any]) -> dict[str, Any]:
    """What the page's templates print: ``given``, and the rest read now.

    It reads the database: for a plain ``def`` route, or a worker thread.
    """
    state = request.app.state
    context: dict[str, Any] = {"look_errors": {}, "saved": None, **given}
    if "look" not in context or "shows" not in context:
        with state.session_factory() as session:
            if "look" not in context:
                context["look"] = settings_view.look(session)
            if "shows" not in context:
                context["shows"] = settings_view.shows(session, state.exchanges)
    if "notifiers" not in context:
        context["notifiers"] = routes_notifications.load_rows(state.session_factory, state.settings)
    context.setdefault("form", routes_notifications.NotifierForm())
    if "access" not in context:
        with state.session_factory() as session:
            context["access"] = settings_view.access(
                session, state.password_set, state.settings.locale
            )
    context.setdefault("token_form", settings_view.TokenForm())
    # A token just made is in the answer to the request that made it, and in no other.
    context.setdefault("made", None)
    context.setdefault("install", settings_view.install(state.settings, state.password_set))
    context.setdefault(
        "dashboard_sections", {one.name: one.label for one in routes_dashboard.section_choices()}
    )
    return context


def settings_page(request: Request, status_code: int = 200, **parts: Any) -> HTMLResponse:
    """The whole page. A part given replaces what its section would read: ``look``
    and ``look_errors``, ``shows``, ``notifiers`` and ``form``, ``access``, ``token_form``
    and ``made``, ``install``.

    It reads the database: for a plain ``def`` route, or a worker thread.
    """
    context = _read(request, parts)
    return render(request, "settings.html", status_code, sections=sections_shown(), **context)


@router.get(SETTINGS_PATH)
def settings(request: Request) -> HTMLResponse:
    return settings_page(request)


# --- look and times --------------------------------------------------------------------------


def _look_part(
    request: Request,
    status_code: int = 200,
    *,
    look: Look | None = None,
    errors: dict[str, str] | None = None,
    saved: bool = False,
) -> HTMLResponse:
    """The section's own part, for HTMX: as stored, or as it was typed and refused."""
    if look is None:
        with request.app.state.session_factory() as session:
            look = settings_view.look(session)
    return render(
        request,
        TEMPLATES["look"],
        status_code,
        look=look,
        look_errors=errors or {},
        saved="look" if saved else None,
    )


@router.post("/settings/look")
def save_look(
    request: Request,
    theme: _Typed = "",
    up_is_red: _Typed = "",
    time_zone: _Typed = "",
    display: _Typed = "",
) -> Response:
    """Store the theme, the colours, the time zone and the currency totals are shown in.

    All four or none: what is refused is said beside its field, 422, with the rest as
    it was typed. A change of theme, colours or currency changes the whole page, so
    HTMX is told to load it again; otherwise the answer is this section, saying so.
    """
    zone = time_zone.strip()
    red = up_is_red == "1"
    chosen: Theme | None = next((known for known in get_args(Theme) if known == theme), None)
    errors: dict[str, str] = {}
    if chosen is None:
        errors["theme"] = _("Choose light, dark, or as this device has it.")
    if not user_settings.is_time_zone(zone):
        errors["time_zone"] = _("Enter a time zone this stocker knows, like Europe/London.")
    if not display:
        errors["display"] = _("Choose the currency totals are shown in.")
    elif major_currency_or_none(display) is None:
        errors["display"] = _("{code} is not a currency totals can be shown in.").format(
            code=display
        )
    if chosen is None or errors:
        with request.app.state.session_factory() as session:
            stored = settings_view.look(session)
        # What was typed, where it can be shown as typed; a choice that is none
        # of those on offer stays as it is stored.
        typed = replace(
            stored,
            theme=chosen or stored.theme,
            up_is_red=red,
            time_zone=zone,
            display=stored.display if "display" in errors else display,
        )
        if is_htmx(request):
            return _look_part(request, 422, look=typed, errors=errors)
        return settings_page(request, 422, look=typed, look_errors=errors)

    with writing(request) as session:
        before = (
            user_settings.theme(session),
            user_settings.up_is_red(session),
            user_settings.display_currency(session),
        )
        user_settings.set_theme(session, chosen)
        user_settings.set_up_is_red(session, red)
        user_settings.set_time_zone(session, zone)
        user_settings.set_display_currency(session, display)
    if not is_htmx(request):
        return see_other(section_path("look"))
    if before != (chosen, red, display):
        # Every colour, or every total, on the page changes. Going to an address that
        # differs only after its # loads nothing, so the page is told to load again too.
        return Response(
            status_code=204, headers={"HX-Redirect": section_path("look"), "HX-Refresh": "true"}
        )
    return _look_part(request, saved=True)


# --- what the pages show ---------------------------------------------------------------------


def _shows_part(request: Request, *, saved: bool = False) -> HTMLResponse:
    """The section's own part, for HTMX, as stored."""
    state = request.app.state
    with state.session_factory() as session:
        shows: Shows = settings_view.shows(session, state.exchanges)
    return render(
        request,
        TEMPLATES["shows"],
        shows=shows,
        dashboard_sections={one.name: one.label for one in routes_dashboard.section_choices()},
        saved="shows" if saved else None,
    )


@router.post("/settings/shows")
def save_shows(
    request: Request,
    count_dividends: _Typed = "",
    sold_line: _Typed = "",
    paid_gain: _Typed = "",
    section: _Ticked = None,
    exchange: _Ticked = None,
    listed: _Ticked = None,
) -> Response:
    """Store what the pages show. A form sends nothing for a box that is not ticked,
    so a box that was not sent is off.

    ``listed`` is every exchange the form had a box for, and only those are judged:
    one followed since the form was read is not hidden by a box it never had. An
    exchange that is followed no longer is dropped from what is stored as hidden.
    """
    ticked_sections = set(section or ())
    asked = {mic.upper() for mic in listed or ()}
    shown = {mic.upper() for mic in exchange or ()}
    with writing(request) as session:
        user_settings.set_count_dividends_in_gains(session, count_dividends == "1")
        user_settings.set_hide_sold_line(session, sold_line != "1")
        user_settings.set_show_paid_gain(session, paid_gain == "1")
        for name in get_args(DashboardSection):
            user_settings.set_section_shown(session, name, name in ticked_sections)
        hidden = user_settings.hidden_exchanges(session)
        user_settings.set_hidden_exchanges(
            session,
            [
                mic
                for mic in chrome.exchanges_followed(session)
                if (mic not in shown if mic in asked else mic in hidden)
            ],
        )
    if not is_htmx(request):
        return see_other(section_path("shows"))
    return _shows_part(request, saved=True)
