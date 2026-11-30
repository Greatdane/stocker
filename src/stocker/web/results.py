"""What an import did, kept for a while so that the page that says so can be read again.

A finished import is answered with the address of a page, and that page is read with
a GET: reloading it sends nothing a second time, so nothing is brought in twice. What
the page says is kept here under a random id, which is all the address carries.

In the memory of the process, and nowhere else: stocker is one process, and what is
kept is only how many of each thing came in, never a row, a name or a note of a file.
The last ``KEPT`` are kept, and none outlives a restart. A result that is no longer
here is said to be so by its page; the import itself is stored and is not undone.

A result can also be kept under a key: the file and the preview it came from. The same
form sent again, as a double-click sends it, is then answered with the page of what the
first one brought in, and not with a sentence saying that nothing was.
"""

import re
import secrets
import threading
from collections import OrderedDict

# The most results kept at once. One more, and the oldest goes.
KEPT = 20
# An id is 32 hex characters, as ``secrets.token_hex`` writes them.
_ID = re.compile(r"[0-9a-f]{32}", re.ASCII)


class Results:
    """The results of the last imports, by id. Safe to use from any thread."""

    def __init__(self) -> None:
        self._kept: OrderedDict[str, object] = OrderedDict()
        # The id of each result kept under a key, by its key.
        self._keys: dict[str, str] = {}
        self._lock = threading.Lock()

    def keep(self, result: object, key: str | None = None) -> str:
        """Keep ``result``, and answer the new id it is kept under: 32 hex characters
        that say nothing of it. With ``key``, ``kept_for(key)`` answers that id while the
        result is kept. The oldest goes when there are more than ``KEPT``."""
        result_id = secrets.token_hex(16)
        with self._lock:
            self._kept[result_id] = result
            if key is not None:
                self._keys[key] = result_id
            while len(self._kept) > KEPT:
                gone, _result = self._kept.popitem(last=False)
                self._keys = {k: v for k, v in self._keys.items() if v != gone}
        return result_id

    def get(self, result_id: str) -> object | None:
        """The result kept under ``result_id``, or None for one that is not kept, or
        that is no id at all. Reading it does not remove it."""
        if _ID.fullmatch(result_id) is None:
            return None
        with self._lock:
            return self._kept.get(result_id)

    def kept_for(self, key: str) -> str | None:
        """The id of the result kept under ``key``, or None when there is none, or it
        is no longer kept."""
        with self._lock:
            return self._keys.get(key)
