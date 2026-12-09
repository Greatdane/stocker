"""Signing in and out, every section of Settings, and the four first steps, in a real
browser.

A password, a session's cookie, an access token and a source's key are at stake here. No assertion
holds one of them: each is looked for where it must not be, and only whether it was
found is asserted, so that a test that fails says nothing of it.
"""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

import pytest
from harness import (
    PLAIN,
    THEMES,
    WIDTHS,
    Stocker,
    never_logged,
    open_page,
    set_theme,
    start_stocker,
    theme_of,
)
from pages import (
    COIN,
    PAGES,
    PORTFOLIO,
    WATCHLIST,
    Seed,
    address,
    answered,
    as_the_browser_writes,
    colour_of,
    inside,
    scrolls_sideways,
)
from playwright.sync_api import Browser, Locator, Page

from stocker.services.access import SESSION_COOKIE
from stocker.web.look import DARK, LIGHT
from stocker.web.settings_view import SECTIONS

pytestmark = pytest.mark.browser

PHONE = 375
PAGE_TOKEN = {"light": LIGHT["page"], "dark": DARK["page"]}
# Each theme at each width: all of one theme first, so that it is set once.
LOOKS = [(theme, width) for theme in THEMES for width in WIDTHS]
# Typed where the password is asked for, and not it. A neutral name, for the hook that
# looks for secrets.
OTHER = "not the made-up one"
# What a browser says of a page that was answered 401, and all it says.
REFUSED = "console error: Failed to load resource: the server responded with a status of 401"
# The ids a locked stocker gives what a command put in. Nobody signed out is told
# whether they are right: every address is sent to sign in, whatever it names.
SOME = Seed(demo_a=1, demo_b=2, coin=3, portfolio=1, watchlist=1)
# Typed where a source's key is asked for. A neutral name again.
SAMPLE_VALUE = "SAMPLE_VALUE"
# The folder that stands two made-up sources in for the real ones, in a stocker started
# with it on its path.
MADE_UP_SOURCES = Path(__file__).parent / "made_up_sources"
KEYED_SOURCE, OPEN_SOURCE = "Made-up keyed source", "Made-up open source"
# The length of an access token, and what it begins with.
TOKEN_LENGTH = 47
TOKEN_BEGINS = "stk_"
SETUP_TITLES = (
    "The currency totals are shown in",
    "Your time zone",
    "Light or dark, and your first portfolio",
    "Optional: where alerts are sent, and keys",
)


def _in_theme(stocker: Stocker, theme: str) -> None:
    """Give ``stocker`` the theme, through the harness, unless it has it."""
    if theme_of(stocker) != theme:
        set_theme(stocker, theme)


def _sign_in_address(stocker: Stocker, path: str) -> str:
    """Where someone who asked for ``path`` signed out is sent."""
    if path == "/":
        return f"{stocker.url}/login"
    return f"{stocker.url}/login?next={quote(path, safe='')}"


def _type_password(page: Page, typed: str) -> None:
    """Type into the sign-in page's one field and send it. A plain form: the page goes.

    The field is waited for first, by itself: were it not there, what is said of the
    wait names the field, and not what was to be typed into it.
    """
    field = page.get_by_label("Password", exact=True)
    field.wait_for()
    field.fill(typed)
    with page.expect_event("load"):
        page.get_by_role("button", name="Sign in", exact=True).click()
    page.wait_for_load_state("networkidle")


def _has(page: Page, text: str) -> bool:
    """Whether ``text`` is anywhere in the page as it now is, or in its address, or in
    anything the browser said about it. Asserted on alone, so that a failure does not
    print what was looked for: ``shown = _has(page, text)``, then ``assert not shown``."""
    in_a_field: bool = page.evaluate(
        "text => [...document.querySelectorAll('input, textarea')]"
        ".some(field => field.value.includes(text))",
        text,
    )
    said: list[str] = page.problems
    return (
        in_a_field
        or text in page.content()
        or text in page.url
        or any(text in problem for problem in said)
    )


def _signed_in(chromium: Browser, stocker: Stocker, path: str, width: int) -> Page:
    """``path`` of a locked stocker, opened by signing in on the way."""
    page = open_page(chromium, stocker, path, width=width)
    _type_password(page, PLAIN)
    return page


def _cookies(page: Page) -> list[str]:
    """The names of the cookies this browser holds. Never what one holds."""
    return [str(cookie.get("name")) for cookie in page.context.cookies()]


def _clicked_through(page: Page, button: Locator) -> None:
    """Click a plain form's button, and wait for the page it is answered with."""
    with page.expect_event("load"):
        button.click()
    page.wait_for_load_state("networkidle")


# --- signing in and out ----------------------------------------------------------------


@pytest.mark.parametrize(("theme_name", "width"), LOOKS)
def test_a_locked_stocker_opens_on_the_sign_in_page_and_nothing_else(
    theme_name: str, width: int, locked: Stocker, chromium: Browser
) -> None:
    _in_theme(locked, theme_name)

    for path in PAGES:
        asked = address(path, SOME)
        page = open_page(chromium, locked, asked, width=width)

        assert page.url == _sign_in_address(locked, asked)
        assert page.status == 200
        assert page.problems == []
        assert not scrolls_sideways(page)
        # The one field and its button, and nothing that leads anywhere else.
        assert page.locator("input:not([type=hidden])").count() == 1
        assert page.get_by_label("Password", exact=True).get_attribute("type") == "password"
        assert page.locator("a, nav, header").count() == 0
        assert inside(page, page.locator("main .sheet"))
        page.context.close()

    # What anyone may have: whether it is up, and how it looks. Nothing of the API.
    page = open_page(chromium, locked, "/login", width=width)
    assert page.loaded["/static/css/app.css"] == 200
    assert page.loaded["/chrome/look.css"] == 200
    assert colour_of(page, "body", "background-color") == as_the_browser_writes(
        PAGE_TOKEN[theme_name]
    )
    assert page.request.get(f"{locked.url}/healthz").status == 200
    assert page.request.get(f"{locked.url}/api/v1/notifications").status == 401


@pytest.mark.parametrize(("theme_name", "width"), LOOKS)
def test_the_right_password_takes_you_to_where_you_were_going(
    theme_name: str, width: int, locked: Stocker, chromium: Browser
) -> None:
    _in_theme(locked, theme_name)
    page = open_page(chromium, locked, "/holdings", width=width)
    assert page.url == _sign_in_address(locked, "/holdings")

    _type_password(page, PLAIN)

    assert page.url == f"{locked.url}/holdings"
    assert page.locator("main").get_by_role("link", name="Made-up Company A").count() >= 1
    assert page.get_by_role("button", name="Sign out", exact=True).is_visible()
    assert not scrolls_sideways(page)
    # The sign-in is one cookie, which no script on a page can read and no other
    # site's form carries.
    kept = [
        (cookie.get("name"), cookie.get("httpOnly"), cookie.get("sameSite"), cookie.get("path"))
        for cookie in page.context.cookies()
    ]
    assert kept == [(SESSION_COOKIE, True, "Lax", "/")]
    assert page.evaluate("document.cookie") == ""
    shown = _has(page, PLAIN)
    assert not shown

    # Settings says a password is set, and how one is; never what it is.
    page.goto(f"{locked.url}/settings")
    page.wait_for_load_state("networkidle")
    assert "A password is set." in page.locator("#access-panel").inner_text()
    shown = _has(page, PLAIN)
    assert not shown
    assert page.problems == []


@pytest.mark.parametrize(("theme_name", "width"), LOOKS)
def test_a_wrong_password_says_so_and_types_nothing_back(
    theme_name: str, width: int, locked: Stocker, chromium: Browser
) -> None:
    _in_theme(locked, theme_name)
    page = open_page(chromium, locked, "/holdings", width=width)

    _type_password(page, OTHER)

    assert page.url == f"{locked.url}/login"
    field = page.get_by_label("Password", exact=True)
    assert field.input_value() == ""
    assert field.get_attribute("aria-invalid") == "true"
    assert page.get_by_role("alert").inner_text() == "That is not the password."
    shown = _has(page, OTHER)
    assert not shown
    assert not scrolls_sideways(page) and inside(page, page.get_by_role("alert"))
    said: list[str] = page.problems
    assert len(said) == 1 and said[0].startswith(REFUSED)
    assert _cookies(page) == []

    # Where they were going is still known, and the right password still takes them
    # there. It also clears the count of wrong ones, which the tests share.
    _type_password(page, PLAIN)
    assert page.url == f"{locked.url}/holdings"


def _sign_ins_are_forgotten(stocker: Stocker) -> None:
    """Every sign-in of this stocker has run out: as time does it, from outside."""
    with closing(sqlite3.connect(stocker.data_dir / "stocker.db", timeout=30)) as database:
        database.execute("DELETE FROM sessions")
        database.commit()


@pytest.mark.parametrize(("theme_name", "width"), LOOKS)
def test_a_session_that_ran_out_under_an_open_page_goes_to_sign_in_and_back(
    theme_name: str, width: int, locked: Stocker, chromium: Browser
) -> None:
    _in_theme(locked, theme_name)
    page = _signed_in(chromium, locked, "/watchlists", width)
    page.get_by_role("navigation", name="Which list is shown").get_by_role(
        "link", name=re.compile(rf"^{WATCHLIST} \(\d+\)$")
    ).click()
    page.wait_for_url(re.compile(r"[?&]list=\d+"))
    page.wait_for_load_state("networkidle")
    where = page.url.removeprefix(locked.url)
    row = page.locator("#watchlist-table tbody").filter(has_text=COIN)
    assert row.count() == 1

    _sign_ins_are_forgotten(locked)
    # The row's own button, which asks without the page going anywhere.
    row.get_by_role("button", name=f"Remove {COIN} from {WATCHLIST}", exact=True).click()
    page.wait_for_url(re.compile(r"/login"))
    page.wait_for_load_state("networkidle")

    assert page.url == _sign_in_address(locked, where)
    assert not scrolls_sideways(page)

    _type_password(page, PLAIN)

    # Back at the list, and what was refused changed nothing: the coin is still on it.
    assert page.url == f"{locked.url}{where}"
    assert page.locator("#watchlist-table tbody").filter(has_text=COIN).count() == 1
    shown = _has(page, PLAIN)
    assert not shown


@pytest.mark.parametrize(("theme_name", "width"), LOOKS)
def test_signing_out_closes_the_pages(
    theme_name: str, width: int, locked: Stocker, chromium: Browser
) -> None:
    _in_theme(locked, theme_name)
    page = _signed_in(chromium, locked, "/holdings", width)
    # The same browser has Alerts open too, in another window.
    other = page.context.new_page()
    other.goto(f"{locked.url}/alerts")
    other.wait_for_load_state("networkidle")
    assert other.url == f"{locked.url}/alerts"
    kept = page.context.cookies()

    _clicked_through(page, page.get_by_role("button", name="Sign out", exact=True))

    assert page.url == f"{locked.url}/login"
    assert _cookies(page) == []
    for path in ("/", "/holdings", "/settings"):
        page.goto(f"{locked.url}{path}")
        assert page.url == _sign_in_address(locked, path)
    # The cookie it had opens nothing any more, were it put back.
    page.context.add_cookies(kept)
    page.goto(f"{locked.url}/holdings")
    assert page.url == _sign_in_address(locked, "/holdings")
    page.context.clear_cookies()

    # The window left open: a plain form sent from it is answered with a way to sign
    # in, and signing in goes back to where it was.
    _clicked_through(other, other.get_by_role("button", name="Sign out", exact=True))
    assert other.get_by_role("alert").count() == 1
    assert not scrolls_sideways(other)
    _clicked_through(other, other.get_by_role("link", name="Sign in", exact=True))
    assert other.url == _sign_in_address(locked, "/alerts")
    _type_password(other, PLAIN)
    assert other.url == f"{locked.url}/alerts"


# --- Settings --------------------------------------------------------------------------


def _saved(page: Page, part: str) -> None:
    """Press Save in one section's form, and wait for it to say it was saved."""
    page.locator(f"{part} form").get_by_role("button", name="Save", exact=True).click()
    page.locator(f"{part} .said").get_by_text("Saved.", exact=True).wait_for()
    answered(page)


@pytest.mark.parametrize("width", WIDTHS)
def test_every_settings_section_fits_and_saves(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, fresh_seeded, "/settings", width=width)

    ids = [section.id for section in SECTIONS]
    assert len(ids) == 8
    assert page.locator(".settings > section").evaluate_all("all => all.map(one => one.id)") == ids
    assert not scrolls_sideways(page)
    for one in ids:
        section = page.locator(f"section#{one}")
        assert section.get_by_role("heading", level=2).is_visible()
        assert inside(page, section), one
        # Nothing in it is wider than it, but what is made to scroll in its own box.
        assert section.evaluate("one => one.scrollWidth <= one.clientWidth"), one

    # What the pages show: the line for shares you sold, off.
    page.locator("#settings-shows").get_by_label("Show the line for shares you sold").uncheck()
    _saved(page, "#settings-shows")
    # New alerts, as H7 has them: keep alerting, 2.5 percent, 90 minutes.
    alerts = page.locator("#settings-alerts")
    alerts.get_by_label("Keep alerting", exact=True).check()
    alerts.get_by_label("How far back before it can fire again").fill("2.5")
    alerts.get_by_label("At least this long between two firings").fill("90")
    _saved(page, "#settings-alerts")
    # Look and times: a time zone alone is answered in place.
    look = page.locator("#settings-look")
    look.get_by_label("Time zone", exact=True).fill("America/Lima")
    _saved(page, "#settings-look")
    # The theme changes every colour, so the whole page is loaded again.
    with page.expect_event("load"):
        look.get_by_label("Dark", exact=True).check()
        look.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_load_state("networkidle")
    assert page.url == f"{fresh_seeded.url}/settings#look"
    # Dark because Settings says so: this window's device still prefers light.
    assert not page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
    assert colour_of(page, "body", "background-color") == as_the_browser_writes(DARK["page"])
    assert page.problems == []

    # The harness is told, and the page is opened again as a device that prefers dark.
    set_theme(fresh_seeded, "dark")
    again = open_page(chromium, fresh_seeded, "/settings", width=width)
    assert again.locator("#settings-look input[name=theme][value=dark]").is_checked()
    assert again.get_by_label("Time zone", exact=True).input_value() == "America/Lima"
    assert not again.get_by_label("Show the line for shares you sold").is_checked()
    assert again.locator("#settings-alerts input[name=after_fire][value=keep]").is_checked()
    assert again.get_by_label("How far back before it can fire again").input_value() == "2.5"
    assert again.get_by_label("At least this long between two firings").input_value() == "90"
    assert colour_of(again, "body", "background-color") == as_the_browser_writes(DARK["page"])
    assert not scrolls_sideways(again)
    for one in ids:
        assert inside(again, again.locator(f"section#{one}")), one
    stored = fresh_seeded.cli("settings")
    assert "The theme is dark." in stored
    assert "Times are shown in the time zone America/Lima." in stored
    assert "The line for shares you sold is hidden." in stored
    assert "A new alert keeps alerting." in stored
    assert "moved back by 2.5%, and fires no sooner than 90 minutes" in stored


@pytest.mark.parametrize("width", WIDTHS)
def test_a_token_is_shown_once(width: int, fresh_seeded: Stocker, chromium: Browser) -> None:
    page = open_page(chromium, fresh_seeded, "/settings", width=width)
    panel = page.locator("#access-panel")
    assert panel.get_by_text("No tokens yet.", exact=True).is_visible()

    panel.get_by_label("Name of a new token").fill("Home script")
    panel.get_by_role("button", name="Make a token", exact=True).click()
    made = panel.locator(".made")
    made.wait_for()
    answered(page)

    token = made.locator("code").first.inner_text()
    never_logged(fresh_seeded, token)
    # Each looked at by itself: a failure says a length or a yes, and not the token.
    length, begins = len(token), token.startswith(TOKEN_BEGINS)
    assert length == TOKEN_LENGTH
    assert begins
    header_is_it = made.locator("code").nth(1).inner_text() == f"Authorization: Bearer {token}"
    assert header_is_it
    assert made.get_by_text("Copy it now. It is not shown again.", exact=True).is_visible()
    assert inside(page, made) and not scrolls_sideways(page)
    for code in made.locator("code").all():
        assert inside(page, code)
    # It came in the answer, and the address never had it.
    in_the_address = token in page.url
    assert not in_the_address
    assert page.problems == []

    again = open_page(chromium, fresh_seeded, "/settings", width=width)

    assert again.locator("#access-panel .made").count() == 0
    shown_again = _has(again, token)
    assert not shown_again
    (row,) = again.locator("#access-panel .tokens .row").all()
    assert row.locator(".who").inner_text() == "Home script"
    only_the_last_four = row.locator("code").inner_text() == f"…{token[-4:]}"
    assert only_the_last_four
    assert inside(again, row) and not scrolls_sideways(again)


@pytest.fixture
def keyed_sources(tmp_path: Path) -> Iterator[Stocker]:
    """A new stocker whose only sources are two made-up ones, one of which needs a key:
    the made-up source of every other test needs none, and has no field for one.

    None of the sources a person has is in it, so nothing it does can reach one,
    whatever a client makes of a proxy: ``made_up_sources`` puts the two in their
    place, in the stocker under test and in no other.
    """
    yield from start_stocker(
        tmp_path / "data", STOCKER_PROVIDER="yfinance", PYTHONPATH=str(MADE_UP_SOURCES)
    )


@pytest.mark.parametrize("width", WIDTHS)
def test_a_saved_key_is_never_shown_again(
    width: int, keyed_sources: Stocker, chromium: Browser
) -> None:
    never_logged(keyed_sources, SAMPLE_VALUE)
    page = open_page(chromium, keyed_sources, "/settings#sources", width=width)
    # Only the made-up two: no source a person has is there to be asked.
    rows = page.locator("#sources .source-row")
    assert rows.locator(".who").all_inner_texts() == [KEYED_SOURCE, OPEN_SOURCE]
    asking = rows.filter(has=page.locator("input[name=key]"))
    assert asking.count() == 1
    row = page.locator(f"#{asking.first.get_attribute('id')}")
    assert row.locator(".status").inner_text() == "needs a key"
    assert row.locator(".key-said").inner_text() == "No key"
    field = row.locator("input[name=key]")
    assert field.get_attribute("type") == "password"

    field.fill(SAMPLE_VALUE)
    row.get_by_role("button", name="Save the key", exact=True).click()
    told = row.locator(".told")
    told.wait_for()
    answered(page)

    # It is saved, and tried at once: the try reached nobody, and says so.
    said = told.locator("p").all_inner_texts()
    assert said == [
        f"Saved the key for {KEYED_SOURCE}.",
        "Nothing could be checked just now. Try it again later.",
    ]
    assert row.locator(".status").inner_text() != "needs a key"

    def only_its_end(page: Page) -> None:
        row = page.locator(f"#{asking.first.get_attribute('id')}")
        shown = _has(page, SAMPLE_VALUE)
        assert not shown
        # The field for a new one is empty, and of the saved one only the end is said.
        assert row.get_by_label("A new key", exact=True).input_value() == ""
        end_is_said = SAMPLE_VALUE[-4:] in row.locator(".key-said").inner_text()
        assert end_is_said
        assert row.get_by_role("button", name="Forget the key", exact=True).is_visible()
        assert inside(page, row) and not scrolls_sideways(page)

    only_its_end(page)
    assert page.url == f"{keyed_sources.url}/settings#sources"
    assert page.problems == []
    again = open_page(chromium, keyed_sources, "/settings#sources", width=width)
    only_its_end(again)
    assert again.problems == []
    # Nor is it in an export that was not asked to hold it.
    data = again.locator("#settings-data")
    with_the_keys = data.get_by_label("Include the addresses of saved places and the saved keys")
    assert not with_the_keys.is_checked()
    with again.expect_download() as given:
        data.get_by_role("button", name="Download an export", exact=True).click()
    in_the_export = SAMPLE_VALUE.encode() in Path(given.value.path()).read_bytes()
    assert not in_the_export
    # One that was asked to has it, as it was typed: so the look above could have found it.
    with_the_keys.check()
    with again.expect_download() as given:
        data.get_by_role("button", name="Download an export", exact=True).click()
    in_the_export = SAMPLE_VALUE.encode() in Path(given.value.path()).read_bytes()
    assert in_the_export


@pytest.mark.parametrize("width", WIDTHS)
def test_this_install_shows_the_version(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, "/settings#install", width=width)

    row = page.locator("#install .install .row").filter(has_text="The version of stocker")
    assert row.locator(".note").inner_text() == "0.1.0"
    assert metadata.version("stocker") == "0.1.0"
    assert row.locator(".note").is_visible()
    assert inside(page, page.locator("section#install")) and not scrolls_sideways(page)
    assert colour_of(page, "body", "background-color") == as_the_browser_writes(PAGE_TOKEN[theme])


# --- the first steps -------------------------------------------------------------------


def _step_path(step: int) -> str:
    return "/setup" if step == 1 else f"/setup?step={step}"


def _step_address(stocker: Stocker, step: int) -> str:
    return f"{stocker.url}{_step_path(step)}"


def _dashboard(page: Page) -> bool:
    """Whether the page is the dashboard and not a first step."""
    here: bool = page.locator(".nav a[aria-current=page]").inner_text() == "Dashboard"
    return here and page.locator(".setup").count() == 0


@pytest.mark.parametrize("width", WIDTHS)
def test_a_new_stocker_opens_on_the_first_steps(
    width: int, new_stocker: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, new_stocker, "/", width=width)
    assert page.url == f"{new_stocker.url}/setup"
    page.context.close()

    # Light first: a theme that was set is a setting of theirs, and the steps are
    # offered no more, though each can still be opened.
    for theme_name in THEMES:
        _in_theme(new_stocker, theme_name)
        for step, title in enumerate(SETUP_TITLES, start=1):
            page = open_page(chromium, new_stocker, _step_path(step), width=width)

            assert page.status == 200
            assert page.locator(".setup .count").inner_text() == f"Step {step} of 4"
            assert page.get_by_role("heading", level=1).inner_text() == title
            assert not scrolls_sideways(page)
            assert inside(page, page.locator(".setup"))
            for part in page.locator(".setup .btn, .setup .skips .act, .setup .input").all():
                if part.is_visible():
                    assert inside(page, part), f"step {step}"
            assert colour_of(page, "body", "background-color") == as_the_browser_writes(
                PAGE_TOKEN[theme_name]
            )
            assert page.problems == []
            page.context.close()
    assert open_page(chromium, new_stocker, "/setup?step=5", width=width).status == 404


@pytest.mark.parametrize("width", WIDTHS)
def test_the_four_steps_end_on_a_dashboard_with_a_portfolio(
    width: int, new_stocker: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, new_stocker, "/", width=width)
    setup = page.locator(".setup")
    go_on = setup.get_by_role("button", name="Save and go on", exact=True)

    setup.locator("input[name=display][value=GBP]").check()
    _clicked_through(page, go_on)
    assert page.url == _step_address(new_stocker, 2)

    page.get_by_label("Time zone", exact=True).fill("Europe/London")
    _clicked_through(page, go_on)
    assert page.url == _step_address(new_stocker, 3)

    # A first portfolio is offered by name, worked out first in, first out.
    assert page.get_by_label("Your first portfolio").input_value() == PORTFOLIO
    assert setup.locator("input[name=cost_method][value=fifo]").is_checked()
    _clicked_through(page, go_on)
    assert page.url == _step_address(new_stocker, 4)

    # No place to send alerts is saved yet, and the step says so.
    assert setup.get_by_text("Nowhere yet. Alerts only show up under the bell.").is_visible()
    assert not scrolls_sideways(page)
    _clicked_through(page, setup.get_by_role("button", name="Finish", exact=True))

    assert page.url == f"{new_stocker.url}/"
    assert _dashboard(page)
    assert PORTFOLIO in page.locator("main").inner_text()
    assert page.problems == []
    # The steps are not offered again.
    page.goto(f"{new_stocker.url}/")
    page.wait_for_load_state("networkidle")
    assert page.url == f"{new_stocker.url}/"
    assert page.locator("a[href^='/setup']").count() == 0
    stored = new_stocker.cli("settings")
    assert "Holdings and gains are shown in GBP." in stored
    assert "Times are shown in the time zone Europe/London." in stored
    assert "The theme is light." in stored
    listed = new_stocker.cli("portfolio", "list")
    assert PORTFOLIO in listed and "first in, first out" in listed.lower()
    page.goto(f"{new_stocker.url}/settings")
    page.wait_for_load_state("networkidle")
    assert page.locator("#notifiers-panel .notifier-row").count() == 0


@pytest.mark.parametrize("width", WIDTHS)
def test_skipping_every_step_is_one_click_each(
    width: int, new_stocker: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, new_stocker, "/", width=width)

    for step in (2, 3, 4):
        skip = page.locator(".setup .skips").get_by_role("link", name="Skip this step", exact=True)
        assert inside(page, skip)
        _clicked_through(page, skip)
        assert page.url == _step_address(new_stocker, step)
    # The last has nothing to skip to: it is finished.
    assert page.locator(".setup .skips").count() == 0
    _clicked_through(page, page.locator(".setup").get_by_role("button", name="Finish", exact=True))

    assert page.url == f"{new_stocker.url}/"
    assert _dashboard(page)
    assert page.problems == []
    # Nothing was stored on the way but that the steps are done.
    assert "There are no portfolios yet." in new_stocker.cli("portfolio", "list")
    assert "The theme is light." in new_stocker.cli("settings")
    page.goto(f"{new_stocker.url}/")
    assert page.url == f"{new_stocker.url}/"


@pytest.mark.parametrize("width", WIDTHS)
def test_skipping_the_rest_is_one_click(
    width: int, new_stocker: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, new_stocker, "/", width=width)

    rest = page.locator(".setup .skips").get_by_role("button", name="Skip the rest", exact=True)
    assert inside(page, rest)
    _clicked_through(page, rest)

    assert page.url == f"{new_stocker.url}/"
    assert _dashboard(page)
    page.goto(f"{new_stocker.url}/")
    assert page.url == f"{new_stocker.url}/"
    assert "There are no portfolios yet." in new_stocker.cli("portfolio", "list")
