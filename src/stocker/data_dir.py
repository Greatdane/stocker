"""The data directory and the files in it, kept to their owner alone.

The database holds the owner's alerts and notification addresses. Stocker
creates its directory and its files closed to every other user of the machine.
A directory that was already there is the owner's to arrange: it is used as it
is, with a warning if others can get into it. The warning is said once for the
permissions the directory has, not at every start: a file in the directory
remembers the permissions it was said of.
"""

import contextlib
import errno
import logging
import os
import secrets
import stat
from pathlib import Path

from stocker.i18n import _

logger = logging.getLogger(__name__)

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

# The database and the two files SQLite keeps beside it while it is open. The first is
# ``stocker.db.session.DATABASE_FILE``, which imports this module and so cannot be
# imported here; a test holds the two the same.
DATABASE_FILES = ("stocker.db", "stocker.db-wal", "stocker.db-shm")

# The file in a data directory that others can open, holding the permissions the warning
# was last said of, as three octal digits. It is there only while the directory is open.
SAID_FILE = ".said-open-to-others"

# Directories already looked at, so that one start looks, and says it, once.
_warned: set[Path] = set()


def ensure_data_dir(data_dir: Path) -> None:
    """Create ``data_dir`` for its owner alone, or use the one that is there.

    Parents that are missing are created too, with the usual permissions.
    """
    data_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        data_dir.mkdir(mode=PRIVATE_DIR_MODE)
    except FileExistsError:
        _warn_if_open_to_others(data_dir)
        return
    # mkdir's mode is cut down by the umask but never widened; say it outright anyway.
    data_dir.chmod(PRIVATE_DIR_MODE)


def _warn_if_open_to_others(data_dir: Path) -> None:
    """Say that others can open ``data_dir``, once for the permissions it has.

    A server's shared folders are often open on purpose, and a line at every start is
    then noise that hides the lines that matter. It is said again when the permissions
    change, and when nothing can be remembered because the folder cannot be written in.
    """
    mode = stat.S_IMODE(data_dir.stat().st_mode)
    said = data_dir / SAID_FILE
    if mode & 0o077 == 0:
        # Closed: opened again later, it is said again.
        with contextlib.suppress(OSError):
            said.unlink()
        return
    key = data_dir.resolve()
    if key in _warned:
        return
    _warned.add(key)
    now = f"{mode:03o}\n"
    try:
        if said.read_text(encoding="ascii") == now:
            return
    except (OSError, ValueError):
        pass
    logger.warning(
        "The data directory %s can be opened by other users of this machine (mode %03o). "
        "It holds your alerts and notification addresses: run `chmod 700` on it to keep "
        "them to yourself. This is not said again unless its permissions change.",
        data_dir,
        mode,
    )
    with contextlib.suppress(OSError):
        descriptor = os.open(said, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, PRIVATE_FILE_MODE)
        with os.fdopen(descriptor, "w", encoding="ascii") as file:
            file.write(now)


def create_private_file(path: Path) -> None:
    """Create ``path`` empty and readable by its owner alone. An existing file is left as it is."""
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    except FileExistsError:
        return
    os.close(descriptor)


def check_writable(data_dir: Path) -> str | None:
    """Whether stocker can keep its files in ``data_dir``: ``None``, or a sentence saying not.

    The folder is made if it is missing, as ``ensure_data_dir`` makes it. A file is then
    created in it for its owner alone and removed again, so nothing is left behind and
    nothing that was there is touched. The database's files that are there must be ones
    this user can read and write. It is asked before the web application starts, so that a
    folder given to another user is said in a sentence and not in a traceback.
    """
    probe = data_dir / f".stocker-write-check-{secrets.token_hex(8)}"
    try:
        ensure_data_dir(data_dir)
        descriptor = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
        os.close(descriptor)
        probe.unlink()
    except OSError as error:
        return _why_not(data_dir, error)
    for name in DATABASE_FILES:
        path = data_dir / name
        if path.exists() and not os.access(path, os.R_OK | os.W_OK):
            return _(
                "stocker cannot write in the file {file} in its data folder: it runs as user "
                "number {user}, so give that user the folder and everything in it, or run "
                "stocker as the user that owns them."
            ).format(file=path, user=os.geteuid())
    return None


def _why_not(data_dir: Path, error: OSError) -> str:
    """The sentence for ``error``, met making ``data_dir`` or writing in it."""
    if error.errno in (errno.EACCES, errno.EPERM):
        return _(
            "stocker cannot write in its data folder {folder}: it runs as user number "
            "{user}, so give that user the folder, or run stocker as the user that owns it."
        ).format(folder=data_dir, user=os.geteuid())
    if error.errno == errno.EROFS:
        return _(
            "stocker cannot write in its data folder {folder}: it is on a read-only file "
            "system, so give stocker a folder it can write in, or mount this one writable."
        ).format(folder=data_dir)
    if error.errno in (errno.ENOTDIR, errno.EEXIST):
        return _(
            "stocker cannot use {folder} as its data folder: it, or a folder above it, is a "
            "file and not a folder."
        ).format(folder=data_dir)
    if error.errno == errno.ENOSPC:
        return _(
            "stocker cannot write in its data folder {folder}: there is no room left on the "
            "disk it is on, so make room there and start stocker again."
        ).format(folder=data_dir)
    if error.errno == errno.EDQUOT:
        # The disk may be far from full: a quota is a share of it, set for a user, a group
        # or a folder, and it is the share that is used up.
        return _(
            "stocker cannot write in its data folder {folder}: the quota on the disk it is "
            "on is used up for user number {user} or for the folder, so free some of it or "
            "raise the quota, and start stocker again."
        ).format(folder=data_dir, user=os.geteuid())
    return _(
        'stocker cannot write in its data folder {folder}: the system says "{reason}".'
    ).format(folder=data_dir, reason=error.strerror or error.__class__.__name__)
