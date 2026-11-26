import re
from dataclasses import replace
from decimal import Decimal
from html import unescape
from pathlib import Path
from typing import Any, Literal

import pytest
from httpx import AsyncClient
from jinja2 import Environment

from stocker.config import Settings
from stocker.i18n import make_jinja_env
from stocker.web import figures
from stocker.web.dashboard_view import MoverRow
from stocker.web.figures import GainView, Marks, Money, Part
from stocker.web.pages import STATIC_DIR
from stocker.web.prices import PriceView

TEMPLATES = Path(STATIC_DIR).parent / "templates"

# ---- Guard: no text in a template outside a translation ----

# Stands for one piece of Jinja: a tag, an expression, a comment, or a translated block.
PLACEHOLDER = "\x00"
# The name of the thing is the same in every language.
BRAND = "stocker"
_TAG = re.compile(r"""<[A-Za-z/!](?:[^>"']|"[^"]*"|'[^']*')*>""")
_ENTITY = re.compile(r"&#?\w+;")
_TWO_LETTERS = re.compile(r"[^\W\d_]{2}")
_VALUE = r"""\s*=\s*(?:"([^"]*)"|'([^']*)')"""
# Attributes a person reads or hears, or is asked to confirm.
_READ = re.compile(r"(?<![\w:@.-])(aria-label|title|placeholder|alt|hx-confirm)" + _VALUE)
# Attributes Alpine works out: a quoted word in one may be put on the page.
_WORKED_OUT = re.compile(r"(?<![\w@.-])((?:x-|:)[\w:.-]+)" + _VALUE)
_QUOTED = re.compile(r"'([^']*)'|\"([^\"]*)\"|`([^`]*)`")
# A quoted word that is only compared with is a value, like the one a radio button sends.
_COMPARED = re.compile(r"[!=]==?\s*'[^']*'|'[^']*'\s*[!=]==?")


def _without_jinja(env: Environment, source: str) -> str:
    """``source`` with each piece of Jinja, and all of each translated block, made a placeholder."""
    kept: list[str] = []
    in_translation = False
    opening = False
    for _lineno, kind, value in env.lex(source):
        if kind == "data" and not in_translation:
            kept.append(value)
            continue
        kept.append(PLACEHOLDER)
        if kind == "block_begin":
            opening = True
        elif kind == "name" and opening:
            opening = False
            if value == "trans":
                in_translation = True
            elif value == "endtrans":
                in_translation = False
    return "".join(kept)


def _says_something(text: str) -> bool:
    return _TWO_LETTERS.search(text.replace(BRAND, "")) is not None


def bare_text(env: Environment, source: str) -> list[str]:
    """Every piece of ``source`` that a person would read and no translator would see."""
    html = _without_jinja(env, source)
    found: list[str] = []
    for match in _READ.finditer(html):
        value = match[2] if match[2] is not None else match[3]
        if _says_something(value):
            found.append(match[0])
    for match in _WORKED_OUT.finditer(html):
        value = match[2] if match[2] is not None else match[3]
        for quoted in _QUOTED.finditer(_COMPARED.sub("", value)):
            if _says_something(next(group for group in quoted.groups() if group is not None)):
                found.append(match[0])
                break
    for piece in _ENTITY.sub(" ", _TAG.sub(PLACEHOLDER, html)).split(PLACEHOLDER):
        if _says_something(piece):
            found.append(piece.strip())
    return found


@pytest.fixture
def env(settings: Settings) -> Environment:
    return make_jinja_env(settings)


@pytest.mark.parametrize(
    "source",
    [
        "<p>Nothing yet.</p>",
        "<p>{{ count }} alerts</p>",
        "<p>{% if on %}On{% endif %}</p>",
        "<p>{% trans %}Add an alert{% endtrans %} now</p>",
        '<button aria-label="Close">{{ _("Close") }}</button>',
        '<a title="More about {{ name }}">{{ name }}</a>',
        "<input placeholder='Search'>",
        '<img src="/static/logo.svg" alt="Logo">',
        '<button hx-delete="/alerts/1" hx-confirm="Delete this alert?">{{ _("Delete") }}</button>',
        """<span x-text="open ? 'Hide' : 'Show'"></span>""",
        """<button :aria-label="open ? 'Close the list' : label"></button>""",
        """<div x-data="{ label: 'Saved' }"></div>""",
        """<div x-bind:title="'Twelve'"></div>""",
        "<p>Zoë</p>",
        "<p>価格</p>",
        '<p class="a > b">Nothing yet.</p>',
        "<p>&nbsp;Prices</p>",
    ],
)
def test_the_guard_finds_text_no_translator_would_see(env: Environment, source: str) -> None:
    assert bare_text(env, source)


@pytest.mark.parametrize(
    "source",
    [
        '<p class="empty">{{ _("Nothing yet.") }}</p>',
        "<p>{% trans %}Add an alert{% endtrans %}</p>",
        "<p>{% trans count=n %}{{ count }} day{% pluralize %}{{ count }} days{% endtrans %}</p>",
        '<a class="brand" href="/">stocker</a>',
        "<title>{% block title %}{% endblock %} · stocker</title>",
        '<span aria-hidden="true">▲</span> <span>▼</span> ≈ ·',
        """<nav aria-label="{{ _('Main') }}"></nav>""",
        '<button aria-label="{% trans %}Close{% endtrans %}"></button>',
        """<button hx-confirm="{{ _('Delete this alert?') }}"></button>""",
        '<span x-text="label"></span>',
        """<div x-data="{ kind: '{{ form.kind }}', on: false }" x-show="kind === 'ntfy'"></div>""",
        """<div x-show="'email' !== kind" :aria-expanded="open"></div>""",
        "{# Shown when nothing is held. #}<p>{{ sentence }}</p>",
        '<svg viewBox="0 0 20 20"><path d="M5 8.5a5 5 0 0 1 10 0Z"/></svg>',
        "<p>{{ a }}, {{ b }} &nbsp; (1)</p>",
        '<input name="symbol" type="text" autocomplete="off" data-title="x">',
    ],
)
def test_the_guard_lets_through_what_is_translated_or_says_nothing(
    env: Environment, source: str
) -> None:
    assert bare_text(env, source) == []


def test_no_template_has_text_outside_a_translation(env: Environment) -> None:
    templates = sorted(TEMPLATES.rglob("*.html"))
    assert len(templates) > 8
    found = {
        str(path.relative_to(TEMPLATES)): bare
        for path in templates
        if (bare := bare_text(env, path.read_text(encoding="utf-8")))
    }
    assert found == {}


# ---- The page frame ----

NAV = [
    ("/", "Dashboard"),
    ("/watchlists", "Watchlists"),
    ("/holdings", "Holdings"),
    ("/alerts", "Alerts"),
    ("/settings/notifications", "Settings"),
]


@pytest.mark.parametrize(
    ("path", "here"),
    [
        ("/", "Dashboard"),
        ("/alerts", "Alerts"),
        ("/settings/notifications", "Settings"),
        ("/holdings", "Holdings"),
    ],
)
async def test_every_page_has_the_nav_the_search_box_and_the_footer(
    client: AsyncClient, path: str, here: str
) -> None:
    r = await client.get(path)
    assert r.status_code == 200
    html = r.text
    for href, label in NAV:
        current = ' class="here" aria-current="page"' if label == here else ""
        assert f'<a href="{href}"{current}>{label}</a>' in html
    assert html.count('aria-current="page"') == 1
    assert '<form class="find" action="/search" method="get" role="search">' in html
    assert '<label class="sr-only" for="find">Find a stock by name or ticker</label>' in html
    assert re.search(
        r'<input [^>]*id="find" name="q" [^>]*placeholder="Find a stock by name or ticker"', html
    )
    after_the_page = html[html.index("</main>") :]
    assert "<footer" in after_the_page
    assert "stocker is not financial or tax advice and never places trades." in after_the_page
    assert 'id="bell" hx-get="/notifications/bell"' in html


async def test_the_frame_keeps_a_place_for_what_loads_later(client: AsyncClient) -> None:
    html = (await client.get("/alerts")).text
    bar, rest = html.split('<main class="page">')
    assert 'id="currency"' in bar
    assert 'id="markets"' in bar
    assert 'id="banners"' in rest
    assert rest.index('id="banners"') < rest.index("<h1>")


def test_the_page_grows_to_1640_pixels_with_a_small_margin() -> None:
    css = (STATIC_DIR / "css" / "input.css").read_text(encoding="utf-8")
    assert "--container-page: 102.5rem;" in css
    assert "--spacing-pad: clamp(1rem, 2.4vw, 2rem);" in css
    page = css[css.index("  .page {") :]
    page = page[: page.index("}")]
    assert "max-inline-size: var(--container-page);" in page
    assert "padding: var(--spacing-pad);" in page


# ---- The macros every page prints its figures with ----


def macros(env: Environment) -> Any:
    return env.get_template("_macros.html").module


def words(html: str) -> str:
    """What a page says once its tags are gone, as a screen reader meets it."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", str(html)))).strip()


def gbp(value: str) -> Money:
    return figures.money(Decimal(value), "GBP", locale="en_GB")


def part(kind: Literal["price", "fx", "dividends"], value: str) -> Part:
    money = gbp(value)
    amount = Decimal(value)
    return Part(kind, money, "up" if amount > 0 else "down" if amount < 0 else "flat")


def gain(*parts: Part, mark: bool = False) -> GainView:
    marks = figures.marks(estimated=mark, provisional=False)
    return GainView(
        value=gbp("2182.10"),
        cost=gbp("2040.00"),
        total=figures.change(Decimal("142.10"), "GBP", of=Decimal("2040"), locale="en_GB"),
        parts=parts,
        marks=marks,
        cost_marks=marks,
    )


def test_money_is_printed_as_it_was_worked_out(env: Environment) -> None:
    assert str(macros(env).money(gbp("-72.71"))) == "-£72.71"


def test_a_mark_goes_in_brackets_after_its_figure(env: Environment) -> None:
    estimated = figures.marks(estimated=True, provisional=False)
    both = figures.marks(estimated=True, provisional=True)
    assert words(macros(env).marked("£860.00", estimated)) == "£860.00 (estimated)"
    assert (
        words(macros(env).marked("£860.00", both))
        == "£860.00 (estimated; a recent day's rate, not final)"
    )


def test_a_figure_with_no_mark_has_no_brackets(env: Environment) -> None:
    unmarked = Marks(estimated=False, provisional=False, text="")
    assert str(macros(env).marked("£860.00", unmarked)) == "£860.00"


def test_a_change_macro_says_up_or_down_in_words_too(env: Environment) -> None:
    up = figures.change(Decimal("510"), "GBP", of=Decimal("2770"), locale="en_GB")
    down = figures.change(Decimal("-72.71"), "GBP", of=Decimal("2770"), locale="en_GB")
    risen = str(macros(env).change(up))
    fallen = str(macros(env).change(down))
    # The arrow is not the only signal, and neither is the colour.
    assert '<span aria-hidden="true">▲</span>' in risen
    assert '<span class="sr-only">up</span>' in risen
    assert 'class="change up"' in risen
    assert words(risen) == "▲ up £510.00 (18.41%)"
    assert '<span aria-hidden="true">▼</span>' in fallen
    assert '<span class="sr-only">down</span>' in fallen
    assert 'class="change down"' in fallen
    assert words(fallen) == "▼ down £72.71 (2.62%)"


def test_a_change_of_nothing_has_no_arrow_and_no_colour(env: Environment) -> None:
    flat = figures.change(Decimal("0.001"), "GBP", of=Decimal("2770"), locale="en_GB")
    html = str(macros(env).change(flat))
    assert 'class="change flat"' in html
    assert "▲" not in html
    assert "▼" not in html
    assert words(html).startswith("£0.00")


def test_a_change_with_nothing_to_take_a_percentage_of_prints_the_amount_alone(
    env: Environment,
) -> None:
    up = figures.change(Decimal("510"), "GBP", locale="en_GB")
    assert words(macros(env).change(up)) == "▲ up £510.00"


def test_a_chip_is_the_percentage_alone_on_its_wash(env: Environment) -> None:
    down = figures.change(Decimal("-0.52"), "EUR", of=Decimal("69.88"), locale="en_GB")
    html = str(macros(env).chip(down))
    assert 'class="chip down"' in html
    assert '<span class="sr-only">down</span>' in html
    assert words(html) == "▼ down 0.74%"


def test_a_chip_with_no_percentage_is_not_drawn(env: Environment) -> None:
    up = figures.change(Decimal("510"), "GBP", locale="en_GB")
    assert str(macros(env).chip(up)).strip() == ""


PRICE, RATES, PAID = part("price", "172.90"), part("fx", "-30.80"), part("dividends", "12.00")


@pytest.mark.parametrize(
    ("parts", "price_words", "sentence"),
    [
        ((PRICE, RATES), "prices", "£172.90 from share prices, -£30.80 from exchange rates"),
        ((PRICE, RATES), "price", "£172.90 from the share price, -£30.80 from the exchange rate"),
        (
            (PRICE, RATES, PAID),
            "prices",
            "£172.90 from share prices, -£30.80 from exchange rates, £12.00 from dividends",
        ),
        (
            (PRICE, RATES, PAID),
            "price",
            "£172.90 from the share price, -£30.80 from the exchange rate, £12.00 from dividends",
        ),
        ((PRICE, PAID), "prices", "£172.90 from share prices, £12.00 from dividends"),
        ((PRICE, PAID), "price", "£172.90 from the share price, £12.00 from dividends"),
    ],
)
def test_a_gain_says_where_it_came_from_in_one_sentence(
    env: Environment, parts: tuple[Part, ...], price_words: str, sentence: str
) -> None:
    html = str(macros(env).gain(gain(*parts), price_words))
    assert words(html) == "▲ up £142.10 (6.97%) " + sentence
    assert f'<div class="why">{sentence}</div>'.replace(
        "-£30.80", '<span class="down">-£30.80</span>'
    ) in re.sub(r"\s*\n\s*", "", html)


def test_each_parts_sentence_is_one_message_for_a_translator(env: Environment) -> None:
    source = (TEMPLATES / "_macros.html").read_text(encoding="utf-8")
    messages = {
        message[0] if isinstance(message, tuple) else message
        for _line, _function, message in env.extract_translations(source)
    }
    assert {
        "%(price)s from share prices, %(rates)s from exchange rates",
        "%(price)s from the share price, %(rates)s from the exchange rate",
        "%(price)s from share prices, %(rates)s from exchange rates, %(dividends)s from dividends",
        "%(price)s from the share price, %(rates)s from the exchange rate, "
        "%(dividends)s from dividends",
        "%(price)s from share prices, %(dividends)s from dividends",
        "%(price)s from the share price, %(dividends)s from dividends",
    } <= messages


def test_a_near_alert_is_one_message_for_each_direction_and_whether_held(
    env: Environment,
) -> None:
    # Pre-flight ruling 84: never what it is for and its target put side by side.
    source = (TEMPLATES / "_dashboard_alerts.html").read_text(encoding="utf-8")
    messages = {
        message[0] if isinstance(message, tuple) else message
        for _line, _function, message in env.extract_translations(source)
    }
    assert {
        "<b>Sell</b> at %(target)s",
        "<b>Warn me</b> at %(target)s",
        "<b>Watch</b> at %(target)s",
        "<b>Buy</b> at %(target)s",
    } <= messages
    assert "<b>%(label)s</b> %(target)s" not in messages


def test_a_gain_with_no_parts_is_the_total_alone(env: Environment) -> None:
    html = str(macros(env).gain(gain(), "prices"))
    assert words(html) == "▲ up £142.10 (6.97%)"
    assert 'class="why"' not in html


def test_a_gains_mark_follows_its_total(env: Environment) -> None:
    html = str(macros(env).gain(gain(PRICE, RATES, mark=True), "price"))
    assert words(html).startswith("▲ up £142.10 (6.97%) (estimated) £172.90 from the share price")


def test_what_a_provider_named_is_escaped_in_an_empty_state(env: Environment) -> None:
    html = str(macros(env).empty("Nothing held in <b>ACME</b> yet."))
    assert html == '<p class="empty">Nothing held in &lt;b&gt;ACME&lt;/b&gt; yet.</p>'


def test_the_price_macro_is_there_for_the_stock_page_to_fill(env: Environment) -> None:
    assert callable(macros(env).price)


def test_a_movers_price_at_a_days_rate_says_which_day_as_a_pin_card_does(
    env: Environment,
) -> None:
    price = PriceView(
        own="€69.36",
        converted="£58.12",
        same_money=False,
        converted_note="at the rate of 17 Nov 2026",
        change=None,
        source_line="at 14:05 CET, from Fake",
        credit=None,
        extended=None,
    )
    row = MoverRow(1, "Made-up", "ZZZV", "/stocks/1", price, None)
    movers = words(
        env.get_template("_dashboard_movers.html").render(movers=[row], lists=[], mover_credits=[])
    )
    assert "€69.36 ≈ £58.12 at the rate of 17 Nov 2026" in movers
    # With no rate at all, the note stands where the second price would.
    none = replace(price, converted=None, converted_note="no exchange rate to GBP just now")
    alone = words(
        env.get_template("_dashboard_movers.html").render(
            movers=[replace(row, price=none)], lists=[], mover_credits=[]
        )
    )
    assert "€69.36 no exchange rate to GBP just now" in alone


def test_no_template_uses_a_money_filter_and_the_environment_has_none(env: Environment) -> None:
    """Money is written by the view (``web.figures``) and printed as it comes. A filter
    that rounds to the currency's decimals would write a price per share wrongly. The
    ``money`` macro of ``_macros.html`` is another thing: it prints what was written."""
    assert "money" not in env.filters
    templates = sorted(TEMPLATES.rglob("*.html"))
    assert len(templates) > 8
    used = [
        path.name
        for path in templates
        if re.search(r"\|\s*money\b", path.read_text(encoding="utf-8"))
    ]
    assert used == []
