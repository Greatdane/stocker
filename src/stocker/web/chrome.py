"""What every page shows beside its own content: which exchanges are open, what the
owner should know before reading the figures, and the currency the figures are in.

Nothing here works anything out. The states are the calendar service's, the health
is the health board's, and a split's sentence was written when the split was applied.
The functions that take a session read the database on the calling thread.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from stocker.db.models import Instrument, NotificationLog, Transaction
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.minor_units import major_currency_or_none
from stocker.i18n import _, format_countdown, format_time
from stocker.providers.health import Health
from stocker.services import user_settings
from stocker.services.alert_dispatch import IN_APP_CHANNEL
from stocker.services.calendars import ExchangeStatus
from stocker.services.instruments import exchanges_of
from stocker.services.pins import pinned_instrument_ids
from stocker.services.splits import SPLIT_CAUSE
from stocker.services.trades import held_instrument_ids
from stocker.services.watchlists import watched_instrument_ids

# Always on offer in the switch, whatever is held.
COMMON_CURRENCIES = ("USD", "GBP", "EUR", "JPY")
# Where the browser goes when the page it came from cannot be told, or is not ours.
HOME = "/"


@dataclass(frozen=True)
class Market:
    mic: str
    # For the dot: True only when the exchange is trading, not on its break.
    open: bool
    sentence: str


@dataclass(frozen=True)
class Banner:
    kind: Literal["split", "health"]
    sentence: str
    # A split's stock page, when it is known.
    stock_url: str | None


# --- the markets row -----------------------------------------------------------------------


def exchanges_followed(session: Session) -> list[str]:
    """The exchanges of what is held, watched or pinned, the hidden ones included, by MIC.

    A coin trades on no exchange, whatever it was stored with, and is never counted.
    """
    followed = (
        held_instrument_ids(session)
        | watched_instrument_ids(session)
        | pinned_instrument_ids(session)
    )
    return sorted(exchanges_of(session, followed))


def followed_mics(session: Session) -> list[str]:
    """The exchanges of what is held, watched or pinned, less the hidden ones, by MIC."""
    hidden = user_settings.hidden_exchanges(session)
    return [mic for mic in exchanges_followed(session) if mic not in hidden]


def markets(
    statuses: Sequence[ExchangeStatus], exchanges: ExchangeTable, now: datetime, *, locale: str
) -> list[Market]:
    """One sentence for each exchange, the one whose state changes soonest first.

    Those that change together are in the order of their names, and one with no time
    of a next change comes after every one that has it.
    """
    named = [(_name(status.mic, exchanges), status) for status in statuses]
    with_a_time = [(name, status) for name, status in named if status.next_change is not None]
    without = [(name, status) for name, status in named if status.next_change is None]
    with_a_time.sort(key=lambda pair: (pair[1].next_change, pair[0]))
    without.sort(key=lambda pair: pair[0])
    return [
        Market(
            mic=status.mic,
            open=status.state == "open",
            sentence=_sentence(name, status, now, locale),
        )
        for name, status in (*with_a_time, *without)
    ]


def state_words(status: ExchangeStatus, exchanges: ExchangeTable) -> str:
    """The exchange and its state, with no time in it: "Frankfurt (Xetra) closed".

    For a place that is not asked for again each minute, where a countdown would go
    stale.
    """
    exchange = _name(status.mic, exchanges)
    if status.state == "unknown":
        return _("{exchange}: opening hours unknown").format(exchange=exchange)
    return _state_alone(status).format(exchange=exchange)


def _name(mic: str, exchanges: ExchangeTable) -> str:
    exchange = exchanges.get(mic)
    if exchange is None:
        return mic
    return exchange.short_name or exchange.name


def _sentence(exchange: str, status: ExchangeStatus, now: datetime, locale: str) -> str:
    if status.state == "unknown":
        if status.unknown == "calendar_ended":
            pattern = _("{exchange}: opening hours unknown, its calendar has run out")
        else:
            pattern = _("{exchange}: opening hours unknown")
        return pattern.format(exchange=exchange)
    if status.next_change is None:
        return _state_alone(status).format(exchange=exchange)
    countdown = format_countdown(status.next_change - now, locale)
    return _state_and_change(status).format(exchange=exchange, countdown=countdown)


def _state_and_change(status: ExchangeStatus) -> str:
    if status.state == "open":
        if status.closes_early:
            return _("{exchange} open, closes early in {countdown}")
        return _("{exchange} open, closes in {countdown}")
    if status.state == "break":
        return _("{exchange} on its break, reopens in {countdown}")
    if status.state == "holiday":
        return _("{exchange} closed for a holiday, opens in {countdown}")
    return _("{exchange} closed, opens in {countdown}")


def _state_alone(status: ExchangeStatus) -> str:
    if status.state == "open":
        if status.closes_early:
            return _("{exchange} open, closes early")
        return _("{exchange} open")
    if status.state == "break":
        return _("{exchange} on its break")
    if status.state == "holiday":
        return _("{exchange} closed for a holiday")
    return _("{exchange} closed")


# --- the banners ---------------------------------------------------------------------------


def banners(
    session: Session,
    health: Mapping[str, Health],
    names: Callable[[str], str],
    *,
    locale: str,
) -> list[Banner]:
    """What to say above the page: each source that is not answering as it should, in the
    order of their names, then each split notice that has not been seen, oldest first.

    ``health`` is that of the providers in use, by id, and ``names`` gives a provider's
    name for its id.
    """
    zone = user_settings.time_zone(session)
    unwell = sorted(
        (names(provider_id), state) for provider_id, state in health.items() if state.state != "ok"
    )
    said = [
        Banner(kind="health", sentence=health_sentence(name, state, zone, locale), stock_url=None)
        for name, state in unwell
    ]
    # The row does not say which stock it is about, so there is no page to link to.
    said.extend(
        Banner(kind="split", sentence=body, stock_url=None)
        for body in session.scalars(
            select(NotificationLog.body)
            .where(*_UNSEEN_SPLITS)
            .order_by(NotificationLog.sent_at, NotificationLog.id)
        )
    )
    return said


# A split's notice in the app. The rows for what was sent elsewhere are not shown again.
_UNSEEN_SPLITS = (
    NotificationLog.cause == SPLIT_CAUSE,
    NotificationLog.channel == IN_APP_CHANNEL,
    NotificationLog.read_at.is_(None),
)


def mark_splits_seen(session: Session, now: datetime) -> None:
    """Take every split notice off the banner. The rows stay, as read. The caller commits."""
    session.execute(update(NotificationLog).where(*_UNSEEN_SPLITS).values(read_at=now))


def health_sentence(source: str, health: Health, zone: str, locale: str) -> str:
    """What is said of a source that is not answering as it should, wherever it is said."""
    if health.state == "failing":
        return _("{source} is not answering, so prices may be old.").format(source=source)
    if health.blocked_until is None:
        return _("{source} asked us to wait. Prices may be old for a while.").format(source=source)
    time = format_time(health.blocked_until, locale, zone)
    if zone == user_settings.DEFAULT_TIME_ZONE:
        # No zone of the reader's own to go by: the time is named as what it is.
        pattern = _("{source} asked us to wait until {time} UTC. Prices may be old until then.")
    else:
        pattern = _("{source} asked us to wait until {time}. Prices may be old until then.")
    return pattern.format(source=source, time=time)


# --- the display currency ------------------------------------------------------------------


def currency_options(session: Session) -> tuple[str, list[str]]:
    """The currency figures are shown in, and the others on offer, each once, by code.

    On offer: every currency an instrument with a trade is quoted in, every currency a
    trade was paid in, and US dollars, pounds, euros and yen.
    """
    current = user_settings.display_currency(session)
    quoted = session.scalars(
        select(Instrument.quote_currency)
        .join(Transaction, Transaction.instrument_id == Instrument.id)
        .distinct()
    )
    paid = session.scalars(select(Transaction.paid_currency).distinct())
    in_use = {code for code in (*quoted, *paid) if major_currency_or_none(code) is not None}
    return current, sorted((in_use | set(COMMON_CURRENCIES)) - {current})


def local_path(wanted: str | None) -> str:
    """``wanted`` if it is a path on this site, else the first page.

    Only a path can be gone back to: it starts with one ``/``, and has no ``//`` and no
    backslash, which a browser may read as the start of another site's address.
    """
    if (
        not wanted
        or not wanted.startswith("/")
        or "//" in wanted
        or "\\" in wanted
        or not wanted.isprintable()
    ):
        return HOME
    return wanted
