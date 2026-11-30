"""What a person does on stocker's pages, in the pages' own words.

No pytest in here, so that ``scripts/screenshots.py`` can use it as the tests do.
"""

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Locator, Page, Response

from stocker.domain.exact import divide, maths

if TYPE_CHECKING:
    from harness import Stocker

PORTFOLIO = "My portfolio"
WATCHLIST = "Watching"
DEMO_A = "Made-up Company A"
DEMO_B = "Made-up Company B"
COIN = "Made-up Coin"
# Where every notification that went anywhere is listed.
LOG = "/notifications/log"
# How long ago the seed's two buys were, in days.
BOUGHT_DAYS_AGO = 10


@dataclass(frozen=True)
class Seed:
    """The ids of what ``seed`` put in, read from the addresses the pages lead to."""

    demo_a: int
    demo_b: int
    coin: int
    portfolio: int
    watchlist: int


# The twelve pages of J14, by address: the five of the navigation, the two more the bar
# at the top leads to (what the search box finds, and the log under the bell), and one
# for each thing the seed put in. The names in braces are ``Seed``'s: ``address`` fills
# them in.
PAGES: tuple[str, ...] = (
    "/",
    "/watchlists",
    "/holdings",
    "/alerts",
    "/settings",
    "/search?q=demo",
    "/notifications/log",
    "/stocks/{demo_a}",
    "/stocks/{demo_b}",
    "/stocks/{coin}",
    "/holdings?portfolio={portfolio}",
    "/watchlists?list={watchlist}",
)

# What each stocker was seeded with, by its data folder.
_SEEDS: dict[Path, Seed] = {}


def address(path: str, seed: Seed) -> str:
    """One of ``PAGES`` with the seed's ids in it: ``/stocks/{demo_a}`` as ``/stocks/1``."""
    return path.format(**asdict(seed))


def bought_on() -> str:
    """The day of the seed's two buys: ten days before today, as a command takes a date."""
    return (datetime.now(UTC).date() - timedelta(days=BOUGHT_DAYS_AGO)).isoformat()


def seed_by_command(stocker: "Stocker") -> None:
    """All of J10 that a command can put in, and the watchlist. No browser is needed.

    Totals in pounds and times in UTC; "My portfolio" (first in, first out) with 10 of
    DEMO.A bought at €90.00 for £780.00 in all and 100 of DEMO.B bought at £2.00, both
    ten days ago; a watchlist "Watching" with the made-up coin on it.
    """
    day = bought_on()
    stocker.cli("settings", "display-currency", "GBP")
    stocker.cli("settings", "time-zone", "UTC")
    stocker.cli("portfolio", "add", PORTFOLIO, "--method", "fifo")
    stocker.cli(
        "trade",
        "add",
        PORTFOLIO,
        "FAKE:DEMO.A",
        "buy",
        day,
        "10",
        "90",
        "--paid-currency",
        "GBP",
        "--paid-total",
        "780",
    )
    stocker.cli("trade", "add", PORTFOLIO, "FAKE:DEMO.B", "buy", day, "100", "2")
    stocker.cli("watchlist", "add", WATCHLIST)
    stocker.cli("watchlist", "put", WATCHLIST, "FAKE:DEMO-USD")


def seed(page: Page, stocker: "Stocker") -> Seed:
    """Put J10 into ``stocker``: by command what a command can, the rest on ``page``.

    Only the pages can pin a stock, so DEMO.A is pinned there. The ids are read from
    the addresses the pages lead to. ``page`` is any page open on the stocker; it is
    left on DEMO.A's own page. ``seed_of`` hands the same ``Seed`` back later.
    """
    seed_by_command(stocker)

    page.goto(f"{stocker.url}/holdings")
    page.get_by_role("navigation", name="Which portfolio is shown").get_by_role(
        "link", name=PORTFOLIO, exact=True
    ).click()
    page.wait_for_url(re.compile(r"[?&]portfolio=\d+"))
    portfolio = _number_in(page.url, r"[?&]portfolio=(\d+)")
    demo_b = _stock_behind(page, DEMO_B)

    page.goto(f"{stocker.url}/watchlists")
    page.get_by_role("navigation", name="Which list is shown").get_by_role(
        "link", name=re.compile(rf"^{WATCHLIST} \(\d+\)$")
    ).click()
    page.wait_for_url(re.compile(r"[?&]list=\d+"))
    watchlist = _number_in(page.url, r"[?&]list=(\d+)")
    coin = _stock_behind(page, COIN)

    page.goto(f"{stocker.url}/holdings")
    demo_a = _stock_behind(page, DEMO_A)
    page.get_by_role("button", name="Pin to dashboard").click()
    page.get_by_role("button", name="Unpin").wait_for()

    found = Seed(demo_a=demo_a, demo_b=demo_b, coin=coin, portfolio=portfolio, watchlist=watchlist)
    _SEEDS[stocker.data_dir] = found
    return found


def seed_of(stocker: "Stocker") -> Seed:
    """What ``seed`` put into this stocker. Raises ``LookupError`` if it never did."""
    try:
        return _SEEDS[stocker.data_dir]
    except KeyError:
        raise LookupError("this stocker was not seeded on its pages") from None


def _stock_behind(page: Page, name: str) -> int:
    """Follow the link called ``name`` in a table's row, and read the id it leads to."""
    page.locator("main").get_by_role("link", name=name, exact=True).first.click()
    page.wait_for_url(re.compile(r"/stocks/\d+"))
    return _number_in(page.url, r"/stocks/(\d+)")


def _number_in(url: str, pattern: str) -> int:
    found = re.search(pattern, url)
    if found is None:
        raise AssertionError(f"{url} does not say which one it is")
    return int(found[1])


def add_alert(
    page: Page,
    stock_id: int,
    *,
    direction: str,
    price: str,
    keep: bool = False,
    confirm: bool = False,
) -> None:
    """Add an alert on a stock from its own page, as a person does.

    ``direction`` is the page's own word for it, "Rises to" or "Falls to", and ``price``
    is typed as it is given, in the stock's currency. ``keep`` chooses "Keep alerting"
    in place of stopping after one firing. ``page`` is taken to the stock's page unless
    it is on it already, and left there.

    A target the price has met already is asked about before it is saved. With
    ``confirm`` the question is answered "Save it anyway"; without, the form is left
    open on its question and nothing is stored. Otherwise this returns once the form
    has closed, which it does only when the alert was saved.
    """
    where = f"/stocks/{stock_id}"
    if urlsplit(page.url).path != where:
        page.goto(urljoin(page.url, where))
        page.wait_for_load_state("networkidle")
    alerts = page.locator("#stock-alerts")
    form = open_alert_form(page)
    chosen = form.get_by_label(direction, exact=True)
    if not chosen.is_checked():
        # Choosing a direction asks for the price's field again: typed into only after.
        with page.expect_response(_the_alert_form):
            chosen.check()
        answered(page)
    type_alert_price(page, form, price)
    if keep:
        form.get_by_label("Keep alerting", exact=True).check()
    form.get_by_role("button", name="Save alert", exact=True).click()
    asked = form.get_by_role("button", name="Save it anyway", exact=True)
    closed = alerts.locator("> .alert-form:empty")
    asked.or_(closed).first.wait_for(state="attached")
    if confirm and asked.count():
        asked.click()
        closed.wait_for(state="attached")
    answered(page)


def open_alert_form(page: Page) -> Locator:
    """Click "Add an alert" on the stock's page ``page`` is on, and hand back the form
    once it has opened in its place under the stock's alerts."""
    alerts = page.locator("#stock-alerts")
    alerts.get_by_role("link", name="Add an alert", exact=True).click()
    form = alerts.locator("> .alert-form form")
    form.wait_for()
    return form


def type_alert_price(page: Page, form: Locator, price: str) -> None:
    """Type ``price`` into an alert's form and leave the field, then wait for what
    stands beside it to have come: the price in your own currency."""
    type_into(page, form.get_by_label(re.compile("^Price, in ")), price, _the_alert_form)


def add_webhook(page: Page, name: str, address: str) -> None:
    """On Settings, add a place to send alerts: a webhook called ``name`` at ``address``.

    ``page`` is taken to Settings unless it is there, and left there once the place is
    in the list. Nothing is sent to the address by this.
    """
    if urlsplit(page.url).path != "/settings":
        page.goto(urljoin(page.url, "/settings"))
        page.wait_for_load_state("networkidle")
    panel = page.locator("#notifiers-panel")
    panel.get_by_text("Add a place to send alerts", exact=True).click()
    form = panel.locator("form.form")
    form.get_by_label("Name", exact=True).fill(name)
    form.get_by_label("Webhook", exact=True).check()
    form.get_by_label("Address", exact=True).fill(address)
    form.get_by_role("button", name="Save", exact=True).click()
    panel.locator(".notifier-row .who").get_by_text(name, exact=True).wait_for()
    answered(page)


def type_into(
    page: Page, field: Locator, text: str, asks: Callable[[Response], bool] | None = None
) -> None:
    """Type ``text`` into ``field`` key by key in place of what it holds, and leave it.

    As a person does, so that the browser says the field was changed when it is left;
    a value that is only set is not said to have changed. ``asks`` is given for a field
    that asks the server for something when it is left: this waits for that answer,
    and for it to be put in its place.
    """
    field.click()
    field.press("ControlOrMeta+a")
    field.press("Delete")
    field.press_sequentially(text)
    if asks is None:
        field.press("Tab")
        return
    with page.expect_response(asks):
        field.press("Tab")
    answered(page)


def _the_alert_form(response: Response) -> bool:
    return urlsplit(response.url).path == "/alerts/form"


def answered(page: Page) -> None:
    """Wait until nothing on the page is waiting for an answer it asked for, and what
    came has been put in its place. For after a click or a field left: a page that
    was idle before is "idle" at once, whatever it has just been made to ask."""
    page.wait_for_function(
        "() => !document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')"
    )


def log_rows(page: Page, stocker: "Stocker") -> int:
    """How many rows the notification log has now. ``page`` is not taken anywhere:
    the log is asked for beside it, as the same browser."""
    answer = page.request.get(f"{stocker.url}{LOG}")
    if answer.status != 200:
        raise AssertionError(f"the notification log answered {answer.status}")
    return len(re.findall(r'<tr id="log-row-\d+"', answer.text()))


def wait_for_fire(
    page: Page, stocker: "Stocker", *, seconds: int = 120, more_than: int | None = None
) -> None:
    """Wait until an alert has fired: until the notification log has a row more.

    More than ``more_than`` rows, or than it has when this is called: give the count
    read before the alert was saved (``log_rows``) when the alert may fire before this
    is called. The alert check runs every 30 seconds and the bell asks for itself only
    every 60, so it is the log that is asked, every two seconds, beside ``page``:
    ``page`` itself is not reloaded and goes on asking as it does.

    Raises ``AssertionError`` when nothing fired within ``seconds``.
    """
    before = log_rows(page, stocker) if more_than is None else more_than
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if log_rows(page, stocker) > before:
            return
        # The page's own clock: its polling goes on while this waits.
        page.wait_for_timeout(2000)
    raise AssertionError(f"no alert fired within {seconds} seconds")


def unread(page: Page) -> int:
    """How many notifications the bell at the top of ``page`` says are unread."""
    said = page.locator("#bell .bell-button").get_attribute("data-unread")
    if said is None:
        raise AssertionError("the bell does not say how many are unread")
    return int(said)


def inside(page: Page, part: Locator) -> bool:
    """Whether the first element of ``part`` is shown, and all of it between the left
    and right edges of the window: nothing of it is off to one side."""
    box = part.first.bounding_box()
    if box is None or box["width"] <= 0 or box["height"] <= 0:
        return False
    width: int = page.evaluate("document.documentElement.clientWidth")
    return box["x"] >= 0 and box["x"] + box["width"] <= width + 0.5


# Each token as the browser works it out: a probe is given the token as its colour.
_TOKENS = """
names => {
  const probe = document.createElement("span");
  document.body.append(probe);
  const found = {};
  for (const name of names) {
    probe.style.color = `var(--color-${name})`;
    found[name] = getComputedStyle(probe).color;
  }
  probe.remove();
  return found;
}
"""


def tokens_of(page: Page, names: Iterable[str]) -> dict[str, str]:
    """What each ``--color-<name>`` token of the page comes to, as the browser writes a
    colour: ``{"up": "rgb(23, 121, 76)"}``."""
    found: dict[str, str] = page.evaluate(_TOKENS, list(names))
    return found


def as_the_browser_writes(colour: str) -> str:
    """``#f4f6f8`` as ``rgb(244, 246, 248)``."""
    red, green, blue = (int(colour[at : at + 2], 16) for at in (1, 3, 5))
    return f"rgb({red}, {green}, {blue})"


def scrolls_sideways(page: Page) -> bool:
    """Whether the page is wider than its window, so that it scrolls from side to side."""
    wide: bool = page.evaluate(
        "document.scrollingElement.scrollWidth > document.scrollingElement.clientWidth"
    )
    return wide


def colour_of(page: Page, selector: str, prop: str = "color") -> str:
    """The colour the browser worked out for the first element matching ``selector``.

    As the browser writes it: ``rgb(23, 33, 43)``. ``prop`` is any CSS property that
    holds a colour: ``background-color``, ``border-top-color``.
    """
    value: str = page.locator(selector).first.evaluate(
        "(element, prop) => getComputedStyle(element).getPropertyValue(prop)", prop
    )
    return value


# Paints each background behind the element onto one white pixel, outermost first, then
# reads the pixel; then paints the text's colour over that and reads it again. The
# browser does the mixing of anything see-through, in whatever form the colour is written.
_PAINTED = """
element => {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 1;
  const pen = canvas.getContext("2d", { willReadFrequently: true });
  const paint = colour => { pen.fillStyle = colour; pen.fillRect(0, 0, 1, 1); };
  const read = () => Array.from(pen.getImageData(0, 0, 1, 1).data.slice(0, 3));
  const behind = [];
  for (let at = element; at; at = at.parentElement) {
    behind.unshift(getComputedStyle(at).backgroundColor);
  }
  paint("#ffffff");
  behind.forEach(paint);
  const background = read();
  paint(getComputedStyle(element).color);
  return { text: read(), background };
}
"""


def contrast(page: Page, selector: str) -> Decimal:
    """The WCAG contrast ratio of the text of the first element matching ``selector``.

    Its text colour against what is painted behind it: its own background, or the
    nearest one behind that. From 1 (the same colour) to 21 (black on white).
    """
    painted = page.locator(selector).first.evaluate(_PAINTED)
    text = _luminance(painted["text"])
    background = _luminance(painted["background"])
    lighter, darker = max(text, background), min(text, background)
    with maths():
        return divide(lighter + Decimal("0.05"), darker + Decimal("0.05"))


def _luminance(channels: list[int]) -> Decimal:
    """The relative luminance of a colour given as red, green and blue from 0 to 255."""
    with maths():
        red, green, blue = (_linear(divide(Decimal(channel), Decimal(255))) for channel in channels)
        return Decimal("0.2126") * red + Decimal("0.7152") * green + Decimal("0.0722") * blue


def _linear(channel: Decimal) -> Decimal:
    with maths():
        if channel <= Decimal("0.04045"):
            return divide(channel, Decimal("12.92"))
        return divide(channel + Decimal("0.055"), Decimal("1.055")) ** Decimal("2.4")
