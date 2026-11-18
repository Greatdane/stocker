"""Current prices: asked of the providers only when what is remembered is too old.

Every quote that is fetched is remembered here, in memory, and written to the
``quotes_cache`` table. A quote younger than its provider's cache age is answered
from memory without a request.

A provider whose terms allow its data to be kept for a day at most (``storage`` is
``cache_24h`` on its spec) is held to that here: its quotes are never handed out,
and do not stay in the table, once they were fetched more than 24 hours ago. Every
write to the table deletes the rows whose time is up, so whatever writes it (the
server, with or without its scheduler, or one run of the command line) also clears it;
``purge_expired`` does the same for a table nobody is writing to.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Delete, delete
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import QuoteCache
from stocker.domain.types import Quote, QuoteBatch
from stocker.providers.registry import Credit, ProviderSpec, Registry, UnknownProvider
from stocker.providers.router import InstrumentRef, ProviderRouter

logger = logging.getLogger(__name__)

# How long the quotes of a ``cache_24h`` provider may be kept. Fixed by the terms such a
# provider's data comes with, so it is not a setting.
SHORT_STORAGE = timedelta(hours=24)


@dataclass(frozen=True)
class _Remembered:
    quote: Quote
    fetched_at: datetime


class QuoteService:
    """Quotes through the router, with a memory of the latest one for each instrument.

    Only a stored instrument is remembered: a ref whose id is zero or negative stands
    for one that is not saved, and its quote is fetched every time and written nowhere.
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
        self._memory: dict[int, _Remembered] = {}

    async def get(
        self, refs: list[InstrumentRef], *, max_age: timedelta | None = None
    ) -> QuoteBatch:
        """A quote for each ref: the remembered one if it is fresh, else a fetched one.

        A remembered quote is fresh when it was fetched less than ``max_age`` ago.
        ``max_age=None`` means the cache age of the provider the quote came from: its
        spec's, else ``Settings.quote_cache_seconds``. The refs without a fresh quote
        go to the router in one call.

        Never raises a ``ProviderError``: each ref ends in exactly one of ``quotes``
        and ``failures``. Raises ``ValueError`` if two refs with one id are not the
        same instrument.
        """
        now = self._clock.now()
        quotes: dict[int, Quote] = {}
        to_fetch: list[InstrumentRef] = []
        for ref in refs:
            fresh = self._fresh(ref.instrument_id, now, max_age)
            if fresh is None:
                to_fetch.append(ref)
            else:
                quotes[ref.instrument_id] = fresh
        if not to_fetch:
            return QuoteBatch(quotes=quotes, failures={})

        fetched = await self._router.quotes(to_fetch)
        fetched_at = self._clock.now()
        to_keep = {
            instrument_id: quote
            for instrument_id, quote in fetched.quotes.items()
            if instrument_id > 0
        }
        for instrument_id, quote in to_keep.items():
            self._memory[instrument_id] = _Remembered(quote, fetched_at)
        if to_keep:
            await asyncio.to_thread(self._store, to_keep, fetched_at)
        return QuoteBatch(quotes={**quotes, **fetched.quotes}, failures=fetched.failures)

    def remembered(self, instrument_id: int) -> Quote | None:
        """The latest quote fetched for the instrument, however old, if it may still be kept."""
        kept = self._kept(instrument_id, self._clock.now())
        return None if kept is None else kept.quote

    def source_name(self, provider_id: str) -> str:
        """The name to show for the provider a quote came from."""
        spec = self._spec(provider_id)
        return provider_id if spec is None else spec.display_name

    def price_credit(self, provider_id: str) -> Credit | None:
        """The credit to show beside a price from the provider, or None if it asks for none.

        Never raises: a provider nobody registered asks for nothing.
        """
        spec = self._spec(provider_id)
        credit = None if spec is None else spec.credit
        return credit if credit is not None and credit.where == "beside_prices" else None

    def providers_for(self, ref: InstrumentRef) -> tuple[str, ...]:
        """The providers that can be asked for the ref's quote, in the order they are asked.

        Empty when no provider in use has a symbol for the instrument.
        """
        usable = self._router.usable("quote", mic=ref.mic, kind=ref.kind)
        return tuple(provider_id for provider_id in usable if ref.symbols.get(provider_id))

    async def purge_expired(self) -> int:
        """Delete the stored quotes that may not be kept any longer. Returns how many.

        These are the quotes of the ``cache_24h`` providers that were fetched more
        than 24 hours ago.
        """
        cutoff = self._clock.now() - SHORT_STORAGE
        for instrument_id, kept in list(self._memory.items()):
            if self._short_lived(kept.quote.source) and kept.fetched_at < cutoff:
                del self._memory[instrument_id]
        if not self._short_lived_ids():
            return 0
        return await asyncio.to_thread(self._delete_fetched_before, cutoff)

    # --- memory ----------------------------------------------------------------------

    def _kept(self, instrument_id: int, now: datetime) -> _Remembered | None:
        """What is remembered for the instrument, forgetting it first if its time is up."""
        kept = self._memory.get(instrument_id)
        if kept is None:
            return None
        if self._short_lived(kept.quote.source) and now - kept.fetched_at > SHORT_STORAGE:
            del self._memory[instrument_id]
            return None
        return kept

    def _fresh(self, instrument_id: int, now: datetime, max_age: timedelta | None) -> Quote | None:
        kept = self._kept(instrument_id, now)
        if kept is None:
            return None
        if max_age is None:
            max_age = self._cache_age(kept.quote.source)
        age = now - kept.fetched_at
        # A negative age means the clock was set back: how old the quote is, is unknown.
        return kept.quote if timedelta(0) <= age < max_age else None

    def _cache_age(self, provider_id: str) -> timedelta:
        spec = self._spec(provider_id)
        seconds = None if spec is None else spec.quote_cache_seconds
        if seconds is None:
            seconds = self._settings.quote_cache_seconds
        return timedelta(seconds=seconds)

    def _short_lived(self, provider_id: str) -> bool:
        spec = self._spec(provider_id)
        return spec is not None and spec.storage == "cache_24h"

    def _short_lived_ids(self) -> list[str]:
        return [spec.id for spec in self._registry.all() if spec.storage == "cache_24h"]

    def _spec(self, provider_id: str) -> ProviderSpec | None:
        try:
            return self._registry.get(provider_id)
        except UnknownProvider:
            return None

    # --- the table (on a worker thread) ----------------------------------------------

    def _store(self, quotes: dict[int, Quote], fetched_at: datetime) -> None:
        """Write ``quotes`` over what the table holds for their instruments, and delete
        the rows that may not be kept any longer as of ``fetched_at``.

        One transaction. A failure is logged and goes no further: the quotes were
        fetched and are remembered, whether or not the table has them.
        """
        rows = [
            {
                "instrument_id": instrument_id,
                "price": quote.price,
                "currency": quote.currency,
                "prev_close": quote.prev_close,
                "as_of": quote.as_of,
                "market_state": quote.market_state,
                "extended_price": quote.extended_price,
                "extended_as_of": quote.extended_as_of,
                "extended_session": quote.extended_session,
                "provider": quote.source,
                "fetched_at": fetched_at,
            }
            for instrument_id, quote in quotes.items()
        ]
        statement = insert(QuoteCache).values(rows)
        statement = statement.on_conflict_do_update(
            index_elements=[QuoteCache.instrument_id],
            set_={name: statement.excluded[name] for name in rows[0] if name != "instrument_id"},
        )
        try:
            with self._session_factory.begin() as session:
                session.execute(statement)
                # Here and not only in the hourly purge: that runs in the server alone,
                # and the command line writes this table too.
                if self._short_lived_ids():
                    session.execute(self._expired(fetched_at - SHORT_STORAGE))
        except Exception as error:
            # Only the class: a database error's text repeats the statement it could not run.
            logger.warning(
                "%d fetched quotes could not be saved (%s)", len(rows), type(error).__name__
            )

    def _expired(self, cutoff: datetime) -> Delete:
        """The delete of every short-lived provider's rows fetched before ``cutoff``."""
        return delete(QuoteCache).where(
            QuoteCache.provider.in_(self._short_lived_ids()), QuoteCache.fetched_at < cutoff
        )

    def _delete_fetched_before(self, cutoff: datetime) -> int:
        with self._session_factory.begin() as session:
            deleted = session.scalars(self._expired(cutoff).returning(QuoteCache.instrument_id))
            return len(deleted.all())
