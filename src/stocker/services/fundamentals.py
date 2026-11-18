"""Market value and price to earnings: asked of a source at most once a day, and kept.

The figures are shown on a stock's own page and nowhere else, so they are fetched
when that page is looked at and never by a job: a stock nobody opens costs nothing,
and one opened fifty times a day costs one request. The page never waits for a
source. It reads what is stored (``stored``), has a fetch started if one is due
(``refresh_soon``), and shows the answer when it is there.

One row is kept for an instrument, replaced whole by each answer. An answer with no
figure in it is kept too, so that the stock is not asked about again for a day. A
fetch that fails changes nothing: what is stored goes on being served, with the date
it was true on.

A provider whose terms allow its data to be kept for a day at most (``storage`` is
``cache_24h`` on its spec) is held to that here as it is for quotes: its row is never
handed out, and does not stay in the table, once it was fetched more than 24 hours
ago. Every write to the table deletes the rows whose time is up, and
``purge_expired`` does the same for a table nobody is writing to.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import Delete, delete, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import FundamentalsRow
from stocker.domain.errors import ProviderError
from stocker.domain.types import Fundamentals, InstrumentKind
from stocker.providers.registry import Registry, UnknownProvider
from stocker.providers.router import InstrumentRef, ProviderRouter
from stocker.services.quotes import SHORT_STORAGE

logger = logging.getLogger(__name__)

# What can have a market value. An index and a currency pair are not companies or
# funds, and no source is asked about one.
FUNDAMENTAL_KINDS: frozenset[InstrumentKind] = frozenset({"share", "etf", "fund", "crypto"})


class FundamentalsService:
    """The stored market value and price to earnings of stored instruments.

    Only a stored instrument has them kept: a ref whose id is zero or negative stands
    for one that is not saved, and is never asked about.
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
        # One fetch-and-write at a time for an instrument.
        self._locks: dict[int, asyncio.Lock] = {}
        # When the last fetch for an instrument failed or was refused. Kept in memory
        # only: after a restart each is simply asked about once more.
        self._failed_at: dict[int, datetime] = {}
        # What ``stored`` last answered for an instrument, so that ``refresh_soon`` can
        # tell whether a fetch is due without reading the database on the event loop.
        self._seen: dict[int, Fundamentals | None] = {}
        # The fetches ``refresh_soon`` started that are still under way.
        self._tasks: dict[int, asyncio.Task[Fundamentals | None]] = {}

    def stored(self, instrument_id: int) -> Fundamentals | None:
        """What is stored for the instrument. None if nothing is, or it may no longer be served.

        Reads the database and asks nobody: call it from a worker thread, not from the
        event loop.
        """
        with self._session_factory() as session:
            row = session.get(FundamentalsRow, instrument_id)
            found = None
            if row is not None and not self._expired(row.provider, row.fetched_at):
                found = Fundamentals(
                    market_cap=row.market_cap,
                    market_cap_currency=row.market_cap_currency,
                    trailing_pe=row.trailing_pe,
                    as_of=row.as_of,
                    source=row.provider,
                )
        self._seen[instrument_id] = found
        return found

    def due(self, ref: InstrumentRef, stored: Fundamentals | None) -> bool:
        """Whether a source should be asked about ``ref`` now, ``stored`` being what is kept.

        It should when all of these hold:

        - the instrument is stored and of a kind that has these figures;
        - a provider in use for them has a symbol for it;
        - nothing is kept, or what is kept was true more than
          ``Settings.fundamentals_refresh_hours`` ago;
        - no fetch of it failed or was refused within the last
          ``Settings.history_recheck_minutes``.

        Reads no database and asks nobody.
        """
        if ref.instrument_id <= 0 or ref.kind not in FUNDAMENTAL_KINDS:
            return False
        usable = self._router.usable("fundamentals", mic=ref.mic, kind=ref.kind)
        if not any(ref.symbols.get(provider_id) for provider_id in usable):
            return False
        now = self._clock.now()
        if stored is not None:
            age = now - stored.as_of
            # A negative age means the clock was set back: how old it is, is unknown.
            if timedelta(0) <= age <= timedelta(hours=self._settings.fundamentals_refresh_hours):
                return False
        failed = self._failed_at.get(ref.instrument_id)
        if failed is None:
            return True
        recheck = timedelta(minutes=self._settings.history_recheck_minutes)
        return not timedelta(0) <= now - failed < recheck

    async def refresh(self, ref: InstrumentRef) -> Fundamentals | None:
        """Ask a source about ``ref`` if that is due, store the answer, and return what
        is stored now.

        Never raises a ``ProviderError``: a fetch that fails or is refused is
        remembered (see ``due``), logged once for as long as it goes on, and what was
        stored before is the answer. None when nothing is stored.
        """
        instrument_id = ref.instrument_id
        if instrument_id <= 0:
            return None
        async with self._locks.setdefault(instrument_id, asyncio.Lock()):
            stored = await asyncio.to_thread(self.stored, instrument_id)
            if not self.due(ref, stored):
                return stored
            try:
                answer = await self._router.fundamentals(ref)
                await asyncio.to_thread(self._store, instrument_id, answer, self._clock.now())
            except ProviderError as error:
                known = instrument_id in self._failed_at
                self._failed_at[instrument_id] = self._clock.now()
                if not known:
                    # Only the class: the message may repeat what the provider sent.
                    logger.warning(
                        "The market value and price to earnings of instrument %d could"
                        " not be fetched (%s). What is stored is used until they can.",
                        instrument_id,
                        type(error).__name__,
                    )
                return stored
            except IntegrityError:
                # The instrument was deleted while its source was being asked.
                self._seen.pop(instrument_id, None)
                return None
            except Exception:
                # A mistake, or an answer that could not be written: not an outage, and
                # not met by asking the source again at once either.
                self._failed_at[instrument_id] = self._clock.now()
                raise
            self._failed_at.pop(instrument_id, None)
            return await asyncio.to_thread(self.stored, instrument_id)

    def refresh_soon(self, ref: InstrumentRef) -> bool:
        """Start ``refresh`` in the background if a fetch is due. True if it started one.

        For a page, which never waits for a source. Call it on the event loop, after
        ``stored``: whether a fetch is due is judged by what ``stored`` last answered
        for the instrument. With nothing read yet (after a restart) a task is started,
        and it is the task that looks in the table before anybody is asked.

        False while a fetch of the instrument is under way. ``settle`` waits for what
        was started; a task that fails is logged and goes no further.
        """
        instrument_id = ref.instrument_id
        if instrument_id in self._tasks or not self.due(ref, self._seen.get(instrument_id)):
            return False
        task = asyncio.get_running_loop().create_task(self.refresh(ref))
        self._tasks[instrument_id] = task
        task.add_done_callback(lambda done: self._finished(instrument_id, done))
        return True

    def pending(self, instrument_id: int) -> bool:
        """Whether a fetch ``refresh_soon`` started for the instrument is still under way."""
        return instrument_id in self._tasks

    async def settle(self) -> None:
        """Wait for the fetches ``refresh_soon`` started to finish."""
        while self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def purge_expired(self) -> int:
        """Delete the stored rows that may not be kept any longer. Returns how many.

        These are the rows of the ``cache_24h`` providers that were fetched more than
        24 hours ago.
        """
        if not self._short_lived_ids():
            return 0
        return await asyncio.to_thread(self._delete_fetched_before, self._cutoff(self._clock.now()))

    # --- the background ------------------------------------------------------------------

    def _finished(self, instrument_id: int, task: asyncio.Task[Fundamentals | None]) -> None:
        if self._tasks.get(instrument_id) is task:
            del self._tasks[instrument_id]
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            # Only the class: an error's text may repeat what a provider or the database said.
            logger.warning(
                "Fetching the market value and price to earnings of instrument %d went wrong (%s)",
                instrument_id,
                type(error).__name__,
            )

    # --- what may be kept ----------------------------------------------------------------

    def _short_lived(self, provider_id: str) -> bool:
        try:
            return self._registry.get(provider_id).storage == "cache_24h"
        except UnknownProvider:
            return False

    def _short_lived_ids(self) -> list[str]:
        return [spec.id for spec in self._registry.all() if spec.storage == "cache_24h"]

    def _expired(self, provider_id: str, fetched_at: datetime) -> bool:
        return self._short_lived(provider_id) and fetched_at < self._cutoff(self._clock.now())

    @staticmethod
    def _cutoff(now: datetime) -> datetime:
        return now - SHORT_STORAGE

    def _expired_rows(self, cutoff: datetime) -> Delete:
        """The delete of every short-lived provider's rows fetched before ``cutoff``."""
        return delete(FundamentalsRow).where(
            FundamentalsRow.provider.in_(self._short_lived_ids()),
            FundamentalsRow.fetched_at < cutoff,
        )

    # --- the table (on a worker thread) --------------------------------------------------

    def _store(self, instrument_id: int, answer: Fundamentals, fetched_at: datetime) -> None:
        """Write ``answer`` over the instrument's row, and delete the rows that may not
        be kept any longer as of ``fetched_at``. One transaction."""
        values = {
            "market_cap": answer.market_cap,
            "market_cap_currency": answer.market_cap_currency,
            "trailing_pe": answer.trailing_pe,
            "as_of": answer.as_of,
            "provider": answer.source,
            "fetched_at": fetched_at,
        }
        statement = insert(FundamentalsRow).values(instrument_id=instrument_id, **values)
        statement = statement.on_conflict_do_update(
            index_elements=[FundamentalsRow.instrument_id],
            set_={name: statement.excluded[name] for name in values},
        )
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            session.execute(statement)
            # Here and not only in the purge: that runs in the server's scheduler alone.
            if self._short_lived_ids():
                session.execute(self._expired_rows(self._cutoff(fetched_at)))
            session.commit()

    def _delete_fetched_before(self, cutoff: datetime) -> int:
        with self._session_factory() as session:
            session.execute(text("BEGIN IMMEDIATE"))
            deleted = session.scalars(
                self._expired_rows(cutoff).returning(FundamentalsRow.instrument_id)
            ).all()
            session.commit()
            return len(deleted)
