"""The Settings page: one page of sections, each its own small form.

A section is on the page once ``TEMPLATES`` names the template that fills it, and
``_read`` reads what that template prints. The forms here are the two that are plain
settings; the other sections' forms are answered by their own routes.
"""

from dataclasses import replace
from decimal import Decimal
from typing import Annotated, Any, get_args

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from stocker.db.models import AfterFire
from stocker.domain.minor_units import major_currency_or_none
from stocker.i18n import _
from stocker.services import alerts, export, user_settings
from stocker.services.user_settings import AlertDefaults, DashboardSection, Theme
from stocker.web import (
    alert_form,
    chrome,
    routes_dashboard,
    routes_notifications,
    settings_view,
)
from stocker.web.pages import is_htmx, locale_of, render, see_other, writing
from stocker.web.settings_view import Look, NewAlerts, Shows

router = APIRouter()

SETTINGS_PATH = "/settings"

# The template that fills each section that is on the page, by the section's id. A
# section of ``settings_view.SECTIONS`` that is not here is not on the page yet: the
# task that builds it adds its template here, and what the template prints to ``_read``.
TEMPLATES: dict[str, str] = {
    "look": "_settings_look.html",
    "shows": "_settings_shows.html",
    "alerts": "_settings_alerts.html",
    "notifications": "_settings_notifications.html",
    "sources": "_settings_sources.html",
    "access": "_settings_access.html",
    "data": "_settings_data.html",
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
    context: dict[str, Any] = {"look_errors": {}, "new_alerts_errors": {}, "saved": None, **given}
    if "look" not in context or "shows" not in context or "new_alerts" not in context:
        with state.session_factory() as session:
            if "look" not in context:
                context["look"] = settings_view.look(session)
            if "shows" not in context:
                context["shows"] = settings_view.shows(session, state.exchanges)
            if "new_alerts" not in context:
                context["new_alerts"] = settings_view.new_alerts(session, locale_of(request))
    if "notifiers" not in context:
        context["notifiers"] = routes_notifications.load_rows(state.session_factory, state.settings)
    context.setdefault("form", routes_notifications.NotifierForm())
    if "access" not in context:
        with state.session_factory() as session:
            context["access"] = settings_view.access(
                session, state.password_set, state.settings.locale
            )
    if "sources" not in context:
        with state.session_factory() as session:
            context["sources"] = settings_view.sources(
                session, state.data, state.data.health.snapshot(), state.clock.now()
            )
    # What a source's row says about the change just asked of it, by the source's id.
    context.setdefault("source_notes", {})
    context.setdefault("token_form", settings_view.TokenForm())
    # A token just made is in the answer to the request that made it, and in no other.
    context.setdefault("made", None)
    # Why the backup just asked for could not be made, when it could not.
    context.setdefault("data_error", None)
    # What is said of the file just sent: what came in, or why nothing did.
    context.setdefault("imported", [])
    context.setdefault("import_refused", [])
    if "left_out" not in context:
        with state.session_factory() as session:
            context["left_out"] = settings_view.left_out_of_an_export(
                export.unreadable(session, state.settings), locale_of(request)
            )
    context.setdefault("install", settings_view.install(state.settings, state.password_set))
    context.setdefault(
        "dashboard_sections", {one.name: one.label for one in routes_dashboard.section_choices()}
    )
    return context


def settings_page(request: Request, status_code: int = 200, **parts: Any) -> HTMLResponse:
    """The whole page. A part given replaces what its section would read: ``look``
    and ``look_errors``, ``shows``, ``new_alerts`` and ``new_alerts_errors``, ``notifiers``
    and ``form``, ``sources`` and ``source_notes``, ``access``, ``token_form``
    and ``made``, ``data_error``, ``left_out``, ``imported`` and ``import_refused``,
    ``install``.

    It reads the database: for a plain ``def`` route, or a worker thread.
    """
    context = _read(request, parts)
    return render(request, "settings.html", status_code, sections=sections_shown(), **context)


@router.get(SETTINGS_PATH)
def settings(request: Request) -> HTMLResponse:
    return settings_page(request)


# --- look and times --------------------------------------------------------------------------


def known_theme(typed: str) -> Theme | None:
    """What was sent as one of the three themes, or None when it is none of them."""
    return next((known for known in get_args(Theme) if known == typed), None)


def theme_refusal() -> str:
    """What is said of a theme that is none of the three."""
    return _("Choose light, dark, or as this device has it.")


def time_zone_refusal(zone: str) -> str | None:
    """Why ``zone`` cannot be the time zone times are shown in, or None when it can."""
    if user_settings.is_time_zone(zone):
        return None
    return _("Enter a time zone this stocker knows, like Europe/London.")


def currency_refusal(code: str) -> str | None:
    """Why totals cannot be shown in ``code``, or None when they can. It is never
    made a currency by changing its capitals: GBp is pence, and no total is in pence."""
    if not code:
        return _("Choose the currency totals are shown in.")
    if major_currency_or_none(code) is None:
        return _("{code} is not a currency totals can be shown in.").format(code=code)
    return None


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
    chosen = known_theme(theme)
    errors: dict[str, str] = {}
    if chosen is None:
        errors["theme"] = theme_refusal()
    for name, refusal in (
        ("time_zone", time_zone_refusal(zone)),
        ("display", currency_refusal(display)),
    ):
        if refusal is not None:
            errors[name] = refusal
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


# --- new alerts ------------------------------------------------------------------------------

# The fields of the form, by the field of an alert the writer's refusal names.
_ALERT_FIELDS = {"rearm_margin_pct": "margin", "cooldown_minutes": "cooldown"}


def _new_alerts_part(
    request: Request,
    status_code: int = 200,
    *,
    new_alerts: NewAlerts | None = None,
    errors: dict[str, str] | None = None,
    saved: bool = False,
) -> HTMLResponse:
    """The section's own part, for HTMX: as stored, or as it was typed and refused."""
    if new_alerts is None:
        with request.app.state.session_factory() as session:
            new_alerts = settings_view.new_alerts(session, locale_of(request))
    return render(
        request,
        TEMPLATES["alerts"],
        status_code,
        new_alerts=new_alerts,
        new_alerts_errors=errors or {},
        saved="alerts" if saved else None,
    )


@router.post("/settings/alerts")
def save_new_alerts(
    request: Request,
    after_fire: _Typed = "",
    margin: _Typed = "",
    cooldown: _Typed = "",
) -> Response:
    """Store what a new alert starts with: what happens after it fires, how far back
    the price has to move, and the least time between two firings.

    All three or none: what is refused is said beside its field, 422, with the rest
    as it was typed. A number left empty stays as it is stored, as the command leaves
    what it is not given. The numbers are read as the form for an alert reads them,
    and judged by the rule an alert is stored under. No alert is read or written.
    """
    locale = locale_of(request)
    with request.app.state.session_factory() as session:
        stored = user_settings.alert_defaults(session)
    chosen: AfterFire | None = next(
        (known for known in get_args(AfterFire) if known == after_fire), None
    )
    margin_pct, minutes, errors = alert_form.read_again(margin, cooldown, stored, locale=locale)
    if chosen is None:
        errors["after_fire"] = _("Choose Spent once or Keep alerting.")
    if "margin" not in errors:
        try:
            alerts.check_firing_again(margin_pct, 0)
        except alerts.AlertError as error:
            errors[_ALERT_FIELDS[error.field]] = error.message
    if minutes is not None:
        try:
            alerts.check_firing_again(Decimal(0), minutes)
        except alerts.AlertError as error:
            errors[_ALERT_FIELDS[error.field]] = error.message
    if chosen is None or minutes is None or errors:
        as_stored = settings_view.new_alerts_of(stored, locale)
        # What was typed, where it can be shown as typed; a choice that is neither of
        # those on offer, and a number left empty, stay as they are stored.
        typed = replace(
            as_stored,
            after_fire=chosen or stored.after_fire,
            margin=margin.strip() or as_stored.margin,
            cooldown=cooldown.strip() or as_stored.cooldown,
        )
        if is_htmx(request):
            return _new_alerts_part(request, 422, new_alerts=typed, errors=errors)
        return settings_page(request, 422, new_alerts=typed, new_alerts_errors=errors)

    with writing(request) as session:
        user_settings.set_alert_defaults(session, AlertDefaults(chosen, margin_pct, minutes))
    if not is_htmx(request):
        return see_other(section_path("alerts"))
    return _new_alerts_part(request, saved=True)
