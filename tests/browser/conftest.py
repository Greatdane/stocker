"""The fixtures of the browser tests. What they are built from is in ``harness.py``."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from harness import (
    PLAIN,
    THEMES,
    Stocker,
    open_page,
    set_theme,
    start_seeded,
    start_stocker,
    theme_of,
)
from pages import seed, seed_by_command
from playwright.sync_api import Browser, sync_playwright

_started = contextmanager(start_stocker)


@pytest.fixture(scope="session")
def chromium() -> Iterator[Browser]:
    """One headless Chromium for the whole run. Each page gets a window of its own."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture(autouse=True)
def _every_window_is_closed(request: pytest.FixtureRequest) -> Iterator[None]:
    """After each test, close the windows it opened: the next test starts with none."""
    yield
    if "chromium" in request.fixturenames:
        browser: Browser = request.getfixturevalue("chromium")
        for context in browser.contexts:
            context.close()


def _seeded(chromium: Browser, tmp: Path) -> Iterator[Stocker]:
    with _started(tmp) as stocker:
        page = open_page(chromium, stocker, "/", width=1280)
        try:
            seed(page, stocker)
        finally:
            page.context.close()
        yield stocker


@pytest.fixture(scope="module")
def seeded(chromium: Browser, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stocker]:
    """A stocker holding J10, shared by a whole module: for reading only.

    A test that writes anything takes ``fresh_seeded``. A setting is changed only
    inside ``setting``, which puts it back.
    """
    yield from _seeded(chromium, tmp_path_factory.mktemp("seeded") / "data")


@pytest.fixture
def fresh_seeded(chromium: Browser, tmp_path: Path) -> Iterator[Stocker]:
    """A stocker holding J10 that is this test's alone: for every test that writes."""
    yield from _seeded(chromium, tmp_path / "data")


@pytest.fixture
def new_stocker(tmp_path: Path) -> Iterator[Stocker]:
    """A stocker with nothing in it: it opens on its first steps."""
    yield from start_stocker(tmp_path / "data")


@pytest.fixture(scope="module")
def locked(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stocker]:
    """A stocker behind the password ``PLAIN``, holding what a command can put of J10.

    The two buys and the watchlist are put in by command, before any browser has signed
    in. Nothing is pinned, and ``pages.seed_of`` knows nothing of it.
    """
    yield from start_seeded(
        tmp_path_factory.mktemp("locked") / "data", seed_by_command, STOCKER_PASSWORD=PLAIN
    )


@pytest.fixture(scope="module", params=THEMES)
def theme(request: pytest.FixtureRequest, seeded: Stocker) -> str:
    """Each theme in turn, for the tests about looks and fit: ``seeded`` is shown in it.

    Module-scoped, so that pytest runs every test of one theme and then every test of
    the other. The theme itself is set by ``_seeded_is_in_the_theme_asked_for``, and
    only when it has to change: once for each theme, not once for each test.
    """
    theme_name: str = request.param
    return theme_name


@pytest.fixture(autouse=True)
def _seeded_is_in_the_theme_asked_for(request: pytest.FixtureRequest) -> None:
    """Before each test on ``seeded``: the theme it asked for, or light if it asked for none.

    So no test sees the theme the one before it left, whatever order they run in.
    """
    if "seeded" not in request.fixturenames:
        return
    stocker: Stocker = request.getfixturevalue("seeded")
    wanted = request.getfixturevalue("theme") if "theme" in request.fixturenames else "light"
    if theme_of(stocker) != wanted:
        set_theme(stocker, wanted)
