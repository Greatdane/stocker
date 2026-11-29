"""The user's own settings: the currency figures are shown in, whether dividends count in
gains, how the screens look and what they show, and what a new alert starts with. And
whether this stocker is new: nothing in it that a person made or set.

Each is one row of ``settings`` for the one user there is. A setting that was never
set reads as its default, and reading stores nothing. Reading never raises: a stored
value of the wrong shape reads as the default too.

Each function takes a session and reads or writes on the calling thread; the caller
commits.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast, get_args
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.db.models import (
    AfterFire,
    Alert,
    DashboardPin,
    Notifier,
    Portfolio,
    ProviderSetting,
    Setting,
    Transaction,
    Watchlist,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.minor_units import major_currency_or_none
from stocker.services.provider_config import CHAINS_KEY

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
ALERT_DEFAULTS_KEY = "alert_defaults"
# Set once the first steps were finished or skipped: they are not offered again.
SETUP_DONE_KEY = "setup_done"
# Every ``settings`` row a person sets. What stocker stores by itself is not here: when
# the daily job ran, and the hash a password is kept as.
_SET_BY_A_PERSON = (
    DISPLAY_CURRENCY_KEY,
    COUNT_DIVIDENDS_KEY,
    THEME_KEY,
    UP_IS_RED_KEY,
    TIME_ZONE_KEY,
    HIDDEN_EXCHANGES_KEY,
    HIDE_SOLD_LINE_KEY,
    HIDDEN_SECTIONS_KEY,
    SHOW_PAID_GAIN_KEY,
    ALERT_DEFAULTS_KEY,
    # The order sources are asked in, as saved.
    CHAINS_KEY,
)

# The most an alert that keeps alerting can ask the price to move back, in percent,
# and the longest it can wait before it fires again: a week of minutes.
MAX_REARM_MARGIN_PCT = Decimal(50)
MAX_COOLDOWN_MINUTES = 7 * 24 * 60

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


@dataclass(frozen=True)
class AlertDefaults:
    """What a new alert starts with, until the form that makes it says otherwise."""

    # spend: it fires once. keep: it keeps alerting.
    after_fire: AfterFire = "spend"
    # For one that keeps alerting: how far back across its target the price has to
    # move, in percent of the target, before it is armed again.
    rearm_margin_pct: Decimal = Decimal(2)
    # And the least time between two firings.
    cooldown_minutes: int = 60


def _alert_defaults_or_none(
    after_fire: object, margin: object, cooldown: object
) -> AlertDefaults | None:
    """These three as the defaults for a new alert, or None if any is not one."""
    if not isinstance(after_fire, str) or after_fire not in get_args(AfterFire):
        return None
    if not isinstance(margin, Decimal) or not margin.is_finite():
        return None
    if not 0 <= margin <= MAX_REARM_MARGIN_PCT:
        return None
    # A bool is an int to Python, and is not a number of minutes.
    if isinstance(cooldown, bool) or not isinstance(cooldown, int):
        return None
    if not 0 <= cooldown <= MAX_COOLDOWN_MINUTES:
        return None
    return AlertDefaults(cast(AfterFire, after_fire), margin, cooldown)


def alert_defaults(session: Session) -> AlertDefaults:
    """What a new alert starts with. Spent once, 2% and 60 minutes until it is set.

    A stored value any part of which is of the wrong shape reads whole as the default.
    """
    value = _stored(session, ALERT_DEFAULTS_KEY)
    if not isinstance(value, dict):
        return AlertDefaults()
    margin = value.get("rearm_margin_pct")
    # Stored as a string, so that no digit is lost: a number there was not stored by this.
    if not isinstance(margin, str):
        return AlertDefaults()
    try:
        margin_pct = Decimal(margin)
    except InvalidOperation:
        return AlertDefaults()
    found = _alert_defaults_or_none(
        value.get("after_fire"), margin_pct, value.get("cooldown_minutes")
    )
    return found or AlertDefaults()


def set_alert_defaults(session: Session, defaults: AlertDefaults) -> None:
    """Start every new alert with these from now on. No stored alert is changed.

    Raises ``ValueError``, having stored nothing, unless the margin is from 0 to 50
    percent and the cooldown from 0 to 10080 minutes, which is a week.
    """
    checked = _alert_defaults_or_none(
        defaults.after_fire, defaults.rearm_margin_pct, defaults.cooldown_minutes
    )
    if checked is None:
        raise ValueError(f"{defaults!r} is not what a new alert can start with")
    _store(
        session,
        ALERT_DEFAULTS_KEY,
        {
            "after_fire": checked.after_fire,
            # A decimal string, never a float: no digit of it is lost.
            "rearm_margin_pct": format(checked.rearm_margin_pct, "f"),
            "cooldown_minutes": checked.cooldown_minutes,
        },
    )


def setup_wanted(session: Session) -> bool:
    """Whether this stocker is new, so that its first steps are offered.

    True while nothing is stored that a person made or set: no portfolio, trade,
    watchlist, pinned stock, alert, place to send alerts or saved key, and no setting
    of theirs, and the steps were neither finished nor skipped. What stocker stores by
    itself does not count: when the daily job ran, the hash a password is kept as, how
    a source has been answering, and a source switched on or off with no key saved.

    Reading stores nothing.
    """
    if session.get(Setting, (LOCAL_USER_ID, SETUP_DONE_KEY)) is not None:
        return False
    made = (
        select(Setting.key).where(Setting.key.in_(_SET_BY_A_PERSON)),
        select(Portfolio.id),
        select(Transaction.id),
        select(Watchlist.id),
        select(DashboardPin.instrument_id),
        select(Alert.id),
        select(Notifier.id),
        select(ProviderSetting.provider).where(ProviderSetting.api_key_sealed.is_not(None)),
    )
    return all(session.scalars(one.limit(1)).first() is None for one in made)


def set_setup_done(session: Session) -> None:
    """The first steps were finished or skipped: do not offer them again."""
    _store(session, SETUP_DONE_KEY, True)


def _stored(session: Session, key: str) -> Any:
    """What is stored under ``key``, whatever its shape, or None when nothing is."""
    row = session.get(Setting, (LOCAL_USER_ID, key))
    return None if row is None else row.value


def _store(
    session: Session, key: str, value: str | bool | list[str] | dict[str, str | int]
) -> None:
    ensure_local_user(session)
    row = session.get(Setting, (LOCAL_USER_ID, key))
    if row is None:
        session.add(Setting(user_id=LOCAL_USER_ID, key=key, value=value))
    else:
        row.value = value
    session.flush()
