"""What every page route needs: rendering a template, and telling HTMX from a plain request."""

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

STATIC_DIR = Path(__file__).parent / "static"


def is_htmx(request: Request) -> bool:
    """Whether HTMX sent the request, and so wants a part of a page, not a whole one."""
    return request.headers.get("HX-Request") == "true"


def render(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    html = request.app.state.jinja.get_template(template).render(**context)
    return HTMLResponse(html, status_code=status_code)


def see_other(path: str) -> RedirectResponse:
    """Send the browser to ``path`` with a GET, after a form was handled."""
    return RedirectResponse(path, status_code=303)
