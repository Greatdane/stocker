"""Alerts in a real browser: the track, the question before a target already met, a
fire that reaches the bell and the log, the log and the notifier forms on a phone, and
what changing or deleting an alert leaves open: every form but its own.

Every price is made up (J12). The stocker checks its alerts every 30 seconds, and the
fires here are real ones: nothing is written into its database from outside.
"""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from harness import (
    THEMES,
    WIDTHS,
    Stocker,
    free_port,
    never_logged,
    open_page,
    setting,
    start_stocker,
)
from pages import (
    LOG,
    add_alert,
    add_webhook,
    answered,
    inside,
    log_rows,
    open_alert_form,
    scrolls_sideways,
    seed,
    seed_of,
    type_alert_price,
    type_into,
    unread,
    wait_for_fire,
)
from playwright.sync_api import Browser, Locator, Page

pytestmark = pytest.mark.browser

PHONE = 375
# The last part of a made-up webhook's address: what must never be shown again. A
# neutral name, for the hook that looks for secrets.
SAMPLE_VALUE = "SAMPLE_VALUE"
# How long the bell may take to say what the log already has: it asks every 60 seconds.
BELL_SECONDS = 70
# What each way of sending asks for, by the ``id`` of its field, beside the name.
FIELDS = {
    "ntfy": {"notifier-server", "notifier-topic"},
    "Email": {
        "notifier-smtp-host",
        "notifier-smtp-port",
        "notifier-smtp-user",
        "notifier-smtp-password",
        "notifier-email-from",
        "notifier-email-to",
    },
    "Telegram": {"notifier-bot-token", "notifier-chat-id"},
    "Webhook": {"notifier-webhook"},
    "Another service": {"notifier-address"},
}


def _nowhere() -> str:
    """The address of a webhook nothing listens at, on this machine: nothing leaves it."""
    return f"http://127.0.0.1:{free_port()}/{SAMPLE_VALUE}"


def _alert_rows(page: Page) -> Locator:
    return page.locator("#stock-alerts .targets > li")


@pytest.fixture(scope="module")
def lived_in(chromium: Browser, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Stocker]:
    """A stocker holding J10 in which things have happened, for reading only: a place
    to send alerts is saved, a webhook nothing listens at, and J12's alert that was
    already met (DEMO.A rises to €95.00) has fired, so the log has rows."""
    with contextmanager(start_stocker)(tmp_path_factory.mktemp("lived-in") / "data") as stocker:
        page = open_page(chromium, stocker, "/", width=1280)
        try:
            found = seed(page, stocker)
            add_webhook(page, "Made-up hook", _nowhere())
            add_alert(page, found.demo_a, direction="Rises to", price="95", confirm=True)
            wait_for_fire(page, stocker, more_than=0)
        finally:
            page.context.close()
        yield stocker


# --- the track -------------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_the_track_says_how_far_the_price_has_to_go(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
    alerts = page.locator("#stock-alerts")
    assert alerts.locator(".track").count() == 0

    # The form says what the target comes to in pounds, before anything is saved.
    form = open_alert_form(page)
    type_alert_price(page, form, "110")
    assert form.locator(".beside .hint").inner_text() == "≈ £93.50"
    assert inside(page, form) and not scrolls_sideways(page)
    form.get_by_role("button", name="Save alert", exact=True).click()
    form.wait_for(state="detached")
    answered(page)

    # J12: €10.00 to go, 10% of the price; held and rising, so it is a reminder to sell.
    track = alerts.locator(".track")
    assert track.locator(".to-go").inner_text() == "€10.00 to go before your sell reminder (10%)"
    assert track.locator(".to-go").is_visible()
    (row,) = _alert_rows(page).all()
    said = row.inner_text()
    assert "Sell when it rises to €110.00" in said
    assert "€10.00 away (10%)" in said and "Active" in said
    # What a share cost, the price now and the target are each marked on the line.
    assert track.locator("svg line.cost title").text_content() == "Cost €90.00"
    assert track.locator("svg circle.price title").text_content() == "Price €100.00"
    assert track.locator("svg line.target title").text_content() == "Sell €110.00"
    assert track.locator("svg text.lab").all_text_contents() == ["Cost €90.00", "Price €100.00"]
    # The price stands between what was paid and the target: 90, 100, 110. Each mark
    # is drawn: an upright has a height, and no width to speak of.
    marks = [
        track.locator(f"svg {mark}").bounding_box()
        for mark in ("line.cost", "circle.price", "line.target")
    ]
    assert all(box is not None and box["height"] > 0 for box in marks)
    middles = [box["x"] + box["width"] / 2 for box in marks if box is not None]
    assert len(middles) == 3 and middles == sorted(middles) and len(set(middles)) == 3
    rail = track.locator("svg line.rail").bounding_box()
    assert rail is not None and rail["x"] <= middles[0] and middles[2] <= rail["x"] + rail["width"]
    # The track is no wider than the column it is in, and neither is any of its words.
    column = alerts.bounding_box()
    assert column is not None
    for part in (track, track.locator("svg"), *track.locator("svg text.lab").all()):
        box = part.bounding_box()
        assert box is not None
        assert box["x"] >= column["x"] - 0.5
        assert box["x"] + box["width"] <= column["x"] + column["width"] + 0.5
        assert inside(page, part)
    assert not scrolls_sideways(page)
    assert page.problems == []

    # The Alerts page names the same alert the same way.
    listed = open_page(chromium, fresh_seeded, "/alerts", width=width)
    said = listed.locator("#alerts-list tbody").first.inner_text()
    assert "Sell €110.00" in said and "€10.00" in said and "10%" in said
    assert not scrolls_sideways(listed)


# --- a target already met --------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_a_target_already_met_is_asked_about_before_it_is_saved(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    stock = f"/stocks/{found.demo_a}"
    page = open_page(chromium, fresh_seeded, stock, width=width)

    # J12: DEMO.A is at €100.00, so "rises to €95.00" is met before it is saved.
    add_alert(page, found.demo_a, direction="Rises to", price="95")

    form = page.locator("#stock-alerts > .alert-form form")
    asked = form.locator(".confirm")
    assert asked.inner_text() == (
        "DEMO.A is already at €100.00, so this alert would fire at the first price it "
        "can be judged on. Price from Fake. Save it anyway?"
    )
    assert inside(page, asked) and not scrolls_sideways(page)
    assert form.get_by_role("button", name="Save alert", exact=True).count() == 0
    # Nothing was stored by asking: not on this page, and not for another that reads it.
    assert _alert_rows(page).count() == 0
    other = open_page(chromium, fresh_seeded, stock, width=width)
    assert _alert_rows(other).count() == 0
    assert "There are no alerts on this." in other.locator("#stock-alerts").inner_text()

    # Saved only once the question is answered.
    form.get_by_role("button", name="Save it anyway", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    (row,) = _alert_rows(page).all()
    assert "rises to €95.00" in row.inner_text()
    other.reload()
    assert "rises to €95.00" in _alert_rows(other).inner_text()
    assert page.problems == []


# --- a fire ----------------------------------------------------------------------------


def test_an_alert_that_fires_reaches_the_bell_and_the_log(
    fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    # Two windows, a phone and a laptop: neither is loaded again from here on.
    phone = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=PHONE)
    laptop = open_page(chromium, fresh_seeded, "/", width=1280)
    before = {phone: unread(phone), laptop: unread(laptop)}
    rows = log_rows(phone, fresh_seeded)

    add_alert(phone, found.demo_a, direction="Rises to", price="95", confirm=True)
    assert "Active" in _alert_rows(phone).inner_text()
    wait_for_fire(phone, fresh_seeded, more_than=rows)

    # The log has it, at the price it fired at.
    for width in WIDTHS:
        log = open_page(chromium, fresh_seeded, LOG, width=width)
        (row,) = log.locator("#log-panel tbody tr").all()
        assert row.locator("td[data-label='Price at the time']").inner_text() == "€100.00"
        happened = row.locator("td[data-label='What happened']").inner_text()
        assert happened.split("\n") == ["Target reached", "Made-up Company A reached €100.00"]
        assert not scrolls_sideways(log) and log.problems == []
        log.context.close()

    # The bell says so by itself: one more than it said before the alert was saved.
    for page, count in before.items():
        page.wait_for_function(
            "count => Number(document.querySelector('#bell .bell-button').dataset.unread)"
            " === count + 1",
            arg=count,
            timeout=BELL_SECONDS * 1000,
        )
        assert page.locator("#bell .bell-count").inner_text() == str(count + 1)
        assert inside(page, page.locator("#bell .bell-button"))
        # What is under the bell names the stock and the price.
        page.locator("#bell .bell-button").click()
        entry = page.locator("#bell .bell-entry").first
        entry.wait_for()
        assert "Made-up Company A" in entry.inner_text() and "€100.00" in entry.inner_text()
        assert inside(page, page.locator("#bell .bell-panel"))
        assert not scrolls_sideways(page)
        assert page.problems == []

    # The alert has fired and stopped: it says so on its stock's page and on the Alerts page.
    for width in WIDTHS:
        stock = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
        assert "Fired" in _alert_rows(stock).locator(".status").inner_text()
        assert stock.get_by_role("button", name="Switch back on", exact=True).count() == 1
        listed = open_page(chromium, fresh_seeded, "/alerts", width=width)
        assert "Fired" in listed.locator("#alerts-list tbody").first.inner_text()
        assert not scrolls_sideways(stock) and not scrolls_sideways(listed)


# --- the log and the notifier forms on a phone -----------------------------------------


@pytest.mark.parametrize("look", THEMES)
def test_the_log_fits_a_phone_in_both_themes(
    look: str, lived_in: Stocker, chromium: Browser
) -> None:
    with setting(lived_in, "theme", look):
        page = open_page(chromium, lived_in, LOG, width=PHONE)

        assert page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches") == (
            look == "dark"
        )
        assert not scrolls_sideways(page)
        rows = page.locator("#log-panel tbody tr").all()
        assert len(rows) >= 1
        for row in rows:
            cause = row.locator("td[data-label='What happened']")
            price = row.locator("td[data-label='Price at the time']")
            assert cause.is_visible() and inside(page, cause)
            assert "Made-up Company A reached €100.00" in cause.inner_text()
            assert price.is_visible() and inside(page, price)
            assert price.inner_text() == "€100.00"
            outcome = row.locator("td[data-label='What came of it']")
            assert outcome.is_visible() and inside(page, outcome)
            assert outcome.inner_text().strip() != ""
            assert inside(page, row.get_by_role("button", name="Delete", exact=True))
        for name in ("Delete the selected entries", "Delete every entry"):
            assert inside(page, page.get_by_role("button", name=name, exact=True))
        assert SAMPLE_VALUE not in page.content()
        assert page.problems == []


@pytest.mark.parametrize("look", THEMES)
def test_each_notifier_form_fits_a_phone_in_both_themes(
    look: str, lived_in: Stocker, chromium: Browser
) -> None:
    with setting(lived_in, "theme", look):
        page = open_page(chromium, lived_in, "/settings", width=PHONE)
        panel = page.locator("#notifiers-panel")
        panel.get_by_text("Add a place to send alerts", exact=True).click()
        form = panel.locator("form.form")
        form.wait_for()

        for kind, fields in FIELDS.items():
            form.get_by_label(kind, exact=True).check()
            form.locator(f"#{sorted(fields)[0]}").wait_for(state="visible")
            shown = form.locator(".input:visible")
            # The name, and what this way of sending asks for: nothing of another's.
            assert set(shown.evaluate_all("fields => fields.map(field => field.id)")) == {
                "notifier-name",
                *fields,
            }, kind
            for at in range(shown.count()):
                assert inside(page, shown.nth(at)), (kind, at)
            assert inside(page, form.get_by_role("button", name="Save", exact=True)), kind
            assert inside(page, form), kind
            assert not scrolls_sideways(page), kind
        # The place that is saved: its name, and what tries it and deletes it.
        row = panel.locator(".notifier-row")
        assert row.count() == 1
        assert inside(page, row.locator(".who"))
        assert inside(page, row.get_by_role("button", name="Send a test", exact=True))
        assert inside(page, row.get_by_role("button", name="Delete", exact=True))
        assert SAMPLE_VALUE not in page.content()
        assert page.problems == []


@pytest.mark.parametrize("width", WIDTHS)
def test_a_saved_place_never_shows_its_address_again(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    never_logged(fresh_seeded, SAMPLE_VALUE)
    page = open_page(chromium, fresh_seeded, "/settings", width=width)

    add_webhook(page, "Made-up hook", _nowhere())

    def nowhere_in(page: Page) -> None:
        assert SAMPLE_VALUE not in page.content()
        assert SAMPLE_VALUE not in page.locator("body").inner_text()
        assert not page.evaluate(
            "value => Array.from(document.querySelectorAll('input, textarea'))"
            ".some(field => field.value.includes(value))",
            SAMPLE_VALUE,
        )

    row = page.locator("#notifiers-panel .notifier-row")
    assert row.locator(".who").inner_text() == "Made-up hook"
    nowhere_in(page)
    page.reload()
    nowhere_in(page)
    assert page.locator("#notifiers-panel .notifier-row .who").inner_text() == "Made-up hook"
    # A test that cannot be delivered says so, and still does not say where to.
    row = page.locator("#notifiers-panel .notifier-row")
    row.get_by_role("button", name="Send a test", exact=True).click()
    page.locator("#notifiers-panel .notifier-row .result-failed").wait_for()
    assert page.locator("#notifiers-panel .result-failed").inner_text().strip() != ""
    nowhere_in(page)
    assert inside(page, page.locator("#notifiers-panel .notifier-row"))
    assert not scrolls_sideways(page)
    for path in (LOG, "/alerts", "/"):
        nowhere_in(open_page(chromium, fresh_seeded, path, width=width))


# --- R-F5: deleting the last alert -------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_deleting_the_last_alert_leaves_an_open_form_open(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    stock = f"/stocks/{found.demo_a}"
    page = open_page(chromium, fresh_seeded, stock, width=width)
    asked: list[str] = []
    page.on("dialog", lambda dialog: asked.append(dialog.message))
    add_alert(page, found.demo_a, direction="Rises to", price="110")
    assert _alert_rows(page).count() == 1

    form = open_alert_form(page)
    type_alert_price(page, form, "120")
    form.get_by_label("Note to self", exact=True).fill("Half of them")
    _alert_rows(page).get_by_role("button", name="Delete", exact=True).click()
    page.locator("#stock-alerts-list .empty").wait_for()
    answered(page)

    # It asked first, and the answer was yes.
    assert asked == ["Delete this alert?"]
    assert _alert_rows(page).count() == 0
    assert page.locator("#stock-alerts .track").count() == 0
    # The form is the one that was open, with what was typed into it.
    assert form.is_visible()
    assert form.get_by_label("Price, in EUR", exact=True).input_value() == "120"
    assert form.locator(".beside .hint").inner_text() == "≈ £102.00"
    assert form.get_by_label("Note to self", exact=True).input_value() == "Half of them"
    assert inside(page, form) and not scrolls_sideways(page)
    # And it still saves: the alert it adds is the stock's only one.
    form.get_by_role("button", name="Save alert", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    assert "rises to €120.00" in _alert_rows(page).inner_text()
    page.reload()
    (row,) = _alert_rows(page).all()
    assert "rises to €120.00" in row.inner_text()
    assert page.problems == []


@pytest.mark.parametrize("width", WIDTHS)
def test_deleting_the_last_alert_on_the_alerts_page_leaves_an_open_form_open(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
    add_alert(page, found.demo_a, direction="Rises to", price="110")
    page = open_page(chromium, fresh_seeded, "/alerts", width=width)
    asked: list[str] = []
    page.on("dialog", lambda dialog: asked.append(dialog.message))

    adder = page.locator("#alerts-panel .adder")
    adder.get_by_label("Stock", exact=True).select_option(str(found.demo_a))
    adder.get_by_role("button", name="Add an alert", exact=True).click()
    form = adder.locator(".alert-form form")
    form.wait_for()
    type_into(page, form.get_by_label("Price, in EUR", exact=True), "120")
    page.locator("#alerts-list").get_by_role("button", name="Delete", exact=True).click()
    page.locator("#alerts-list .empty").wait_for()
    answered(page)

    assert asked == ["Delete this alert?"]
    assert page.locator("#alerts-list").inner_text().strip() == "No alerts yet."
    assert form.is_visible()
    assert form.get_by_label("Price, in EUR", exact=True).input_value() == "120"
    assert inside(page, form) and not scrolls_sideways(page)
    page.reload()
    assert page.locator("#alerts-list").inner_text().strip() == "No alerts yet."
    assert page.problems == []


# --- T9-M1: what is done to one alert leaves every other form open --------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_changing_an_alert_on_a_stocks_page_leaves_the_other_forms_open(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
    # One that is met already, so that it fires and can be switched back on; three more.
    add_alert(page, found.demo_a, direction="Rises to", price="95", confirm=True)
    for price in ("110", "120", "130"):
        add_alert(page, found.demo_a, direction="Rises to", price=price)
    wait_for_fire(page, fresh_seeded, more_than=0)
    page.reload()

    def row(target: str) -> Locator:
        return _alert_rows(page).filter(has_text=f"rises to {target}")

    def the_forms_are_as_they_were() -> None:
        assert adding.is_visible() and editing.is_visible()
        assert adding.get_by_label("Price, in EUR", exact=True).input_value() == "140"
        assert adding.get_by_label("Note to self", exact=True).input_value() == "Half of them"
        assert editing.get_by_label("Note to self", exact=True).input_value() == "The rest"

    # A form open to add an alert, and one open to edit the last of them.
    adding = open_alert_form(page)
    type_alert_price(page, adding, "140")
    adding.get_by_label("Note to self", exact=True).fill("Half of them")
    row("€130.00").get_by_role("link", name="Edit", exact=True).click()
    editing = row("€130.00").locator(".alert-form form")
    editing.wait_for()
    editing.get_by_label("Note to self", exact=True).fill("The rest")

    row("€110.00").get_by_role("button", name="Pause", exact=True).click()
    row("€110.00").get_by_role("button", name="Resume", exact=True).wait_for()
    answered(page)
    assert "Paused" in row("€110.00").locator(".status").inner_text()
    the_forms_are_as_they_were()
    row("€110.00").get_by_role("button", name="Resume", exact=True).click()
    row("€110.00").get_by_role("button", name="Pause", exact=True).wait_for()
    answered(page)
    the_forms_are_as_they_were()

    assert "Fired" in row("€95.00").locator(".status").inner_text()
    row("€95.00").get_by_role("button", name="Switch back on", exact=True).click()
    row("€95.00").get_by_role("button", name="Pause", exact=True).wait_for()
    answered(page)
    the_forms_are_as_they_were()

    # Deleted from another row than the one that is edited: only its own row goes.
    row("€120.00").get_by_role("button", name="Delete", exact=True).click()
    row("€120.00").wait_for(state="detached")
    answered(page)
    assert _alert_rows(page).count() == 3
    assert page.locator("#stock-alerts-track svg line.target").count() == 3
    the_forms_are_as_they_were()
    assert inside(page, adding) and inside(page, editing) and not scrolls_sideways(page)

    # The edit saves into its own row, and the form that adds is still as it was.
    type_alert_price(page, editing, "135")
    editing.get_by_role("button", name="Save alert", exact=True).click()
    editing.wait_for(state="detached")
    answered(page)
    assert row("€135.00").count() == 1 and row("€130.00").count() == 0
    assert adding.is_visible()
    assert adding.get_by_label("Price, in EUR", exact=True).input_value() == "140"
    assert adding.get_by_label("Note to self", exact=True).input_value() == "Half of them"
    assert page.problems == []


@pytest.mark.parametrize("width", WIDTHS)
def test_changing_alerts_on_the_alerts_page_leaves_the_other_forms_open(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
    for price in ("110", "120", "130"):
        add_alert(page, found.demo_a, direction="Rises to", price=price)
    page = open_page(chromium, fresh_seeded, "/alerts", width=width)
    rows = page.locator('#alerts-list tbody[id^="alert-"]')
    said = page.locator("#alerts-said")
    stock = page.locator("#alerts-picker").get_by_label("Stock", exact=True)

    def row(target: str) -> Locator:
        # By its row of figures: a form open under it names other prices.
        return rows.filter(has=page.locator('tr[id^="alert-row-"]', has_text=target))

    def the_forms_are_as_they_were() -> None:
        assert adding.is_visible() and editing.is_visible()
        assert adding.get_by_label("Price, in GBP", exact=True).input_value() == "3"
        assert adding.get_by_label("Note to self", exact=True).input_value() == "Half of them"
        assert editing.get_by_label("Note to self", exact=True).input_value() == "The rest"
        assert stock.input_value() == str(found.demo_b)

    # A form open to add an alert on the other stock, and one open to edit the last row.
    assert rows.count() == 3 and said.is_hidden()
    stock.select_option(str(found.demo_b))
    page.locator("#alerts-picker").get_by_role("button", name="Add an alert", exact=True).click()
    adding = page.locator("#alerts-panel .adder > .alert-form form")
    adding.wait_for()
    type_alert_price(page, adding, "3")
    adding.get_by_label("Note to self", exact=True).fill("Half of them")
    row("€130.00").get_by_role("link", name="Edit", exact=True).click()
    editing = row("€130.00").locator(".alert-form form")
    editing.wait_for()
    editing.get_by_label("Note to self", exact=True).fill("The rest")

    row("€110.00").get_by_role("button", name="Pause", exact=True).click()
    row("€110.00").get_by_role("button", name="Resume", exact=True).wait_for()
    answered(page)
    the_forms_are_as_they_were()

    # The ticked one is deleted: its row goes, and the page says how many went.
    row("€110.00").get_by_role("checkbox").check()
    page.get_by_role("button", name="Delete the selected alerts", exact=True).click()
    row("€110.00").wait_for(state="detached")
    answered(page)
    assert said.inner_text() == "1 alert was deleted." and inside(page, said)
    assert rows.count() == 2
    the_forms_are_as_they_were()

    # One deleted from its row: that no longer says how many went before it.
    row("€120.00").get_by_role("button", name="Delete", exact=True).click()
    row("€120.00").wait_for(state="detached")
    answered(page)
    assert said.is_hidden() and said.inner_text() == ""
    assert rows.count() == 1
    the_forms_are_as_they_were()
    assert inside(page, adding) and inside(page, editing) and not scrolls_sideways(page)

    # The edit saves into its own row, and the form that adds is still as it was.
    editing.get_by_role("button", name="Save alert", exact=True).click()
    editing.wait_for(state="detached")
    answered(page)
    assert "The rest" in row("€130.00").inner_text()
    assert adding.is_visible()
    assert adding.get_by_label("Price, in GBP", exact=True).input_value() == "3"
    assert adding.get_by_label("Note to self", exact=True).input_value() == "Half of them"
    assert stock.input_value() == str(found.demo_b)
    assert page.problems == []
