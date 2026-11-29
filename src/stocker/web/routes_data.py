"""The Your data section of Settings: a backup of the database, downloaded, and what
a person made taken out as a JSON file or, the trades alone, as CSV.

A backup is asked for with a POST, so that no link can start one and whether the
secrets are in it is in no address. It is made in the data folder under a random
name, sent, and removed once sent. Restoring one is a command, never a page: the
database cannot be swapped under a stocker that is running.

An export is asked for with a POST for the same two reasons. It is small, is written
in memory and is never a file on this machine. The CSV of trades holds no secret and
is a link.
"""

import asyncio
import json
from typing import Annotated, Any

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from stocker.db.models import Portfolio
from stocker.services import backup, export
from stocker.services.backup import BackupError, BackupInfo
from stocker.web import routes_settings

router = APIRouter()

BACKUP_PATH = "/settings/backup"
EXPORT_PATH = "/settings/export"
TRADES_CSV_PATH = "/holdings/trades.csv"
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
def download_trades(request: Request, portfolio: int | None = None) -> Response:
    """Answer with the trades, of one portfolio or of all, as a CSV file for the
    browser to save. A 404 for a portfolio that is not there."""
    state = request.app.state
    with state.session_factory() as session:
        if portfolio is not None and session.get(Portfolio, portfolio) is None:
            raise HTTPException(status_code=404)
        # With a byte-order mark, so that a spreadsheet reads the accents in it.
        body = export.trades_file(session, portfolio)
    return _download(body, "text/csv; charset=utf-8", export.trades_name(state.clock.now()))
