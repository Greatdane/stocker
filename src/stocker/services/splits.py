"""What a split does to everything that is stated per share.

Trades are stored as traded and scaled by the stored splits each time a holding is
worked out, so nothing of them is touched here. Two things are:

An alert's target is a price per share, so a split scales it. The target is not
scaled step by step: each time, it is worked out afresh from the target as typed
(``original_threshold``, which is never written) and every split that applies now and
came after the day the alert was typed. So running it again changes nothing, a split
stored late or behind a later one is not missed, and a split that is ignored or
corrected stops counting, or counts as corrected, for the alerts as for the holdings.

Stored price history is on the basis of the splits known when it was fetched, so it is
discarded when a split is stored, changed, ignored or restored, and each time the
splits are synced for some days after a split: a provider can publish the first day
after a split before it has adjusted the older days for it, and a series fetched then
is on two bases until it is fetched again.

A split the user typed, corrected, ignored or restored is the user's from then on: a
sync never changes it.

On the day a split takes effect the price falls to a fraction of what it was, and an
alert that waits for a fall would fire on it. ``SplitGuard`` is what the alert check
asks before it fires anything: it has the splits fetched first, so the target is
scaled before the price is compared with it.

A split a source reported, of a stock that was held or alerted on when it took effect,
is said to the user: once in the app, and once to each saved notifier. Each stored split
says when that was done or found not to be needed (``announced_at``), so a sync
announces whatever an earlier one stored and did not get to. A split the user typed or
changed is not announced: the page that did it says what changed.
"""

import asyncio
import logging
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from fractions import Fraction
from typing import Any, Concatenate, Final, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import (
    Alert,
    CorporateAction,
    Instrument,
    NotificationLog,
    PriceBar,
    PriceSeries,
)
from stocker.domain.actions import MAX_SPLIT_TERM
from stocker.domain.dividend_maths import shares_on
from stocker.domain.errors import CapabilityNotSupported, ProviderError, SymbolNotSupported
from stocker.domain.exact import divide, from_fraction, maths
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.lots import Trade
from stocker.domain.types import InstrumentKind, Quote, Split
from stocker.i18n import _, format_date, format_number, ngettext
from stocker.providers.router import InstrumentRef, nobody_to_ask
from stocker.services.alert_dispatch import (
    IN_APP_CHANNEL,
    Channel,
    enqueue,
    saved_channels,
    stock_link,
)
from stocker.services.alert_eval import SplitToday
from stocker.services.calendars import CalendarService
from stocker.services.corporate_actions import (
    SAME_SPLIT_DAYS,
    CorporateActionsService,
    SyncResult,
    applying_splits,
    day_zone,
    exchange_day,
    same_split,
    split_on,
    unannounced_splits,
)
from stocker.services.history import HistoryService
from stocker.services.instruments import display_symbol
from stocker.services.portfolios import list_portfolios
from stocker.services.trades import as_trade, trades_of

logger = logging.getLogger(__name__)

# What an alert's target is rounded to when a split does not divide it evenly.
ALERT_PLACES = Decimal("0.000001")
# The ``source`` and the ``status`` of a split typed by the user.
MANUAL: Final = "manual"
# The ``cause`` of a ``notification_log`` row that says a split was applied.
SPLIT_CAUSE: Final = "split_applied"
# A split whose ex-date is more than this many days back is not announced: on the first
# sync of a stock that is every split it ever had.
SPLIT_NOTICE_DAYS = 30
# What can split or pay a dividend.
SPLITTABLE: frozenset[InstrumentKind] = frozenset({"share", "etf", "fund"})
# A price further than this share of the previous close from it may be a split's doing.
SPLIT_GUARD_MOVE = Decimal("0.40")
# See ``SplitGuard._hold_gap``.
_LEAST_HOLD_GAP = timedelta(minutes=10)
# What asking for an instrument's splits before an alert fires came to. ``checked``: they
# are up to date. ``try_later``: they could not be fetched this time. ``cannot_know``: no
# provider in use has them, now or later. ``gave_up``: they could not be fetched this time
# either, and that has gone on for as long as an alert is made to wait for them.
SplitCheck = Literal["checked", "try_later", "cannot_know", "gave_up"]
# What a stored split is shown as. ``applied``: a source's, as reported. ``entered``: typed
# by the user. ``changed``: a source's that the user corrected or restored, which the table
# does not tell apart. ``ignored``: left out by the user, whoever it came from.
SplitShown = Literal["applied", "entered", "changed", "ignored"]


def split_today(
    session: Session,
    ref: InstrumentRef,
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None = None,
) -> SplitToday | None:
    """The splits of ``ref`` that take effect today: see ``split_today_of``."""
    return split_today_of(session, ref.instrument_id, ref.kind, ref.mic, now, exchanges, calendars)


def split_today_of(
    session: Session,
    instrument_id: int,
    kind: InstrumentKind,
    mic: str | None,
    now: datetime,
    exchanges: ExchangeTable | None,
    calendars: CalendarService | None = None,
) -> SplitToday | None:
    """The splits of an instrument that take effect today, where it trades.

    The stored splits that apply and take effect today, as the one number a price from
    before them is multiplied by (a third for a 3-for-1); with it, the daily close
    stored for the session before today, as shares are counted today, and when today
    began there. ``calendars`` say which day that session was; without them, and for
    what trades on no exchange, it is the day before today. Where the exchange's hours
    are not known there is no saying, and no stored close is given. The first reading
    of a calendar takes a second: this is for a worker thread.
    None when no split takes effect today, and for what cannot split. The alert check
    judges a day's move with it and the pages measure one with it
    (``alert_eval.close_to_measure_from``), so that no page says a move is reached that
    the alert would not fire on. Reads the database on the calling thread.
    """
    if kind not in SPLITTABLE:
        return None
    today = exchange_day(now, mic, exchanges)
    splits = applying_splits(session, instrument_id, today)
    factor = split_on(splits, today)
    if factor is None:
        return None
    return SplitToday(
        factor=factor,
        close_before=_close_before(
            session, instrument_id, _session_before(mic, today, calendars), splits
        ),
        began=datetime.combine(today, time(0), tzinfo=day_zone(kind, mic, exchanges)),
    )


def _session_before(mic: str | None, today: date, calendars: CalendarService | None) -> date | None:
    """The day of the session before ``today``. None when there is no saying."""
    if mic is None or calendars is None:
        return today - timedelta(days=1)
    return calendars.session_before(mic, today)


def _close_before(
    session: Session, instrument_id: int, day: date | None, splits: Sequence[Split]
) -> Decimal | None:
    """The daily close stored for ``day``, the session before today, as shares are
    counted today.

    Only that day's: an older bar is the close of another session, and the price may
    have gone anywhere since. A daily bar is dated its own day, at midnight UTC. The
    stored bars have the splits up to the day their series is adjusted through worked
    into them; the ones since, today's among them, are worked in here. None when no bar
    of that day is stored, and when ``day`` is None.
    """
    if day is None:
        return None
    series = session.get(PriceSeries, (instrument_id, "1d"))
    if series is None:
        return None
    close = session.scalar(
        select(PriceBar.close).where(
            PriceBar.instrument_id == instrument_id,
            PriceBar.interval == "1d",
            PriceBar.ts == datetime(day.year, day.month, day.day, tzinfo=UTC),
        )
    )
    if close is None:
        return None
    behind = Fraction(1)
    for split in splits:
        if split.ex_date > series.adjusted_through and split.ratio_from > 0 < split.ratio_to:
            behind *= Fraction(split.ratio_to, split.ratio_from)
    return from_fraction(Fraction(close) / behind)


@dataclass(frozen=True)
class StoredSplit:
    """A stored split of an instrument, whatever its status."""

    ex_date: date
    ratio_from: int
    ratio_to: int
    # A provider id, or "manual".
    source: str
    shown: SplitShown
    # False only for one that is ignored.
    applies: bool


class SplitError(ValueError):
    """A split that cannot be added or changed as asked.

    ``message`` is a sentence for the user, and names no command: a page shows it as it
    is. ``hint`` is what the command line says after it, when there is a command to name.
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class NearbySplit(SplitError):
    """Refused because it would leave two applying splits of one ratio close together.

    ``near`` is the split that applies already. The same request made with
    ``two_splits=True`` goes through.
    """

    def __init__(self, message: str, hint: str | None, near: StoredSplit) -> None:
        super().__init__(message, hint)
        self.near = near


def stored_splits(session: Session, instrument_id: int) -> list[StoredSplit]:
    """Every stored split of the instrument, whatever its status, newest first.

    Reads the database on the calling thread.
    """
    rows = session.scalars(
        select(CorporateAction)
        .where(CorporateAction.instrument_id == instrument_id, CorporateAction.type == "split")
        .order_by(CorporateAction.ex_date.desc())
    )
    return [_as_stored(row) for row in rows]


def _as_stored(row: CorporateAction) -> StoredSplit:
    shown: SplitShown
    if row.status == "ignored":
        shown = "ignored"
    elif row.source == MANUAL:
        shown = "entered"
    elif row.status == "applied":
        shown = "applied"
    else:
        shown = "changed"
    return StoredSplit(
        ex_date=row.ex_date,
        # The table's CHECK keeps both present on a split.
        ratio_from=row.ratio_from or 0,
        ratio_to=row.ratio_to or 0,
        source=row.source,
        shown=shown,
        applies=shown != "ignored",
    )


def rescale_alerts(
    session: Session, instrument_id: int, splits: Sequence[Split], zone: tzinfo, today: date
) -> int:
    """Work out each alert target of the instrument again, from what was typed.

    Only an alert of the kind "price" has a target that was typed as a price. A
    percentage ("pct_day", and the percent of "pct_cost") is no price for a split to
    divide, and the price a "pct_cost" alert waits for follows the cost of what is
    held, which is worked out with the splits in it: neither is read or written here.

    ``splits`` are the ones that apply now, in any order. For each alert, whatever its
    status, the ones that count have their ex-date after the day the target was typed
    (``target_typed_at`` as a day in ``zone``, the instrument's exchange) and no later
    than ``today``, the day it is there: a split that has not begun moves no target, or
    a price of today would be compared with a target of tomorrow's shares. A target typed
    on an ex-date was typed against the new prices, and that split does not count. The
    target becomes ``original_threshold`` multiplied by the old shares and divided by
    the new ones of every split that counts, rounded once to ``ALERT_PLACES``, and
    never to nothing: a target above zero stays at least ``ALERT_PLACES``, since a
    target of zero would be met by any price. ``split_adjusted_through`` becomes the
    latest of their ex-dates, or None when none counts. ``original_threshold`` is never
    written.

    It is a recomputation, so it can be run any number of times, after any change to
    the stored splits: a second run changes nothing, and a split that no longer applies
    no longer counts. Returns how many alerts had their target changed. The caller
    commits.

    The target as typed and the day it was typed go together: an edit of the target
    (``alerts.edit_alert``) writes ``original_threshold`` and ``target_typed_at`` at
    the same moment, so a split before the edit does not scale a target typed after it.
    """
    changed = 0
    for alert in _typed_targets(session, instrument_id):
        typed = alert.target_typed_at.astimezone(zone).date()
        counting = [split for split in splits if typed < split.ex_date <= today]
        old_shares, new_shares = 1, 1
        for split in counting:
            old_shares *= split.ratio_from
            new_shares *= split.ratio_to
        target = _rounded(
            divide(alert.original_threshold * Decimal(old_shares), Decimal(new_shares)),
            above_zero=alert.original_threshold > 0,
        )
        through = max((split.ex_date for split in counting), default=None)
        if alert.split_adjusted_through != through:
            alert.split_adjusted_through = through
        if alert.threshold != target:
            alert.threshold = target
            changed += 1
    return changed


def _typed_targets(session: Session, instrument_id: int) -> list[Alert]:
    """The instrument's alerts whose target is a typed price: the ones a split moves."""
    return list(
        session.scalars(
            select(Alert).where(Alert.instrument_id == instrument_id, Alert.kind == "price")
        )
    )


def _rounded(target: Decimal, *, above_zero: bool) -> Decimal:
    """``target`` to ``ALERT_PLACES``, written without zeros at its end.

    With ``above_zero``, one that would round to nothing is ``ALERT_PLACES``.
    """
    with maths():
        rounded = target.quantize(ALERT_PLACES)
        if above_zero and rounded <= 0:
            return ALERT_PLACES
        return _without_zeros(rounded)


def _without_zeros(value: Decimal) -> Decimal:
    """``value`` written without zeros at its end: 2.50 is 2.5, and 3E+2 is 300."""
    with maths():
        plain = value.normalize()
        exponent = plain.as_tuple().exponent
        whole = isinstance(exponent, int) and exponent > 0
        return plain.quantize(Decimal(1)) if whole else plain


def plural_of(shares: Decimal) -> int:
    """The count a sentence about ``shares`` takes its form from. A part of a share is
    not one share, whatever it rounds to."""
    return int(shares) if shares == shares.to_integral_value() else 2


@dataclass(frozen=True)
class SplitSync:
    """What one sync of an instrument's splits and dividends came to."""

    result: SyncResult
    alerts_rescaled: int
    # Whether the stored price history was discarded: a split was new, or one is recent.
    history_discarded: bool
    # How many splits this sync announced: wrote into the app, to be sent on from there.
    notices: int = 0


@contextmanager
def _writing(session_factory: sessionmaker[Session], *, write: bool = True) -> Iterator[Session]:
    """A session that holds the write lock from the start, and commits at the end.

    So what was read is still so when it is written. Nothing is committed if the block
    raises, or when ``write`` is False: the block is then a rehearsal, run for what it
    refuses.
    """
    with session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        yield session
        if write:
            session.commit()
        else:
            session.rollback()


class SplitsService:
    """Syncs an instrument's splits, keeps the ones typed by hand, and applies both.

    One operation at a time for an instrument: a second one waits.

    Nothing is sent from here: the notice of a split is written into the app and left
    waiting for every saved notifier that is enabled (see ``_write_notices``).
    """

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        actions: CorporateActionsService,
        history: HistoryService,
        exchanges: ExchangeTable,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self._session_factory = session_factory
        self._actions = actions
        self._history = history
        self._exchanges = exchanges
        self._settings = settings
        self._clock = clock
        self._locks: dict[int, asyncio.Lock] = {}
        # Kept in memory only: after a restart every instrument is simply synced once more.
        self._synced_at: dict[int, datetime] = {}

    async def sync(self, ref: InstrumentRef) -> SplitSync:
        """Fetch and store the splits and dividends of ``ref``, and apply the stored splits.

        Alert targets are scaled from every stored split that applies, not from the
        ones this sync added. That makes the first sync of an old stock harmless (each
        split's ex-date is compared with each alert's own day) and repairs an app that
        stopped between storing a split and scaling the alerts. They are scaled too
        when the splits could not be fetched but the dividends could.

        The stored price history is discarded when a split was new and when one is
        recent (see ``refetch_recently_split``), but never by a sync whose splits could
        not be fetched: a source that gave no answer about splits gave no reason to
        fetch the prices again, and the next sync that gets one discards them.

        A split a source reported that no sync has announced or judged yet, new to
        this sync or not, is announced if it took effect within ``SPLIT_NOTICE_DAYS``
        days and changed a holding or an alert target: written into the app, and left
        waiting there for each notifier (see ``_write_notices``). That is done as soon
        as the targets are scaled, before the history is touched, and whatever fails
        after it leaves it done. A sync sends nothing itself and waits for no
        notifier. Nothing about a notice fails the sync: one that could not be written
        is written by the next sync.

        Raises what ``CorporateActionsService.sync`` raises: the provider's error when
        neither question could be asked, and ``ValueError`` for an instrument that is
        not stored. Nothing is scaled, announced or discarded then.
        """
        async with self._lock(ref.instrument_id):
            result = await self._actions.sync(ref)
            rescaled = await asyncio.to_thread(self._rescale, ref.instrument_id)
            notices = await self._announce(ref.instrument_id)
            # Only now: the split guard goes by this, and an alert check running beside
            # this sync must not take the splits for fetched while a target is still on
            # the old share basis. A sync whose scaling raised is not one either.
            if result.splits_error is None:
                self._synced_at[ref.instrument_id] = self._clock.now()
            # With no answer about splits there is nothing new to act on: what is
            # stored is kept, and the next sync that gets an answer discards it.
            recent = result.splits_error is None and await self._refetch_recently_split(
                ref.instrument_id
            )
            return SplitSync(
                result=result,
                alerts_rescaled=rescaled,
                history_discarded=bool(result.new_splits) or recent,
                notices=notices,
            )

    def synced_at(self, instrument_id: int) -> datetime | None:
        """When the instrument's splits were last fetched with an answer, and the alert
        targets scaled by them. None if never since the app started."""
        return self._synced_at.get(instrument_id)

    async def refetch_recently_split(self, instrument_id: int) -> bool:
        """Discard the stored price history if a split of the instrument is recent.

        Recent is an ex-date today or within the last ``Settings.history_refetch_days``
        days, by the day at the instrument's exchange. For that long a provider may
        still be adjusting its older prices for the split, so what was fetched in the
        meantime may be on two bases: the next read fetches the series whole. Only a
        split that applies counts. Returns whether the history was discarded.
        """
        async with self._lock(instrument_id):
            return await self._refetch_recently_split(instrument_id)

    async def add_manual(
        self, instrument_id: int, ex_date: date, ratio_from: int, ratio_to: int
    ) -> int:
        """Store a split no provider reported: ``ratio_to`` new shares for ``ratio_from`` old.

        Raises ``SplitError`` when a split is already stored on that date, whatever its
        status, and when one of the same ratio that applies is stored within
        ``SAME_SPLIT_DAYS`` days of it: the two would be one split, applied twice.
        Returns how many alert targets changed.
        """
        return await self._change(instrument_id, self._add, ex_date, ratio_from, ratio_to)

    async def correct(
        self,
        instrument_id: int,
        ex_date: date,
        ratio_from: int,
        ratio_to: int,
        *,
        two_splits: bool = False,
    ) -> int:
        """Change the ratio of the stored split on ``ex_date``. It is the user's from then on.

        A corrected split applies, also one that was ignored. Raises ``NearbySplit``
        when another split that applies has the new ratio and lies within
        ``SAME_SPLIT_DAYS`` days: the two would be one split, applied twice. With
        ``two_splits`` they are taken for two, and it goes through. A split that
        applies and is given the ratio it already has is not asked about.

        Returns how many alert targets changed: each is worked out with the new ratio.
        """
        return await self._change(
            instrument_id, self._correct, ex_date, ratio_from, ratio_to, two_splits
        )

    async def ignore(self, instrument_id: int, ex_date: date) -> int:
        """Stop the stored split on ``ex_date`` from applying to anything.

        Returns how many alert targets changed: each is worked out without the split.
        """
        return await self._change(instrument_id, self._set_status, ex_date, "ignored")

    async def restore(self, instrument_id: int, ex_date: date, *, two_splits: bool = False) -> int:
        """Make an ignored split apply again. Returns how many alert targets changed.

        Raises ``NearbySplit`` when another split of its ratio applies within
        ``SAME_SPLIT_DAYS`` days of it: the two would be one split, applied twice. With
        ``two_splits`` they are taken for two, and it goes through.
        """
        return await self._change(instrument_id, self._set_status, ex_date, MANUAL, two_splits)

    async def _change[**P](
        self,
        instrument_id: int,
        change: "Callable[Concatenate[int, bool, P], None]",
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> int:
        """Make one change to the stored splits, and apply it. Returns the alerts changed.

        The change is rehearsed first, so that whatever is refused is refused before
        anything is touched. Then the stored price history is discarded, and only then
        is the change written: were it written and the discard then to fail, nothing
        later would know the bars are on the old basis. A discard that fails leaves
        nothing written, and the same request can be made again. A manual row on a
        provider's own date is never new to a sync, so nothing else would discard.
        """
        async with self._lock(instrument_id):
            await asyncio.to_thread(change, instrument_id, False, *args, **kwargs)
            await self._history.discard(instrument_id)
            await asyncio.to_thread(change, instrument_id, True, *args, **kwargs)
            return await asyncio.to_thread(self._rescale, instrument_id)

    # --- one at a time ----------------------------------------------------------------------

    def _lock(self, instrument_id: int) -> asyncio.Lock:
        return self._locks.setdefault(instrument_id, asyncio.Lock())

    async def _refetch_recently_split(self, instrument_id: int) -> bool:
        if not await asyncio.to_thread(self._recently_split, instrument_id):
            return False
        await self._history.discard(instrument_id)
        return True

    # --- the notice of a split --------------------------------------------------------------

    async def _announce(self, instrument_id: int) -> int:
        """Announce the splits of the instrument that are waiting for it (see
        ``_write_notices``). Returns how many notices were written. Never raises: what
        could not be written is left for the next sync, which finds it as this one did.
        One split that could not be judged or written holds back no other: only what
        fails before any split is looked at, or when all of it is committed, leaves
        every one of them for the next sync.
        """
        try:
            return await asyncio.to_thread(self._write_notices, instrument_id)
        except Exception as error:
            # Only the class: a database error's text repeats the row it could not write.
            logger.warning(
                "A split of instrument %d could not be announced (%s)",
                instrument_id,
                type(error).__name__,
            )
            return 0

    def _write_notices(self, instrument_id: int) -> int:
        """Announce or pass over each split of the instrument not yet looked at.

        Those are its stored splits that apply today at its exchange and have no
        ``announced_at`` (``unannounced_splits``): the ones this sync stored, and any
        an earlier sync stored and then did not get this far with. One whose day has
        not come is left for the first sync on or after it.

        Worth announcing: its ex-date is no more than ``SPLIT_NOTICE_DAYS`` days before
        today at the instrument's exchange, and it changed something of the user's.
        Shares were held when the ex-date began (over every portfolio, counted with
        every other split that applies), or an alert's price target was typed before the
        ex-date, as ``rescale_alerts`` counts it. So the first sync of an old stock, whose
        every split is new, announces nothing.

        A split worth announcing gets one entry in the app and one waiting row for
        every saved notifier that is enabled, each naming the instrument. Whoever next
        sends what is due (``outbox.deliver_due_once``) sends those, and tries again
        when one fails. An entry already in the app with the same title and body is
        the same notice, however it came to be there without the split's
        ``announced_at``: it is not written again, and nothing is left waiting for it.

        Announced or not, each split looked at gets ``announced_at``: it is judged
        once, and what is typed in later (a trade from before it, say) announces nothing.

        One transaction that holds the write lock from the start, and within it each
        split in a savepoint of its own: a split's entry, its waiting rows and its
        ``announced_at`` are written together or not at all, and of two processes the
        second finds nothing left to announce. A split whose judging or writing raises
        is rolled back alone, with whatever of its notice was written, and logged once
        by the class of its error. It keeps no ``announced_at``, so the next sync looks
        at it again, and the other splits are announced all the same. Returns how many
        notices were written.
        """
        now = self._clock.now()
        written = 0
        with _writing(self._session_factory) as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None or instrument.kind not in SPLITTABLE:
                return 0
            zone = self._zone(instrument)
            today = self._today(instrument)
            waiting = unannounced_splits(session, instrument_id, today)
            if not waiting:
                return 0
            applying = applying_splits(session, instrument_id, today)
            held = [
                [as_trade(row) for row in trades_of(session, portfolio.id, instrument_id)]
                for portfolio in list_portfolios(session)
            ]
            typed = [
                alert.target_typed_at.astimezone(zone).date()
                for alert in _typed_targets(session, instrument_id)
            ]
            channels = saved_channels(session)
            for row in waiting:
                try:
                    # Left with nothing raised, the savepoint is kept; left by an
                    # error, everything written since it began is undone.
                    with session.begin_nested():
                        noticed = self._look_at(
                            session, instrument, row, today, now, applying, held, typed, channels
                        )
                except Exception as error:
                    # Only the class: a database error's text repeats the row it could
                    # not write.
                    logger.warning(
                        "A split of instrument %d could not be announced (%s)",
                        instrument_id,
                        type(error).__name__,
                    )
                    continue
                if noticed:
                    written += 1
        return written

    def _look_at(
        self,
        session: Session,
        instrument: Instrument,
        row: CorporateAction,
        today: date,
        now: datetime,
        applying: Sequence[Split],
        held: Sequence[Sequence[Trade]],
        typed: Sequence[date],
        channels: Sequence[Channel],
    ) -> bool:
        """Judge the waiting split ``row`` and, if it is worth announcing, write its notice.

        Whatever it comes to, ``row`` is marked as looked at. True when a notice was
        written: one entry in the app and a waiting row for each of ``channels``.
        Nothing is committed, and the caller undoes all of it if this raises. The other
        arguments are what ``_write_notices`` read once for all the splits.
        """
        row.announced_at = now
        # The table's CHECK keeps both present on a split.
        split = Split(
            ex_date=row.ex_date,
            ratio_from=row.ratio_from or 0,
            ratio_to=row.ratio_to or 0,
            source=row.source,
        )
        if (today - split.ex_date).days > SPLIT_NOTICE_DAYS:
            return False
        others = [other for other in applying if other.ex_date != split.ex_date]
        with maths():
            before = sum(
                (shares_on(trades, others, split.ex_date) for trades in held),
                Decimal(0),
            )
            turned_into = before * Decimal(split.ratio_to)
        alerts = sum(1 for day in typed if day < split.ex_date)
        if before.is_zero() and alerts == 0:
            return False
        after = divide(turned_into, Decimal(split.ratio_from))
        title, body = self._notice(instrument, split, before, after, alerts)
        if _announced(session, title, body):
            return False
        entry = NotificationLog(
            alert_id=None,
            instrument_id=instrument.id,
            sent_at=now,
            cause=SPLIT_CAUSE,
            price=None,
            channel=IN_APP_CHANNEL,
            title=title,
            body=body,
            delivered=True,
        )
        session.add(entry)
        enqueue(session, entry, channels, self._payload(instrument, entry))
        return True

    def _payload(self, instrument: Instrument, entry: NotificationLog) -> dict[str, Any]:
        """What a webhook is sent for the notice ``entry``, in the shape an alert's
        firing has."""
        return {
            "event": "split",
            "cause": SPLIT_CAUSE,
            "stock": {
                "symbol": display_symbol(instrument),
                "name": instrument.name,
                "currency": instrument.quote_currency,
            },
            "alert": None,
            "target": None,
            "price": None,
            "time": entry.sent_at.astimezone(UTC).isoformat(),
            "note": "",
            "link": stock_link(instrument.id, self._settings.public_url),
            "title": entry.title,
            "body": entry.body,
        }

    def _notice(
        self, instrument: Instrument, split: Split, before: Decimal, after: Decimal, alerts: int
    ) -> tuple[str, str]:
        """The title and the body of the notice of ``split``.

        ``before`` shares became ``after``, and ``alerts`` alert targets were moved: one
        of the two may be nothing, and is then not mentioned.
        """
        locale = self._settings.locale
        split_as = {
            "new": format_number(Decimal(split.ratio_to), locale, 0),
            "old": format_number(Decimal(split.ratio_from), locale, 0),
        }
        # Translators: the title of a notice. {name} is a company, as in "Made-up plc
        # split 3 for 1": {new} new shares for every {old} old ones.
        title = _("{name} split {new} for {old}").format(name=instrument.name, **split_as)
        # Each is in the number of its own count, which one sentence cannot be for two
        # counts at once. A translation gives each its forms and places them as it likes.
        # Translators: a part of a sentence, put where {shares} stands in "{ticker}
        # split {new} for {old} on {date}. {shares}." and in "... {shares}, and
        # {moved}.". {before} and {after} are counts of shares, before and after a
        # split; either may be a fraction, as in "Your 25 shares are now 2.5".
        shares = ngettext(
            "Your {before} share is now {after}",
            "Your {before} shares are now {after}",
            plural_of(before),
        ).format(
            before=format_number(_without_zeros(before), locale),
            after=format_number(_without_zeros(after), locale),
        )
        # Translators: a part of a sentence, put where {moved} stands in "{ticker} split
        # {new} for {old} on {date}. {moved}." and in "... {shares}, and {moved}.". An
        # alert's target is the price it waits for, which a split scales.
        moved = ngettext(
            "{count} alert target was moved", "{count} alert targets were moved", alerts
        ).format(count=format_number(Decimal(alerts), locale, 0))
        if before.is_zero():
            # Translators: {moved} is "1 alert target was moved" or its plural, which
            # is translated on its own. {ticker} is a stock's symbol, {date} a day.
            pattern = _("{ticker} split {new} for {old} on {date}. {moved}.")
        elif alerts == 0:
            # Translators: {shares} is "Your 100 shares are now 300" or its singular,
            # which is translated on its own. {ticker} is a stock's symbol.
            pattern = _("{ticker} split {new} for {old} on {date}. {shares}.")
        else:
            # Translators: {shares} is "Your 100 shares are now 300" and {moved} is "1
            # alert target was moved", each translated on its own, in its own number.
            pattern = _("{ticker} split {new} for {old} on {date}. {shares}, and {moved}.")
        body = pattern.format(
            ticker=instrument.ticker,
            date=self._date(split.ex_date),
            shares=shares,
            moved=moved,
            **split_as,
        )
        return title, body

    # --- the tables (on a worker thread) ----------------------------------------------------

    def _zone(self, instrument: Instrument) -> tzinfo:
        return _zone(self._exchanges, instrument.mic)

    def _today(self, instrument: Instrument) -> date:
        return self._clock.now().astimezone(self._zone(instrument)).date()

    def _rescale(self, instrument_id: int) -> int:
        with _writing(self._session_factory) as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None or instrument.kind not in SPLITTABLE:
                return 0
            today = self._today(instrument)
            return rescale_alerts(
                session,
                instrument_id,
                applying_splits(session, instrument_id, today),
                self._zone(instrument),
                today,
            )

    def _recently_split(self, instrument_id: int) -> bool:
        with self._session_factory() as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                return False
            today = self._today(instrument)
            return any(
                0 <= (today - split.ex_date).days <= self._settings.history_refetch_days
                for split in applying_splits(session, instrument_id, today)
            )

    def _instrument(self, session: Session, instrument_id: int) -> Instrument:
        """The stored instrument, which is of a kind that can split."""
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            raise SplitError(_("That instrument is not stored, so it has no splits to keep."))
        if instrument.kind not in SPLITTABLE:
            raise SplitError(
                _("{id} is not a share or a fund, and only those split.").format(
                    id=_written(instrument)
                )
            )
        return instrument

    def _checked_ratio(self, ratio_from: int, ratio_to: int) -> None:
        locale = self._settings.locale
        if not (1 <= ratio_from <= MAX_SPLIT_TERM and 1 <= ratio_to <= MAX_SPLIT_TERM):
            raise SplitError(
                _(
                    "Each side of a split is a whole number from 1 to {largest}: "
                    "3-for-1, or 1-for-10 for a consolidation."
                ).format(largest=format_number(Decimal(MAX_SPLIT_TERM), locale, 0))
            )
        if ratio_from == ratio_to:
            raise SplitError(
                _("{new} for {old} is no split: the two numbers have to differ.").format(
                    new=format_number(Decimal(ratio_to), locale, 0),
                    old=format_number(Decimal(ratio_from), locale, 0),
                )
            )

    def _split(self, session: Session, instrument: Instrument, ex_date: date) -> CorporateAction:
        """The stored split of the instrument on ``ex_date``, whatever its status."""
        row = _stored_split(session, instrument.id, ex_date)
        if row is None:
            raise SplitError(
                _("No split of {id} is stored on {date}.").format(
                    id=_written(instrument), date=self._date(ex_date)
                ),
                _("`stocker split add` adds one."),
            )
        return row

    def _not_a_twin(
        self,
        session: Session,
        instrument: Instrument,
        row: CorporateAction,
        ratio_from: int,
        ratio_to: int,
    ) -> None:
        """Refuse to make ``row`` apply with that ratio beside another that is its twin.

        The check is the one ``_add`` makes, with ``row`` itself left out of the search.
        """
        near = _same_split_nearby(
            session, instrument.id, row.ex_date, ratio_from, ratio_to, exclude_id=row.id
        )
        if near is None:
            return
        locale = self._settings.locale
        raise NearbySplit(
            _(
                "A {new}-for-{old} split of {id} already applies on {date}, within "
                "{days} days of this one. Two splits of one ratio that close together "
                "are usually one split under two dates, and it would be applied twice. "
                "If they really are two splits, say so and it will apply as well."
            ).format(
                new=format_number(Decimal(near.ratio_to or 0), locale, 0),
                old=format_number(Decimal(near.ratio_from or 0), locale, 0),
                id=_written(instrument),
                date=self._date(near.ex_date),
                days=format_number(Decimal(SAME_SPLIT_DAYS), locale, 0),
            ),
            _("Add `--two-splits` to the command to say so."),
            _as_stored(near),
        )

    def _date(self, day: date) -> str:
        return format_date(day, self._settings.locale)

    def _add(
        self, instrument_id: int, write: bool, ex_date: date, ratio_from: int, ratio_to: int
    ) -> None:
        self._checked_ratio(ratio_from, ratio_to)
        now = self._clock.now()
        with _writing(self._session_factory, write=write) as session:
            instrument = self._instrument(session, instrument_id)
            if ex_date > self._today(instrument):
                raise SplitError(
                    _("The date of a split cannot be in the future: it has not happened.")
                )
            if _stored_split(session, instrument_id, ex_date) is not None:
                raise SplitError(
                    _("A split of {id} is already stored on {date}.").format(
                        id=_written(instrument), date=self._date(ex_date)
                    ),
                    _("Change its ratio with `stocker split correct`."),
                )
            near = _same_split_nearby(session, instrument_id, ex_date, ratio_from, ratio_to)
            if near is not None:
                locale = self._settings.locale
                raise SplitError(
                    _(
                        "A {new}-for-{old} split of {id} is already stored on {date}, "
                        "within {days} days of this one, and a split counted twice is "
                        "applied twice."
                    ).format(
                        new=format_number(Decimal(near.ratio_to or 0), locale, 0),
                        old=format_number(Decimal(near.ratio_from or 0), locale, 0),
                        id=_written(instrument),
                        date=self._date(near.ex_date),
                        days=format_number(Decimal(SAME_SPLIT_DAYS), locale, 0),
                    ),
                    _(
                        "If the stored one is wrong, change its ratio with "
                        "`stocker split correct` or leave it out with `stocker split ignore`."
                    ),
                )
            session.add(
                CorporateAction(
                    instrument_id=instrument_id,
                    type="split",
                    ex_date=ex_date,
                    ratio_from=ratio_from,
                    ratio_to=ratio_to,
                    source=MANUAL,
                    status=MANUAL,
                    detected_at=now,
                    # Typed by the user, on a page that says what it changed: no notice.
                    announced_at=now,
                )
            )

    def _correct(
        self,
        instrument_id: int,
        write: bool,
        ex_date: date,
        ratio_from: int,
        ratio_to: int,
        two_splits: bool,
    ) -> None:
        self._checked_ratio(ratio_from, ratio_to)
        with _writing(self._session_factory, write=write) as session:
            instrument = self._instrument(session, instrument_id)
            row = self._split(session, instrument, ex_date)
            # One that applies with this ratio already brings nothing new beside a twin.
            as_before = row.status != "ignored" and same_split(row, ex_date, ratio_from, ratio_to)
            if not (two_splits or as_before):
                self._not_a_twin(session, instrument, row, ratio_from, ratio_to)
            row.ratio_from = ratio_from
            row.ratio_to = ratio_to
            row.status = MANUAL
            self._decided(row)

    def _set_status(
        self,
        instrument_id: int,
        write: bool,
        ex_date: date,
        status: Literal["ignored", "manual"],
        two_splits: bool = False,
    ) -> None:
        with _writing(self._session_factory, write=write) as session:
            instrument = self._instrument(session, instrument_id)
            row = self._split(session, instrument, ex_date)
            where = {"id": _written(instrument), "date": self._date(ex_date)}
            if status == "ignored":
                if row.status == "ignored":
                    raise SplitError(
                        _("The split of {id} on {date} is already ignored.").format(**where)
                    )
                row.status = "ignored"
                self._decided(row)
            else:
                if row.status != "ignored":
                    raise SplitError(
                        _(
                            "The split of {id} on {date} is not ignored, so there is "
                            "nothing to restore."
                        ).format(**where)
                    )
                if not two_splits:
                    # The table's CHECK keeps both present on a split.
                    self._not_a_twin(
                        session, instrument, row, row.ratio_from or 0, row.ratio_to or 0
                    )
                row.status = MANUAL
                self._decided(row)

    def _decided(self, row: CorporateAction) -> None:
        """Note that the user has decided about the split ``row``: it is theirs now, and
        the page that did it said what changed, so no sync announces it. One announced
        or judged before keeps the time of that."""
        if row.announced_at is None:
            row.announced_at = self._clock.now()


class SplitGuard:
    """Decides whether an instrument's splits must be fetched before an alert on it fires.

    The alert check asks ``wanted`` only once a price has met an alert's target, or is
    back across the target of one that waits, so an alert that is not due costs no
    request.
    """

    def __init__(
        self, splits: SplitsService, exchanges: ExchangeTable, settings: Settings, clock: Clock
    ) -> None:
        self._splits = splits
        self._exchanges = exchanges
        self._settings = settings
        self._clock = clock
        # For each instrument whose splits could not be fetched when last asked for:
        # when that began, and when it was last so. In memory only: after a restart
        # the wait starts again.
        self._held: dict[int, tuple[datetime, datetime]] = {}

    def wanted(self, ref: InstrumentRef, quote: Quote, *, rearming: bool = False) -> bool:
        """Whether the splits of ``ref`` are to be fetched before an alert fires on ``quote``.

        ``rearming`` says that what is due is not a firing: an alert that has fired and
        waits is about to be armed again on ``quote``.

        Never for what cannot split. Always, for what can, when ``rearming``: a price
        from after a split is far back across a target still on the old share basis,
        and an alert armed by it fires a second time for one crossing. That is not left
        to the previous close or to how lately the splits were fetched. It costs one
        fetch for a re-arm, and an alert is armed again once for each time it fires.

        Otherwise, when either is so:

        * the splits have not been fetched, with an answer, since the day began at the
          instrument's exchange (in UTC for one that has no exchange). So no alert
          fires on a day whose splits were never asked for, whatever the previous close
          says: on the day of a split a provider may give a previous close that is
          already on the new share basis, and then no large move is to be seen;
        * the price is further than ``SPLIT_GUARD_MOVE`` of the previous close from it,
          or the previous close is not known or not above zero, and the splits were
          last fetched more than ``Settings.split_guard_minutes`` ago.
        """
        if ref.kind not in SPLITTABLE:
            return False
        if rearming:
            return True
        synced = self._splits.synced_at(ref.instrument_id)
        if synced is None:
            return True
        now = self._clock.now()
        zone = _zone(self._exchanges, ref.mic)
        if synced.astimezone(zone).date() < now.astimezone(zone).date():
            return True
        if now - synced <= timedelta(minutes=self._settings.split_guard_minutes):
            return False
        previous = quote.prev_close
        if previous is None or previous <= 0:
            return True
        with maths():
            return abs(quote.price - previous) > SPLIT_GUARD_MOVE * previous

    async def check(self, ref: InstrumentRef) -> SplitCheck:
        """Sync the splits of ``ref`` (see ``SplitsService.sync``) and say what came of it.

        ``checked`` when the splits were answered: the alert targets are scaled by them
        now. ``try_later`` when they could not be fetched for a reason that passes: a
        provider that is down, refuses the request or the key, or is being left alone.
        ``cannot_know`` when no provider in use has the instrument's splits at all: none
        knows the symbol, none can be asked for splits, or none is in use for them.
        Waiting changes nothing about that, so an alert must not wait for it.

        ``gave_up`` in place of ``try_later`` once that has been the answer for
        ``Settings.split_guard_hold_minutes``, counted from the first of them: an alert
        that never fires is worse than one that fires without this check. That is for
        a firing only. The caller does not arm a waiting alert on ``gave_up``: armed
        wrongly it fires a second time, so it waits for as long as this is the answer,
        and asks again at each run. The wait is
        one of being held without a break, so that an old failure does not let a later
        alert through at once. The count starts again:

        * with either of the other answers;
        * after a run of the alert check that had a price for the instrument and
          asked nothing about it (``run_over``);
        * when the last ``try_later`` was longer ago than ``_hold_gap``: a night, a
          weekend, or a stretch with no price to judge an alert on.

        The answer goes by the first error the providers gave, as the router reports
        it. Anything that is not a provider's error is raised, and is no answer: it
        leaves the count as it was, as long as the caller names the instrument
        among those it asked about when the run is over.
        """
        try:
            synced = await self._splits.sync(ref)
        except ProviderError as error:
            # Neither the splits nor the dividends: the error is that of the splits.
            return self._counted(ref.instrument_id, _unanswered(error))
        failed = synced.result.splits_error
        return self._counted(
            ref.instrument_id, "checked" if failed is None else _unanswered(failed)
        )

    def run_over(self, asked: Collection[int], priced: Collection[int]) -> None:
        """Note that a run of the alert check is over.

        ``asked`` are the instruments ``check`` was called for in it, whatever came
        of the call. ``priced`` are those it had a price for that an alert can be
        judged on. One that had such a price and was not asked about is not held any
        more: no alert on it was due, and its count starts again the next time its
        splits cannot be fetched. One without such a price is left as it is: nothing
        could be judged, so nothing is known of it.
        """
        for instrument_id in priced:
            if instrument_id not in asked:
                self._held.pop(instrument_id, None)

    def _hold_gap(self) -> timedelta:
        """The longest time between two ``try_later`` that are one wait.

        Three checks, and no less than ten minutes: a few runs without a price in
        between do not break a wait, and a night does.
        """
        return max(3 * timedelta(seconds=self._settings.alert_interval_seconds), _LEAST_HOLD_GAP)

    def _counted(self, instrument_id: int, answer: SplitCheck) -> SplitCheck:
        """``answer``, or ``gave_up`` for a ``try_later`` that has lasted too long."""
        if answer != "try_later":
            self._held.pop(instrument_id, None)
            return answer
        now = self._clock.now()
        since, last = self._held.get(instrument_id, (now, now))
        if now - last > self._hold_gap():
            since = now
        self._held[instrument_id] = (since, now)
        if now - since >= timedelta(minutes=self._settings.split_guard_hold_minutes):
            return "gave_up"
        return answer


def cannot_know(error: ProviderError) -> bool:
    """Whether ``error`` says that no provider in use has the answer at all.

    None knows the symbol, none can be asked the question, or none is in use for it:
    waiting changes nothing about that. Any other error passes, and is worth asking
    again later.
    """
    return isinstance(error, SymbolNotSupported | CapabilityNotSupported) or nobody_to_ask(error)


def _unanswered(error: ProviderError) -> SplitCheck:
    """What it means for an alert that the splits were not answered, because of ``error``."""
    return "cannot_know" if cannot_know(error) else "try_later"


def _zone(exchanges: ExchangeTable, mic: str | None) -> tzinfo:
    """The zone of the exchange ``mic``. UTC for no exchange, or one that is not known."""
    exchange = None if mic is None else exchanges.get(mic)
    return UTC if exchange is None else ZoneInfo(exchange.timezone)


def _written(instrument: Instrument) -> str:
    return instrument.canonical_id or instrument.ticker


def _announced(session: Session, title: str, body: str) -> bool:
    """Whether the app already holds a split's notice with this title and body."""
    found = session.scalar(
        select(NotificationLog.id)
        .where(
            NotificationLog.cause == SPLIT_CAUSE,
            NotificationLog.channel == IN_APP_CHANNEL,
            NotificationLog.title == title,
            NotificationLog.body == body,
        )
        .limit(1)
    )
    return found is not None


def _stored_split(session: Session, instrument_id: int, ex_date: date) -> CorporateAction | None:
    return session.scalar(
        select(CorporateAction).where(
            CorporateAction.instrument_id == instrument_id,
            CorporateAction.type == "split",
            CorporateAction.ex_date == ex_date,
        )
    )


def _same_split_nearby(
    session: Session,
    instrument_id: int,
    ex_date: date,
    ratio_from: int,
    ratio_to: int,
    exclude_id: int | None = None,
) -> CorporateAction | None:
    """The nearest stored split that applies and is, as likely as not, the one given
    (see ``same_split``). One the user ignored counts for nothing, so it is not looked at.
    Nor is the row ``exclude_id``: the one being changed is not its own twin."""
    rows = session.scalars(
        select(CorporateAction).where(
            CorporateAction.instrument_id == instrument_id,
            CorporateAction.type == "split",
            CorporateAction.status.in_(("applied", MANUAL)),
        )
    )
    near = [
        row
        for row in rows
        if row.id != exclude_id and same_split(row, ex_date, ratio_from, ratio_to)
    ]
    return min(near, key=lambda row: abs((row.ex_date - ex_date).days), default=None)
