"""The user's own settings: the currency figures are shown in, whether dividends count in
gains, and how the screens look and what they show.

Each is one row of ``settings`` for the one user there is. A setting that was never
set reads as its default, and reading stores nothing. Reading never raises: a stored
value of the wrong shape reads as the default too.

Each function takes a session and reads or writes on the calling thread; the caller
commits.
"""

from collections.abc import Iterable
from typing import Any, Literal, cast, get_args
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from stocker.db.models import Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.minor_units import major_currency_or_none

DISPLAY_CURRENCY_KEY = "display_currency"
COUNT_DIVIDENDS_KEY = "count_dividends_in_gains"
DEFAULT_DISPLAY_CURRENCY = "USD"

THEME_KEY = "theme"
UP_IS_RED_KEY = "up_is_red"
TIME_ZONE_KEY = "time_zone"
HIDDEN_EXCHANGES_KEY = "hidden_exchanges"
HIDE_SOLD_LINE_KEY = "hide_sold_line"
HIDDEN_SECTIONS_KEY = "hidden_sections"
SHOW_PAID_GAIN_KEY = "show_paid_gain"

# system: light or dark as the device the page is read on has it.
Theme = Literal["light", "dark", "system"]
DashboardSection = Literal["totals", "pins", "alerts", "watchlists", "portfolios"]
DEFAULT_THEME: Theme = "light"
DEFAULT_TIME_ZONE = "UTC"


def display_currency(session: Session) -> str:
    """The currency holdings and gains are shown in: US dollars until one is set.

    A stored value that is not a currency reads as the default too.
    """
    row = session.get(Setting, (LOCAL_USER_ID, DISPLAY_CURRENCY_KEY))
    if row is None or not isinstance(row.value, str):
        return DEFAULT_DISPLAY_CURRENCY
    return major_currency_or_none(row.value) or DEFAULT_DISPLAY_CURRENCY


def set_display_currency(session: Session, currency: str) -> None:
    """Show holdings and gains in ``currency`` from now on.

    Raises ``ValueError``, having stored nothing, unless it is a currency in its major
    unit, written exactly: GBP, never GBp or gbp.
    """
    if major_currency_or_none(currency) is None:
        raise ValueError(f"{currency!r} is not a currency figures can be shown in")
    _store(session, DISPLAY_CURRENCY_KEY, currency)


def count_dividends_in_gains(session: Session) -> bool:
    """Whether the dividends received are counted in the gains shown. False until it is set."""
    row = session.get(Setting, (LOCAL_USER_ID, COUNT_DIVIDENDS_KEY))
    return row is not None and row.value is True


def set_count_dividends_in_gains(session: Session, on: bool) -> None:
    """Count the dividends received in the gains shown, or stop counting them."""
    _store(session, COUNT_DIVIDENDS_KEY, bool(on))


def theme(session: Session) -> Theme:
    """Whether the pages are light, dark, or as the device has it. Light until it is set."""
    value = _stored(session, THEME_KEY)
    if isinstance(value, str) and value in get_args(Theme):
        return cast(Theme, value)
    return DEFAULT_THEME


def set_theme(session: Session, theme: Theme) -> None:
    """Show the pages in ``theme`` from now on. Raises ``ValueError`` for one that is none."""
    if theme not in get_args(Theme):
        raise ValueError(f"{theme!r} is not a theme")
    _store(session, THEME_KEY, theme)


def up_is_red(session: Session) -> bool:
    """Whether a rise is shown in red and a fall in green. False, green for a rise, until set."""
    return _stored(session, UP_IS_RED_KEY) is True


def set_up_is_red(session: Session, on: bool) -> None:
    """Show a rise in red and a fall in green, or the other way round."""
    _store(session, UP_IS_RED_KEY, bool(on))


def is_time_zone(zone: object) -> bool:
    """Whether ``zone`` is the name of a time zone this machine knows, like Europe/London."""
    if not isinstance(zone, str) or not zone or zone != zone.strip():
        return False
    try:
        ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        # Not found, not a name a zone can have, or the name of a folder of zones.
        return False
    return True


def time_zone(session: Session) -> str:
    """The time zone times are shown in. UTC until one is set."""
    value = _stored(session, TIME_ZONE_KEY)
    return value if isinstance(value, str) and is_time_zone(value) else DEFAULT_TIME_ZONE


def set_time_zone(session: Session, zone: str) -> None:
    """Show times in ``zone`` from now on.

    Raises ``ValueError``, having stored nothing, unless ``zoneinfo`` knows it.
    """
    if not is_time_zone(zone):
        raise ValueError(f"{zone!r} is not a time zone")
    _store(session, TIME_ZONE_KEY, zone)


def hidden_exchanges(session: Session) -> frozenset[str]:
    """The exchanges, by MIC, that are not shown among the markets. None until some are set."""
    value = _stored(session, HIDDEN_EXCHANGES_KEY)
    if not isinstance(value, list) or not all(isinstance(mic, str) and mic for mic in value):
        return frozenset()
    return frozenset(value)


def set_hidden_exchanges(session: Session, mics: Iterable[str]) -> None:
    """Hide these exchanges, and no others, from now on.

    A MIC is stored in capitals, as an instrument has it, however it was written.
    Raises ``ValueError``, having stored nothing, if one of them is not a name.
    """
    wanted = list(mics)
    if not all(isinstance(mic, str) and mic for mic in wanted):
        raise ValueError("an exchange is named by its MIC")
    _store(session, HIDDEN_EXCHANGES_KEY, sorted({mic.upper() for mic in wanted}))


def hide_sold_line(session: Session) -> bool:
    """Whether the line for shares that were sold is left off. False until it is set."""
    return _stored(session, HIDE_SOLD_LINE_KEY) is True


def set_hide_sold_line(session: Session, on: bool) -> None:
    """Leave the line for shares that were sold off, or show it."""
    _store(session, HIDE_SOLD_LINE_KEY, bool(on))


def hidden_sections(session: Session) -> frozenset[DashboardSection]:
    """The sections of the dashboard that are not shown. None until one is hidden."""
    value = _stored(session, HIDDEN_SECTIONS_KEY)
    sections = get_args(DashboardSection)
    if not isinstance(value, list) or not all(
        isinstance(section, str) and section in sections for section in value
    ):
        return frozenset()
    return frozenset(cast(list[DashboardSection], value))


def set_section_shown(session: Session, section: DashboardSection, shown: bool) -> None:
    """Show this section of the dashboard, or hide it. The others stay as they are.

    Raises ``ValueError`` for a section the dashboard does not have.
    """
    if section not in get_args(DashboardSection):
        raise ValueError(f"{section!r} is not a section of the dashboard")
    hidden = set(hidden_sections(session))
    if shown:
        hidden.discard(section)
    else:
        hidden.add(section)
    _store(session, HIDDEN_SECTIONS_KEY, sorted(hidden))


def show_paid_gain(session: Session) -> bool:
    """Whether the gain in the currency a holding was paid for in is shown too. False until set."""
    return _stored(session, SHOW_PAID_GAIN_KEY) is True


def set_show_paid_gain(session: Session, on: bool) -> None:
    """Show the gain in the currency a holding was paid for in as well, or stop showing it."""
    _store(session, SHOW_PAID_GAIN_KEY, bool(on))


def _stored(session: Session, key: str) -> Any:
    """What is stored under ``key``, whatever its shape, or None when nothing is."""
    row = session.get(Setting, (LOCAL_USER_ID, key))
    return None if row is None else row.value


def _store(session: Session, key: str, value: str | bool | list[str]) -> None:
    ensure_local_user(session)
    row = session.get(Setting, (LOCAL_USER_ID, key))
    if row is None:
        session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=value))
    else:
        row.value = value
    session.flush()
