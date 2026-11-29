"""The first steps of a new stocker: four short pages at ``/setup``.

They are offered from the first page alone, and only while nothing is stored that a
person made or set (``user_settings.setup_wanted``). The page can be opened at any
time, and every step can be skipped: asking for the next step stores nothing.

A step stores through what Settings stores through, and only its own part: the
currency, the time zone, then the theme and a first portfolio. The last step stores
nothing itself: it shows the Settings page's own list of places to send alerts and
its own row for each source that needs a key, and their forms are answered by the
routes they are answered by there. No step makes an alert.

A step that is refused is 422, says why beside its field, and stores none of itself.
Finishing, or skipping the rest, marks the steps done and goes to the first page.
"""

from datetime import datetime
from typing import Annotated, Any, get_args

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from stocker.domain.lots import CostMethod
from stocker.i18n import _
from stocker.services import portfolios, user_settings
from stocker.services.portfolios import PortfolioError
from stocker.web import chrome, routes_notifications, routes_settings, settings_view
from stocker.web.pages import render, see_other, writing
from stocker.web.routes_dashboard import SETUP_PATH

router = APIRouter()

HOME = "/"
STEPS = 4

_Typed = Annotated[str, Form()]


def step_path(step: int) -> str:
    """Where one step is."""
    return SETUP_PATH if step == 1 else f"{SETUP_PATH}?step={step}"


def _step(typed: str) -> int:
    """The step asked for, as it is written: 1 to 4. A 404 for anything else."""
    if typed not in {str(step) for step in range(1, STEPS + 1)}:
        raise HTTPException(status_code=404)
    return int(typed)


def _read(request: Request, step: int, given: dict[str, Any]) -> dict[str, Any]:
    """What one step's form shows: ``given``, as it was typed, and the rest as stored.

    It reads the database: for a plain ``def`` route.
    """
    state = request.app.state
    context: dict[str, Any] = {"errors": {}, **given}
    with state.session_factory() as session:
        if step == 1:
            stored = user_settings.display_currency(session)
            common = stored in chrome.COMMON_CURRENCIES
            context.setdefault("display", stored if common else "")
            context.setdefault("other", "" if common else stored)
            context["currencies"] = chrome.COMMON_CURRENCIES
        elif step == 2:
            look = settings_view.look(session)
            # The field is filled with what the browser reports only while no zone
            # was chosen: one that was set, or just typed, is not written over.
            context["detect"] = (
                "time_zone" not in context and look.time_zone == user_settings.DEFAULT_TIME_ZONE
            )
            context.setdefault("time_zone", look.time_zone)
            context["zones"] = look.zones
        elif step == 3:
            context.setdefault("theme", user_settings.theme(session))
            # A first portfolio is offered while there is none.
            first = not portfolios.list_portfolios(session)
            context.setdefault("name", _("My portfolio") if first else "")
            context.setdefault("cost_method", "fifo")
        else:
            data = state.data
            health = data.health.snapshot()
            now = state.clock.now()
            context["lines"] = [
                settings_view.source_line(session, data, spec, health, now)
                for spec in data.registry.all()
                if spec.requires_api_key
            ]
    if step == STEPS:
        context["notifiers"] = routes_notifications.load_rows(state.session_factory, state.settings)
        context["form"] = routes_notifications.NotifierForm()
    return context


def _page(request: Request, step: int, status_code: int = 200, **given: Any) -> HTMLResponse:
    """One step's page. For a plain ``def`` route."""
    return render(
        request,
        "setup.html",
        status_code,
        step=step,
        steps=STEPS,
        next_path=step_path(step + 1) if step < STEPS else None,
        **_read(request, step, given),
    )


@router.get(SETUP_PATH)
def setup(request: Request, step: str = "1") -> HTMLResponse:
    """One of the four steps. Asking for it stores nothing."""
    return _page(request, _step(step))


# Before the route that takes a step's number: "skip" is not one.
@router.post(SETUP_PATH + "/skip")
def skip_the_rest(request: Request) -> Response:
    """Skip every step that is left: they are not offered again."""
    with writing(request) as session:
        user_settings.set_setup_done(session)
    return see_other(HOME)


@router.post(SETUP_PATH + "/{step}")
def save_step(
    request: Request,
    step: str,
    display: _Typed = "",
    other: _Typed = "",
    time_zone: _Typed = "",
    theme: _Typed = "",
    name: _Typed = "",
    cost_method: _Typed = "",
) -> Response:
    """Store what one step asks for, and go on to the next; after the last, home.

    Only the step's own fields are read. What is refused is said beside its field,
    422, on the same step, and nothing of the step is stored.
    """
    number = _step(step)
    if number == 1:
        return _save_currency(request, display, other.strip())
    if number == 2:
        return _save_time_zone(request, time_zone.strip())
    if number == 3:
        return _save_look_and_portfolio(request, theme, name.strip(), cost_method)
    with writing(request) as session:
        user_settings.set_setup_done(session)
    return see_other(HOME)


def _save_currency(request: Request, display: str, other: str) -> Response:
    """Step 1. A code that was typed is the one meant, whichever of the four is chosen."""
    code = other or display
    refusal = routes_settings.currency_refusal(code)
    if refusal is not None:
        chosen = display if display in chrome.COMMON_CURRENCIES else ""
        errors = {"other" if other else "display": refusal}
        return _page(request, 1, 422, display=chosen, other=other, errors=errors)
    with writing(request) as session:
        user_settings.set_display_currency(session, code)
    return see_other(step_path(2))


def _save_time_zone(request: Request, zone: str) -> Response:
    """Step 2."""
    refusal = routes_settings.time_zone_refusal(zone)
    if refusal is not None:
        return _page(request, 2, 422, time_zone=zone, errors={"time_zone": refusal})
    with writing(request) as session:
        user_settings.set_time_zone(session, zone)
    return see_other(step_path(3))


def _save_look_and_portfolio(request: Request, theme: str, name: str, cost_method: str) -> Response:
    """Step 3: the theme, and a first portfolio if it was given a name.

    Both or neither: a portfolio that is refused leaves the theme as it was.
    """
    chosen = routes_settings.known_theme(theme)
    # A form that sends no way of working out cost gets the one a portfolio starts with.
    method = cost_method or "fifo"
    errors: dict[str, str] = {}
    if chosen is None:
        errors["theme"] = routes_settings.theme_refusal()
    if name:
        try:
            portfolios.known_method(method)
        except PortfolioError as error:
            errors["cost_method"] = error.message
    if chosen is not None and not errors:
        try:
            with writing(request) as session:
                user_settings.set_theme(session, chosen)
                if name:
                    portfolios.create_portfolio(
                        session, name, portfolios.known_method(method), now=_now(request)
                    )
        except PortfolioError as error:
            # Leaving ``writing`` this way stored nothing: not the theme either.
            errors["name"] = error.message
        else:
            return see_other(step_path(4))
    typed: dict[str, Any] = {"name": name, "errors": errors}
    if chosen is not None:
        typed["theme"] = chosen
    if method in get_args(CostMethod):
        typed["cost_method"] = method
    return _page(request, 3, 422, **typed)


def _now(request: Request) -> datetime:
    now: datetime = request.app.state.clock.now()
    return now
