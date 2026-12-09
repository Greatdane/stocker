"""Every page, opened in a real browser at phone and laptop width, in both themes."""

import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import harness
import pytest
from harness import (
    PLAIN,
    WIDTHS,
    Stocker,
    free_port,
    never_logged,
    open_page,
    setting,
    start_seeded,
    start_stocker,
)
from pages import PAGES, address, colour_of, contrast, scrolls_sideways, seed_of
from playwright.sync_api import Browser

from stocker.web.look import DARK, LIGHT

pytestmark = pytest.mark.browser

# What the browser's own parts are drawn in, as it reports it: only the dark theme says.
COLOR_SCHEME = {"light": "normal", "dark": "dark"}
PAGE_TOKEN = {"light": LIGHT["page"], "dark": DARK["page"]}


def _as_the_browser_writes(colour: str) -> str:
    """``#f4f6f8`` as ``rgb(244, 246, 248)``."""
    red, green, blue = (int(colour[at : at + 2], 16) for at in (1, 3, 5))
    return f"rgb({red}, {green}, {blue})"


def test_the_harness_never_takes_port_8080(tmp_path: Path) -> None:
    offered = iter([8080, 8080, 49200])

    assert free_port(lambda: next(offered)) == 49200
    assert free_port() != 8080
    with pytest.raises(ValueError, match="8080"):
        next(start_stocker(tmp_path / "data", STOCKER_PORT="8080"))
    assert not (tmp_path / "data").exists()


def test_a_stocker_started_without_its_stylesheet_is_named_as_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(harness, "STYLESHEET", tmp_path / "app.css")

    with pytest.raises(RuntimeError) as failed:
        next(start_stocker(tmp_path / "data"))

    said = str(failed.value)
    assert said == harness.NO_STYLESHEET
    assert "scripts/fetch_tailwind.sh" in said
    assert "bin/tailwindcss -i src/stocker/web/static/css/input.css" in said
    assert said.count(". ") == 0 and said.endswith(".")


def test_there_are_twelve_pages_and_each_is_named_once() -> None:
    assert len(PAGES) == 12
    assert len(set(PAGES)) == 12


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize("width", WIDTHS)
def test_a_page_fits_its_width_and_loads_only_from_here(
    path: str, width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, address(path, seed_of(seeded)), width=width)

    assert page.status == 200
    assert not scrolls_sideways(page)
    assert page.problems == []
    # The theme is the stylesheet's, asked for by every page: <html> says nothing of it.
    assert page.loaded["/static/css/app.css"] == 200
    assert page.loaded["/chrome/look.css"] == 200
    assert sorted(page.evaluate("document.documentElement.getAttributeNames()")) == ["dir", "lang"]
    assert (
        page.evaluate("getComputedStyle(document.documentElement).colorScheme")
        == COLOR_SCHEME[theme]
    )
    assert colour_of(page, "body", "background-color") == _as_the_browser_writes(PAGE_TOKEN[theme])
    assert contrast(page, "body") >= 7


def test_the_two_themes_do_not_share_a_page_colour() -> None:
    assert PAGE_TOKEN["light"] != PAGE_TOKEN["dark"]


@pytest.mark.parametrize("width", WIDTHS)
def test_the_dashboard_shows_the_seeds_totals(
    width: int, seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, "/", width=width)

    totals = page.locator("#totals").inner_text()
    for figure in ("£1,100.00", "£120.00", "12.24%", "£12.00"):
        assert figure in totals
    # DEMO.A is pinned, and its day's change is J9's.
    pinned = page.locator("#pins").inner_text()
    assert "Made-up Company A" in pinned
    assert "2.04%" in pinned


# --- the harness itself: what the tests above lean on ----------------------------------


def test_a_page_that_asks_elsewhere_or_is_not_there_is_a_problem(
    seeded: Stocker, chromium: Browser
) -> None:
    missing = open_page(chromium, seeded, "/no-such-page", width=375)
    assert missing.status == 404
    assert any(problem.startswith("console error") for problem in missing.problems)

    page = open_page(chromium, seeded, "/alerts", width=375)
    assert page.problems == []
    # A port nothing listens on, on this machine: nothing leaves it.
    elsewhere = f"http://127.0.0.1:{free_port()}"
    page.evaluate("address => fetch(address).catch(() => null)", f"{elsewhere}/x")
    assert f"a request to another origin: {elsewhere}" in page.problems
    assert any(problem.startswith("a request that failed") for problem in page.problems)


def test_a_page_wider_than_its_window_is_seen_to_scroll_sideways(
    seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, "/alerts", width=375)
    assert not scrolls_sideways(page)

    page.evaluate(
        "() => { const wide = document.createElement('div'); wide.style.width = '600px';"
        " wide.textContent = 'x'; document.querySelector('main').append(wide); }"
    )

    assert scrolls_sideways(page)


def test_contrast_is_one_for_the_same_colour_and_twenty_one_for_black_on_white(
    seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, "/alerts", width=375)
    page.evaluate(
        "() => { document.body.innerHTML ="
        ' \'<p id="a">x</p><div id="b"><p>x</p></div><p id="c">x</p>\';'
        " const style = (id, text, behind) => { const at = document.getElementById(id);"
        " at.style.color = text; at.style.backgroundColor = behind; };"
        " style('a', '#000000', '#ffffff'); style('b', '#777777', '#777777');"
        " style('c', 'rgba(0, 0, 0, 0.5)', '#ffffff'); }"
    )

    assert contrast(page, "#a") == 21
    # The paragraph has no background of its own: the one behind it counts.
    assert contrast(page, "#b p") == 1
    # Half-see-through black on white is the grey the two make.
    assert 3 < contrast(page, "#c") < 6


def test_a_setting_is_put_back_and_the_page_is_opened_in_its_theme(
    seeded: Stocker, chromium: Browser
) -> None:
    before = seeded.cli("settings")
    assert "The theme is light." in before
    assert "A rise is shown in green and a fall in red." in before

    with setting(seeded, "theme", "dark"), setting(seeded, "colours", "red-up"):
        inside = seeded.cli("settings")
        assert "The theme is dark." in inside
        assert "A rise is shown in red and a fall in green." in inside
        page = open_page(chromium, seeded, "/alerts", width=375)
        assert page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")

    assert seeded.cli("settings") == before
    page = open_page(chromium, seeded, "/alerts", width=375)
    assert not page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
    with pytest.raises(ValueError, match="count-dividends is not put back"):
        setting(seeded, "count-dividends", "on").__enter__()
    # One that is given nothing to set is told so, before any command is run.
    with pytest.raises(ValueError, match="what to set theme to"):
        setting(seeded, "theme").__enter__()
    with pytest.raises(ValueError, match="the name of a setting"):
        setting(seeded).__enter__()
    assert seeded.cli("settings") == before


def test_a_command_that_fails_says_what_it_printed(seeded: Stocker) -> None:
    with pytest.raises(harness.CommandFailed, match="There is no portfolio called Nowhere"):
        seeded.cli("trade", "list", "Nowhere")


def test_a_stocker_that_logged_a_traceback_fails_when_it_stops(tmp_path: Path) -> None:
    running = start_stocker(tmp_path / "data")
    next(running)
    log = tmp_path / "data.log"
    with log.open("a") as written:
        written.write("Traceback (most recent call last):\n  made up for this test\n")

    with pytest.raises(AssertionError, match="logged a traceback"):
        next(running, None)


def test_a_stocker_that_logged_the_password_fails_when_it_stops_and_does_not_repeat_it(
    tmp_path: Path,
) -> None:
    running = start_stocker(tmp_path / "data")
    next(running)
    with (tmp_path / "data.log").open("a") as written:
        written.write(f"made up for this test: {PLAIN}\n")

    with pytest.raises(AssertionError, match="never to be logged") as failed:
        next(running, None)
    repeated = PLAIN in str(failed.value)
    assert not repeated


def test_a_stocker_that_logged_what_a_test_said_never_to_fails_when_it_stops(
    tmp_path: Path,
) -> None:
    running = start_stocker(tmp_path / "data")
    stocker = next(running)
    never_logged(stocker, "made up, with a space")
    with (tmp_path / "data.log").open("a") as written:
        # As an address would hold it.
        written.write('"GET /somewhere?next=made+up%2C+with+a+space HTTP/1.1" 200 OK\n')

    with pytest.raises(AssertionError, match="never to be logged"):
        next(running, None)

    # What one stocker was told is not asked of the next in the same folder.
    again = start_stocker(tmp_path / "data")
    next(again)
    (tmp_path / "data.log").write_text("")
    assert next(again, None) is None


def test_a_stocker_whose_seeding_fails_is_stopped_there_and_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Something else still holds what started the stocker, as a traceback can: so that
    # nothing but ``start_seeded`` itself can be what stops the child.
    held: list[Iterator[Stocker]] = []
    started: list[Stocker] = []

    def start_and_hold(tmp: Path, **env: str) -> Iterator[Stocker]:
        held.append(start_stocker(tmp, **env))
        return held[-1]

    def seed(stocker: Stocker) -> None:
        started.append(stocker)
        raise RuntimeError("made up for this test")

    monkeypatch.setattr(harness, "start_stocker", start_and_hold)
    try:
        with pytest.raises(RuntimeError, match="made up for this test"):
            next(start_seeded(tmp_path / "data", seed))

        (stocker,) = started
        with pytest.raises(urllib.error.URLError):
            urllib.request.urlopen(f"{stocker.url}/healthz", timeout=2)
    finally:
        for running in held:
            running.close()  # type: ignore[attr-defined]


def test_a_stocker_that_is_seeded_is_handed_over_seeded_and_stopped_after(tmp_path: Path) -> None:
    running = start_seeded(tmp_path / "data", lambda stocker: stocker.cli("portfolio", "add", "X"))
    stocker = next(running)
    assert "X" in stocker.cli("portfolio", "list")

    assert next(running, None) is None
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"{stocker.url}/healthz", timeout=2)


def test_a_fresh_seed_is_its_own_and_knows_its_ids(
    fresh_seeded: Stocker, seeded: Stocker, chromium: Browser
) -> None:
    assert fresh_seeded.data_dir != seeded.data_dir
    assert fresh_seeded.url != seeded.url
    found = seed_of(fresh_seeded)
    assert len({found.demo_a, found.demo_b, found.coin}) == 3

    page = open_page(chromium, fresh_seeded, f"/stocks/{found.coin}", width=1280)

    assert "Made-up Coin" in page.locator("main").inner_text()


def test_a_new_stocker_opens_on_its_first_steps(new_stocker: Stocker, chromium: Browser) -> None:
    page = open_page(chromium, new_stocker, "/", width=375)

    assert page.url == f"{new_stocker.url}/setup"
    assert page.problems == []


def test_a_locked_stocker_is_seeded_before_anyone_signs_in(
    locked: Stocker, chromium: Browser
) -> None:
    assert "DEMO-USD" in locked.cli("watchlist", "show", "Watching")
    assert PLAIN not in repr(locked)

    page = open_page(chromium, locked, "/holdings", width=375)

    assert page.url.startswith(f"{locked.url}/login")
    assert page.get_by_label("Password").count() == 1
