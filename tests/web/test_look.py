import re
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.services import user_settings
from stocker.services.user_settings import Theme
from stocker.web.look import DARK, LIGHT, look_css
from stocker.web.pages import STATIC_DIR

INPUT_CSS = (STATIC_DIR / "css" / "input.css").read_text(encoding="utf-8")
TEMPLATES = Path(STATIC_DIR).parent / "templates"

SWAPPED = {"up": "down", "down": "up", "up-wash": "down-wash", "down-wash": "up-wash"}


def theme_block(css: str) -> str:
    """What is between the braces of ``@theme``."""
    found = re.search(r"\n@theme[^{\n]*\{(.*?)\n\}", css, re.DOTALL)
    assert found is not None
    return found[1]


def tokens_of(css: str) -> dict[str, str]:
    """Every ``--color-name: value`` in ``css``, the last one winning as it does in a browser."""
    return dict(re.findall(r"--color-([a-z-]+):\s*([^;}]+)", css))


def channel(eight_bit: int) -> Decimal:
    """One of red, green and blue as WCAG 2 makes it linear."""
    share = Decimal(eight_bit) / Decimal(255)
    if share <= Decimal("0.04045"):
        return share / Decimal("12.92")
    return ((share + Decimal("0.055")) / Decimal("1.055")) ** Decimal("2.4")


def luminance(colour: str) -> Decimal:
    assert re.fullmatch(r"#[0-9a-f]{6}", colour), colour
    red, green, blue = (channel(int(colour[i : i + 2], 16)) for i in (1, 3, 5))
    return Decimal("0.2126") * red + Decimal("0.7152") * green + Decimal("0.0722") * blue


def contrast(one: str, other: str) -> Decimal:
    lighter, darker = sorted((luminance(one), luminance(other)), reverse=True)
    return (lighter + Decimal("0.05")) / (darker + Decimal("0.05"))


def red_for_up(tokens: Mapping[str, str]) -> dict[str, str]:
    return {name: tokens[SWAPPED.get(name, name)] for name in tokens}


def test_contrast_is_worked_out_as_wcag_does() -> None:
    assert contrast("#000000", "#ffffff") == 21
    assert contrast("#ffffff", "#ffffff") == 1
    # The grey known for being just 4.5 to 1 on white.
    assert Decimal("4.54") < contrast("#767676", "#ffffff") < Decimal("4.55")
    # The light alert colour is a little short of 4.5, which is why it is held to 3.
    assert Decimal("4.47") < contrast("#a8690c", "#ffffff") < Decimal("4.49")


def test_the_light_values_are_the_stylesheets_own() -> None:
    assert tokens_of(theme_block(INPUT_CSS)) == LIGHT


def test_every_colour_token_has_a_dark_value() -> None:
    assert set(DARK) == set(re.findall(r"--color-([a-z-]+):", theme_block(INPUT_CSS)))


def test_the_dark_values_are_the_ones_chosen() -> None:
    assert DARK == {
        "page": "#10151b",
        "sheet": "#171e26",
        "ink": "#e6ebf0",
        "soft": "#9aa6b2",
        "faint": "#6b7682",
        "rule": "#26303b",
        "up": "#4cc38a",
        "down": "#f0806c",
        "alert": "#e0a445",
        "alert-wash": "#3a2c10",
        "up-wash": "#12301f",
        "down-wash": "#3a1a15",
        "error": "#f0806c",
        "ok": "#4cc38a",
    }


def test_the_washes_behind_a_chip_are_the_mockups() -> None:
    assert LIGHT["up-wash"] == "#e4f3ea"
    assert LIGHT["down-wash"] == "#fbe9e6"


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=["light", "dark"])
def test_text_can_be_read_on_the_sheet(tokens: Mapping[str, str]) -> None:
    assert contrast(tokens["ink"], tokens["sheet"]) >= 7
    for name in ("soft", "up", "down", "error", "ok"):
        assert contrast(tokens[name], tokens["sheet"]) >= Decimal("4.5"), name
    # The alert colour draws lines and edges, and words only when they are bold or large.
    assert contrast(tokens["alert"], tokens["sheet"]) >= 3


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=["light", "dark"])
def test_a_banner_can_be_read_on_its_wash(tokens: Mapping[str, str]) -> None:
    banners = re.search(r"\.banners \{([^}]*)\}", INPUT_CSS)
    assert banners is not None and "background: var(--color-alert-wash);" in banners[1]
    # Its words are the page's own ink: no colour of theirs is set.
    assert "color:" not in banners[1].replace("background: var(--color-alert-wash);", "")
    assert contrast(tokens["ink"], tokens["alert-wash"]) >= 7


@pytest.mark.parametrize(
    "tokens",
    [LIGHT, DARK, red_for_up(LIGHT), red_for_up(DARK)],
    ids=["light", "dark", "light, red for up", "dark, red for up"],
)
def test_a_chip_can_be_read_on_its_wash(tokens: Mapping[str, str]) -> None:
    assert contrast(tokens["up"], tokens["up-wash"]) >= Decimal("4.5")
    assert contrast(tokens["down"], tokens["down-wash"]) >= Decimal("4.5")


def test_light_adds_nothing() -> None:
    assert look_css("light", up_is_red=False) == ""


def test_dark_sets_every_token() -> None:
    css = look_css("dark", up_is_red=False)
    assert css.startswith(":root{")
    assert "@media" not in css
    assert tokens_of(css) == DARK


def test_dark_and_system_use_the_same_values() -> None:
    dark = look_css("dark", up_is_red=False)
    system = look_css("system", up_is_red=False)
    assert system == "@media (prefers-color-scheme: dark){" + dark + "}"


def test_red_for_up_swaps_the_colours_and_their_washes() -> None:
    assert tokens_of(look_css("dark", up_is_red=True)) == red_for_up(DARK)
    assert tokens_of(look_css("light", up_is_red=True)) == {
        "up": LIGHT["down"],
        "down": LIGHT["up"],
        "up-wash": LIGHT["down-wash"],
        "down-wash": LIGHT["up-wash"],
    }


def test_red_for_up_is_swapped_in_whichever_theme_the_device_has() -> None:
    system = look_css("system", up_is_red=True)
    light, separator, dark = system.partition("@media (prefers-color-scheme: dark){")
    assert separator
    assert light == look_css("light", up_is_red=True)
    assert dark == look_css("dark", up_is_red=True) + "}"


def test_the_stylesheet_uses_logical_properties_only() -> None:
    assert not re.search(
        r"\b(margin|padding|border)-(left|right)\b"
        r"|\btext-align:\s*(left|right)"
        r"|(?<![-\w])(left|right):",
        INPUT_CSS,
    )


def test_only_the_tokens_name_a_colour() -> None:
    rest = re.sub(r"/\*.*?\*/", "", INPUT_CSS.replace(theme_block(INPUT_CSS), ""), flags=re.DOTALL)
    # U+0020-007E in a font's unicode-range is no colour.
    rest = re.sub(r"unicode-range:[^;]+;", "", rest)
    assert not re.findall(r"#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?|oklch|oklab)\(", rest)
    assert not re.findall(r":\s*(?:white|black|red|green|gr[ae]y|orange)\b", rest)


JAPANESE_RANGE = "U+3000-30FF, U+4E00-9FFF, U+FF00-FFEF"


def font_faces(family: str) -> list[dict[str, str]]:
    """Each @font-face rule of ``family`` in the stylesheet, as its declarations."""
    faces = [
        dict(re.findall(r"([\w-]+):\s*([^;]+);", body))
        for body in re.findall(r"@font-face\s*\{([^}]*)\}", INPUT_CSS)
    ]
    return [face for face in faces if face["font-family"] == f'"{family}"']


def test_the_stylesheet_names_the_japanese_family_after_the_latin_one() -> None:
    assert (
        '--font-sans: "IBM Plex Sans", "IBM Plex Sans JP", system-ui, sans-serif;'
        in theme_block(INPUT_CSS)
    )


def test_the_japanese_faces_are_fetched_only_for_japanese_text() -> None:
    faces = font_faces("IBM Plex Sans JP")
    assert {face["font-weight"]: face["src"] for face in faces} == {
        "400 500": 'url("../fonts/IBMPlexSansJP-Regular.woff2") format("woff2")',
        "600": 'url("../fonts/IBMPlexSansJP-SemiBold.woff2") format("woff2")',
    }
    for face in faces:
        assert face["unicode-range"] == JAPANESE_RANGE
        assert (face["font-style"], face["font-display"]) == ("normal", "swap")
    # No Latin face answers for a Japanese character, and no Japanese face for a Latin one.
    latin = font_faces("IBM Plex Sans")
    assert len(latin) == 3
    for face in latin:
        assert "U+0020-007E" in face["unicode-range"]
        assert not re.search(r"U\+(3[0-9A-F]{3}|[4-9][0-9A-F]{3}|FF)", face["unicode-range"])


def test_one_width_turns_the_columns_into_one() -> None:
    assert set(re.findall(r"@media\s*\(([^)]+)\)", INPUT_CSS)) == {"min-width: 47.5rem"}


def test_the_stock_page_has_its_two_columns_and_puts_the_trades_last_on_a_phone() -> None:
    assert "grid-template-columns: minmax(0, 1.6fr) minmax(20rem, 1fr);" in INPUT_CSS
    orders = dict(re.findall(r"\.body > \.(chart|side|ledger) \{\s*order: (\d);", INPUT_CSS))
    assert orders == {"chart": "1", "side": "2", "ledger": "3"}


@pytest.mark.parametrize(
    "name",
    [
        "sheet",
        "title",
        "two",
        "list",
        "total",
        "pins",
        "pin",
        "ports",
        "body",
        "side",
        "ledger",
        "chip",
        "dot",
    ],
)
def test_the_layout_classes_of_the_mockups_are_there(name: str) -> None:
    assert re.search(rf"^  \.{name}[ ,{{]", INPUT_CSS, re.MULTILINE), name


async def test_light_is_the_default_and_adds_nothing(client: AsyncClient) -> None:
    r = await client.get("/chrome/look.css")
    assert r.status_code == 200
    assert r.text == ""
    assert r.headers["content-type"] == "text/css; charset=utf-8"
    assert r.headers["cache-control"] == "no-cache"


async def test_the_stylesheet_follows_the_settings(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        user_settings.set_theme(session, "system")
        user_settings.set_up_is_red(session, True)
    r = await client.get("/chrome/look.css")
    assert r.text == look_css("system", up_is_red=True)
    assert r.headers["content-type"] == "text/css; charset=utf-8"


def test_every_page_links_the_look_after_the_stylesheet() -> None:
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert base.index('href="/static/css/app.css"') < base.index('href="/chrome/look.css"')


def test_words_in_the_alert_colour_are_bold() -> None:
    """On white the light alert colour is short of what small, regular text needs."""
    css = re.sub(r"/\*.*?\*/", "", INPUT_CSS, flags=re.DOTALL)
    rules = {
        selector.strip(): body
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if re.search(r"(?<![-\w])color: var\(--color-alert\);", body)
    }
    # The bell is a drawing. The count beside it is checked below.
    bell = rules.pop('.bell-button:not([data-unread="0"])')
    assert "font-weight" not in bell
    assert len(rules) >= 5
    for selector, body in rules.items():
        assert "font-weight: 600;" in body, selector


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=["light", "dark"])
def test_the_count_beside_the_bell_is_in_ink_on_its_wash(tokens: Mapping[str, str]) -> None:
    # In the bell's alert colour it would be 3.96 to 1 on its wash in light.
    count = re.search(r"\.bell-count \{([^{}]*)\}", INPUT_CSS)
    assert count is not None
    assert "color: var(--color-ink);" in count[1]
    assert "background: var(--color-alert-wash);" in count[1]
    assert contrast(tokens["ink"], tokens["alert-wash"]) >= 7


@pytest.mark.parametrize("tokens", [LIGHT, DARK], ids=["light", "dark"])
def test_a_mistake_is_the_red_of_a_fall_and_a_success_the_green_of_a_rise(
    tokens: Mapping[str, str],
) -> None:
    assert tokens["error"] == tokens["down"]
    assert tokens["ok"] == tokens["up"]


@pytest.mark.parametrize("theme", ["light", "dark", "system"])
def test_red_for_up_leaves_mistakes_red_and_successes_green(theme: Theme) -> None:
    plain = tokens_of(look_css(theme, up_is_red=False))
    swapped = tokens_of(look_css(theme, up_is_red=True))
    for name in ("error", "ok"):
        assert swapped.get(name) == plain.get(name), name
    # In full: whatever the look says of them, it is the theme's own red and green.
    assert red_for_up(DARK)["error"] == DARK["error"] == "#f0806c"
    assert red_for_up(DARK)["ok"] == DARK["ok"] == "#4cc38a"
    assert "--color-error" not in look_css("light", up_is_red=True)
    assert "--color-ok" not in look_css("light", up_is_red=True)
    assert "--color-error:#f0806c" in look_css("dark", up_is_red=True)
    assert "--color-ok:#4cc38a" in look_css("dark", up_is_red=True)


def test_only_gains_and_losses_use_the_colours_that_swap() -> None:
    css = re.sub(r"/\*.*?\*/", "", INPUT_CSS, flags=re.DOTALL)
    using = {
        selector.strip(): token
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        for token in re.findall(r"var\(--color-(up|down|error|ok)\)", body)
    }
    assert using == {
        ".up": "up",
        ".down": "down",
        ".dot.open": "ok",
        ".row .result-ok": "ok",
        ".row .result-failed": "error",
        '.input[aria-invalid="true"]': "error",
        ".error": "error",
        ".logged .held .failed": "error",
    }
