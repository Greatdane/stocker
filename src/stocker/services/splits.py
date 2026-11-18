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
"""

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from decimal import Decimal
from typing import Concatenate, Final, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import Alert, CorporateAction, Instrument
from stocker.domain.actions import MAX_SPLIT_TERM
from stocker.domain.exact import divide, maths
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import InstrumentKind, Split
from stocker.i18n import _, format_date, format_number
from stocker.providers.router import InstrumentRef
from stocker.services.corporate_actions import (
    CorporateActionsService,
    SyncResult,
    applying_splits,
)
from stocker.services.history import HistoryService

# What an alert's target is rounded to when a split does not divide it evenly.
ALERT_PLACES = Decimal("0.000001")
# The ``source`` and the ``status`` of a split typed by the user.
MANUAL: Final = "manual"
# What can split or pay a dividend.
SPLITTABLE: frozenset[InstrumentKind] = frozenset({"share", "etf", "fund"})


class SplitError(ValueError):
    """A split that cannot be added or changed as asked. ``message`` is a sentence for the user."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def rescale_alerts(
    session: Session, instrument_id: int, splits: Sequence[Split], zone: tzinfo
) -> int:
    """Work out each alert target of the instrument again, from what was typed.

    ``splits`` are the ones that apply now, in any order. For each alert, whatever its
    status, the ones that count have their ex-date after the day the alert was typed
    (``created_at`` as a day in ``zone``, the instrument's exchange). An alert typed on
    an ex-date was typed against the new prices, and that split does not count. The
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

    The target as typed and the day it was typed go together. When an alert's target
    can be edited, the edit must set ``original_threshold`` and the day the splits are
    compared with at the same moment, or a split before the edit would scale a target
    typed after it.
    """
    changed = 0
    for alert in session.scalars(select(Alert).where(Alert.instrument_id == instrument_id)):
        typed = alert.created_at.astimezone(zone).date()
        counting = [split for split in splits if split.ex_date > typed]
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


def _rounded(target: Decimal, *, above_zero: bool) -> Decimal:
    """``target`` to ``ALERT_PLACES``, written without zeros at its end.

    With ``above_zero``, one that would round to nothing is ``ALERT_PLACES``.
    """
    with maths():
        rounded = target.quantize(ALERT_PLACES)
        if above_zero and rounded <= 0:
            return ALERT_PLACES
        rounded = rounded.normalize()
        # 3E+2 is written 300.
        exponent = rounded.as_tuple().exponent
        whole = isinstance(exponent, int) and exponent > 0
        return rounded.quantize(Decimal(1)) if whole else rounded


@dataclass(frozen=True)
class SplitSync:
    """What one sync of an instrument's splits and dividends came to."""

    result: SyncResult
    alerts_rescaled: int
    # Whether the stored price history was discarded: a split was new, or one is recent.
    history_discarded: bool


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
        recent (see ``refetch_recently_split``).

        Raises what ``CorporateActionsService.sync`` raises: the provider's error when
        neither question could be asked, and ``ValueError`` for an instrument that is
        not stored. Nothing is scaled or discarded then.
        """
        async with self._lock(ref.instrument_id):
            result = await self._actions.sync(ref)
            if result.splits_error is None:
                self._synced_at[ref.instrument_id] = self._clock.now()
            rescaled = await asyncio.to_thread(self._rescale, ref.instrument_id)
            recent = await self._refetch_recently_split(ref.instrument_id)
            return SplitSync(
                result=result,
                alerts_rescaled=rescaled,
                history_discarded=bool(result.new_splits) or recent,
            )

    def synced_at(self, instrument_id: int) -> datetime | None:
        """When the instrument's splits were last fetched with an answer. None if never
        since the app started."""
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
        status. Returns how many alert targets changed.
        """
        return await self._change(instrument_id, self._add, ex_date, ratio_from, ratio_to)

    async def correct(
        self, instrument_id: int, ex_date: date, ratio_from: int, ratio_to: int
    ) -> int:
        """Change the ratio of the stored split on ``ex_date``. It is the user's from then on.

        Returns how many alert targets changed: each is worked out with the new ratio.
        """
        return await self._change(instrument_id, self._correct, ex_date, ratio_from, ratio_to)

    async def ignore(self, instrument_id: int, ex_date: date) -> int:
        """Stop the stored split on ``ex_date`` from applying to anything.

        Returns how many alert targets changed: each is worked out without the split.
        """
        return await self._change(instrument_id, self._set_status, ex_date, "ignored")

    async def restore(self, instrument_id: int, ex_date: date) -> int:
        """Make an ignored split apply again. Returns how many alert targets changed."""
        return await self._change(instrument_id, self._set_status, ex_date, MANUAL)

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

    # --- the tables (on a worker thread) ----------------------------------------------------

    def _zone(self, instrument: Instrument) -> tzinfo:
        """The zone of the instrument's exchange. UTC for one that has no exchange."""
        exchange = None if instrument.mic is None else self._exchanges.get(instrument.mic)
        return UTC if exchange is None else ZoneInfo(exchange.timezone)

    def _today(self, instrument: Instrument) -> date:
        return self._clock.now().astimezone(self._zone(instrument)).date()

    def _rescale(self, instrument_id: int) -> int:
        with _writing(self._session_factory) as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None or instrument.kind not in SPLITTABLE:
                return 0
            return rescale_alerts(
                session,
                instrument_id,
                applying_splits(session, instrument_id),
                self._zone(instrument),
            )

    def _recently_split(self, instrument_id: int) -> bool:
        with self._session_factory() as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                return False
            today = self._today(instrument)
            return any(
                0 <= (today - split.ex_date).days <= self._settings.history_refetch_days
                for split in applying_splits(session, instrument_id)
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
                _("No split of {id} is stored on {date}. `stocker split add` adds one.").format(
                    id=_written(instrument), date=self._date(ex_date)
                )
            )
        return row

    def _date(self, day: date) -> str:
        return format_date(day, self._settings.locale)

    def _add(
        self, instrument_id: int, write: bool, ex_date: date, ratio_from: int, ratio_to: int
    ) -> None:
        self._checked_ratio(ratio_from, ratio_to)
        with _writing(self._session_factory, write=write) as session:
            instrument = self._instrument(session, instrument_id)
            if ex_date > self._today(instrument):
                raise SplitError(
                    _("The date of a split cannot be in the future: it has not happened.")
                )
            if _stored_split(session, instrument_id, ex_date) is not None:
                raise SplitError(
                    _(
                        "A split of {id} is already stored on {date}. Change its ratio "
                        "with `stocker split correct`."
                    ).format(id=_written(instrument), date=self._date(ex_date))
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
                    detected_at=self._clock.now(),
                )
            )

    def _correct(
        self, instrument_id: int, write: bool, ex_date: date, ratio_from: int, ratio_to: int
    ) -> None:
        self._checked_ratio(ratio_from, ratio_to)
        with _writing(self._session_factory, write=write) as session:
            row = self._split(session, self._instrument(session, instrument_id), ex_date)
            row.ratio_from = ratio_from
            row.ratio_to = ratio_to
            row.status = MANUAL

    def _set_status(
        self,
        instrument_id: int,
        write: bool,
        ex_date: date,
        status: Literal["ignored", "manual"],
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
            else:
                if row.status != "ignored":
                    raise SplitError(
                        _(
                            "The split of {id} on {date} is not ignored, so there is "
                            "nothing to restore."
                        ).format(**where)
                    )
                row.status = MANUAL


def _written(instrument: Instrument) -> str:
    return instrument.canonical_id or instrument.ticker


def _stored_split(session: Session, instrument_id: int, ex_date: date) -> CorporateAction | None:
    return session.scalar(
        select(CorporateAction).where(
            CorporateAction.instrument_id == instrument_id,
            CorporateAction.type == "split",
            CorporateAction.ex_date == ex_date,
        )
    )
