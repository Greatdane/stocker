"""Your data, the three steps of a CSV import, an export brought into a new stocker, the
watchlist note and the search a stock is picked from, in a real browser.

What a download holds is at stake here, and what an import writes. Every file is one
the browser itself was given or sent, as a person's would be. A saved address is looked
for where it must not be, and only whether it was found is asserted.
"""

import csv
import io
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from harness import (
    HOST,
    WIDTHS,
    Stocker,
    free_port,
    never_logged,
    open_page,
    setting,
    start_stocker,
)
from pages import (
    COIN,
    DEMO_A,
    DEMO_B,
    PORTFOLIO,
    WATCHLIST,
    add_alert,
    add_webhook,
    answered,
    inside,
    scrolls_sideways,
    seed_of,
)
from playwright.sync_api import Browser, Download, Locator, Page

from stocker.services import backup, export
from stocker.web import routes_import

pytestmark = pytest.mark.browser

PHONE = 375
# Part of a saved place's address. A neutral name, for the hook that looks for secrets.
SAMPLE_VALUE = "SAMPLE_VALUE"
MOMENT = r"\d{4}-\d{2}-\d{2}-\d{4}"
BACKUP_NAME = re.compile(rf"stocker-backup-{MOMENT}\.db")
BACKUP_WITH_SECRETS_NAME = re.compile(rf"stocker-backup-with-secrets-{MOMENT}\.db")
EXPORT_NAME = re.compile(rf"stocker-export-{MOMENT}\.json")
TRADES_NAME = re.compile(rf"stocker-trades-{MOMENT}\.csv")
BYTE_ORDER_MARK = b"\xef\xbb\xbf"
# The portfolio J13's file goes into.
BROUGHT = "Brought in"
PREVIEW = re.compile(r"/import/[0-9a-f]{32}/preview")
DONE = re.compile(r"/import/done/[0-9a-f]{32}")
JSON_DONE = re.compile(r"/settings/import/done/[0-9a-f]{32}#data")
NOT_KEPT = "This result is no longer kept. What was brought in is on the Holdings page."
# No result was ever kept under this.
NEVER_AN_ID = "0" * 32
# What a browser says of a page that was answered 422, and all it says.
REFUSED = "console error: Failed to load resource: the server responded with a status of 422"
# What the browser says of a form whose answer was a file to save, and not a page.
SAVED_NOT_SHOWN = "a request that failed: POST /settings/export (net::ERR_ABORTED)"
# The two trades of J10, as a backup holds them: the stock, what, how many, the price.
J10_TRADES = [("DEMO.A", "buy", "10", "90"), ("DEMO.B", "buy", "100", "2")]


def _day(ago: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=ago)).isoformat()


def _j13(folder: Path, *, and_a_sale_of_fifty: bool = False) -> Path:
    """J13's file: 20 bought at 50, 20 at 70, 10 sold at 80, all of DEMO.A. With
    ``and_a_sale_of_fifty``, a fourth row on line 5 that sells more than is held."""
    rows = [
        "symbol,date,side,quantity,price",
        f"FAKE:DEMO.A,{_day(20)},buy,20,50",
        f"FAKE:DEMO.A,{_day(10)},buy,20,70",
        f"FAKE:DEMO.A,{_day(5)},sell,10,80",
    ]
    if and_a_sale_of_fifty:
        rows.append(f"FAKE:DEMO.A,{_day(4)},sell,50,80")
    file = folder / "trades.csv"
    file.write_text("\n".join(rows) + "\n")
    return file


def _downloaded(page: Page, by: Locator) -> Download:
    """Click what starts a download, and hand back what the browser was given."""
    with page.expect_download() as given:
        by.click()
    return given.value


def _bytes(download: Download) -> bytes:
    return Path(download.path()).read_bytes()


def _clicked_through(page: Page, button: Locator) -> None:
    """Click a plain form's button, and wait for the page it is answered with."""
    with page.expect_event("load"):
        button.click()
    page.wait_for_load_state("networkidle")


def _your_data(chromium: Browser, stocker: Stocker, width: int = 1280) -> tuple[Page, Locator]:
    page = open_page(chromium, stocker, "/settings#data", width=width)
    return page, page.locator("#settings-data")


def _backup(page: Page, data: Locator, *, with_secrets: bool = False) -> Download:
    box = data.get_by_label("Include saved places, keys and access tokens")
    box.set_checked(with_secrets)
    return _downloaded(page, data.get_by_role("button", name="Download a backup", exact=True))


def _export(page: Page, data: Locator, *, with_secrets: bool = False) -> Download:
    box = data.get_by_label("Include the addresses of saved places and the saved keys")
    box.set_checked(with_secrets)
    return _downloaded(page, data.get_by_role("button", name="Download an export", exact=True))


def _words(part: Locator) -> str:
    """All that ``part`` says, with one space wherever the page breaks or spaces it."""
    return " ".join(part.inner_text().split())


def _count(database: sqlite3.Connection, table: str) -> int:
    (count,) = database.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(count)


def _fits(page: Page, parts: str) -> None:
    """Nothing scrolls the page sideways, and each of ``parts`` that is shown is
    between the window's edges."""
    assert not scrolls_sideways(page)
    for part in page.locator(parts).all():
        if part.is_visible():
            assert inside(page, part), part.evaluate("part => part.outerHTML.slice(0, 120)")


# --- the three steps of a CSV import ---------------------------------------------------


def _read_file(page: Page, stocker: Stocker, file: Path, portfolio: str) -> None:
    """The first step: the file and its portfolio, sent. Left on the second."""
    page.goto(f"{stocker.url}/import")
    page.locator("#import-csv").set_input_files(file)
    page.get_by_label("Portfolio the trades go into").select_option(label=portfolio)
    _clicked_through(page, page.get_by_role("button", name="Read the file", exact=True))


def _see(page: Page) -> None:
    """The second step, sent as it stands. Left on the third."""
    _clicked_through(page, page.get_by_role("button", name="See what would come in", exact=True))


def _bring_button(page: Page) -> Locator:
    return page.locator(".bring .acts form").first.get_by_role("button")


def _counts(page: Page) -> list[str]:
    return page.locator(".bring .counts li").all_inner_texts()


def _brought_in(page: Page, stocker: Stocker, file: Path) -> None:
    """All three steps, into "Brought in". Left on the page that says what came in."""
    _read_file(page, stocker, file, BROUGHT)
    _see(page)
    _clicked_through(page, _bring_button(page))


def _row_of(page: Page, portfolio: str) -> Locator:
    """The Holdings row of DEMO.A in ``portfolio``."""
    return page.locator("#holdings-table tr[id^='held-']").filter(
        has=page.locator("td[data-label='Portfolio']").get_by_text(portfolio, exact=True)
    )


def _held(page: Page, stocker: Stocker, portfolio: str) -> str:
    page.goto(f"{stocker.url}/holdings")
    page.wait_for_load_state("networkidle")
    return _row_of(page, portfolio).locator("td[data-label='Held']").inner_text().strip()


def _kept_files(stocker: Stocker) -> list[str]:
    folder = stocker.data_dir / routes_import.IMPORTS
    return sorted(one.name for one in folder.iterdir()) if folder.exists() else []


@pytest.fixture
def with_room(fresh_seeded: Stocker) -> Stocker:
    """A stocker holding J10 and a second portfolio with nothing in it, "Brought in"."""
    fresh_seeded.cli("portfolio", "add", BROUGHT, "--method", "fifo")
    return fresh_seeded


@pytest.mark.parametrize("width", WIDTHS)
def test_a_csv_goes_through_its_three_steps_into_a_portfolio(
    width: int, with_room: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    page = open_page(chromium, with_room, "/settings#data", width=width)
    # From Your data, where the way in is.
    _clicked_through(
        page,
        page.locator("#settings-data").get_by_role(
            "link", name="Import trades from a CSV file", exact=True
        ),
    )
    assert page.url == f"{with_room.url}/import"
    assert "Step 1 of 3" in page.locator(".bring .lede").inner_text()
    _fits(page, ".bring .input, .bring .btn, .bring .act")

    page.locator("#import-csv").set_input_files(_j13(tmp_path))
    page.get_by_label("Portfolio the trades go into").select_option(label=BROUGHT)
    _clicked_through(page, page.get_by_role("button", name="Read the file", exact=True))

    # The second step: the file as it is written, and each column found by its name.
    assert "Step 2 of 3" in page.locator(".bring .lede").inner_text()
    assert page.locator(".as-written thead th").all_inner_texts() == [
        "symbol",
        "date",
        "side",
        "quantity",
        "price",
    ]
    for field, column in (
        ("Stock (needed)", "symbol"),
        ("Date (needed)", "date"),
        ("Bought, sold or received", "side"),
        ("Quantity (needed)", "quantity"),
        ("Price per share (needed)", "price"),
        ("Fees", "Not in this file"),
    ):
        chosen = page.get_by_label(field, exact=True).locator("option:checked")
        assert chosen.inner_text() == column, field
    assert page.locator("input[name=date_form][value=iso]").is_checked()
    assert page.locator("input[name=decimal_sign][value=point]").is_checked()
    _fits(page, ".bring .input, .bring .seg, .bring .seg label, .bring .btn, .bring .act")
    assert page.locator(".bring .wide").evaluate("box => box.scrollWidth >= box.clientWidth")

    _see(page)

    # The third: what would come in, and nothing written yet.
    assert PREVIEW.search(page.url)
    assert "Step 3 of 3" in page.locator(".bring .lede").inner_text()
    assert _counts(page) == [
        "3 trades will be added.",
        "0 are already there, and are left as they are.",
        "0 cannot be brought in, and are left out.",
    ]
    assert page.get_by_role("heading", name="Rows that will not be added").count() == 0
    assert page.locator(".bring table tbody tr").count() == 3
    assert _bring_button(page).inner_text() == "Bring in 3 trades"
    _fits(page, ".bring .counts li, .bring .acts .btn, .bring .acts .act, .bring .wide")
    assert "There are no trades" in with_room.cli("trade", "list", BROUGHT)

    _clicked_through(page, _bring_button(page))

    assert DONE.fullmatch(page.url.removeprefix(with_room.url))
    assert _counts(page) == ["3 trades were brought in."]
    assert _kept_files(with_room) == []
    _fits(page, ".bring .counts li, .bring .act")
    assert page.problems == []

    # J13, read in euros: 30 left, which cost €1,900.00, and €300.00 from the 10 sold.
    with setting(with_room, "display-currency", "EUR"):
        _clicked_through(page, page.get_by_role("link", name="See your holdings", exact=True))
        row = _row_of(page, BROUGHT)
        assert row.locator("th").get_by_role("link").inner_text() == DEMO_A
        assert row.locator("td[data-label='Held']").inner_text().strip() == "30"
        # Each figure whole: its sign, its marker and nothing said to be estimated.
        assert _words(row.locator("td[data-label='Cost']")) == (
            "€1,900.00 €63.3333 each, First in, first out"
        )
        sold = row.locator("td[data-label='Since you bought'] .sold")
        assert sold.locator(".what").inner_text() == "From shares you sold"
        assert _words(sold) == "From shares you sold ▲ up €300.00"
        assert _words(sold.locator(".change.up")) == "▲ up €300.00"
        _fits(page, "#holdings-table tr[id^='held-'] th, #holdings-table tr[id^='held-'] td")
    # And in pounds, as the seed has it: worked out at the made-up rate, and said to be.
    page.reload()
    page.wait_for_load_state("networkidle")
    row = _row_of(page, BROUGHT)
    assert _words(row.locator("td[data-label='Cost']")) == (
        "£1,615.00 (estimated) €1,900.00, €63.3333 each, First in, first out"
    )
    sold = row.locator("td[data-label='Since you bought'] .sold")
    assert _words(sold) == "From shares you sold ▲ up £255.00 (estimated)"
    assert _words(sold.locator(".change.up")) == "▲ up £255.00"
    # What was there before is as it was.
    assert _row_of(page, PORTFOLIO).first.locator("td[data-label='Held']").inner_text() == "10"


def test_the_done_page_can_be_reloaded(
    with_room: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    page = open_page(chromium, with_room, "/import", width=PHONE)
    _brought_in(page, with_room, _j13(tmp_path))
    done = page.url
    assert DONE.fullmatch(done.removeprefix(with_room.url))

    for _ in range(2):
        page.reload()
        page.wait_for_load_state("networkidle")
        assert page.url == done
        assert _counts(page) == ["3 trades were brought in."]
    assert page.problems == []
    # Reading it again sent nothing again: 30 shares, and not 60 or 90.
    assert _held(page, with_room, BROUGHT) == "30"

    # A result that was never kept is one sentence, and no failure.
    stale = open_page(chromium, with_room, f"/import/done/{NEVER_AN_ID}", width=PHONE)
    assert stale.status == 200
    assert stale.locator(".bring [role=status]").inner_text() == NOT_KEPT
    assert stale.locator(".bring .counts").count() == 0
    _fits(stale, ".bring [role=status], .bring .act")
    assert stale.problems == []


def test_the_same_file_again_adds_nothing(
    with_room: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    file = _j13(tmp_path)
    page = open_page(chromium, with_room, "/import", width=1280)
    _brought_in(page, with_room, file)
    assert _counts(page) == ["3 trades were brought in."]

    _clicked_through(page, page.get_by_role("link", name="Import another file", exact=True))
    _read_file(page, with_room, file, BROUGHT)
    _see(page)

    assert _counts(page) == [
        "0 trades will be added.",
        "3 are already there, and are left as they are.",
        "0 cannot be brought in, and are left out.",
    ]
    lines = page.locator(".left-out-rows tbody tr td:first-child").all_inner_texts()
    assert lines == ["2", "3", "4"]
    assert page.get_by_role("heading", name="Rows that will be added").count() == 0
    # Nothing to bring in, so nothing can be pressed.
    assert _bring_button(page).is_disabled()
    assert page.problems == []
    assert _held(page, with_room, BROUGHT) == "30"


def test_a_row_that_cannot_come_in_is_named_in_the_preview(
    with_room: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    page = open_page(chromium, with_room, "/import", width=PHONE)
    _read_file(page, with_room, _j13(tmp_path, and_a_sale_of_fifty=True), BROUGHT)
    _see(page)

    assert _counts(page) == [
        "3 trades will be added.",
        "0 are already there, and are left as they are.",
        "1 cannot be brought in, and is left out.",
    ]
    (left,) = page.locator(".left-out-rows tbody tr").all()
    line, stock, why = left.locator("td").all_inner_texts()
    assert (line, stock) == ("5", "FAKE:DEMO.A")
    assert why == (
        "That sells more than there is: this portfolio holds 30 of them on that date, "
        "counted in the shares of that day."
    )
    assert left.locator("td").nth(2).is_visible()
    _fits(page, ".bring .counts li, .bring .wide, .bring .acts .btn")
    assert _bring_button(page).inner_text() == "Bring in 3 trades"

    _clicked_through(page, _bring_button(page))

    # The three that could, came in: H14.
    assert _counts(page) == [
        "3 trades were brought in.",
        "1 row could not be brought in, and was left out.",
    ]
    assert page.problems == []
    assert _held(page, with_room, BROUGHT) == "30"


@pytest.mark.parametrize("width", WIDTHS)
def test_start_again_forgets_the_file(
    width: int, theme: str, seeded: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    before = seeded.cli("trade", "list", PORTFOLIO)
    page = open_page(chromium, seeded, "/import", width=width)
    _fits(page, ".bring .input, .bring .btn, .bring .act")
    _read_file(page, seeded, _j13(tmp_path), PORTFOLIO)
    assert len(_kept_files(seeded)) == 1
    _fits(page, ".bring .input, .bring .seg, .bring .seg label, .bring .btn, .bring .act")

    # Read with the day first, no date of the file is one: nothing would come in.
    page.locator("input[name=date_form][value=dmy]").check()
    _see(page)
    assert _counts(page)[0] == "0 trades will be added."
    _fits(page, ".bring .counts li, .bring .wide, .bring .acts .btn, .bring .acts .act")

    # Back to the columns, with what was chosen still chosen, and on again.
    _clicked_through(page, page.get_by_role("button", name="Change the columns", exact=True))
    assert "Step 2 of 3" in page.locator(".bring .lede").inner_text()
    assert page.locator("input[name=date_form][value=dmy]").is_checked()
    assert page.get_by_label("Stock (needed)", exact=True).locator(
        "option:checked"
    ).inner_text() == ("symbol")
    page.locator("input[name=date_form][value=iso]").check()
    _see(page)
    assert _counts(page)[0] == "3 trades will be added."
    preview = page.url
    _fits(page, ".bring .counts li, .bring .wide, .bring .acts .btn, .bring .acts .act")

    page.get_by_role("link", name="Start again", exact=True).click()
    page.wait_for_url(f"{seeded.url}/import")
    page.wait_for_load_state("networkidle")

    assert "Step 1 of 3" in page.locator(".bring .lede").inner_text()
    assert page.locator("#import-csv").input_value() == ""
    assert _kept_files(seeded) == []
    assert page.problems == []
    # Nothing was written by any of it, and the file is not to be had again.
    assert seeded.cli("trade", "list", PORTFOLIO) == before
    gone = page.request.post(preview, form={"portfolio_id": str(seed_of(seeded).portfolio)})
    assert gone.status == 404


# --- backups and exports ---------------------------------------------------------------


def test_a_backup_downloads_and_opens_as_a_database(
    seeded: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    page, data = _your_data(chromium, seeded)
    # Restoring is a command, and the page says which.
    assert data.locator("code").get_by_text("stocker restore FILE", exact=True).is_visible()

    download = _backup(page, data)

    assert BACKUP_NAME.fullmatch(download.suggested_filename)
    taken = tmp_path / "backup.db"
    download.save_as(taken)
    with closing(sqlite3.connect(taken)) as database:
        assert database.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        trades = database.execute(
            "SELECT s.ticker, t.side, t.quantity, t.price FROM transactions t "
            "JOIN instruments s ON s.id = t.instrument_id ORDER BY s.ticker"
        ).fetchall()
        assert trades == J10_TRADES
        assert _count(database, "portfolios") == 1
        # Never in a backup, asked for or not.
        assert _count(database, "sessions") == 0
    # The page is where it was, and the file it was sent from is kept no longer.
    assert page.url == f"{seeded.url}/settings#data"
    assert list((seeded.data_dir / backup.SCRATCH).iterdir()) == []


def _sealed_address(stocker: Stocker) -> str:
    """The one saved place's address, as this stocker's database holds it."""
    with closing(sqlite3.connect(stocker.data_dir / "stocker.db", timeout=30)) as database:
        ((sealed,),) = database.execute("SELECT address_sealed FROM notifiers").fetchall()
    return str(sealed)


def test_a_backup_without_secrets_has_no_saved_address_in_its_bytes(
    fresh_seeded: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    never_logged(fresh_seeded, SAMPLE_VALUE)
    page = open_page(chromium, fresh_seeded, "/settings", width=1280)
    add_webhook(page, "Made-up hook", f"http://{HOST}:{free_port()}/{SAMPLE_VALUE}")
    sealed = _sealed_address(fresh_seeded).encode()
    data = page.locator("#settings-data")

    without = _backup(page, data)

    assert BACKUP_NAME.fullmatch(without.suggested_filename)
    held = _bytes(without)
    as_typed, as_stored = SAMPLE_VALUE.encode() in held, sealed in held
    assert not as_typed
    assert not as_stored
    without.save_as(tmp_path / "without.db")
    with closing(sqlite3.connect(tmp_path / "without.db")) as database:
        assert database.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert _count(database, "notifiers") == 0
        assert _count(database, "transactions") == 2

    # Asked for, they are in it, and the file's own name says so.
    with_them = _backup(page, data, with_secrets=True)

    assert BACKUP_WITH_SECRETS_NAME.fullmatch(with_them.suggested_filename)
    as_stored = sealed in _bytes(with_them)
    assert as_stored
    with_them.save_as(tmp_path / "with.db")
    with closing(sqlite3.connect(tmp_path / "with.db")) as database:
        assert _count(database, "notifiers") == 1
        assert _count(database, "sessions") == 0

    # An export leaves the address out too, and says that it did; asked, it has it.
    plain = _export(page, data)
    in_the_export = SAMPLE_VALUE.encode() in _bytes(plain)
    assert not in_the_export
    asked = _export(page, data, with_secrets=True)
    in_the_export = SAMPLE_VALUE.encode() in _bytes(asked)
    assert in_the_export
    # No address the browser was at said which was asked for.
    assert page.url == f"{fresh_seeded.url}/settings"
    assert list((fresh_seeded.data_dir / backup.SCRATCH).iterdir()) == []


def test_the_json_export_and_the_trades_csv_download(seeded: Stocker, chromium: Browser) -> None:
    page, data = _your_data(chromium, seeded)

    download = _export(page, data)

    assert EXPORT_NAME.fullmatch(download.suggested_filename)
    written = json.loads(_bytes(download))
    assert written["stocker_export"] == export.EXPORT_VERSION == 1
    (portfolio,) = written["portfolios"]
    assert portfolio["name"] == PORTFOLIO
    assert len(portfolio["trades"]) == 2
    assert [one["name"] for one in written["watchlists"]] == [WATCHLIST]

    download = _downloaded(page, data.get_by_role("link", name="Export trades as CSV", exact=True))

    assert TRADES_NAME.fullmatch(download.suggested_filename)
    raw = _bytes(download)
    assert raw.startswith(BYTE_ORDER_MARK)
    rows = list(csv.reader(io.StringIO(raw.removeprefix(BYTE_ORDER_MARK).decode())))
    assert tuple(rows[0]) == export.CSV_COLUMNS
    assert len(rows) == 3
    assert {row[0] for row in rows[1:]} == {PORTFOLIO}
    assert sorted(row[1] for row in rows[1:]) == ["FAKE:DEMO.A", "FAKE:DEMO.B"]
    assert page.url == f"{seeded.url}/settings#data"


# --- an export brought in ----------------------------------------------------------------


def _send_export(page: Page, file: Path) -> None:
    """Choose ``file`` under "Bring in an export" and send it: a plain form."""
    form = page.locator("#bring-in")
    form.get_by_label("An export that stocker wrote").set_input_files(file)
    _clicked_through(page, form.get_by_role("button", name="Bring in an export", exact=True))


def _total(page: Page) -> str:
    """What everything is worth, as the dashboard's totals say it."""
    return page.locator("#totals dd, #totals .figure").first.inner_text().strip()


@pytest.mark.parametrize("width", WIDTHS)
def test_a_json_file_is_refused_by_a_stocker_that_has_something_in_it(
    width: int, seeded: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    before = [seeded.cli("portfolio", "list"), seeded.cli("trade", "list", PORTFOLIO)]
    page, data = _your_data(chromium, seeded, width)
    file = tmp_path / "export.json"
    _export(page, data).save_as(file)

    _send_export(page, file)

    assert page.url == f"{seeded.url}/settings/import#data"
    said = page.locator("#bring-in .error")
    assert said.all_inner_texts() == [
        "Nothing was brought in.",
        f"This stocker already has a portfolio, {PORTFOLIO}. A file comes only into a "
        f"stocker with nothing in it: delete {PORTFOLIO} on Holdings first.",
    ]
    assert page.locator("#bring-in .came-in").count() == 0
    assert not scrolls_sideways(page)
    for sentence in said.all():
        assert inside(page, sentence)
    problems: list[str] = page.problems
    assert len(problems) == 2
    assert problems[0] == SAVED_NOT_SHOWN and problems[1].startswith(REFUSED)
    # Nothing changed.
    assert [seeded.cli("portfolio", "list"), seeded.cli("trade", "list", PORTFOLIO)] == before
    home = open_page(chromium, seeded, "/", width=width)
    assert "£1,100.00" in home.locator("#totals").inner_text()


@pytest.fixture
def empty(tmp_path: Path) -> Iterator[Stocker]:
    """A stocker with nothing in it, in a folder beside ``fresh_seeded``'s."""
    yield from start_stocker(tmp_path / "empty")


def test_a_json_export_comes_into_a_new_stocker_with_its_alerts_paused(
    fresh_seeded: Stocker, empty: Stocker, chromium: Browser, tmp_path: Path
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=1280)
    # J12's alert, which is switched on where it was made.
    add_alert(page, found.demo_a, direction="Rises to", price="110")
    page.goto(f"{fresh_seeded.url}/alerts")
    page.wait_for_load_state("networkidle")
    assert page.locator("#alerts-list").get_by_role("button", name="Pause", exact=True).count() == 1
    page.goto(f"{fresh_seeded.url}/")
    page.wait_for_load_state("networkidle")
    worth = page.locator("#totals").inner_text()
    assert "£1,100.00" in worth
    page.goto(f"{fresh_seeded.url}/settings#data")
    file = tmp_path / "export.json"
    _export(page, page.locator("#settings-data")).save_as(file)

    new = open_page(chromium, empty, "/settings#data", width=PHONE)
    _send_export(new, file)

    # Sent on to an address that says what came in, under the form it was sent from.
    done = new.url
    assert JSON_DONE.fullmatch(done.removeprefix(empty.url))
    came_in = new.locator("#bring-in .came-in li").all_inner_texts()
    assert came_in[0] == "The file was brought in. Your settings are now the ones in it."
    for sentence in (
        "1 portfolio came in.",
        "2 trades came in.",
        "1 watchlist came in.",
        "1 pinned stock came in.",
        "1 alert came in.",
    ):
        assert sentence in came_in
    assert new.locator("#bring-in .error").count() == 0
    assert inside(new, new.locator("#bring-in .came-in")) and not scrolls_sideways(new)
    assert new.problems == []

    # W-5: read again, it says the same and brings nothing in again.
    for _ in range(2):
        new.reload()
        new.wait_for_load_state("networkidle")
        assert new.url == done
        assert new.locator("#bring-in .came-in li").all_inner_texts() == came_in
    assert new.problems == []
    # The two trades, each once and as the exporter has it.
    assert empty.cli("trade", "list", PORTFOLIO) == fresh_seeded.cli("trade", "list", PORTFOLIO)

    # Every alert came in paused, for its owner to switch on.
    new.goto(f"{empty.url}/alerts")
    new.wait_for_load_state("networkidle")
    alerts = new.locator("#alerts-list")
    assert "€110.00" in alerts.inner_text() and "Paused" in alerts.inner_text()
    assert alerts.get_by_role("button", name="Resume", exact=True).count() == 1
    assert alerts.get_by_role("button", name="Pause", exact=True).count() == 0

    # The new stocker comes to what the one the file was written by does.
    new.goto(f"{empty.url}/")
    new.locator("#totals").get_by_text("£1,100.00").first.wait_for()
    new.wait_for_load_state("networkidle")
    assert new.url == f"{empty.url}/"
    assert new.locator("#totals").inner_text() == worth
    assert DEMO_A in new.locator("#pins").inner_text()
    assert not scrolls_sideways(new)

    # A result that is kept no longer is one sentence, and nothing has failed.
    stale = open_page(chromium, empty, f"/settings/import/done/{NEVER_AN_ID}#data", width=PHONE)
    assert stale.status == 200
    assert stale.locator("#bring-in .came-in li").all_inner_texts() == [NOT_KEPT]
    assert stale.problems == []


# --- the watchlist note ------------------------------------------------------------------


def _watchlist(chromium: Browser, stocker: Stocker, width: int) -> Page:
    return open_page(
        chromium, stocker, f"/watchlists?list={seed_of(stocker).watchlist}", width=width
    )


def _note_saved(page: Page, row: Locator, name: str, note: str) -> None:
    """Type ``note`` into the field open in ``row`` and save it."""
    field = row.get_by_label(f"A note beside {name}", exact=True)
    field.wait_for()
    assert inside(page, field)
    assert inside(page, row.get_by_role("button", name="Save the note", exact=True))
    assert inside(page, row.get_by_role("link", name="Cancel", exact=True))
    assert not scrolls_sideways(page)
    field.fill(note)
    row.get_by_role("button", name="Save the note", exact=True).click()
    field.wait_for(state="detached")
    answered(page)


def test_a_watchlist_note_is_typed_changed_and_cleared_in_its_row(
    fresh_seeded: Stocker, chromium: Browser
) -> None:
    # At each width on the one stocker: the note is cleared at the end, as it began.
    for width in WIDTHS:
        page = _watchlist(chromium, fresh_seeded, width)
        where = page.url
        row = page.locator(f"#watch-{seed_of(fresh_seeded).coin}")
        add = row.get_by_role("link", name=f"Add a note beside {COIN}", exact=True)
        change = row.get_by_role("link", name=f"Change the note beside {COIN}", exact=True)
        assert row.locator(".note").count() == 0

        add.click()
        _note_saved(page, row, COIN, "Wait for the dip")

        assert row.locator("td[data-label='Note'] .note").inner_text() == "Wait for the dip"
        assert inside(page, row.locator(".note")) and inside(page, change)
        assert not scrolls_sideways(page)
        # The page did not go anywhere, and the note is stored: it is there when read again.
        assert page.url == where
        page.reload()
        page.wait_for_load_state("networkidle")
        assert row.locator(".note").inner_text() == "Wait for the dip"

        # Changed: the field opens with the note in it.
        change.click()
        field = row.get_by_label(f"A note beside {COIN}", exact=True)
        field.wait_for()
        assert field.input_value() == "Wait for the dip"
        _note_saved(page, row, COIN, "Sold half in March")
        assert row.locator(".note").inner_text() == "Sold half in March"
        assert not scrolls_sideways(page)

        # Cancelled: nothing is changed by a field that was only opened.
        change.click()
        field.wait_for()
        field.fill("Not this")
        row.get_by_role("link", name="Cancel", exact=True).click()
        field.wait_for(state="detached")
        answered(page)
        assert row.locator(".note").inner_text() == "Sold half in March"

        # Cleared: left empty, there is no note, and one can be added again.
        change.click()
        _note_saved(page, row, COIN, "")
        assert row.locator(".note").count() == 0
        assert add.is_visible() and change.count() == 0
        assert page.problems == []
        page.reload()
        page.wait_for_load_state("networkidle")
        assert row.locator(".note").count() == 0
        assert row.get_by_role("link", name=COIN, exact=True).count() == 1
        page.context.close()


def test_picking_a_stock_from_the_search_with_a_note_puts_both_on_the_list(
    fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    # At each width on the one stocker, a stock of its own: the list grows by one each time.
    picks = (
        (WIDTHS[0], "company a", DEMO_A, found.demo_a, "Ask again in spring"),
        (WIDTHS[1], "company b", DEMO_B, found.demo_b, "Too dear for now"),
    )
    for on_the_list, (width, typed, name, stock, note) in enumerate(picks, start=2):
        page = _watchlist(chromium, fresh_seeded, width)
        where = page.url
        assert page.locator(f"#watch-{stock}").count() == 0

        # As it is typed, the stocks already here show under the field.
        box = page.locator("#watchlist-search").get_by_label("Name or ticker", exact=True)
        box.click()
        box.press_sequentially(typed)
        page.locator("#watchlist-search .results > li").first.wait_for()
        answered(page)
        (line,) = page.locator("#watchlist-search .results > li").all()
        with_note = line.get_by_text("With a note", exact=True)
        assert inside(page, line) and inside(page, with_note)

        with_note.click()
        field = line.get_by_label(f"A note beside {name}", exact=True)
        field.wait_for()
        # The field opens under the name, as wide as the line and no wider.
        add = line.get_by_role("button", name="Add it with this note", exact=True)
        assert inside(page, line.locator(".noting")) and inside(page, field) and inside(page, add)
        assert line.evaluate("line => line.scrollWidth <= line.clientWidth")
        assert not scrolls_sideways(page)
        field.fill(note)
        _clicked_through(page, add)

        # Back on the list, with the stock on it and the note beside it.
        assert page.url.split("#")[0] == where
        row = page.locator(f"#watch-{stock}")
        assert row.get_by_role("link", name=name, exact=True).count() == 1
        assert row.locator("td[data-label='Note'] .note").inner_text() == note
        lists = page.get_by_role("navigation", name="Which list is shown")
        counted = lists.get_by_role("link", name=f"{WATCHLIST} ({on_the_list})", exact=True)
        assert counted.count() == 1
        assert not scrolls_sideways(page)
        assert page.problems == []
        # The coin that was on the list is as it was.
        assert page.locator(f"#watch-{found.coin} .note").count() == 0
        page.context.close()


# --- T8: the search a stock is pinned from -----------------------------------------------

# Where each part of each result is, from the start of its own line: the line's box,
# then the button that picks it and its ticker.
_LINES = """
lines => lines.map(line => {
  const at = part => {
    const box = part.getBoundingClientRect();
    const own = line.getBoundingClientRect();
    return {
      x: Math.round(box.x - own.x), y: Math.round(box.y - own.y),
      width: Math.round(box.width), height: Math.round(box.height),
    };
  };
  const box = line.getBoundingClientRect();
  return {
    left: box.x, right: box.right, height: Math.round(box.height),
    button: at(line.querySelector("form > button.act")),
    ticker: at(line.querySelector(":scope > .tick")),
    form: getComputedStyle(line.querySelector("form")).display,
  };
})
"""


@pytest.mark.parametrize("width", WIDTHS)
def test_the_pin_search_lays_out_its_results_as_the_watchlist_search_does(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    # From the dashboard, as a person gets there.
    page = open_page(chromium, seeded, "/", width=width)
    page.locator("#pins").get_by_role("link", name="Pin another stock", exact=True).click()
    page.wait_for_url(f"{seeded.url}/search?then=pin")
    assert page.get_by_role("heading", level=1).inner_text() == "Pin a stock to the dashboard"
    box = page.get_by_label("Name or ticker", exact=True).last
    box.fill("demo")
    _clicked_through(page, page.locator("main form.search").get_by_role("button", name="Search"))

    pinning = page.locator("main .results > li")
    assert pinning.count() == 3
    assert page.locator("main .results form[action='/dashboard/pins']").count() == 3
    # Nothing here is added with a note: that is the watchlist's.
    assert page.locator("main .results .noting").count() == 0
    assert not scrolls_sideways(page)
    panel = page.locator("main .sheet").first.bounding_box()
    assert panel is not None
    lines = pinning.evaluate_all(_LINES)
    for line in lines:
        # No result is wider than the panel it is in.
        assert line["left"] >= panel["x"] and line["right"] <= panel["x"] + panel["width"] + 0.5
        # The button is inside the result's own line, and the ticker is beside it there.
        button, ticker = line["button"], line["ticker"]
        assert button["width"] > 0 and button["height"] > 0
        assert button["x"] >= 0 and button["x"] + button["width"] <= line["right"] - line["left"]
        assert button["y"] >= 0 and button["y"] + button["height"] <= line["height"]
        assert ticker["x"] >= button["x"] + button["width"]
        assert ticker["y"] >= 0 and ticker["y"] + ticker["height"] <= line["height"]
        assert line["form"] == "contents"
    for at in range(3):
        assert inside(page, pinning.nth(at).get_by_role("button"))
    assert page.problems == []

    # The same three, found for a watchlist: each part is where it is here.
    listing = open_page(
        chromium,
        seeded,
        f"/search?q=demo&then=watchlist%3A{seed_of(seeded).watchlist}",
        width=width,
    )
    watching = listing.locator("main .results > li")
    assert listing.locator("main .results .noting").count() == 3
    assert watching.evaluate_all(_LINES) == lines
    assert pinning.locator("button.act").all_inner_texts() == (
        watching.locator("form > button.act").all_inner_texts()
    )
