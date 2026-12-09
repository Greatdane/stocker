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
    change, and at every start when nothing can be remembered: the folder cannot be
    written in, or the file that remembers is not one stocker can use. The line says
    which of the two it is.

    Only the permissions are remembered. The same permissions under another owner or
    group, or in a copy of the folder on another machine, are not said again.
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
    now = f"{mode:03o}\n".encode("ascii")
    if _remembered(said) == now:
        return
    if _remember(said, now):
        again = "This is not said again unless its permissions change."
    else:
        again = (
            "This is said at every start, because stocker could not note in the directory "
            "that it has been said."
        )
    logger.warning(
        "The data directory %s can be opened by other users of this machine (mode %03o). "
        "It holds your alerts and notification addresses: run `chmod 700` on it to keep "
        "them to yourself. %s",
        data_dir,
        mode,
        again,
    )


# Others may be able to write in the folder this file is in, and so to put anything under
# its name. A link is never followed (it could name the database, or a file outside the
# folder), nothing that is not a plain file with this one name is read or written, and
# opening never waits, as it would on a pipe.
_SAID_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK


def _is_ours_alone(descriptor: int) -> bool:
    found = os.fstat(descriptor)
    return stat.S_ISREG(found.st_mode) and found.st_nlink == 1


def _remembered(said: Path) -> bytes | None:
    """What ``said`` holds, or ``None`` when it is not there or not a file to believe."""
    try:
        descriptor = os.open(said, os.O_RDONLY | _SAID_FLAGS)
    except OSError:
        return None
    try:
        if not _is_ours_alone(descriptor):
            return None
        return os.read(descriptor, 16)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def _remember(said: Path, now: bytes) -> bool:
    """Write ``now`` in ``said``, for its owner alone. Whether it could be written."""
    try:
        # Not truncated as it is opened: what was opened is looked at first.
        descriptor = os.open(said, os.O_CREAT | os.O_WRONLY | _SAID_FLAGS, PRIVATE_FILE_MODE)
    except OSError:
        return False
    try:
        if not _is_ours_alone(descriptor):
            return False
        os.ftruncate(descriptor, 0)
        os.write(descriptor, now)
        return True
    except OSError:
        return False
    finally:
        os.close(descriptor)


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
    created in it for its owner alone and removed again, so the check itself leaves nothing
    behind and touches nothing that was there. ``ensure_data_dir`` does what it does at any
    start: in a folder others can open it may write ``SAID_FILE``, and in a closed one
    remove it. The database's files that are there must be ones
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
            "on is used up for user number {user}, for its group or for the folder, so free "
            "some of it or raise the quota, and start stocker again."
        ).format(folder=data_dir, user=os.geteuid())
    return _(
        'stocker cannot write in its data folder {folder}: the system says "{reason}".'
    ).format(folder=data_dir, reason=error.strerror or error.__class__.__name__)
