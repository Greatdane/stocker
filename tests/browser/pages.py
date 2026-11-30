"""What a person does on stocker's pages, in the pages' own words.

No pytest in here, so that ``scripts/screenshots.py`` can use it as the tests do.
"""

import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING

from playwright.sync_api import Page

from stocker.domain.exact import divide, maths

if TYPE_CHECKING:
    from harness import Stocker

PORTFOLIO = "My portfolio"
WATCHLIST = "Watching"
DEMO_A = "Made-up Company A"
DEMO_B = "Made-up Company B"
COIN = "Made-up Coin"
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
