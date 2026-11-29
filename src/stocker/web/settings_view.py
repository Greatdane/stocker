"""What the Settings page shows: its sections, the settings that are stored as the
forms of two of them print them, the access tokens, and what this install was started
with.

Nothing here writes. The functions that take a session read the database on the
calling thread.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from importlib import metadata
from typing import get_args
from zoneinfo import available_timezones

from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import AfterFire
from stocker.domain.exchanges import ExchangeTable
from stocker.i18n import _, format_number, format_typed, format_when, ngettext
from stocker.services import access as access_service
from stocker.services import user_settings
from stocker.services.user_settings import (
    MAX_COOLDOWN_MINUTES,
    MAX_REARM_MARGIN_PCT,
    AlertDefaults,
    DashboardSection,
    Theme,
)
from stocker.web import chrome


@dataclass(frozen=True)
class Section:
    """One section of the page: the anchor it is reached at, and its heading."""

    id: str
    title: str


def N_(message: str) -> str:
    """Mark ``message`` for translation and return it as it is. It is translated
    where it is printed (``routes_settings.sections_shown``), not when this is read."""
    return message


# Every section the page has or will have, in the page's order. A section is on the
# page once ``routes_settings.TEMPLATES`` names the template that fills it.
SECTIONS: tuple[Section, ...] = (
    Section("look", N_("Look and times")),
    Section("shows", N_("What the pages show")),
    Section("alerts", N_("New alerts")),
    Section("notifications", N_("Notifications")),
    Section("sources", N_("Data sources")),
    Section("access", N_("Access")),
    Section("data", N_("Your data")),
    Section("install", N_("This install")),
)


@dataclass(frozen=True)
class Look:
    """How the pages look and which clock they go by, as stored."""

    theme: Theme
    up_is_red: bool
    time_zone: str
    # Every time zone this machine knows, by name, for the field to offer.
    zones: list[str]
    # The currency totals are shown in, and every one on offer, that one included.
    display: str
    currencies: list[str]


@dataclass(frozen=True)
class Shows:
    """What the pages show and leave out, as stored."""

    count_dividends: bool
    sold_line: bool
    paid_gain: bool
    # Each section of the dashboard, in its order, and whether it is shown.
    sections: dict[DashboardSection, bool]
    # Each exchange of what is held, watched or pinned: its MIC, its name, and
    # whether it is in the markets row.
    exchanges: list[tuple[str, str, bool]]


@dataclass(frozen=True)
class NewAlerts:
    """What a new alert starts with, as its form has it: the choice, and the two
    numbers as text, as they are stored or as they were typed."""

    after_fire: AfterFire
    margin: str
    cooldown: str
    # The most each can be, written out: the percent, and the minutes.
    most_margin: str
    most_minutes: str


@dataclass(frozen=True)
class Install:
    """What this stocker was started with. Each row: what it is, the environment
    variable that sets it, and its value in words. No row carries a secret."""

    rows: list[tuple[str, str, str]]


@dataclass(frozen=True)
class TokenLine:
    """An access token as the list shows it. Of the token itself, its last four
    characters and no more: nothing else of it is kept to show."""

    id: int
    name: str
    hint: str
    # When it was made, and when it was last used, each a sentence.
    made: str
    last_used: str


@dataclass(frozen=True)
class Access:
    """Who may come in: whether a password is set, and the access tokens there are."""

    password_set: bool
    tokens: list[TokenLine]


@dataclass(frozen=True)
class TokenForm:
    """The form that makes a token: the name as it was typed, and why it was refused."""

    name: str = ""
    error: str = ""


@dataclass(frozen=True)
class MadeToken:
    """A token just made, for the one answer that shows it.

    Never printed: not in a log line, nor in what a failed test says.
    """

    name: str
    token: str = field(repr=False)

    @property
    def header(self) -> str:
        """The header a script sends it in, as it is written. No language's words."""
        return f"Authorization: Bearer {self.token}"


def access(session: Session, password_set: bool, locale: str) -> Access:
    """The access tokens, oldest first, their times in the time zone of Settings."""
    zone = user_settings.time_zone(session)
    return Access(
        password_set=password_set,
        tokens=[
            TokenLine(
                id=token.id,
                name=token.name,
                hint=token.hint,
                made=_("Made {when}").format(when=format_when(token.created_at, locale, zone)),
                last_used=_("Never used")
                if token.last_used_at is None
                else _("Last used {when}").format(
                    when=format_when(token.last_used_at, locale, zone)
                ),
            )
            for token in access_service.tokens(session)
        ],
    )


def look(session: Session) -> Look:
    display, others = chrome.currency_options(session)
    return Look(
        theme=user_settings.theme(session),
        up_is_red=user_settings.up_is_red(session),
        time_zone=user_settings.time_zone(session),
        zones=sorted(available_timezones()),
        display=display,
        currencies=sorted({display, *others}),
    )


def new_alerts_of(defaults: AlertDefaults, locale: str) -> NewAlerts:
    """``defaults`` as the form shows them: each number as it is typed in ``locale``."""
    return NewAlerts(
        after_fire=defaults.after_fire,
        margin=format_typed(defaults.rearm_margin_pct, locale),
        cooldown=str(defaults.cooldown_minutes),
        most_margin=format_number(MAX_REARM_MARGIN_PCT, locale, 0),
        most_minutes=format_number(Decimal(MAX_COOLDOWN_MINUTES), locale, 0),
    )


def new_alerts(session: Session, locale: str) -> NewAlerts:
    """What a new alert starts with, as stored."""
    return new_alerts_of(user_settings.alert_defaults(session), locale)


def shows(session: Session, exchanges: ExchangeTable) -> Shows:
    hidden_sections = user_settings.hidden_sections(session)
    hidden_exchanges = user_settings.hidden_exchanges(session)
    named = sorted(
        (chrome._name(mic, exchanges), mic) for mic in chrome.exchanges_followed(session)
    )
    return Shows(
        count_dividends=user_settings.count_dividends_in_gains(session),
        sold_line=not user_settings.hide_sold_line(session),
        paid_gain=user_settings.show_paid_gain(session),
        sections={name: name not in hidden_sections for name in get_args(DashboardSection)},
        exchanges=[(mic, name, mic not in hidden_exchanges) for name, mic in named],
    )


def install(settings: Settings, password_set: bool) -> Install:
    """What the environment set, in words. Of a secret, only whether it is set."""
    by_hash = password_set and bool((settings.password_hash or "").strip())
    return Install(
        rows=[
            (
                _("The address a browser reaches stocker at"),
                "STOCKER_PUBLIC_URL",
                settings.public_url
                or _("Not set: a link in a push is left out, and a webhook's link is a path."),
            ),
            (
                _("Host names answered beyond a home network's"),
                "STOCKER_ALLOWED_HOSTS",
                # Names side by side, and no sentence: nothing between them to translate.
                ", ".join(settings.allowed_hosts)
                or _("None: only localhost and a home network's names and addresses are answered."),
            ),
            (
                _("How often alerts are checked"),
                "STOCKER_ALERT_INTERVAL_SECONDS",
                _alerts_checked(settings),
            ),
            (
                _("How often an open page asks for its prices again"),
                "STOCKER_PAGE_REFRESH_SECONDS",
                _pages_refreshed(settings),
            ),
            (
                _("A secret key"),
                "STOCKER_SECRET_KEY",
                _("Saved keys and addresses are encrypted.")
                if settings.secret_key
                else _(
                    "Saved keys and addresses are not encrypted. They are as safe as the "
                    "data folder's permissions keep them."
                ),
            ),
            (
                _("A password"),
                "STOCKER_PASSWORD_HASH" if by_hash else "STOCKER_PASSWORD",
                _("A password is set: every page and the API ask for it.")
                if password_set
                else _(
                    "No password is set: whoever can reach stocker can read and change "
                    "everything in it."
                ),
            ),
            (_("The data folder"), "STOCKER_DATA_DIR", str(settings.data_dir.resolve())),
            (_("The version of stocker"), "", metadata.version("stocker")),
        ]
    )


def _span(seconds: int, locale: str) -> tuple[bool, int, str]:
    """Whether ``seconds`` is a whole number of minutes, then that number, or the
    seconds when it is not, as a count and as it is written."""
    in_minutes = seconds % 60 == 0
    count = seconds // 60 if in_minutes else seconds
    return in_minutes, count, format_number(Decimal(count), locale, 0)


def _alerts_checked(settings: Settings) -> str:
    if not settings.scheduler_enabled:
        return _("Alerts are not checked by this stocker (STOCKER_SCHEDULER_ENABLED is off).")
    in_minutes, count, written = _span(settings.alert_interval_seconds, settings.locale)
    if in_minutes:
        pattern = ngettext(
            "Alerts are checked every {count} minute.",
            "Alerts are checked every {count} minutes.",
            count,
        )
    else:
        pattern = ngettext(
            "Alerts are checked every {count} second.",
            "Alerts are checked every {count} seconds.",
            count,
        )
    return pattern.format(count=written)


def _pages_refreshed(settings: Settings) -> str:
    in_minutes, count, written = _span(settings.page_refresh_seconds, settings.locale)
    if in_minutes:
        pattern = ngettext(
            "An open page asks for its prices again every {count} minute.",
            "An open page asks for its prices again every {count} minutes.",
            count,
        )
    else:
        pattern = ngettext(
            "An open page asks for its prices again every {count} second.",
            "An open page asks for its prices again every {count} seconds.",
            count,
        )
    return pattern.format(count=written)
