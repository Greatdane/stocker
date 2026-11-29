"""The Your data section of Settings: a backup of the database, downloaded.

A backup is asked for with a POST, so that no link can start one and whether the
secrets are in it is in no address. It is made in the data folder under a random
name, sent, and removed once sent. Restoring one is a command, never a page: the
database cannot be swapped under a stocker that is running.
"""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from stocker.services import backup
from stocker.services.backup import BackupError, BackupInfo
from stocker.web import routes_settings

router = APIRouter()

BACKUP_PATH = "/settings/backup"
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
