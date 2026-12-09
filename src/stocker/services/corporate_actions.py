"""Splits and dividends: fetched through the router and kept in ``corporate_actions``.

A sync adds what a provider reports and is not yet stored. It deletes nothing.
A split is stored from its ex-date on and not before, and a stored split applies from
its ex-date on and not before (a version before this one stored them early): one that
has not happened must scale no holding and no alert target. And a split is stored
once: the same split under an ex-date a few days off is not another. It never
changes a row the user has decided about (``ignored`` or ``manual``), and it never
changes a stored split: holdings and alerts are scaled by a split once, by the ratio
stored then.

The one thing it corrects is a dividend the user has not touched, and only from the
provider that reported it: on the day a split takes effect a provider may list the
split before its dividends take account of it, and the next answer from that provider
must be able to put that right. Another provider's idea of the amount changes nothing.

A provider that cannot be asked is not a provider with nothing to report: a failed
call stores nothing and marks nothing.
"""

import asyncio
import logging
from collections.abc import Awaitable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, tzinfo
from fractions import Fraction
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.db.models import CorporateAction, Instrument
from stocker.domain.errors import ProviderError
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import Dividend, InstrumentKind, Split
from stocker.providers.router import InstrumentRef, ProviderRouter
from stocker.services.history import HistoryService

logger = logging.getLogger(__name__)

# Two splits of one ratio no more than this many days apart are taken for one split under
# two dates: an announcement gives several, and a split typed by hand may carry another
# than the ex-date a provider reports.
SAME_SPLIT_DAYS = 7


@dataclass(frozen=True)
class SyncResult:
    """What one sync added.

    ``new_splits`` are the splits stored by this sync that apply, oldest first. On the first sync
    of an instrument that is every split it ever had, however long ago. One whose ex-date
    has not come yet is not among them: it is new to the first sync on or after its day.

    When one of the two questions could not be asked, the other's answer is stored all
    the same and the error is here: None means the provider answered, so an empty
    result with an error is "not known", not "none".
    """

    new_splits: tuple[Split, ...]
    new_dividends: int
    splits_error: ProviderError | None = None
    dividends_error: ProviderError | None = None


class CorporateActionsService:
    """The stored splits and dividends of stored instruments.

    A ref whose id is zero or negative stands for an instrument that is not saved, and
    is refused with ``ValueError``.

    ``exchanges`` tells which day it is where an instrument trades. Without it, and for
    an instrument with no exchange or one that is not known, the day is that of UTC.
    """

    def __init__(
        self,
        router: ProviderRouter,
        session_factory: sessionmaker[Session],
        history: HistoryService,
        clock: Clock,
        exchanges: ExchangeTable | None = None,
    ) -> None:
        self._router = router
        self._session_factory = session_factory
        self._history = history
        self._clock = clock
        self._exchanges = exchanges
        # The stored splits already reported as differing from the provider's, by
        # instrument and ex-date, so that each is said once and not at every sync.
        self._reported: set[tuple[int, date]] = set()
        self._locks: dict[int, asyncio.Lock] = {}

    async def sync(self, ref: InstrumentRef) -> SyncResult:
        """Fetch the splits and dividends of ``ref`` and store those not yet stored.

        An action is new when no row has its instrument, type and ex-date. Two kinds of
        split are passed over, as if they had not been reported:

        * one whose ex-date is after today at the instrument's exchange. It is stored,
          as new, by the first sync on or after its day;
        * one within ``SAME_SPLIT_DAYS`` days of a split of the same ratio that a
          provider reported, whatever the status of that one: it is the same split
          under another date, from the same provider or from the next one in line. The
          other may be stored, or earlier in this very answer. When the user has
          corrected the stored one, its ratio is the user's and no longer says what the
          provider meant, so any ratio within those days is taken for it.

        A new one is stored as ``applied``, but for a split within ``SAME_SPLIT_DAYS``
        days of one of the same ratio that the user typed and keeps (``manual``): that
        is taken for the same split under another date, stored as ``ignored`` so that
        nothing is scaled by it twice, logged, and left out of ``new_splits``. The user
        can restore it.

        A stored split is never changed, whatever the provider says now. A stored
        dividend is changed only when its status is ``applied``, the answer comes from
        the provider the stored one came from, and the amount or the currency differs;
        each such change is logged.

        When a split is new, the instrument's stored price history is discarded first,
        so that the next look at it fetches bars adjusted for the split.

        When one of the two calls fails, the other's answer is stored and the error is
        in the result. When both fail, the first error (that of the splits) is raised.

        One sync at a time for an instrument: a second one waits, and then finds
        nothing new.
        """
        if ref.instrument_id <= 0:
            raise ValueError(
                "corporate actions are kept for stored instruments only: this one is not stored"
            )
        async with self._locks.setdefault(ref.instrument_id, asyncio.Lock()):
            return await self._sync(ref)

    async def _sync(self, ref: InstrumentRef) -> SyncResult:
        instrument_id = ref.instrument_id
        splits, dividends = await asyncio.gather(
            _answer_or_error(self._router.splits(ref)),
            _answer_or_error(self._router.dividends(ref)),
        )
        splits_error = splits if isinstance(splits, ProviderError) else None
        dividends_error = dividends if isinstance(dividends, ProviderError) else None
        if splits_error is not None and dividends_error is not None:
            raise splits_error
        for what, error in (("splits", splits_error), ("dividends", dividends_error)):
            if error is not None:
                # Only the class: the message may repeat what the provider sent.
                logger.warning(
                    "The %s of instrument %d could not be fetched (%s)",
                    what,
                    instrument_id,
                    type(error).__name__,
                )
        found_splits = [] if isinstance(splits, ProviderError) else self._usable(ref, splits)
        found_dividends = [] if isinstance(dividends, ProviderError) else _one_a_day(dividends)

        # Discarded before the split is stored, not after: were the split stored and the
        # discard then to fail, no later sync would know the bars are on the old basis.
        if await asyncio.to_thread(self._any_new, instrument_id, found_splits):
            await self._history.discard(instrument_id)
        new_splits, new_dividends = await asyncio.to_thread(
            self._store, instrument_id, found_splits, found_dividends, self._clock.now()
        )
        return SyncResult(
            new_splits=new_splits,
            new_dividends=new_dividends,
            splits_error=splits_error,
            dividends_error=dividends_error,
        )

    def splits(self, instrument_id: int) -> list[Split]:
        """The stored splits that apply (``applied`` or ``manual``), oldest first.

        Reads the database: call it from a worker thread, not from the event loop.
        """
        with self._session_factory() as session:
            return applying_splits(session, instrument_id, self._today(session, instrument_id))

    def dividends(self, instrument_id: int) -> list[Dividend]:
        """The stored dividends that apply (``applied`` or ``manual``), oldest first.

        Reads the database: call it from a worker thread, not from the event loop.
        """
        return [
            Dividend(
                ex_date=row.ex_date,
                amount=row.amount,
                currency=row.currency,
                source=row.source,
            )
            for row in self._applying(instrument_id, "dividend")
            # The table's CHECK keeps both present on a dividend.
            if row.amount is not None and row.currency is not None
        ]

    # --- what a provider gave ---------------------------------------------------------------

    def _usable(self, ref: InstrumentRef, splits: Sequence[Split]) -> list[Split]:
        """The splits that can be stored: one for an ex-date, each a ratio of two counts."""
        usable = []
        for split in _one_a_day(splits):
            if split.ratio_from < 1 or split.ratio_to < 1:
                logger.warning(
                    "A split of instrument %d on %s is left out: %d for %d is not a ratio",
                    ref.instrument_id,
                    split.ex_date,
                    split.ratio_to,
                    split.ratio_from,
                )
                continue
            usable.append(split)
        return usable

    # --- the table (on a worker thread) -----------------------------------------------------

    def _applying(self, instrument_id: int, type_: str) -> list[CorporateAction]:
        with self._session_factory() as session:
            return _applying(session, instrument_id, type_)

    def _today(self, session: Session, instrument_id: int) -> date:
        return exchange_day_of(session, instrument_id, self._clock.now(), self._exchanges)

    def _any_new(self, instrument_id: int, splits: list[Split]) -> bool:
        if not splits:
            return False
        with self._session_factory() as session:
            stored = _stored(session, instrument_id)
            today = self._today(session, instrument_id)
        # The first that is to be stored settles it. What ``_store`` leaves out for
        # being a second listing of one earlier in the answer comes after such a one.
        return any(_to_be_stored(stored, split, today) for split in splits)

    def _store(
        self,
        instrument_id: int,
        splits: list[Split],
        dividends: list[Dividend],
        now: datetime,
    ) -> tuple[tuple[Split, ...], int]:
        """Add the actions not yet stored. One transaction. Returns what was added.

        The transaction holds SQLite's write lock from before it reads what is stored.
        Another process storing the same actions (``stocker sync`` beside the running
        app) waits there, and then reads what this one stored: a split is stored by one
        of them only. A split is stored with no ``announced_at``: whether it is said to
        the user is for ``SplitsService`` to settle, in this sync or a later one.
        """
        new_splits: list[Split] = []
        new_dividends = 0
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            stored = _stored(session, instrument_id)
            today = self._today(session, instrument_id)
            for split in splits:
                row = stored.get(("split", split.ex_date))
                if row is None:
                    if not _to_be_stored(stored, split, today):
                        continue
                    typed = _typed_already(stored.values(), split)
                    added = CorporateAction(
                        instrument_id=instrument_id,
                        type="split",
                        ex_date=split.ex_date,
                        ratio_from=split.ratio_from,
                        ratio_to=split.ratio_to,
                        source=split.source,
                        status="applied" if typed is None else "ignored",
                        detected_at=now,
                    )
                    session.add(added)
                    # The next in this answer is compared with it too: an answer may
                    # list one split under two dates.
                    stored[("split", split.ex_date)] = added
                    if typed is None:
                        new_splits.append(split)
                    else:
                        # Said once: the row is stored now, so it is never new again.
                        logger.warning(
                            "The split of instrument %d that %s reports on %s (%d for %d) is"
                            " stored as ignored: the user's split of the same ratio on %s is"
                            " taken for the same one. It can be restored.",
                            instrument_id,
                            split.source,
                            split.ex_date,
                            split.ratio_to,
                            split.ratio_from,
                            typed.ex_date,
                        )
                elif row.status == "applied":
                    self._report_if_different(row, split)
            for dividend in dividends:
                row = stored.get(("dividend", dividend.ex_date))
                if row is None:
                    session.add(
                        CorporateAction(
                            instrument_id=instrument_id,
                            type="dividend",
                            ex_date=dividend.ex_date,
                            amount=dividend.amount,
                            currency=dividend.currency,
                            source=dividend.source,
                            status="applied",
                            detected_at=now,
                        )
                    )
                    new_dividends += 1
                elif (
                    row.status == "applied"
                    and row.source == dividend.source
                    and (row.amount, row.currency) != (dividend.amount, dividend.currency)
                ):
                    row.amount = dividend.amount
                    row.currency = dividend.currency
                    logger.info(
                        "The dividend of instrument %d on %s is corrected to what %s now reports",
                        instrument_id,
                        dividend.ex_date,
                        dividend.source,
                    )
            session.commit()
        return tuple(new_splits), new_dividends

    def _report_if_different(self, row: CorporateAction, split: Split) -> None:
        if (row.ratio_from, row.ratio_to) == (split.ratio_from, split.ratio_to):
            return
        key = (row.instrument_id, row.ex_date)
        if key in self._reported:
            return
        self._reported.add(key)
        logger.warning(
            "The split of instrument %d on %s is stored as %s for %s, and %s now reports"
            " %d for %d. The stored one is kept.",
            row.instrument_id,
            row.ex_date,
            row.ratio_to,
            row.ratio_from,
            split.source,
            split.ratio_to,
            split.ratio_from,
        )


def exchange_day(now: datetime, mic: str | None, exchanges: ExchangeTable | None) -> date:
    """The day ``now`` falls on at the exchange ``mic``.

    The day of UTC with no exchange, with one that is not known, and with no table.
    """
    exchange = None
    if exchanges is not None and mic is not None:
        exchange = exchanges.get(mic)
    zone = UTC if exchange is None else ZoneInfo(exchange.timezone)
    return now.astimezone(zone).date()


def day_zone(kind: InstrumentKind, mic: str | None, exchanges: ExchangeTable | None) -> tzinfo:
    """Where the day of an instrument is counted: at its exchange.

    UTC for a coin, whatever exchange it comes with, for no exchange, and for one that
    is not known. The alert check and the pages that say how near an alert is read a
    price's day here, so that they agree on which day a price is from.
    """
    if kind == "crypto" or mic is None or exchanges is None:
        return UTC
    exchange = exchanges.get(mic)
    return UTC if exchange is None else ZoneInfo(exchange.timezone)


def exchange_day_of(
    session: Session, instrument_id: int, now: datetime, exchanges: ExchangeTable | None
) -> date:
    """The day ``now`` falls on where the stored instrument trades (see ``exchange_day``).

    Reads the database on the calling thread.
    """
    mic = session.scalar(select(Instrument.mic).where(Instrument.id == instrument_id))
    return exchange_day(now, mic, exchanges)


def applying_splits(session: Session, instrument_id: int, today: date) -> list[Split]:
    """The stored splits of the instrument that apply (``applied`` or ``manual``), oldest first.

    One the user has said to ignore is left out, and so is one whose ex-date is after
    ``today``: it has not happened, and scales nothing yet. ``today`` is the day at the
    instrument's exchange (``exchange_day``). Reads the database on the calling thread.
    """
    return [
        Split(
            ex_date=row.ex_date,
            ratio_from=row.ratio_from,
            ratio_to=row.ratio_to,
            source=row.source,
        )
        for row in _applying(session, instrument_id, "split")
        # The table's CHECK keeps both present on a split.
        if row.ratio_from is not None and row.ratio_to is not None and row.ex_date <= today
    ]


def split_on(splits: Iterable[Split], day: date) -> Fraction | None:
    """What a price from before the splits of ``day`` is multiplied by: a third for a 3-for-1.

    Those of ``splits`` that take effect on ``day``, as one number. None when none does.
    """
    factor: Fraction | None = None
    for split in splits:
        if split.ex_date == day and split.ratio_from > 0 and split.ratio_to > 0:
            factor = (factor or Fraction(1)) * Fraction(split.ratio_from, split.ratio_to)
    return factor


def unannounced_splits(session: Session, instrument_id: int, today: date) -> list[CorporateAction]:
    """The stored splits of the instrument that no notice was written or ruled out for.

    Those that apply (``applied`` or ``manual``), whose ex-date is no later than
    ``today`` (the day at the instrument's exchange, as for ``applying_splits``) and
    whose ``announced_at`` is not set, oldest first. Splits only: a dividend is never
    announced, and its ``announced_at`` is never read or written. Reads the database on
    the calling thread; the rows belong to ``session``, for the caller to mark.
    """
    return list(
        session.scalars(
            select(CorporateAction)
            .where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.type == "split",
                CorporateAction.status.in_(("applied", "manual")),
                CorporateAction.announced_at.is_(None),
                CorporateAction.ex_date <= today,
            )
            .order_by(CorporateAction.ex_date)
        )
    )


def _applying(session: Session, instrument_id: int, type_: str) -> list[CorporateAction]:
    return list(
        session.scalars(
            select(CorporateAction)
            .where(
                CorporateAction.instrument_id == instrument_id,
                CorporateAction.type == type_,
                CorporateAction.status.in_(("applied", "manual")),
            )
            .order_by(CorporateAction.ex_date)
        )
    )


def same_split(row: CorporateAction, ex_date: date, ratio_from: int, ratio_to: int) -> bool:
    """Whether the stored ``row`` is a split of the ratio given, within
    ``SAME_SPLIT_DAYS`` days of ``ex_date``: the same split, as likely as not.

    Two for one and four for two are one ratio.
    """
    return (
        row.type == "split"
        and row.ratio_from is not None
        and row.ratio_to is not None
        and row.ratio_from * ratio_to == row.ratio_to * ratio_from
        and abs((row.ex_date - ex_date).days) <= SAME_SPLIT_DAYS
    )


def _to_be_stored(
    stored: dict[tuple[str, date], CorporateAction], split: Split, today: date
) -> bool:
    """Whether ``split``, as a provider reports it, is one to store now.

    Not when a split is stored on its ex-date already, not before its ex-date, and not
    when a provider's split of the same ratio is stored within ``SAME_SPLIT_DAYS`` days
    (see ``same_split``), whatever was made of that one since: it is the one meant.

    A provider's split that the user corrected carries the user's ratio, and what the
    provider reported is kept nowhere. Its status is ``manual``, as is that of one the
    user ignored and restored: the table does not tell the two apart. So a provider's
    split with that status is the one meant by any report within ``SAME_SPLIT_DAYS``
    days of it, whatever the ratio.
    """
    if ("split", split.ex_date) in stored or split.ex_date > today:
        return False
    for row in stored.values():
        # A split the user typed has "manual" for its source, and is ``_typed_already``'s.
        if row.type != "split" or row.source == "manual":
            continue
        if same_split(row, split.ex_date, split.ratio_from, split.ratio_to):
            return False
        if row.status == "manual" and abs((row.ex_date - split.ex_date).days) <= SAME_SPLIT_DAYS:
            return False
    return True


def _typed_already(rows: Iterable[CorporateAction], split: Split) -> CorporateAction | None:
    """The split the user keeps (``manual``) that ``split`` would count a second time."""
    return next(
        (
            row
            for row in sorted(rows, key=lambda row: row.ex_date)
            if row.status == "manual"
            and same_split(row, split.ex_date, split.ratio_from, split.ratio_to)
        ),
        None,
    )


async def _answer_or_error[T](call: Awaitable[list[T]]) -> list[T] | ProviderError:
    """What the call returned, or the ``ProviderError`` it raised. Anything else is raised."""
    try:
        return await call
    except ProviderError as error:
        return error


def _one_a_day[A: (Split, Dividend)](actions: Sequence[A]) -> list[A]:
    """The actions oldest first, one for an ex-date (the first one given for it)."""
    by_date: dict[date, A] = {}
    for action in actions:
        by_date.setdefault(action.ex_date, action)
    return [by_date[ex_date] for ex_date in sorted(by_date)]


def _stored(session: Session, instrument_id: int) -> dict[tuple[str, date], CorporateAction]:
    """Every stored action of the instrument, whatever its status, by type and ex-date."""
    rows = session.scalars(
        select(CorporateAction).where(CorporateAction.instrument_id == instrument_id)
    )
    return {(row.type, row.ex_date): row for row in rows}
