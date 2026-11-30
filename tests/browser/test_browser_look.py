"""The look, in a real browser: the dark theme, red for a rise, the gain in the currency
paid, the forms that open in a row, and the chart.

Every price is made up (J9 to J11). The colours are held against ``stocker.web.look``,
which is where the pages' tokens get their values.
"""

from collections.abc import Mapping

import pytest
from harness import WIDTHS, Stocker, open_page, setting
from pages import (
    add_alert,
    answered,
    as_the_browser_writes,
    bought_on,
    colour_of,
    contrast,
    inside,
    scrolls_sideways,
    seed_of,
    tokens_of,
    type_alert_price,
    type_into,
)
from playwright.sync_api import Browser, Locator, Page

from stocker.web.look import DARK, LIGHT

pytestmark = pytest.mark.browser

TOKENS = {"light": LIGHT, "dark": DARK}
# What red for a rise changes: a rise and a fall, and the wash behind each.
SWAPPED = {"up": "down", "down": "up", "up-wash": "down-wash", "down-wash": "up-wash"}
PHONE = 375
# Text in the soft colour: when a price is from, and the ticker beside a name.
SOFT = ".price .age"


def _written(tokens: Mapping[str, str]) -> dict[str, str]:
    """Each token of a theme as the browser writes a colour."""
    return {name: as_the_browser_writes(value) for name, value in tokens.items()}


def _today(page: Page, stocker: Stocker, which: str) -> Locator:
    """The day's change of one of the seed's two holdings, in its row on Holdings."""
    found = seed_of(stocker)
    stock = {"a": found.demo_a, "b": found.demo_b}[which]
    return page.locator(f"#held-{found.portfolio}-{stock} td[data-label='Today'] .change")


def _colour(part: Locator) -> str:
    colour: str = part.first.evaluate("element => getComputedStyle(element).color")
    return colour


# --- the themes ------------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_the_dark_theme_set_from_the_command_line_is_what_the_pages_show(
    width: int, seeded: Stocker, chromium: Browser
) -> None:
    stock = f"/stocks/{seed_of(seeded).demo_a}"
    light = _written(LIGHT)
    dark = _written(DARK)
    before = open_page(chromium, seeded, stock, width=width)
    assert colour_of(before, ".sheet", "background-color") == light["sheet"]
    assert colour_of(before, "h1") == light["ink"]

    with setting(seeded, "theme", "dark"):
        for path in (stock, "/holdings", "/alerts", "/settings"):
            page = open_page(chromium, seeded, path, width=width)
            # The sheet is dark and what is written on it light.
            assert colour_of(page, ".sheet", "background-color") == dark["sheet"], path
            assert colour_of(page, "h1") == dark["ink"], path
            assert contrast(page, "h1") >= 7, path
            assert contrast(page, ".sheet") >= 4.5, path
            assert not scrolls_sideways(page), path
            assert page.problems == [], path
        for path in (stock, "/holdings"):
            page = open_page(chromium, seeded, path, width=width)
            # The soft text is still read: when a price is from.
            assert colour_of(page, SOFT) == dark["soft"], path
            assert contrast(page, SOFT) >= 4.5, path

    after = open_page(chromium, seeded, stock, width=width)
    assert colour_of(after, ".sheet", "background-color") == light["sheet"]
    assert contrast(after, SOFT) >= 4.5


# --- red for a rise --------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_a_rise_is_green_and_a_fall_red_until_the_colours_are_swapped(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    tokens = _written(TOKENS[theme])
    page = open_page(chromium, seeded, "/holdings", width=width)
    rise, fall = _today(page, seeded, "a"), _today(page, seeded, "b")

    # J9: DEMO.A is up 2.04% on the day and DEMO.B down 1.96%.
    assert "2.04%" in rise.inner_text() and "▲" in rise.inner_text()
    assert "1.96%" in fall.inner_text() and "▼" in fall.inner_text()
    assert _colour(rise) == tokens["up"]
    assert _colour(fall) == tokens["down"]
    assert tokens_of(page, tokens) == tokens
    assert tokens["up"] != tokens["down"]

    with setting(seeded, "colours", "red-up"):
        page = open_page(chromium, seeded, "/holdings", width=width)
        rise, fall = _today(page, seeded, "a"), _today(page, seeded, "b")
        assert _colour(rise) == tokens["down"]
        assert _colour(fall) == tokens["up"]
        # The arrows say which way, whatever the colour.
        assert "2.04%" in rise.inner_text() and "▲" in rise.inner_text()
        assert "1.96%" in fall.inner_text() and "▼" in fall.inner_text()
        # A rise and a fall take each other's colour, their washes with them, and
        # nothing else on the page changes.
        swapped = tokens_of(page, tokens)
        assert swapped == {name: tokens[SWAPPED.get(name, name)] for name in tokens}
        assert {name for name in tokens if swapped[name] != tokens[name]} == set(SWAPPED)

    page = open_page(chromium, seeded, "/holdings", width=width)
    assert _colour(_today(page, seeded, "a")) == tokens["up"]


@pytest.mark.parametrize("width", WIDTHS)
def test_an_error_is_never_the_colour_that_swaps(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    tokens = _written(TOKENS[theme])
    stock = f"/stocks/{seed_of(seeded).demo_a}"

    with setting(seeded, "colours", "red-up"):
        page = open_page(chromium, seeded, stock, width=width)
        alerts = page.locator("#stock-alerts")
        alerts.get_by_role("link", name="Add an alert", exact=True).click()
        form = alerts.locator("> .alert-form form")
        # No price was typed: the form is refused, and says why beside the field.
        form.get_by_role("button", name="Save alert", exact=True).click()
        said = form.locator(".error").first
        said.wait_for()

        assert said.inner_text().strip() != ""
        assert _colour(said) == tokens["error"]
        assert contrast(page, "#stock-alerts .alert-form .error") >= 4.5
        # On the same page a rise is in the colour of a fall: the swap is on.
        assert _colour(page.locator(".head .price .change.up")) == tokens["down"]
        assert tokens["error"] != tokens["up"]
        # Nothing was stored by it.
        assert alerts.locator(".targets li").count() == 0

    page = open_page(chromium, seeded, stock, width=width)
    assert page.locator("#stock-alerts .targets li").count() == 0


# --- the gain ----------------------------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_the_paid_column_shows_the_gain_in_the_currency_paid(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(seeded)
    held = f"#held-{found.portfolio}-{found.demo_a}"
    show, hide = "Show the gain in the currency paid", "Hide the gain in the currency paid"

    with setting(seeded, "display-currency", "EUR"):
        page = open_page(chromium, seeded, "/holdings", width=width)
        assert "£70.00" not in page.locator(held).inner_text()
        page.get_by_role("button", name=show, exact=True).click()
        try:
            page.get_by_role("button", name=hide, exact=True).wait_for()
            row = page.locator(held)
            # J11: €100.00 in euros, £70.00 in the pounds that were paid.
            assert "€100.00" in row.locator("td[data-label='Since you bought']").inner_text()
            paid = row.locator("td[data-label='In the currency paid']")
            assert "£70.00" in paid.inner_text()
            assert not scrolls_sideways(page)
            cells = row.locator("th, td")
            for at in range(cells.count()):
                assert inside(page, cells.nth(at)), cells.nth(at).inner_text()
                # Nothing of a cell is cut off by its own edge.
                assert cells.nth(at).evaluate("cell => cell.scrollWidth <= cell.clientWidth + 1"), (
                    cells.nth(at).inner_text()
                )
            # No rate from pounds to euros is to be had, so DEMO.B is left out of the
            # gain: the sentence saying so is read whole, with nothing moved sideways.
            left_out = page.locator(f"#held-{found.portfolio}-{found.demo_b}-problem .left-out")
            assert "is left out of the gain" in left_out.inner_text()
            assert inside(page, left_out)
            assert page.locator("#holdings-table .wide").evaluate(
                "place => place.scrollWidth <= place.clientWidth + 1"
            )
            if width == PHONE:
                # One column, in reading order: each figure under the one before it.
                boxes = [cells.nth(at).bounding_box() for at in range(cells.count())]
                assert all(box is not None for box in boxes)
                tops = [box["y"] for box in boxes if box is not None]
                assert tops == sorted(tops) and len(set(tops)) == len(tops)
                assert len({box["x"] for box in boxes if box is not None}) == 1
        finally:
            # The column has no command: it is switched back where it was switched on.
            page.goto(f"{seeded.url}/holdings")
            if page.get_by_role("button", name=hide, exact=True).count():
                page.get_by_role("button", name=hide, exact=True).click()
                page.get_by_role("button", name=show, exact=True).wait_for()

    page = open_page(chromium, seeded, "/holdings", width=width)
    assert page.get_by_role("button", name=show, exact=True).count() == 1
    assert "£70.00" in page.locator(held).inner_text()  # the gain itself, in pounds again


@pytest.mark.parametrize("width", WIDTHS)
def test_the_gain_splits_into_prices_and_exchange_rates(
    width: int, theme: str, seeded: Stocker, chromium: Browser
) -> None:
    page = open_page(chromium, seeded, "/holdings", width=width)

    totals = page.locator("#totals")
    # J10: £120.00 gained, £135.00 of it from prices and £15.00 lost to exchange rates.
    assert "£120.00 (12.24%)" in totals.inner_text()
    why = totals.locator(".why")
    assert why.inner_text() == "£135.00 from share prices, -£15.00 from exchange rates"
    assert inside(page, why)
    # What was lost is in the colour of a fall, and is read on the sheet.
    assert _colour(why.locator(".down")) == _written(TOKENS[theme])["down"]
    assert contrast(page, "#totals .why .down") >= 4.5
    assert not scrolls_sideways(page)


# --- the forms that open in a row ------------------------------------------------------


@pytest.mark.parametrize("width", WIDTHS)
def test_a_form_in_a_row_opens_in_place_and_saves(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    slot = f"#trades-{found.portfolio}-{found.demo_b}"

    def opened_trade(page: Page) -> Locator:
        """The form that edits DEMO.B's one trade, opened under its row on Holdings."""
        row = page.locator(f"#held-{found.portfolio}-{found.demo_b} + tr.under")
        row.get_by_text("Trades", exact=True).click()
        page.locator(slot).get_by_role("link", name="Edit", exact=True).click()
        form = page.locator(f"{slot}-form form")
        form.wait_for()
        return form

    # Holdings: the note of DEMO.B's trade, in the form that opens under its row.
    page = open_page(chromium, fresh_seeded, "/holdings", width=width)
    form = opened_trade(page)
    assert inside(page, form) and not scrolls_sideways(page)
    assert form.get_by_label("Quantity", exact=True).input_value() == "100"
    form.get_by_label("Note to self", exact=True).fill("Bought on a dip")
    form.get_by_role("button", name="Save the trade", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    assert not scrolls_sideways(page)
    page.reload()
    # The table of trades has no column for a note: it is read where it is changed.
    form = opened_trade(page)
    assert form.get_by_label("Note to self", exact=True).input_value() == "Bought on a dip"
    assert page.problems == []

    # A watchlist: a note beside the coin, in its row.
    page = open_page(chromium, fresh_seeded, f"/watchlists?list={found.watchlist}", width=width)
    row = page.locator(f"#watch-{found.coin}")
    row.get_by_role("link", name="Add a note beside Made-up Coin", exact=True).click()
    form = row.locator("form.form")
    form.wait_for()
    assert inside(page, form) and not scrolls_sideways(page)
    form.get_by_label("A note beside Made-up Coin", exact=True).fill("Only a look")
    form.get_by_role("button", name="Save the note", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    page.reload()
    row = page.locator(f"#watch-{found.coin}")
    assert row.locator(".note").inner_text() == "Only a look"
    assert row.locator("form.form").count() == 0
    assert not scrolls_sideways(page) and page.problems == []

    # An alert's own Edit, on the stock's page: 110 becomes 112.
    stock = f"/stocks/{found.demo_a}"
    page = open_page(chromium, fresh_seeded, stock, width=width)
    add_alert(page, found.demo_a, direction="Rises to", price="110")
    row = page.locator("#stock-alerts .targets li")
    assert "€110.00" in row.inner_text()
    row.get_by_role("link", name="Edit", exact=True).click()
    form = row.locator(".alert-form form")
    form.wait_for()
    assert inside(page, form) and not scrolls_sideways(page)
    type_alert_price(page, form, "112")
    form.get_by_role("button", name="Save alert", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    page.reload()
    row = page.locator("#stock-alerts .targets li")
    assert "rises to €112.00" in row.inner_text() and "€110.00" not in row.inner_text()
    assert row.locator("form").count() == 1  # only what pauses it: no form is open

    # And on the Alerts page: a second alert at 110 becomes 112 in the row under its own.
    add_alert(page, found.demo_a, direction="Rises to", price="110")
    page = open_page(chromium, fresh_seeded, "/alerts", width=width)
    listed = page.locator("#alerts-list tbody").filter(has_text="€110.00")
    assert listed.count() == 1
    listed.get_by_role("link", name="Edit", exact=True).click()
    form = listed.locator(".alert-form form")
    form.wait_for()
    assert inside(page, form) and not scrolls_sideways(page)
    type_into(page, form.get_by_label("Price, in EUR", exact=True), "112")
    form.get_by_role("button", name="Save alert", exact=True).click()
    form.wait_for(state="detached")
    answered(page)
    page.reload()
    said = page.locator("#alerts-list").inner_text()
    assert said.count("€112.00") == 2 and "€110.00" not in said
    assert page.locator("#alerts-list .alert-form form").count() == 0
    assert not scrolls_sideways(page) and page.problems == []


# --- the chart -------------------------------------------------------------------------

# What stocker gave ECharts for the chart on the page, read back from ECharts itself:
# the day and price of each trade's dot, and each line across the plot.
_OPTION = """
() => {
  const drawn = window.echarts.getInstanceByDom(document.querySelector("[data-chart]"));
  const option = drawn.getOption();
  const prices = option.series[0];
  return {
    dots: prices.markPoint.data.map(dot => ({
      day: option.xAxis[0].data[dot.coord[0]],
      price: String(dot.coord[1]),
      fill: dot.itemStyle.color,
      edge: dot.itemStyle.borderColor,
    })),
    lines: prices.markLine.data.map(line => ({
      price: String(line.yAxis),
      colour: line.lineStyle.color,
      dash: line.lineStyle.type,
      label: line.label.formatter(),
      text: line.label.color,
    })),
  };
}
"""
_DRAWN = """
() => {
  const plot = document.querySelector("[data-chart]");
  return Boolean(
    plot && window.echarts && window.echarts.getInstanceByDom(plot) && plot.querySelector("canvas")
  );
}
"""
# How many different colours the chart's canvas holds: one, or none, is a blank chart.
_COLOURS = """
() => {
  const canvas = document.querySelector("[data-chart] canvas");
  const dots = canvas.getContext("2d").getImageData(0, 0, canvas.width, canvas.height).data;
  const seen = new Set();
  for (let at = 0; at < dots.length; at += 4) {
    seen.add((dots[at] << 24) | (dots[at + 1] << 16) | (dots[at + 2] << 8) | dots[at + 3]);
  }
  return seen.size;
}
"""
# The tokens chart.js draws with, read where it reads them: the custom properties of
# <html>, as they are written (``colours()`` in static/js/chart.js).
_CHART_TOKENS = """
names => Object.fromEntries(names.map(name => [
  name, getComputedStyle(document.documentElement).getPropertyValue(`--color-${name}`).trim(),
]))
"""


def _six_digits(colour: str) -> str:
    """A colour as the stylesheet may have shortened it, written out: ``#fff`` as ``#ffffff``."""
    colour = colour.lower()
    if len(colour) == 4:
        return "#" + "".join(letter * 2 for letter in colour[1:])
    return colour


def _chart(chromium: Browser, stocker: Stocker, width: int) -> Page:
    page = open_page(chromium, stocker, f"/stocks/{seed_of(stocker).demo_a}", width=width)
    page.wait_for_function(_DRAWN)
    return page


@pytest.mark.parametrize("width", WIDTHS)
def test_the_chart_draws_its_markers_in_the_themes_colours(
    width: int, fresh_seeded: Stocker, chromium: Browser
) -> None:
    found = seed_of(fresh_seeded)
    page = open_page(chromium, fresh_seeded, f"/stocks/{found.demo_a}", width=width)
    add_alert(page, found.demo_a, direction="Rises to", price="110")

    def drawn_in(tokens: Mapping[str, str]) -> None:
        page = _chart(chromium, fresh_seeded, width)
        assert page.locator("[data-chart-failed]").is_hidden()
        assert page.evaluate(_COLOURS) > 2
        # chart.js draws with the page's own tokens, and they are this theme's.
        read = page.evaluate(_CHART_TOKENS, ["ink", "soft", "alert", "sheet"])
        assert {name: _six_digits(value) for name, value in read.items()} == {
            name: tokens[name] for name in read
        }
        option = page.evaluate(_OPTION)
        # A full dot on the day of the buy, at what was paid for a share.
        assert [(dot["day"], dot["price"]) for dot in option["dots"]] == [(bought_on(), "90")]
        (dot,) = option["dots"]
        assert _six_digits(dot["fill"]) == tokens["ink"]
        assert _six_digits(dot["edge"]) == tokens["ink"]
        # A dotted line at what a share cost, and a dashed one at the alert's target.
        cost, target = sorted(option["lines"], key=lambda line: int(line["price"]))
        assert (cost["price"], cost["dash"], cost["label"]) == ("90", "dotted", "Cost €90.00")
        assert _six_digits(cost["colour"]) == _six_digits(cost["text"]) == tokens["soft"]
        assert (target["price"], target["dash"], target["label"]) == (
            "110",
            "dashed",
            "Sell €110.00",
        )
        assert _six_digits(target["colour"]) == _six_digits(target["text"]) == tokens["alert"]
        assert page.problems == []

    drawn_in(LIGHT)
    with setting(fresh_seeded, "theme", "dark"):
        drawn_in(DARK)
    assert LIGHT["soft"] != DARK["soft"] and LIGHT["alert"] != DARK["alert"]


def test_the_chart_fits_a_phone(theme: str, seeded: Stocker, chromium: Browser) -> None:
    page = _chart(chromium, seeded, PHONE)

    chart = page.locator("#chart").bounding_box()
    plot = page.locator("[data-chart]").bounding_box()
    canvas = page.locator("[data-chart] canvas").bounding_box()
    assert chart is not None and plot is not None and canvas is not None
    # The plot is as wide as the column it is in, and the canvas as wide as the plot.
    column = page.locator("[data-chart]").evaluate(
        "plot => { const around = getComputedStyle(plot.parentElement);"
        " return plot.parentElement.clientWidth - parseFloat(around.paddingLeft)"
        " - parseFloat(around.paddingRight); }"
    )
    assert abs(plot["width"] - column) <= 1
    assert abs(canvas["width"] - plot["width"]) <= 1
    assert plot["height"] >= 200
    assert inside(page, page.locator("[data-chart] canvas"))
    # Every button that chooses a range or a drawing is within the chart's width.
    buttons = page.locator("#chart .tabs a")
    assert buttons.count() == 11
    for at in range(buttons.count()):
        box = buttons.nth(at).bounding_box()
        assert box is not None, at
        assert box["x"] >= chart["x"] - 0.5, buttons.nth(at).inner_text()
        assert box["x"] + box["width"] <= chart["x"] + chart["width"] + 0.5, buttons.nth(
            at
        ).inner_text()
    # The ranges stand on one line.
    ranges = page.locator("#chart .tabs nav").first.locator("a")
    assert len({ranges.nth(at).bounding_box()["y"] for at in range(ranges.count())}) == 1  # type: ignore[index]
    assert page.evaluate(_COLOURS) > 2
    assert not scrolls_sideways(page)
    assert page.problems == []
