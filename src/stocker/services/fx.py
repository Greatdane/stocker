"""Exchange rates: the current one for a pair, and the one for a past day.

Every rate carries the date its source says it is from (``FxRate.rate_date``), which is
not always the day asked for: a weekend or a holiday is answered with an earlier day's
rate, and a current rate from a daily source, or one read back from the database while
the sources are down, is from the day it was published. Such a rate is given under its
own date and marked ``live=False``. A rate is never given under a date it is not from.

A pair is asked for as given. There is no inversion and no triangulation: when no
provider has a rate from ``base`` to ``quote``, the answer is "no rate", never one
worked out from the opposite pair or from two other pairs. This is a decision of the
design, not an omission: a rate that is worked out agrees with no source, and the cost
of a trade in another currency must be traceable to the rate a named source published.

A rate for a past day, once stored, is permanent: it is what the cost of a trade in
another currency was worked out from, so nothing a provider says later changes it. That
is why a rate is stored only for a day that is over everywhere and has had time to be
published in full (``Settings.fx_final_after_days``); a rate for a later day is given,
with its date, and asked for again the next time it is wanted.

A provider that cannot be asked is not a provider with no rate: a failed call stores
nothing.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.config import Settings
from stocker.db.models import FxRateRow
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.minor_units import major_currency_or_none
from stocker.domain.types import FxRate
from stocker.providers.router import ProviderRouter

# How far ahead of UTC the clocks of the world run at most (UTC+14). A day is in the
# future only when it has begun nowhere: a trade made this morning in Auckland is
# dated a day ahead of the UTC date.
_FURTHEST_AHEAD_OF_UTC = timedelta(hours=14)

# The ``source`` of the rate from a currency to itself. No provider has this id: it
# has no name to show.
IDENTITY = "identity"


class FutureDay(ValueError):
    """A day asked for that has not begun anywhere in the world: it has no rate yet.

    Its own class so that those who read it as "no rate" catch it alone, and no other
    ``ValueError``, which would be a fault.
    """


@dataclass(frozen=True)
class _Remembered:
    rate: FxRate
    # When the service got it, by its own clock.
    at: datetime


class FxService:
    """Current and past exchange rates, fetched through the router and kept in ``fx_rates``.

    A pair is asked for as given: no inversion, no triangulation (see the module's
    docstring before adding either).
    """

    def __init__(
        self,
        router: ProviderRouter,
        session_factory: sessionmaker[Session],
        settings: Settings,
        clock: Clock,
    ) -> None:
        self._router = router
        self._session_factory = session_factory
        self._clock = clock
        self._fresh_for = timedelta(seconds=settings.fx_live_cache_seconds)
        self._max_age = timedelta(days=settings.fx_max_rate_age_days)
        self._final_after = timedelta(days=settings.fx_final_after_days)
        # The current rate of each pair, as last fetched.
        self._live: dict[tuple[str, str], _Remembered] = {}
        # Rates for days that are not final yet, and so are not stored.
        self._not_final: dict[tuple[str, str, date], _Remembered] = {}
        # One request at a time for a base currency (current rates) and for a pair
        # (past rates): a second one waits, and then finds what the first fetched.
        self._live_locks: dict[str, asyncio.Lock] = {}
        self._day_locks: dict[tuple[str, str], asyncio.Lock] = {}

    async def live(self, base: str, quote: str) -> FxRate:
        """The current rate from ``base`` to ``quote``.

        ``live`` is False, and ``rate_date`` says which day the rate is from, when a
        daily source stood in or the rate was read back from the database (see
        ``live_many``).

        Raises ``SymbolNotSupported``, with nothing asked, if either is not a currency
        in its major unit. With no provider's rate and none recent enough stored, raises:

        * ``SymbolNotSupported`` if every provider answered and none carries the pair;
        * ``RateLimited`` if the first provider that could not answer refused the
          request, or is being left alone after a refusal;
        * ``ProviderUnavailable`` if a provider could not be reached, or none is in use.

        One provider that could not answer is enough for the last two: it may be the
        one that carries the pair.
        """
        failures: list[ProviderError] = []
        rates = await self._live_many(base, [quote], failures)
        rate = rates.get(quote)
        if rate is not None:
            return rate
        _refuse_unless_currencies(base, quote)
        if not failures:
            raise SymbolNotSupported(f"no provider carries a rate from {base} to {quote}")
        if isinstance(failures[0], RateLimited):
            raise failures[0]
        raise ProviderUnavailable(f"no exchange rate from {base} to {quote} is to be had")

    async def live_many(self, base: str, quotes: list[str]) -> dict[str, FxRate]:
        """The current rate from ``base`` to each of ``quotes`` that is to be had, by quote.

        For each quote, the first of these that there is:

        * one, if the quote is ``base`` itself (source ``identity``, nothing asked);
        * the rate fetched less than ``Settings.fx_live_cache_seconds`` ago;
        * the rate the first provider in the chain has for it, asked in one call for
          all the quotes that need asking. It is stored as the pair's one ``live`` row;
        * the newest stored rate of the pair, whichever kind, with ``live=False``.

        A rate dated more than ``Settings.fx_max_rate_age_days`` before today is not
        used, whether a provider gave it or the database. A quote with no rate, or that
        is not a currency in its major unit, is left out. Never raises a ``ProviderError``.
        """
        return await self._live_many(base, quotes, [])

    async def _live_many(
        self, base: str, quotes: list[str], failures: list[ProviderError]
    ) -> dict[str, FxRate]:
        """``live_many``, adding to ``failures`` as ``ProviderRouter.fx_live`` does."""
        now = self._clock.now()
        today = _day(now)
        found: dict[str, FxRate] = {}
        wanted: list[str] = []
        for quote in dict.fromkeys(quotes):
            if quote == base:
                found[quote] = _identity(base, today, now)
            elif major_currency_or_none(base) and major_currency_or_none(quote):
                wanted.append(quote)
        if not wanted:
            return found

        earliest = today - self._max_age
        async with self._live_locks.setdefault(base, asyncio.Lock()):
            now = self._clock.now()
            to_fetch: list[str] = []
            for quote in wanted:
                kept = self._live.get((base, quote))
                if kept is not None and now - kept.at < self._fresh_for:
                    found[quote] = kept.rate
                else:
                    to_fetch.append(quote)
            if not to_fetch:
                return found

            fetched = await self._router.fx_live(
                base,
                to_fetch,
                accept=lambda rate: rate.rate_date >= earliest,
                failures=failures,
            )
            if fetched:
                fetched_at = self._clock.now()
                for quote, rate in fetched.items():
                    self._live[base, quote] = _Remembered(rate, fetched_at)
                await asyncio.to_thread(self._store_live, list(fetched.values()))
                found.update(fetched)
            missing = [quote for quote in to_fetch if quote not in fetched]
            if missing:
                # Not remembered: the providers are asked again at the next look.
                found.update(
                    await asyncio.to_thread(self._newest_stored, base, missing, earliest, today)
                )
        return found

    async def historical(self, base: str, quote: str, on: date) -> FxRate:
        """The rate from ``base`` to ``quote`` for the day ``on``, with ``live=False``.

        ``rate_date`` is the day the rate is really from: ``on``, or up to
        ``Settings.fx_max_rate_age_days`` before it when no rate was published on
        ``on``. A provider's rate dated after ``on`` or longer before it is not used,
        and the next provider is asked.

        A stored rate for ``on`` is the answer for good, with nothing asked. A fetched
        one is stored once ``on`` is at least ``Settings.fx_final_after_days`` days
        past (in UTC). Before that the rate is provisional: its source may still
        change it, so it is given but not stored, and not fetched again for
        ``Settings.fx_live_cache_seconds``. That holds too for a day that has begun
        somewhere in the world but not yet in UTC, which gets the latest earlier rate
        under that rate's own date.

        The same currency twice is one (source ``identity``, ``live=True``), with
        nothing asked or stored.

        Raises ``FutureDay`` (a ``ValueError``) if ``on`` is in the future everywhere,
        that is after the date it now is fourteen hours ahead of UTC, and
        ``SymbolNotSupported``, with nothing asked, if either is not a currency in its
        major unit. Otherwise raises as ``ProviderRouter.fx_historical`` does:
        ``SymbolNotSupported`` when no provider has a usable rate for the pair and
        day, ``ProviderUnavailable`` or another ``ProviderError`` when they could not
        be asked. Nothing is stored or remembered then.
        """
        now = self._clock.now()
        if on > _day(now + _FURTHEST_AHEAD_OF_UTC):
            raise FutureDay(f"{on.isoformat()} is in the future: it has no exchange rate yet")
        if base == quote:
            return _identity(base, on, now)
        _refuse_unless_currencies(base, quote)

        async with self._day_locks.setdefault((base, quote), asyncio.Lock()):
            stored = await asyncio.to_thread(self._stored_daily, base, quote, on)
            if stored is not None:
                return stored
            now = self._clock.now()
            kept = self._not_final.get((base, quote, on))
            if kept is not None and now - kept.at < self._fresh_for:
                return kept.rate

            earliest = on - self._max_age
            rate = await self._router.fx_historical(
                base, quote, on, accept=lambda rate: earliest <= rate.rate_date <= on
            )
            if rate.live:
                rate = rate.model_copy(update={"live": False})
            if self.is_final(on):
                self._not_final.pop((base, quote, on), None)
                return await asyncio.to_thread(self._store_daily, rate, on)
            self._remember_not_final((base, quote, on), rate)
            return rate

    def is_final(self, on: date) -> bool:
        """Whether the rates for the day ``on`` are settled: it is at least
        ``Settings.fx_final_after_days`` days past, in UTC. Until then a rate
        ``historical`` gives for it is provisional, and its source may still change it."""
        return on <= _day(self._clock.now()) - self._final_after

    def _remember_not_final(self, key: tuple[str, str, date], rate: FxRate) -> None:
        now = self._clock.now()
        # Days that have since become final, or were asked about long ago, are dropped.
        for old in [k for k, kept in self._not_final.items() if now - kept.at >= self._fresh_for]:
            del self._not_final[old]
        self._not_final[key] = _Remembered(rate, now)

    # --- the table (on a worker thread) -----------------------------------------------------

    def _store_live(self, rates: list[FxRate]) -> None:
        """Make each rate the one ``live`` row of its pair. One transaction."""
        with self._session_factory.begin() as session:
            for rate in rates:
                session.execute(
                    delete(FxRateRow).where(
                        FxRateRow.base == rate.base,
                        FxRateRow.quote == rate.quote,
                        FxRateRow.kind == "live",
                    )
                )
                session.add(_row(rate, "live", rate.rate_date))

    def _newest_stored(
        self, base: str, quotes: list[str], earliest: date, today: date
    ) -> dict[str, FxRate]:
        """For each of ``quotes`` that has one, the stored rate with the latest
        ``rate_date`` from ``earliest`` to ``today``, as a rate that is not live."""
        with self._session_factory() as session:
            found = session.scalars(
                select(FxRateRow)
                .where(
                    FxRateRow.base == base,
                    FxRateRow.quote.in_(quotes),
                    FxRateRow.rate_date >= earliest,
                    FxRateRow.rate_date <= today,
                )
                .order_by(FxRateRow.rate_date, FxRateRow.fetched_at, FxRateRow.id)
            )
            # A later row replaces an earlier one of its pair.
            return {row.quote: _from_row(row) for row in found}

    def _stored_daily(self, base: str, quote: str, on: date) -> FxRate | None:
        with self._session_factory() as session:
            row = _daily_row(session, base, quote, on)
            return None if row is None else _from_row(row)

    def _store_daily(self, rate: FxRate, on: date) -> FxRate:
        """Store ``rate`` as the pair's rate for ``on``, unless one is stored already.

        Returns the stored one, which is the rate for that day from now on.
        """
        with self._session_factory.begin() as session:
            row = _daily_row(session, rate.base, rate.quote, on)
            if row is None:
                row = _row(rate, "daily", on)
                session.add(row)
            return _from_row(row)


def _day(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _identity(currency: str, on: date, now: datetime) -> FxRate:
    return FxRate(
        base=currency,
        quote=currency,
        rate=Decimal(1),
        rate_date=on,
        live=True,
        source=IDENTITY,
        fetched_at=now,
    )


def _refuse_unless_currencies(*codes: str) -> None:
    for code in codes:
        if major_currency_or_none(code) is None:
            raise SymbolNotSupported(f"{code!r} is not a currency in its major unit")


def _row(rate: FxRate, kind: str, on: date) -> FxRateRow:
    return FxRateRow(
        base=rate.base,
        quote=rate.quote,
        kind=kind,
        on_date=on,
        rate_date=rate.rate_date,
        rate=rate.rate,
        provider=rate.source,
        fetched_at=rate.fetched_at,
    )


def _daily_row(session: Session, base: str, quote: str, on: date) -> FxRateRow | None:
    return session.scalars(
        select(FxRateRow).where(
            FxRateRow.base == base,
            FxRateRow.quote == quote,
            FxRateRow.kind == "daily",
            FxRateRow.on_date == on,
        )
    ).one_or_none()


def _from_row(row: FxRateRow) -> FxRate:
    """A stored rate. It is never live, whatever it was when it was fetched."""
    return FxRate(
        base=row.base,
        quote=row.quote,
        rate=row.rate,
        rate_date=row.rate_date,
        live=False,
        source=row.provider,
        fetched_at=row.fetched_at,
    )
