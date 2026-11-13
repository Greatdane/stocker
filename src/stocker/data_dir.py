"""The data directory and the files in it, kept to their owner alone.

The database holds the owner's alerts and notification addresses. Stocker
creates its directory and its files closed to every other user of the machine.
A directory that was already there is the owner's to arrange: it is used as it
is, with a warning if others can get into it.
"""

import logging
import os
import stat
from pathlib import Path

logger = logging.getLogger(__name__)

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

# Directories already warned about, so that one start says it once.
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
    mode = stat.S_IMODE(data_dir.stat().st_mode)
    key = data_dir.resolve()
    if mode & 0o077 == 0 or key in _warned:
        return
    _warned.add(key)
    logger.warning(
        "The data directory %s can be opened by other users of this machine (mode %03o). "
        "It holds your alerts and notification addresses: run `chmod 700` on it to keep "
        "them to yourself.",
        data_dir,
        mode,
    )


def create_private_file(path: Path) -> None:
    """Create ``path`` empty and readable by its owner alone. An existing file is left as it is."""
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, PRIVATE_FILE_MODE)
    except FileExistsError:
        return
    os.close(descriptor)
