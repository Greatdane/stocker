"""The colours of the pages: light, dark, or as the device has it, and red for a rise.

The stylesheet (``static/css/input.css``) defines every colour once, as a token, with
its light value. What is here writes the few lines of CSS that give the tokens other
values, for the setting the owner chose. The pages link it after the stylesheet, so it
wins. A light page with green for a rise needs nothing, and gets nothing.
"""

from collections.abc import Mapping
from types import MappingProxyType

from stocker.services.user_settings import Theme

# Token name to value, for every --color-* token of input.css. A test holds LIGHT
# against the stylesheet, and checks that DARK has the same names.
LIGHT: Mapping[str, str] = MappingProxyType(
    {
        "page": "#f4f6f8",
        "sheet": "#ffffff",
        "ink": "#17212b",
        "soft": "#5f6b78",
        "faint": "#98a2ad",
        "rule": "#e3e7ec",
        "up": "#17794c",
        "down": "#b83a2b",
        "alert": "#a8690c",
        "alert-wash": "#fbf0d9",
        "up-wash": "#e4f3ea",
        "down-wash": "#fbe9e6",
        "error": "#b83a2b",
        "ok": "#17794c",
    }
)
DARK: Mapping[str, str] = MappingProxyType(
    {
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
)

# With red for a rise, each of these takes the other's value. The arrows never change,
# and neither do "error" and "ok": a mistake stays red and a success green.
_SWAPPED = {"up": "down", "down": "up", "up-wash": "down-wash", "down-wash": "up-wash"}
_WHEN_THE_DEVICE_IS_DARK = "@media (prefers-color-scheme: dark)"


def look_css(theme: Theme, up_is_red: bool) -> str:
    """The CSS that turns the stylesheet's light, green-for-a-rise pages into the ones chosen.

    Empty when that is what was chosen. For ``system`` the dark values apply only while
    the device is dark, and red for a rise is swapped within whichever theme applies.
    """
    light = _root(LIGHT, only_swapped=True) if up_is_red else ""
    dark = _root(_red_for_up(DARK) if up_is_red else DARK, dark=True)
    if theme == "light":
        return light
    if theme == "dark":
        return dark
    return f"{light}{_WHEN_THE_DEVICE_IS_DARK}{{{dark}}}"


def _red_for_up(tokens: Mapping[str, str]) -> dict[str, str]:
    return {name: tokens[_SWAPPED.get(name, name)] for name in tokens}


def _root(tokens: Mapping[str, str], *, only_swapped: bool = False, dark: bool = False) -> str:
    """One ``:root`` rule giving ``tokens``, or only the four that red for a rise swaps."""
    if only_swapped:
        tokens = {name: tokens[other] for name, other in _SWAPPED.items()}
    lines = [f"--color-{name}:{value}" for name, value in tokens.items()]
    if dark:
        # So that the browser draws its own parts dark too: scroll bars, the date picker.
        lines.append("color-scheme:dark")
    return ":root{" + ";".join(lines) + "}"
