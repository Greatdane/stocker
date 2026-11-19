"""Price history: fetched through the router, kept in the database, answered from there.

A stored series is on one adjustment basis: every bar in it has the same splits worked
in. So a series is only ever replaced whole or added to at its end, and it is added to
only when the newer bars are shown to continue the stored ones. Whenever that is not
shown, everything is fetched again and takes the place of what was stored. A series and
its bars are written in one transaction: no foreign key ties them together, so nothing
else would keep one from being left without the other.

A bar a provider does not have is a missing row. Nothing is ever filled in.

Only data that may be kept is written: a series from a provider whose terms allow a
day's caching at most (``storage`` on its spec is not ``permanent``) is refused.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import PriceBar, PriceSeries
from stocker.domain.errors import ProviderError, SymbolNotSupported
from stocker.domain.exact import from_fraction, maths
from stocker.domain.types import Bar, BarSeries, Capability, Interval
from stocker.providers.registry import Registry, UnknownProvider
from stocker.providers.router import InstrumentRef, ProviderRouter

logger = logging.getLogger(__name__)

# Daily bars are asked for from here on, which is to say all there are.
DAILY_START = datetime(1970, 1, 1, tzinfo=UTC)

_ONE_DAY = timedelta(days=1)


class NotStorable(Exception):
    """The series came from a provider whose data may not be kept."""


@dataclass(frozen=True)
class _Stored:
    """What is known of a stored series before anything is added to it."""

    provider: str
    adjusted_through: date
    # The newest stored bar.
    last_ts: datetime
    last_open: Decimal


class HistoryService:
    """Bars for stored instruments, from the table, brought up to date when they are old.

    Only a stored instrument has stored history: a ref whose id is zero or negative
    stands for one that is not saved, and is refused with ``ValueError``.
    """

    def __init__(
        self,
        router: ProviderRouter,
        session_factory: sessionmaker[Session],
        registry: Registry,
        settings: Settings,
        clock: Clock,
    ) -> None:
        self._router = router
        self._session_factory = session_factory
        self._registry = registry
        self._settings = settings
        self._clock = clock
        # One fetch-and-write at a time for an instrument, and no discard in the middle of one.
        self._locks: dict[int, asyncio.Lock] = {}
        # When each series was last asked for, and when it was last answered. Kept in
        # memory only: after a restart each series is simply asked for once more.
        self._asked_at: dict[tuple[int, Interval], datetime] = {}
        self._answered_at: dict[tuple[int, Interval], datetime] = {}
        # When a source last answered with bars that were written: an answer with no
        # bars says nothing about the newest stored one.
        self._written_at: dict[tuple[int, Interval], datetime] = {}
        # The stored series whose last fetch failed, each with the class of what it
        # failed with, so that a long outage is logged once.
        self._failing: dict[tuple[int, Interval], type[Exception]] = {}
        # For a series of which nothing is stored: when it was last asked for and came
        # to nothing that waiting a moment would change, and what came (None for an
        # answer with no bars). Kept in memory only, like the times above.
        self._nothing: dict[tuple[int, Interval], tuple[datetime, Exception | None]] = {}

    async def get(
        self, ref: InstrumentRef, interval: Interval, start: datetime, end: datetime
    ) -> list[Bar]:
        """The stored bars of ``ref`` from ``start`` to ``end``, both included, oldest first.

        The series is brought up to date first when nothing is stored or what is stored
        is due (see ``_due``).

        With bars stored, a fetch that fails with a ``ProviderError``, or whose answer
        may not be kept (``NotStorable``), is logged and the stored bars are the answer.

        With nothing stored, the error is raised. Nothing is written, so a failure is
        never recorded as "no history". An outage or a refusal is asked about again at
        the next call: the limiter and the health board pace those. The three outcomes
        that waiting a moment does not change (an answer with no bars,
        ``SymbolNotSupported`` and ``NotStorable``) are remembered, in memory, for
        ``Settings.history_recheck_minutes``: within that time the same comes again
        without a request.
        """
        instrument_id = _stored_id(ref)
        key = (instrument_id, interval)
        async with self._lock(instrument_id):
            now = self._clock.now()
            stored = await asyncio.to_thread(self._stored, instrument_id, interval)
            if stored is None:
                await self._first_fetch(ref, interval, now)
            elif self._due(key, stored, now):
                try:
                    await self._refresh(ref, interval, stored, now)
                except (ProviderError, NotStorable) as error:
                    known = key in self._failing
                    self._failing[key] = type(error)
                    if not known:
                        # Only the class: the message may repeat what the provider sent.
                        logger.warning(
                            "The %s price history of instrument %d could not be brought up to"
                            " date (%s). What is stored is used until it can.",
                            interval,
                            instrument_id,
                            type(error).__name__,
                        )
            return await asyncio.to_thread(self._read, instrument_id, interval, start, end)

    async def _first_fetch(self, ref: InstrumentRef, interval: Interval, now: datetime) -> None:
        """Fetch a series of which nothing is stored, unless that just came to nothing."""
        key = (ref.instrument_id, interval)
        remembered = self._nothing.get(key)
        if remembered is not None:
            asked, outcome = remembered
            # A negative time means the clock was set back: when it was asked is unknown.
            if timedelta(0) <= now - asked < self._recheck():
                if outcome is None:
                    return
                # A new one of its kind: the first has the traceback of its own raising.
                raise type(outcome)(*outcome.args)
            del self._nothing[key]
        try:
            count = await self._refresh(ref, interval, None, now)
        except (SymbolNotSupported, NotStorable) as error:
            self._nothing[key] = (now, error)
            raise
        if count == 0:
            self._nothing[key] = (now, None)

    async def refresh(self, ref: InstrumentRef, interval: Interval) -> int:
        """Fetch what is new, or everything, and store it. Returns how many bars are now stored.

        Everything is fetched (daily bars from ``DAILY_START``, others for the last
        ``Settings.history_intraday_days`` days) and takes the place of what was stored
        when nothing is stored, when the stored series was adjusted more than
        ``Settings.history_refetch_days`` ago, and when newer bars do not continue the
        stored ones (see ``_continues``). Otherwise the bars from the last stored one
        on are fetched; the last stored bar, which may have covered part of its time
        only, is replaced and the newer ones are added.

        An answer with no bars changes nothing. Raises the router's ``ProviderError``
        and ``NotStorable``; either way what was stored is as it was.
        """
        instrument_id = _stored_id(ref)
        async with self._lock(instrument_id):
            stored = await asyncio.to_thread(self._stored, instrument_id, interval)
            return await self._refresh(ref, interval, stored, self._clock.now())

    async def discard(self, instrument_id: int) -> None:
        """Forget the stored bars of the instrument, at every interval.

        For when they are no longer on the right basis, as after a split: the next
        ``get`` fetches everything again.
        """
        async with self._lock(instrument_id):
            await asyncio.to_thread(self._delete, instrument_id)
            for key in [key for key in self._nothing if key[0] == instrument_id]:
                del self._nothing[key]

    def providers_for(self, ref: InstrumentRef, interval: Interval) -> tuple[str, ...]:
        """The providers that can be asked for the ref's bars, in the order they are asked.

        Empty when no provider in use has a symbol for the instrument: asking would
        come to nothing until the providers in use, or the symbols stored, change.
        """
        capability: Capability = "history_daily" if interval == "1d" else "history_intraday"
        usable = self._router.usable(capability, mic=ref.mic, kind=ref.kind)
        return tuple(provider_id for provider_id in usable if ref.symbols.get(provider_id))

    def last_failure(self, instrument_id: int, interval: Interval) -> type[Exception] | None:
        """The class of what kept a stored series from being brought up to date.

        That is the error ``get`` logged and did not raise, when it last tried. None
        when the last fetch was answered, and for a series that was never fetched.
        """
        return self._failing.get((instrument_id, interval))

    def stored_bars(
        self, instrument_id: int, interval: Interval, start: datetime, end: datetime
    ) -> list[Bar]:
        """The stored bars from ``start`` to ``end``, both included, oldest first.

        Nothing is fetched and nobody is asked, however old what is stored is, and
        nothing stored is an empty list. For what is shown beside something that has
        brought the series up to date already, and for what must never cost a request.

        Reads the database: call it from a worker thread, not from the event loop.
        """
        return self._read(instrument_id, interval, start, end)

    def answered_at(self, instrument_id: int, interval: Interval) -> datetime | None:
        """When a source last answered for the stored series with bars, and its newest
        bar was written as the source then had it. An answer with no bars is not counted.

        Kept in memory only: None for a series never fetched, and after a restart
        until it is fetched again. So a newest bar may be older than this says, and
        is never newer.
        """
        return self._written_at.get((instrument_id, interval))

    def adjusted_through(self, instrument_id: int, interval: Interval) -> date | None:
        """The day up to which splits are worked into the stored bars. None if none are stored.

        Reads the database: call it from a worker thread, not from the event loop.
        """
        with self._session_factory() as session:
            series = session.get(PriceSeries, (instrument_id, interval))
            return None if series is None else series.adjusted_through

    # --- when to ask ----------------------------------------------------------------------

    def _lock(self, instrument_id: int) -> asyncio.Lock:
        return self._locks.setdefault(instrument_id, asyncio.Lock())

    def _recheck(self) -> timedelta:
        return timedelta(minutes=self._settings.history_recheck_minutes)

    def _due(self, key: tuple[int, Interval], stored: _Stored, now: datetime) -> bool:
        """Whether a stored series should be brought up to date before it is used.

        Daily bars: when the newest is older than yesterday (in UTC), or when the series
        has not been fetched yet today, since the newest bar may have been stored
        before its day was over. Other bars: when the newest is older than
        ``Settings.history_recheck_minutes``.

        Whatever its bars say, a series is not asked for again within that many minutes
        of the last time it was: a market that is closed has no newer bar to give.
        """
        if key[1] == "1d":
            today = now.astimezone(UTC).date()
            answered = self._answered_at.get(key)
            old = (
                stored.last_ts.date() < today - _ONE_DAY
                or answered is None
                or answered.astimezone(UTC).date() < today
            )
        else:
            old = now - stored.last_ts > self._recheck()
        if not old:
            return False
        asked = self._asked_at.get(key)
        # A negative time means the clock was set back: when it was asked is unknown.
        return asked is None or not timedelta(0) <= now - asked < self._recheck()

    def _too_old_to_add_to(self, stored: _Stored, now: datetime) -> bool:
        age = now.astimezone(UTC).date() - stored.adjusted_through
        return age > timedelta(days=self._settings.history_refetch_days)

    def _whole_start(self, interval: Interval, now: datetime) -> datetime:
        if interval == "1d":
            return DAILY_START
        return now - timedelta(days=self._settings.history_intraday_days)

    # --- fetching -------------------------------------------------------------------------

    async def _refresh(
        self, ref: InstrumentRef, interval: Interval, stored: _Stored | None, now: datetime
    ) -> int:
        """What ``refresh`` says, for a caller that holds the instrument's lock."""
        instrument_id = ref.instrument_id
        key = (instrument_id, interval)
        self._asked_at[key] = now
        if stored is not None and not self._too_old_to_add_to(stored, now):
            newer = await self._router.history(ref, interval, stored.last_ts, now)
            self._storable(newer)
            bars = _in_order(newer.bars)
            if not bars:
                self._answered(key, now, written=False)
                return await asyncio.to_thread(self._count, instrument_id, interval)
            if _continues(stored, newer.source, bars):
                count = await asyncio.to_thread(
                    self._add, instrument_id, interval, stored, bars, now
                )
                if count is not None:
                    self._answered(key, now, written=True)
                    return count

        whole = await self._router.history(ref, interval, self._whole_start(interval, now), now)
        self._storable(whole)
        bars = _in_order(whole.bars)
        if bars:
            count = await asyncio.to_thread(
                self._replace, instrument_id, interval, whole, bars, now
            )
        else:
            # Nothing is written over what is stored: a provider with nothing to say
            # just now is likelier than a history that vanished.
            count = await asyncio.to_thread(self._count, instrument_id, interval)
        self._answered(key, now, written=bool(bars))
        return count

    def _answered(self, key: tuple[int, Interval], now: datetime, *, written: bool) -> None:
        self._answered_at[key] = now
        if written:
            self._written_at[key] = now
        self._failing.pop(key, None)

    def _storable(self, series: BarSeries) -> None:
        """Raise ``NotStorable`` unless the provider the series came from lets it be kept."""
        try:
            storage = self._registry.get(series.source).storage
        except UnknownProvider:
            # Nobody knows its terms, so nothing says it may be kept.
            raise NotStorable(series.source) from None
        if storage != "permanent":
            raise NotStorable(series.source)

    # --- the tables (on a worker thread) --------------------------------------------------

    def _stored(self, instrument_id: int, interval: Interval) -> _Stored | None:
        """The stored series and its newest bar. None unless both are there."""
        with self._session_factory() as session:
            series = session.get(PriceSeries, (instrument_id, interval))
            last = session.scalars(
                select(PriceBar)
                .where(PriceBar.instrument_id == instrument_id, PriceBar.interval == interval)
                .order_by(PriceBar.ts.desc())
                .limit(1)
            ).first()
            if series is None or last is None:
                return None
            return _Stored(
                provider=series.provider,
                adjusted_through=series.adjusted_through,
                last_ts=last.ts,
                last_open=last.open,
            )

    def _read(
        self, instrument_id: int, interval: Interval, start: datetime, end: datetime
    ) -> list[Bar]:
        with self._session_factory() as session:
            rows = session.scalars(
                select(PriceBar)
                .where(
                    PriceBar.instrument_id == instrument_id,
                    PriceBar.interval == interval,
                    PriceBar.ts >= start,
                    PriceBar.ts <= end,
                )
                .order_by(PriceBar.ts)
            )
            return [
                Bar(
                    ts=row.ts,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    volume=row.volume,
                )
                for row in rows
            ]

    def _count(self, instrument_id: int, interval: Interval) -> int:
        with self._session_factory() as session:
            return _count(session, instrument_id, interval)

    def _replace(
        self,
        instrument_id: int,
        interval: Interval,
        series: BarSeries,
        bars: list[Bar],
        fetched_at: datetime,
    ) -> int:
        """Put ``bars`` in the place of every stored bar of the series. One transaction."""
        described = insert(PriceSeries).values(
            instrument_id=instrument_id,
            interval=interval,
            adjusted_through=series.adjusted_through,
            provider=series.source,
            fetched_at=fetched_at,
        )
        described = described.on_conflict_do_update(
            index_elements=[PriceSeries.instrument_id, PriceSeries.interval],
            set_={
                name: described.excluded[name]
                for name in ("adjusted_through", "provider", "fetched_at")
            },
        )
        with self._session_factory.begin() as session:
            session.execute(
                delete(PriceBar).where(
                    PriceBar.instrument_id == instrument_id, PriceBar.interval == interval
                )
            )
            session.execute(insert(PriceBar), _rows(instrument_id, interval, bars))
            session.execute(described)
        return len(bars)

    def _add(
        self,
        instrument_id: int,
        interval: Interval,
        stored: _Stored,
        bars: list[Bar],
        now: datetime,
    ) -> int | None:
        """Replace the last stored bar with ``bars``, which start at it. One transaction.

        The row of the series is left as it is: the older bars were not adjusted again.
        Bars within the day that are older than the settings keep are deleted with it.

        Returns how many bars are stored afterwards, or None, with nothing written, if
        the series is no longer the one ``stored`` describes.
        """
        with self._session_factory.begin() as session:
            series = session.get(PriceSeries, (instrument_id, interval))
            if (
                series is None
                or series.provider != stored.provider
                or series.adjusted_through != stored.adjusted_through
            ):
                return None
            of_the_series = (PriceBar.instrument_id == instrument_id, PriceBar.interval == interval)
            session.execute(delete(PriceBar).where(*of_the_series, PriceBar.ts >= stored.last_ts))
            session.execute(insert(PriceBar), _rows(instrument_id, interval, bars))
            if interval != "1d":
                kept_from = now - timedelta(days=self._settings.history_intraday_days)
                session.execute(delete(PriceBar).where(*of_the_series, PriceBar.ts < kept_from))
            return _count(session, instrument_id, interval)

    def _delete(self, instrument_id: int) -> None:
        with self._session_factory.begin() as session:
            session.execute(delete(PriceBar).where(PriceBar.instrument_id == instrument_id))
            session.execute(delete(PriceSeries).where(PriceSeries.instrument_id == instrument_id))


def as_counted_today(bar: Bar, behind: Fraction) -> Bar:
    """``bar`` as it would be stored once the splits it is ``behind`` by are worked in.

    ``behind`` is ``split_factor`` of the splits that apply, after the day the stored
    series is adjusted through. Each price is divided by it and the volume multiplied,
    to the nearest share.
    """
    if behind == 1:
        return bar
    with maths():
        return Bar(
            ts=bar.ts,
            open=from_fraction(Fraction(bar.open) / behind),
            high=from_fraction(Fraction(bar.high) / behind),
            low=from_fraction(Fraction(bar.low) / behind),
            close=from_fraction(Fraction(bar.close) / behind),
            volume=None if bar.volume is None else round(Fraction(bar.volume) * behind),
        )


def _stored_id(ref: InstrumentRef) -> int:
    if ref.instrument_id <= 0:
        raise ValueError(
            "price history is kept for stored instruments only: this one is not stored"
        )
    return ref.instrument_id


def _in_order(bars: tuple[Bar, ...]) -> list[Bar]:
    """The bars oldest first, each moment once (the last one given for it).

    A provider promises as much. Checking costs little, and a broken promise would
    otherwise be a failed write.
    """
    by_moment = {bar.ts: bar for bar in bars}
    return [by_moment[ts] for ts in sorted(by_moment)]


def _continues(stored: _Stored, source: str, bars: list[Bar]) -> bool:
    """Whether ``bars`` can be added to the stored series without mixing two bases.

    They must come from the provider the series came from, and begin with the bar that
    was stored last, opening where it opened. That bar may since have moved on from a
    part of its time to the whole, but its opening price does not change, unless the
    provider has divided its prices by a split in the meantime. A wrong "no" costs one
    fetch of everything; a wrong "yes" would leave a series on two bases.
    """
    first = bars[0]
    return (
        source == stored.provider and first.ts == stored.last_ts and first.open == stored.last_open
    )


def _rows(instrument_id: int, interval: Interval, bars: list[Bar]) -> list[dict[str, Any]]:
    return [
        {
            "instrument_id": instrument_id,
            "interval": interval,
            "ts": bar.ts,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": bar.volume,
        }
        for bar in bars
    ]


def _count(session: Session, instrument_id: int, interval: Interval) -> int:
    return session.scalars(
        select(func.count())
        .select_from(PriceBar)
        .where(PriceBar.instrument_id == instrument_id, PriceBar.interval == interval)
    ).one()
