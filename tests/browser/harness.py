"""A real stocker on made-up prices, and a browser page opened on it.

No pytest in here: the fixtures of ``conftest.py`` are built from this, and so is
``scripts/screenshots.py``, which puts this folder on ``sys.path`` and imports ``harness``
and ``pages``.

The stocker is a child process, the same ``stocker serve`` a person runs, on the fake
provider and on a port of its own that is never 8080. Commands are run on its data
folder with the console script beside the interpreter, never ``uv run``.
"""

import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import quote, quote_plus, urlsplit

from playwright.sync_api import Browser, ConsoleMessage, Dialog, Page, Request, Response

# The one made-up password. A neutral name, for the hook that looks for secrets.
PLAIN = "correct horse"
WIDTHS = (375, 1280)
THEMES = ("light", "dark")

ROOT = Path(__file__).parent.parent.parent
# The console script of the environment the tests run in.
STOCKER = Path(sys.executable).with_name("stocker")
# Built by the Tailwind CLI and not committed: a checkout may not have it yet.
STYLESHEET = ROOT / "src/stocker/web/static/css/app.css"
NO_STYLESHEET = (
    "stocker's stylesheet is not built, so every page would be unstyled: run "
    "scripts/fetch_tailwind.sh, then bin/tailwindcss -i src/stocker/web/static/css/input.css "
    "-o src/stocker/web/static/css/app.css --minify."
)
# The port a stocker a person started is most likely on. Nothing here ever takes it.
FORBIDDEN_PORT = 8080
HOST = "127.0.0.1"
START_SECONDS = 30
STOP_SECONDS = 10
COMMAND_SECONDS = 60

# What `stocker settings` says of each setting ``setting`` can put back, and how to read
# the value to give the command from it.
_SHOWN: dict[str, tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = {
    "display-currency": (
        re.compile(r"^Holdings and gains are shown in (\S+)\.$", re.M),
        lambda found: found[1],
    ),
    "theme": (
        re.compile(r"^The theme (is light|is dark|follows your device)\.$", re.M),
        lambda found: {"is light": "light", "is dark": "dark"}.get(found[1], "system"),
    ),
    "colours": (
        re.compile(r"^A rise is shown in (red|green) and a fall in (?:red|green)\.$", re.M),
        lambda found: f"{found[1]}-up",
    ),
    "time-zone": (
        re.compile(r"^Times are shown in the time zone (\S+)\.$", re.M),
        lambda found: found[1],
    ),
    "sold-line": (
        re.compile(r"^The line for shares you sold is (shown|hidden)\.$", re.M),
        lambda found: "on" if found[1] == "shown" else "off",
    ),
}
# The theme each stocker was last given through ``setting`` or ``set_theme``, by its data
# folder: what ``open_page`` tells the browser its device prefers. A stocker starts light.
_THEME: dict[Path, str] = {}
# What a test said its stocker must never log, by the stocker's data folder: a token it
# was shown, a key it typed. Looked for in the log once the stocker has stopped.
_NEVER_LOGGED: dict[Path, list[str]] = {}


class CommandFailed(Exception):
    """A `stocker` command ended with something other than 0."""


@dataclass(frozen=True)
class Stocker:
    """A running stocker: where a browser finds it, and the folder it keeps its data in."""

    # http://127.0.0.1:<port>, never 8080.
    url: str
    data_dir: Path
    # What the child was started with, for its commands to run with too. It can hold the
    # made-up password, so it is never printed.
    env: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    def cli(self, *args: str) -> str:
        """Run ``stocker <args>`` on this data folder, and hand back what it printed.

        Raises ``CommandFailed`` when it does not end with 0, with what it printed.
        """
        done = subprocess.run(
            [str(STOCKER), *args],
            env=dict(self.env),
            capture_output=True,
            text=True,
            timeout=COMMAND_SECONDS,
            check=False,
        )
        if done.returncode != 0:
            raise CommandFailed(
                f"stocker {args[0] if args else ''} ended with {done.returncode}:\n"
                f"{done.stdout}{done.stderr}"
            )
        return done.stdout


def _a_port_the_system_gives() -> int:
    """Bind to port 0, read which port that became, and let it go."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listening:
        listening.bind((HOST, 0))
        port: int = listening.getsockname()[1]
    return port


def free_port(pick: Callable[[], int] = _a_port_the_system_gives) -> int:
    """A port nothing is listening on, and never 8080: that one is asked for again."""
    for _ in range(100):
        port = pick()
        if port != FORBIDDEN_PORT:
            return port
    raise RuntimeError("no free port but 8080 was to be had, and 8080 is never taken")


def start_stocker(tmp: Path, **env: str) -> Iterator[Stocker]:
    """Start ``stocker serve`` on the fake provider with its data in ``tmp``; stop it after.

    A generator: a fixture does ``yield from start_stocker(tmp)``, and a script wraps it
    in ``contextlib.contextmanager``. ``env`` is added to the child's environment, and
    to that of every command run through ``Stocker.cli``.

    Waits up to 30 seconds for ``/healthz``. Afterwards the child is sent SIGTERM and
    given 10 seconds; a traceback in what it logged is raised as an ``AssertionError``.
    So is the made-up password, the password it was started with and anything a test
    gave ``never_logged``, were one of them in the log: that error says only that
    something was, and repeats neither it nor the log.
    Its log is the file ``<tmp>.log`` beside ``tmp``.
    """
    if not STYLESHEET.is_file():
        raise RuntimeError(NO_STYLESHEET)
    if env.get("STOCKER_PORT") == str(FORBIDDEN_PORT):
        raise ValueError("port 8080 is never used here: leave STOCKER_PORT out")
    port = int(env["STOCKER_PORT"]) if "STOCKER_PORT" in env else free_port()
    tmp.mkdir(parents=True, exist_ok=True)
    # Only the owner: stocker says so in every command's output otherwise.
    tmp.chmod(0o700)
    child_env = {
        # Nothing of the machine's own STOCKER_ settings reaches the child.
        **{name: value for name, value in os.environ.items() if not name.startswith("STOCKER_")},
        "STOCKER_PROVIDER": "fake",
        "STOCKER_HOST": HOST,
        "STOCKER_PORT": str(port),
        "STOCKER_DATA_DIR": str(tmp),
        "STOCKER_ALERT_INTERVAL_SECONDS": "30",
        "STOCKER_LOCALE": "en_GB",
        **env,
    }
    stocker = Stocker(url=f"http://{HOST}:{port}", data_dir=tmp, env=child_env)
    log_path = tmp.with_name(tmp.name + ".log")
    # Appended to, so that whatever else writes to the file is never written over.
    with log_path.open("a") as log:
        child = subprocess.Popen(
            [str(STOCKER), "serve"],
            env=child_env,
            cwd=tmp,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            _wait_until_healthy(stocker, child, log_path)
            yield stocker
        finally:
            _THEME.pop(tmp, None)
            never = [PLAIN, env.get("STOCKER_PASSWORD", ""), *_NEVER_LOGGED.pop(tmp, [])]
            if child.poll() is None:
                child.send_signal(signal.SIGTERM)
                try:
                    child.wait(timeout=STOP_SECONDS)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    logged = log_path.read_text()
    if any(written in logged for secret in never if secret for written in _as_logged(secret)):
        raise AssertionError(
            "the stocker under test logged something that is never to be logged: the "
            f"made-up password, or what a test gave never_logged. Its log is {log_path.name}."
        )
    if "Traceback (most recent call last)" in logged:
        raise AssertionError(f"the stocker under test logged a traceback:\n{logged}")


def start_seeded(tmp: Path, seed: Callable[[Stocker], object], **env: str) -> Iterator[Stocker]:
    """``start_stocker``, with ``seed(stocker)`` run before the stocker is handed over.

    A generator, as ``start_stocker`` is. A ``seed`` that raises has the stocker stopped
    there and then, and its log looked through, before what it raised is passed on: the
    child is never left for whenever the generator that started it is collected.
    """
    with contextmanager(start_stocker)(tmp, **env) as stocker:
        seed(stocker)
        yield stocker


def _as_logged(secret: str) -> set[str]:
    """``secret`` as a log line could hold it: as it is, or as an address writes it."""
    return {secret, quote(secret), quote_plus(secret)}


def never_logged(stocker: Stocker, *secrets: str) -> None:
    """Say what ``stocker`` must never log: a token it showed, a key typed into it.

    Each is looked for in the stocker's log once it has stopped, with the made-up
    password, which is looked for in every stocker's log unasked. One that is found
    fails the test the stocker was started for, without being repeated.
    """
    _NEVER_LOGGED.setdefault(stocker.data_dir, []).extend(secrets)


def _wait_until_healthy(stocker: Stocker, child: subprocess.Popen[bytes], log_path: Path) -> None:
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(
                f"stocker serve ended with {child.returncode} before it was up:\n"
                f"{log_path.read_text()}"
            )
        with (
            suppress(urllib.error.URLError, ConnectionError, TimeoutError),
            urllib.request.urlopen(f"{stocker.url}/healthz", timeout=2) as answer,
        ):
            if answer.status == 200:
                return
        time.sleep(0.1)
    raise RuntimeError(
        f"stocker serve was not up within {START_SECONDS} seconds:\n{log_path.read_text()}"
    )


@contextmanager
def setting(stocker: Stocker, *args: str) -> Iterator[None]:
    """Run ``stocker settings <args>``, and afterwards put back what was set before.

    For the theme, the colours, the display currency, the time zone and the sold line:
    ``setting(stocker, "theme", "dark")``. What was set before is read from what
    ``stocker settings`` prints. The paid column has no command, and is switched back
    through its control on the page.
    """
    if not args:
        raise ValueError(f"setting() needs the name of a setting: one of {', '.join(_SHOWN)}")
    name = args[0]
    if name not in _SHOWN:
        raise ValueError(f"{name} is not put back by setting(): it knows {', '.join(_SHOWN)}")
    if len(args) < 2:
        raise ValueError(
            f"setting() needs what to set {name} to, as `stocker settings {name}` takes it: "
            f'setting(stocker, "{name}", ...)'
        )
    pattern, value_of = _SHOWN[name]
    found = pattern.search(stocker.cli("settings"))
    if found is None:
        raise RuntimeError(f"`stocker settings` does not say what {name} is set to")
    before = value_of(found)
    stocker.cli("settings", *args)
    if name == "theme":
        _THEME[stocker.data_dir] = args[1]
    try:
        yield
    finally:
        stocker.cli("settings", name, before)
        if name == "theme":
            _THEME[stocker.data_dir] = before


def set_theme(stocker: Stocker, theme: str) -> None:
    """Give the stocker a theme and leave it so: ``setting`` is the one that puts back."""
    stocker.cli("settings", "theme", theme)
    _THEME[stocker.data_dir] = theme


def theme_of(stocker: Stocker) -> str:
    """The theme this stocker was last given here: light, until it is given another."""
    return _THEME.get(stocker.data_dir, "light")


def open_page(
    browser: Browser,
    stocker: Stocker,
    path: str,
    *,
    width: int,
    height: int = 900,
    dialogs: Literal["accept", "dismiss"] = "accept",
    scale: int = 1,
) -> Page:
    """Open ``path`` of ``stocker`` in a browser window of its own, ``width`` wide.

    The device says it prefers the theme the stocker was last given here, so
    that a page which only followed the device could never pass for one that was told.
    Every question the page asks ("Delete this alert?") is answered yes, or no with
    ``dialogs="dismiss"``. ``scale`` is the device's pixels to a CSS pixel: 2 for the
    README's pictures. The page is handed back once it has stopped asking for
    things, with:

    - ``page.problems``: every console error, script error and failed request, and
      every request to an origin other than the stocker's own, in the order they came.
      It goes on being added to for as long as the page is open.
    - ``page.status``: the status the address was answered with, after redirects.
    - ``page.loaded``: the status of every answer the page has had, by its path:
      ``page.loaded["/chrome/look.css"]``. The last one, where a path was asked twice.

    The window stays open until its context is closed: ``page.context.close()``, or the
    fixture that closes every window after each test.
    """
    theme = theme_of(stocker)
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme="dark" if theme == "dark" else "light",
        locale="en-GB",
        device_scale_factor=scale,
    )
    page = context.new_page()
    problems: list[str] = []
    own = urlsplit(stocker.url)

    def on_console(message: ConsoleMessage) -> None:
        if message.type == "error":
            problems.append(f"console error: {message.text}")

    def on_request(request: Request) -> None:
        asked = urlsplit(request.url)
        if asked.scheme in ("data", "blob", "about"):
            return
        if (asked.scheme, asked.netloc) != (own.scheme, own.netloc):
            problems.append(f"a request to another origin: {asked.scheme}://{asked.netloc}")

    def on_failed(request: Request) -> None:
        asked = urlsplit(request.url)
        problems.append(f"a request that failed: {request.method} {asked.path} ({request.failure})")

    def on_dialog(dialog: Dialog) -> None:
        if dialogs == "accept":
            dialog.accept()
        else:
            dialog.dismiss()

    loaded: dict[str, int] = {}

    def on_response(response: Response) -> None:
        loaded[urlsplit(response.url).path] = response.status

    page.on("console", on_console)
    page.on("response", on_response)
    page.on("pageerror", lambda error: problems.append(f"script error: {error}"))
    page.on("request", on_request)
    page.on("requestfailed", on_failed)
    page.on("dialog", on_dialog)
    answer = page.goto(stocker.url + path)
    settle(page)
    page.problems = problems  # type: ignore[attr-defined]
    page.loaded = loaded  # type: ignore[attr-defined]
    page.status = None if answer is None else answer.status  # type: ignore[attr-defined]
    return page


def settle(page: Page) -> None:
    """Wait until the page has stopped asking for things: its parts load themselves."""
    page.wait_for_load_state("networkidle")
