"""Make the README's six pictures, from made-up prices only.

    uv run python scripts/screenshots.py [OUT_DIR]

Starts a stocker on the fake provider with its data in a folder of its own that is
deleted afterwards (time zone UTC, totals in pounds, numbers written as en_GB has them),
puts in the made-up trades of J10 and the alert of J12, and writes six PNG files to
OUT_DIR, ``docs/screenshots/`` unless told: the dashboard, a stock's page, Holdings and
Alerts, 1280 pixels wide and light; the dashboard in dark; and a stock's page 375 pixels
wide. Each is taken at device scale 2, of the window alone, with no browser around it:
all but Holdings, which is taken down to the foot of its page, so that the allocation
chart under the table is whole and not cut by the window's lower edge.

A picture is not written when its page shows the data folder, the user's name, the
machine's name or a home folder, or when the page had a console error or a failed
request. What carries words or a time (tEXt, iTXt, zTXt, eXIf, tIME) is left out of
each file, and its pixels are compressed as small as zlib can make them.

A tool for whoever makes a release, run on their own machine: it is not in the image,
and it needs the browser tests' Chromium (``uv run playwright install chromium``).
"""

import getpass
import socket
import struct
import sys
import tempfile
import zlib
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests" / "browser"))

from harness import Stocker, open_page, setting, start_stocker  # noqa: E402
from pages import add_alert, seed  # noqa: E402
from playwright.sync_api import Browser, Page, sync_playwright  # noqa: E402

OUT_DIR = ROOT / "docs" / "screenshots"
SCALE = 2
WIDE = (1280, 860)
PHONE = (375, 812)
# One alert fills a short window: the rest of a tall one would be empty.
SHORT = (1280, 440)
# The chart draws itself in a little while after the page is idle.
DRAWN_MS = 1500
_started = contextmanager(start_stocker)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# All a PNG needs to be drawn as it was taken: nothing else is kept.
KEPT = {b"IHDR", b"PLTE", b"tRNS", b"sRGB", b"IDAT", b"IEND"}


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("usage: uv run python scripts/screenshots.py [OUT_DIR]", file=sys.stderr)
        return 2
    out = Path(argv[1]) if len(argv) == 2 else OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(prefix="stocker-pictures-") as tmp,
        _started(Path(tmp) / "data", STOCKER_LOCALE="en_GB") as stocker,
        sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch(headless=True)
        try:
            _take_them_all(browser, stocker, out)
        finally:
            browser.close()
    return 0


def _take_them_all(browser: Browser, stocker: Stocker, out: Path) -> None:
    page = open_page(browser, stocker, "/", width=WIDE[0])
    try:
        seeded = seed(page, stocker)
        # J12: DEMO.A at €100.00, an alert on it rising to €110.00.
        add_alert(page, seeded.demo_a, direction="Rises to", price="110")
    finally:
        page.context.close()
    stock = f"/stocks/{seeded.demo_a}"
    _shoot(browser, stocker, "/", WIDE, out / "dashboard.png")
    _shoot(browser, stocker, stock, WIDE, out / "stock.png")
    _shoot(browser, stocker, "/holdings", WIDE, out / "holdings.png", whole=True)
    _shoot(browser, stocker, "/alerts", SHORT, out / "alerts.png")
    _shoot(browser, stocker, stock, PHONE, out / "stock-phone.png")
    with setting(stocker, "theme", "dark"):
        _shoot(browser, stocker, "/", WIDE, out / "dashboard-dark.png")


def _shoot(
    browser: Browser,
    stocker: Stocker,
    path: str,
    size: tuple[int, int],
    to: Path,
    *,
    whole: bool = False,
) -> None:
    """Write to ``to`` a picture of ``path`` in a window of ``size``.

    With ``whole``, of the page to its foot and not of the window alone, for a page
    that is longer than the window and whose last card would be cut by it.
    """
    width, height = size
    page = open_page(browser, stocker, path, width=width, height=height, scale=SCALE)
    try:
        page.wait_for_timeout(DRAWN_MS)
        _nothing_of_this_machine(page, stocker)
        problems: list[str] = page.problems  # type: ignore[attr-defined]
        status: int | None = page.status  # type: ignore[attr-defined]
        if status != 200 or problems:
            raise RuntimeError(f"{path} did not open cleanly: {status}, {problems}")
        taken = page.screenshot(animations="disabled", caret="hide", full_page=whole)
    finally:
        page.context.close()
    to.write_bytes(bare_png(taken))
    print(f"{to.name}: {to.stat().st_size:,} bytes")


def _nothing_of_this_machine(page: Page, stocker: Stocker) -> None:
    """Refuse a page that shows where its data is, who runs it or on what machine."""
    shown = page.content() + page.inner_text("body")
    private = {
        str(stocker.data_dir),
        str(stocker.data_dir.parent),
        str(Path.home()),
        "/Users/",
        "/home/",
        getpass.getuser(),
        socket.gethostname(),
        socket.gethostname().split(".")[0],
    }
    found = [word for word in private if len(word) >= 3 and word in shown]
    if found:
        # Not repeated: the message would carry what is not to be shown.
        raise RuntimeError(f"{page.url} shows something of this machine; no picture is taken")


def bare_png(data: bytes) -> bytes:
    """``data``, a PNG, with only the chunks it is drawn by, its pixels compressed again."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG")
    chunks: list[tuple[bytes, bytes]] = []
    pixels = b""
    at = len(PNG_SIGNATURE)
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        at += 12 + length
        if kind == b"IDAT":
            pixels += body
        elif kind in KEPT:
            chunks.append((kind, body))
    squeezed = zlib.compress(zlib.decompress(pixels), 9)
    written = PNG_SIGNATURE
    for kind, body in chunks:
        if kind == b"IEND":
            written += _chunk(b"IDAT", squeezed)
        written += _chunk(kind, body)
    return written


def _chunk(kind: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(kind + body) & 0xFFFFFFFF
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
