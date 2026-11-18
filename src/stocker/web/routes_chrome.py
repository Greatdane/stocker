"""What every page loads for itself, beside its own content. For now: its colours."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from stocker.services import user_settings
from stocker.web.look import look_css

router = APIRouter(prefix="/chrome")


@router.get("/look.css")
def look(request: Request) -> Response:
    """The colours chosen in the settings, as a stylesheet linked after the main one."""
    with request.app.state.session_factory() as session:
        css = look_css(user_settings.theme(session), user_settings.up_is_red(session))
    # Asked for again with every page, so a change of setting shows on the next one.
    return Response(css, media_type="text/css", headers={"Cache-Control": "no-cache"})
