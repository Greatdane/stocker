"""The Your data section of Settings: a backup of the database, downloaded, and what
a person made taken out as a JSON file or, the trades alone, as CSV.

A backup is asked for with a POST, so that no link can start one and whether the
secrets are in it is in no address. It is made in the data folder under a random
name, sent, and removed once sent. Restoring one is a command, never a page: the
database cannot be swapped under a stocker that is running.

An export is asked for with a POST for the same two reasons. It is small, is written
in memory and is never a file on this machine. The CSV of trades holds no secret and
is a link.

An export is brought in by sending the file. Its size is judged before it is read,
it is read into a checked plan before the database is touched, and it is written
whole or not at all, into a stocker with nothing in it. The file may hold secrets:
nothing of it is written into the answer or the log. A file that came in is answered
with the address of a page that says what did, read with a GET: a reload of it sends
nothing again. What it says is kept in ``web/results.py``, as counts alone.
"""

import asyncio
import json
import logging
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as RefusedUnread

from stocker import after_trade
from stocker.db.models import Portfolio
from stocker.i18n import _, format_number
from stocker.services import backup, export, import_write
from stocker.services.backup import BackupError, BackupInfo
from stocker.services.import_plan import ImportRefused, plan_from_file
from stocker.services.import_write import Imported
from stocker.web import routes_settings, uploads
from stocker.web.pages import QueryNumber, is_htmx, locale_of, see_other, writing
from stocker.web.results import Results

logger = logging.getLogger(__name__)

router = APIRouter()

BACKUP_PATH = "/settings/backup"
EXPORT_PATH = "/settings/export"
TRADES_CSV_PATH = "/holdings/trades.csv"
IMPORT_PATH = "/settings/import"
# Where what came in is said: this, then the id its result is kept under.
IMPORT_DONE_PATH = IMPORT_PATH + "/done"
# The field of the form the file is sent in.
IMPORT_FIELD = "file"
# The section of the Settings page the form is in.
DATA_SECTION = "data"
_MEGABYTE = 1_048_576
# What a ticked box sends. Anything else is not asking for the secrets.
ASKED = "1"
# A file in the scratch folder this old was left by a download that never finished.
# A younger one may be on its way to a browser right now, and is left alone.
STALE_SECONDS: float = 3600


def _make(state: Any, with_secrets: bool) -> BackupInfo:
    """Make one backup in the scratch folder. For a worker thread: it takes seconds."""
    data_dir = state.settings.data_dir
    backup.clear_scratch(data_dir, older_than_seconds=STALE_SECONDS)
    return backup.write_backup(
        state.engine, backup.scratch_file(data_dir), with_secrets=with_secrets
    )


@router.post(BACKUP_PATH)
async def download_backup(
    request: Request, asked: Annotated[str, Form(alias="secrets")] = ""
) -> Response:
    """Answer with a backup of the database, as a file for the browser to save.

    The secrets are in it only when the box was ticked. The file is removed as soon
    as it has been sent; one that never was is removed at the next start, or before a
    later backup.
    """
    state = request.app.state
    with_secrets = asked == ASKED
    try:
        info = await asyncio.to_thread(_make, state, with_secrets)
    except BackupError as error:
        return await asyncio.to_thread(
            routes_settings.settings_page, request, 500, data_error=error.message
        )
    return FileResponse(
        info.path,
        media_type="application/vnd.sqlite3",
        filename=backup.backup_name(state.clock.now(), with_secrets=with_secrets),
        # A backup may hold secrets: no cache keeps a copy of it.
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(backup.remove_backup, info.path),
    )


def _download(body: bytes, media_type: str, filename: str) -> Response:
    """``body`` as a file for the browser to save, which no cache keeps a copy of."""
    return Response(
        body,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.post(EXPORT_PATH)
def download_export(
    request: Request, asked: Annotated[str, Form(alias="secrets")] = ""
) -> Response:
    """Answer with everything a person made, as a JSON file for the browser to save.

    The saved addresses and keys are in it only when the box was ticked. A plain
    ``def``: it reads the database, on a thread of the pool.
    """
    state = request.app.state
    now = state.clock.now()
    with state.session_factory() as session:
        data = export.export_data(session, state.settings, with_secrets=asked == ASKED, now=now)
    # No ``default``: a number that is not a string yet is refused, never rounded.
    body = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return _download(body.encode(), "application/json", export.export_name(now))


@router.get(TRADES_CSV_PATH)
def download_trades(request: Request, portfolio: QueryNumber | None = None) -> Response:
    """Answer with the trades, of one portfolio or of all, as a CSV file for the
    browser to save. A 404 for a portfolio that is not there."""
    state = request.app.state
    with state.session_factory() as session:
        if portfolio is not None and session.get(Portfolio, portfolio) is None:
            raise HTTPException(status_code=404)
        # With a byte-order mark, so that a spreadsheet reads the accents in it.
        body = export.trades_file(session, portfolio)
    return _download(body, "text/csv; charset=utf-8", export.trades_name(state.clock.now()))


# --- an export brought in -----------------------------------------------------------------


def _bring_in(request: Request, raw: bytes) -> Imported:
    """Read the file into a plan, then write the plan. For a worker thread.

    The file is read and checked before the write lock is taken: a long file holds up
    no other writer while it is only being read.
    """
    plan = plan_from_file(raw)
    state = request.app.state
    with writing(request) as session:
        return import_write.import_data(
            session,
            state.settings,
            plan,
            registry=state.data.registry,
            exchanges=state.exchanges,
            now=state.clock.now(),
            locale=locale_of(request),
        )


async def _not_brought_in(request: Request, status_code: int, said: list[str]) -> Response:
    return await asyncio.to_thread(
        routes_settings.settings_page, request, status_code, import_refused=said
    )


@router.get(IMPORT_PATH)
def import_section() -> Response:
    """Where a file is brought in from: the address a file is sent to shows nothing."""
    return see_other(routes_settings.section_path(DATA_SECTION))


@router.post(IMPORT_PATH)
async def bring_in_export(request: Request) -> Response:
    """Bring a JSON export into this stocker, whole or not at all, and answer with the
    address of the page that says what came in: 303, or for a request HTMX sent 200
    with ``HX-Redirect``, which a 303 would be followed past.

    No ``File()`` and no ``Form()`` parameter: the size is judged before the body is
    read (411 with no length, 413 over the limit). What refuses the file is said
    under the form, with its place in the file: 422. Nothing of the file is in the
    answer. Bringing the file in asks a source for nothing. Once it is in, the targets
    that follow a cost are worked out again, and what follows any import of trades is
    begun and not waited for: the dividend estimates of its stocks are brought into
    line, and the past exchange rates its trades need are fetched, so that the
    holdings page finds them stored. A failure of either undoes nothing.
    """
    state = request.app.state
    try:
        taken, _form = await uploads.read_upload(
            request, field=IMPORT_FIELD, limit=uploads.MAX_JSON_BYTES
        )
    except RefusedUnread as refused:
        if refused.status_code != 413:
            raise
        most = format_number(Decimal(uploads.MAX_JSON_BYTES // _MEGABYTE), locale_of(request), 0)
        too_large = _(
            "That file is too large: an export can be {most} MB at most. Nothing was brought in."
        ).format(most=most)
        return await _not_brought_in(request, 413, [too_large])
    if not taken:
        return await _not_brought_in(
            request, 422, [_("Choose a file first: an export that stocker wrote.")]
        )
    try:
        imported = await asyncio.to_thread(_bring_in, request, taken)
    except ImportRefused as refused:
        return await _not_brought_in(request, 422, import_write.refusal_said(refused))
    # Only counts: what came in may hold addresses and keys.
    logger.info(
        "An export was brought in: %d portfolios, %d trades, %d alerts",
        imported.portfolios,
        imported.trades,
        imported.alerts,
    )
    # The keys, switches and orders of the sources that came in are put in force. No
    # source is asked for anything by that.
    await state.data.reload()
    # Never raises: what it follows is stored already. Of every stock, and waited
    # for, so that the page that answers shows the targets as they now are.
    await after_trade.all_alerts_follow(state.data)
    # Begun, and not waited for: a long history asks for a rate for each of its days.
    # It never raises either, and stopping stocker stops it with nothing lost.
    state.data.in_background(after_trade.after_import(state.data, imported.instrument_ids))
    # Counts, and the stocks by their numbers here: nothing of the file itself.
    results: Results = state.results
    # With the section's anchor, so that the browser shows what came in.
    where = f"{IMPORT_DONE_PATH}/{results.keep(imported)}#{DATA_SECTION}"
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": where})
    return see_other(where)


@router.get(IMPORT_DONE_PATH + "/{result_id}")
def brought_in(request: Request, result_id: str) -> Response:
    """What an export that was brought in did, under its form on the Settings page.
    Reading it writes nothing, however often.

    A result that is no longer kept, or an id that never was one, is answered 200
    with a sentence saying so: what came in is stored, and nothing has failed.
    """
    imported = request.app.state.results.get(result_id)
    if not isinstance(imported, Imported):
        said = [_("This result is no longer kept. What was brought in is on the Holdings page.")]
    else:
        said = import_write.said_of(imported, locale_of(request))
    return routes_settings.settings_page(request, imported=said)
