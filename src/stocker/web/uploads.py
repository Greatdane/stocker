"""Taking a file a person sends, and refusing one that is too large before it is read.

A route that takes a file declares no ``File()`` and no ``Form()`` parameter: FastAPI
would read the whole body, and spool the file to disk, before the route ran, and there
would be nothing left to refuse. It takes the ``Request`` and calls ``read_upload``,
which looks at the declared length first.

The declared length is what a browser says, and is not trusted further than that: the
body is counted as it comes, and the request is cut off at the most it may hold.
"""

from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import Message

# The most a file may hold (decision 15): a CSV of trades, and a JSON export.
MAX_CSV_BYTES = 2_097_152
MAX_JSON_BYTES = 20_971_520
# What the form around a file may take beside it: its boundaries, its headers and the
# few short fields that come with the file.
FORM_ROOM = 65_536
# One file in a request, and a handful of fields.
MAX_FILES = 1
MAX_FIELDS = 8

_LENGTH_REQUIRED = 411
_TOO_LARGE = 413


def _declared_length(request: Request) -> int:
    """How long the request says its body is, or the 411 for one that does not say.

    A body sent in pieces has no length, whatever else its headers say: a server that
    is given both takes the pieces, and the length would then be a number about
    nothing.
    """
    declared = request.headers.get("content-length", "")
    in_pieces = "transfer-encoding" in request.headers
    # Plain digits only: ``int`` would take a sign, spaces and digits of other scripts.
    if in_pieces or not (declared.isascii() and declared.isdigit()):
        raise HTTPException(status_code=_LENGTH_REQUIRED)
    return int(declared)


def _counted(request: Request, most: int) -> Request:
    """``request``, read through a count: a body that goes over ``most`` bytes is cut
    off with a 413, however long it said it was."""
    taken = 0

    async def receive() -> Message:
        nonlocal taken
        message = await request.receive()
        if message["type"] == "http.request":
            taken += len(message.get("body", b""))
            if taken > most:
                raise HTTPException(status_code=_TOO_LARGE)
        return message

    return Request(request.scope, receive)


async def read_upload(request: Request, *, field: str, limit: int) -> tuple[bytes, FormData]:
    """The bytes of the file sent as ``field``, at most ``limit`` of them, and the form
    it came in, for the other fields of it.

    Refused before anything is read: a request that does not say how long it is
    (411), and one that says it is longer than ``limit`` and ``FORM_ROOM`` (413).
    Refused while it is read: a body that turns out longer than that, and a file of
    more than ``limit`` bytes (413); more than one file, more than ``MAX_FIELDS``
    fields, or a form that cannot be read (400, from Starlette).

    No file at all gives no bytes: the field is missing, was sent as text, or nothing
    was chosen. The route says so in its own sentence. The form is closed when this
    returns: its text fields can still be read, its file cannot.
    """
    most = limit + FORM_ROOM
    if _declared_length(request) > most:
        raise HTTPException(status_code=_TOO_LARGE)
    form = await _counted(request, most).form(max_files=MAX_FILES, max_fields=MAX_FIELDS)
    try:
        sent = form.get(field)
        if not isinstance(sent, UploadFile):
            return b"", form
        # One byte more than may be taken, to tell a file of the limit from a longer one.
        taken = await sent.read(limit + 1)
    finally:
        await form.close()
    if len(taken) > limit:
        raise HTTPException(status_code=_TOO_LARGE)
    return taken, form
