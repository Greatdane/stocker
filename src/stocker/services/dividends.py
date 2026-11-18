"""Dividends: what each portfolio received, or is taken to have received, from each one.

A provider says what a share paid, per share, on each ex-date. For every such dividend
and every portfolio that held the share when the ex-date began, ``refresh`` keeps one
entry: an estimate, the amount per share times the shares held, counted as they were
counted that day. The estimate follows the trades and the stored dividend for as long
as it is an estimate. Once the user has confirmed it, corrected it or said to ignore
it, and for every entry typed by hand, a refresh changes nothing: what the user said
stands.

Providers disagree about units: pence for pounds, a whole year's payments for one. So
each dividend is put beside the share's close of its ex-date, both per share as shares
were counted that day and in the listing's currency. An amount that is not believable
for the price is flagged. A flagged estimate is listed and left out of every total
until the user has looked at it. One that cannot be checked (no close, no rate, a split
the stored prices know nothing of) is counted.

What was received is shown in a display currency as a cost is: as it was received when
that is the display currency, and otherwise at the exchange rate of the day it was
paid, or of the ex-date when no pay date was given, and said to be estimated. An entry
whose rate cannot be had is left out and named, never counted as nothing.

Nothing here is part of what a holding is worth.
"""

import asyncio
from bisect import bisect_right
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.clock import Clock
from stocker.db.models import CorporateAction, DividendEntry, Instrument, Portfolio
from stocker.domain.dividend_maths import (
    UnitCheck,
    close_as_traded,
    dividend_in,
    shares_on,
    unit_check,
)
from stocker.domain.errors import ProviderError
from stocker.domain.exact import MAX_PLACES, exact, maths, places
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.gains import Amount, NoRate
from stocker.domain.lots import Trade
from stocker.domain.minor_units import major_currency_or_none
from stocker.domain.types import Bar, Dividend, Split
from stocker.i18n import _
from stocker.providers.router import InstrumentRef
from stocker.services.corporate_actions import CorporateActionsService, applying_splits
from stocker.services.fx import FutureDay, FxService
from stocker.services.history import HistoryService, NotStorable
from stocker.services.ratebook import RateBook
from stocker.services.trades import HOLDABLE, MAX_WHOLE_DIGITS, as_trade, trades_of

# How far before the ex-date a close is looked for.
CLOSE_REACH = timedelta(days=7)

# Why an entry is not in a total:
# - "suspect": its amount is not believable for the share price, and nobody has looked;
# - "no_rate": no source had the exchange rate it needs, when asked;
# - "rate_later": that rate could not be asked for just now.
LeftOut = Literal["suspect", "no_rate", "rate_later"]

_FLAGGED: frozenset[str] = frozenset({"too_small", "too_large"})
# How far ahead of UTC the clocks of the world run at most: the rule the trades go by.
_FURTHEST_AHEAD_OF_UTC = timedelta(hours=14)


@dataclass(frozen=True)
class RefreshResult:
    """What one refresh did to the entries of an instrument."""

    created: int
    # Entries of which a value changed.
    updated: int
    removed: int
    # Entries whose unit check is too_small or too_large after this refresh.
    flagged: int


@dataclass(frozen=True)
class DividendTotal:
    """The dividends received, in one currency."""

    display: str
    # Confirmed and estimated entries that could be counted.
    amount: Decimal
    # Some of it was converted at a historical rate.
    estimated: bool
    provisional: bool
    # Entries counted that the user has not confirmed.
    unconfirmed: int
    # (entry id, why), in the order the entries are listed.
    left_out: tuple[tuple[int, LeftOut], ...]


@dataclass(frozen=True)
class Received:
    """The dividends received: in all, and for each instrument in each portfolio."""

    total: DividendTotal
    # (portfolio id, instrument id) → what was counted for it. One with nothing counted
    # is not here.
    by_holding: Mapping[tuple[int, int], Amount]


class DividendError(ValueError):
    """A change to a dividend entry that is refused.

    ``field`` names what is at fault (``id`` when the entry itself is), and ``message``
    is a sentence for the user.
    """

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class _Check:
    """What the check of one dividend's unit came to."""

    result: UnitCheck | None
    # False: the price or the rate could not be asked for just now, so nothing new is known.
    asked: bool = True


_NOTHING_TO_SAY = _Check(None)
_NOT_ASKED = _Check(None, asked=False)

# What tells one stored dividend from another, and from itself restated.
_Key = tuple[date, Decimal, str]


def _key(dividend: Dividend) -> _Key:
    return dividend.ex_date, dividend.amount, dividend.currency


@dataclass(frozen=True)
class _StoredSplit:
    ex_date: date
    # Whether the provider's prices can be taken to be adjusted for it, by its ratio:
    # only a split stored as its provider reported it. One typed, corrected, ignored
    # or restored is the user's, and the prices may be adjusted otherwise or not at all.
    in_the_prices: bool


@dataclass(frozen=True)
class _ToCheck:
    """What the checks of an instrument's dividends are made from."""

    # The dividends that have, or are about to have, an estimate.
    dividends: tuple[Dividend, ...]
    quote_currency: str
    # The splits that apply.
    splits: tuple[Split, ...]
    # Every stored split, applying or not.
    stored_splits: tuple[_StoredSplit, ...]


@dataclass(frozen=True)
class _Row:
    """What a total needs of one entry."""

    id: int
    portfolio_id: int
    instrument_id: int
    confirmed: bool
    suspect: bool
    total: Decimal
    currency: str
    # The day whose rate it is converted at.
    on: date


@contextmanager
def _writing(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """A session that holds the write lock from the start, and commits at the end.

    So the trades that were read are still the trades when the entries are written.
    """
    with session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        yield session
        session.commit()


class DividendService:
    """Keeps the estimated entries in line with the trades, and adds up what was received."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        actions: CorporateActionsService,
        history: HistoryService,
        fx: FxService,
        clock: Clock,
        *,
        exchanges: ExchangeTable | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._actions = actions
        self._history = history
        self._fx = fx
        self._clock = clock
        # Where each exchange's day begins. Without it every day begins in UTC.
        self._exchanges = exchanges
        self._locks: dict[int, asyncio.Lock] = {}

    async def refresh(self, ref: InstrumentRef, portfolio_id: int | None = None) -> RefreshResult:
        """Bring the entries of ``ref`` into line with its stored dividends and the trades.

        In the portfolio named, or in every portfolio that has a trade in the
        instrument or an entry for it. A dividend whose ex-date has not begun at the
        instrument's exchange (in UTC when it has none) is not one yet: the shares may
        still be sold, so it has no estimate until the day comes, and one it was given
        is deleted. For each other stored dividend that applies, a
        portfolio that held shares when the ex-date began gets an estimated entry, and
        an entry that is still an estimate is worked out again, or deleted when no
        shares were held after all or the dividend is no longer stored. An entry the
        user confirmed or ignored, or typed by hand, is never changed or deleted.

        Each dividend with an estimate has its unit checked, once however many
        portfolios hold it, and the answer is kept on its estimates. The check never
        stops an entry being made. When the price or the rate it needs cannot be asked
        for just now, an estimate whose amount has not changed keeps what the check
        said of it before.

        Asks a provider only for the price history and the exchange rates the checks
        need, and never raises for either. Raises ``ValueError`` for an instrument that
        is not stored.
        """
        if ref.instrument_id <= 0:
            raise ValueError(
                "dividend entries are kept for stored instruments only: this one is not stored"
            )
        async with self._locks.setdefault(ref.instrument_id, asyncio.Lock()):
            to_check = await asyncio.to_thread(self._to_check, ref.instrument_id, portfolio_id)
            checks = await self._checks(ref, to_check)
            return await asyncio.to_thread(self._write, ref.instrument_id, portfolio_id, checks)

    async def received(
        self, display: str, portfolio_id: int | None = None, instrument_id: int | None = None
    ) -> DividendTotal:
        """What was received in ``display``: of everything, or of one portfolio or instrument.

        See ``breakdown``.
        """
        return (await self.breakdown(display, portfolio_id, instrument_id)).total

    async def breakdown(
        self, display: str, portfolio_id: int | None = None, instrument_id: int | None = None
    ) -> Received:
        """What was received in ``display``, in all and for each instrument in each portfolio.

        Every entry that is not ignored counts, an estimate included, but an estimate
        whose amount is flagged: that one is left out as "suspect". Each is converted
        at the rate of the day it was paid, or of its ex-date when it has no pay date,
        unless it was received in ``display``. One whose rate cannot be had is left out
        with why. Each rate is asked for once, and nothing is written.

        Raises ``ValueError`` unless ``display`` is a currency in its major unit.
        """
        if major_currency_or_none(display) is None:
            raise ValueError(f"{display!r} is not a currency figures can be shown in")
        rows = await asyncio.to_thread(self._rows, portfolio_id, instrument_id)
        book = RateBook(self._fx)
        await book.load(
            sorted(
                {
                    (row.currency, display, row.on)
                    for row in rows
                    if not row.suspect and row.currency != display and not row.total.is_zero()
                }
            )
        )
        left_out: list[tuple[int, LeftOut]] = []
        by_holding: dict[tuple[int, int], Amount] = {}
        unconfirmed = 0
        with maths():
            for row in rows:
                if row.suspect:
                    left_out.append((row.id, "suspect"))
                    continue
                try:
                    amount = dividend_in(row.total, row.currency, row.on, display, book)
                except NoRate as error:
                    why = book.why_missing(error.base, error.quote, error.on)
                    left_out.append((row.id, "no_rate" if why == "none" else "rate_later"))
                    continue
                if not row.confirmed:
                    unconfirmed += 1
                pair = (row.portfolio_id, row.instrument_id)
                by_holding[pair] = _sum(by_holding.get(pair, Amount(Decimal(0), display)), amount)
            whole = Amount(Decimal(0), display)
            for amount in by_holding.values():
                whole = _sum(whole, amount)
        return Received(
            total=DividendTotal(
                display=display,
                amount=whole.value,
                estimated=whole.estimated,
                provisional=whole.provisional,
                unconfirmed=unconfirmed,
                left_out=tuple(left_out),
            ),
            by_holding=by_holding,
        )

    # --- the check of the unit --------------------------------------------------------------

    async def _checks(self, ref: InstrumentRef, to_check: _ToCheck) -> dict[_Key, _Check]:
        """What the check says of each dividend of ``to_check``. Never raises for a provider."""
        if not to_check.dividends:
            return {}
        days = [dividend.ex_date for dividend in to_check.dividends]
        try:
            bars = await self._history.get(
                ref, "1d", _midnight(min(days) - CLOSE_REACH), _midnight(max(days))
            )
        except ProviderError:
            return dict.fromkeys(map(_key, to_check.dividends), _NOT_ASKED)
        except (NotStorable, ValueError):
            # Its prices may not be kept, so there are none to read.
            return dict.fromkeys(map(_key, to_check.dividends), _NOTHING_TO_SAY)
        through = await asyncio.to_thread(self._history.adjusted_through, ref.instrument_id, "1d")
        bar_days = [bar.ts.astimezone(UTC).date() for bar in bars]
        checks: dict[_Key, _Check] = {}
        for dividend in to_check.dividends:
            # The last bar on or before the ex-date.
            at = bisect_right(bar_days, dividend.ex_date) - 1
            if at < 0 or through is None or bar_days[at] < dividend.ex_date - CLOSE_REACH:
                checks[_key(dividend)] = _NOTHING_TO_SAY
                continue
            checks[_key(dividend)] = await self._check(
                dividend, bars[at], bar_days[at], through, to_check
            )
        return checks

    async def _check(
        self, dividend: Dividend, bar: Bar, bar_day: date, through: date, to_check: _ToCheck
    ) -> _Check:
        """The dividend beside the close of ``bar``, both per share as counted on the ex-date."""
        if any(
            bar_day < split.ex_date <= through and not split.in_the_prices
            for split in to_check.stored_splits
        ):
            # The stored prices are adjusted for what their provider knows, and not for
            # this: nothing says what basis the close is on.
            return _NOTHING_TO_SAY
        close = close_as_traded(bar.close, to_check.splits, dividend.ex_date, through)
        per_share = dividend.amount
        if dividend.currency != to_check.quote_currency:
            try:
                rate = await self._fx.historical(
                    dividend.currency, to_check.quote_currency, dividend.ex_date
                )
            except ProviderError:
                return _NOT_ASKED
            except FutureDay:
                # The ex-date has not begun anywhere: it has no rate yet.
                return _NOTHING_TO_SAY
            with maths():
                per_share = exact(per_share * rate.rate)
        return _Check(unit_check(per_share, close))

    # --- the tables (on a worker thread) ----------------------------------------------------

    def _begun(self, instrument: Instrument) -> list[Dividend]:
        """The stored dividends that apply and whose ex-date has begun at the exchange."""
        exchange = None
        if self._exchanges is not None and instrument.mic is not None:
            exchange = self._exchanges.get(instrument.mic)
        zone = UTC if exchange is None else ZoneInfo(exchange.timezone)
        today = self._clock.now().astimezone(zone).date()
        return [
            dividend
            for dividend in self._actions.dividends(instrument.id)
            if dividend.ex_date <= today
        ]

    def _to_check(self, instrument_id: int, portfolio_id: int | None) -> _ToCheck:
        with self._session_factory() as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                return _ToCheck((), "", (), ())
            dividends = self._begun(instrument)
            splits = applying_splits(session, instrument_id)
            existing = _existing(session, instrument_id, portfolio_id)
            estimated: set[date] = set()
            for scope_id, trades in _scope(session, instrument_id, portfolio_id).items():
                for dividend in dividends:
                    entry = existing.get((scope_id, dividend.ex_date))
                    if entry is not None and not _is_estimate(entry):
                        continue
                    if shares_on(trades, splits, dividend.ex_date) > 0:
                        estimated.add(dividend.ex_date)
            stored_splits = tuple(
                _StoredSplit(
                    ex_date=row.ex_date,
                    in_the_prices=row.status == "applied",
                )
                for row in session.scalars(
                    select(CorporateAction).where(
                        CorporateAction.instrument_id == instrument_id,
                        CorporateAction.type == "split",
                    )
                )
            )
            return _ToCheck(
                dividends=tuple(d for d in dividends if d.ex_date in estimated),
                quote_currency=instrument.quote_currency,
                splits=tuple(splits),
                stored_splits=stored_splits,
            )

    def _write(
        self, instrument_id: int, portfolio_id: int | None, checks: Mapping[_Key, _Check]
    ) -> RefreshResult:
        now = self._clock.now()
        created = updated = removed = flagged = 0
        with _writing(self._session_factory) as session:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                return RefreshResult(0, 0, 0, 0)
            dividends = {dividend.ex_date: dividend for dividend in self._begun(instrument)}
            splits = applying_splits(session, instrument_id)
            existing = _existing(session, instrument_id, portfolio_id)
            for scope_id, trades in _scope(session, instrument_id, portfolio_id).items():
                for dividend in dividends.values():
                    entry = existing.get((scope_id, dividend.ex_date))
                    if entry is not None and not _is_estimate(entry):
                        continue
                    held = shares_on(trades, splits, dividend.ex_date)
                    if not held > 0:
                        if entry is not None:
                            session.delete(entry)
                            removed += 1
                        continue
                    values = _estimate(
                        dividend, held, _said(checks.get(_key(dividend)), entry, dividend)
                    )
                    if entry is None:
                        session.add(
                            DividendEntry(
                                portfolio_id=scope_id,
                                instrument_id=instrument_id,
                                ex_date=dividend.ex_date,
                                pay_date=None,
                                tax_withheld=Decimal(0),
                                source="auto",
                                status="estimated",
                                created_at=now,
                                updated_at=now,
                                **values,
                            )
                        )
                        created += 1
                    elif any(getattr(entry, name) != value for name, value in values.items()):
                        for name, value in values.items():
                            setattr(entry, name, value)
                        entry.updated_at = now
                        updated += 1
                    if values["unit_check"] in _FLAGGED:
                        flagged += 1
            for (_scope_id, ex_date), entry in existing.items():
                if _is_estimate(entry) and ex_date not in dividends:
                    # The dividend it was worked out from is no longer one that applies,
                    # or its ex-date has not begun after all.
                    session.delete(entry)
                    removed += 1
        return RefreshResult(created=created, updated=updated, removed=removed, flagged=flagged)

    def _rows(self, portfolio_id: int | None, instrument_id: int | None) -> list[_Row]:
        with self._session_factory() as session:
            return [
                _Row(
                    id=entry.id,
                    portfolio_id=entry.portfolio_id,
                    instrument_id=entry.instrument_id,
                    confirmed=entry.status == "confirmed",
                    suspect=is_suspect(entry),
                    total=entry.received_total,
                    currency=entry.received_currency,
                    on=entry.pay_date or entry.ex_date,
                )
                for entry in entries(session, portfolio_id, instrument_id)
                if entry.status != "ignored"
            ]


def is_suspect(entry: DividendEntry) -> bool:
    """Whether the entry is left out of every total: a flagged amount nobody has looked at."""
    return entry.status == "estimated" and entry.unit_check in _FLAGGED


def _sum(a: Amount, b: Amount) -> Amount:
    with maths():
        return Amount(
            a.value + b.value,
            a.currency,
            estimated=a.estimated or b.estimated,
            provisional=a.provisional or b.provisional,
        )


def _midnight(day: date) -> datetime:
    """The moment of the daily bar of ``day``."""
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _is_estimate(entry: DividendEntry) -> bool:
    """Whether a refresh may change the entry: nobody has said anything of it."""
    return entry.source == "auto" and entry.status == "estimated"


def _scope(
    session: Session, instrument_id: int, portfolio_id: int | None
) -> dict[int, list[Trade]]:
    """The trades in the instrument of each portfolio a refresh is for, by portfolio.

    The portfolio named, whatever it holds. Without one, every portfolio that has a
    trade in the instrument or an entry for it: an estimate outlives its last trade
    until a refresh finds it.
    """
    trades: dict[int, list[Trade]] = {} if portfolio_id is None else {portfolio_id: []}
    for row in trades_of(session, portfolio_id, instrument_id):
        trades.setdefault(row.portfolio_id, []).append(as_trade(row))
    if portfolio_id is None:
        for held_in in session.scalars(
            select(DividendEntry.portfolio_id)
            .where(DividendEntry.instrument_id == instrument_id)
            .distinct()
        ):
            trades.setdefault(held_in, [])
    return trades


def _existing(
    session: Session, instrument_id: int, portfolio_id: int | None
) -> dict[tuple[int, date], DividendEntry]:
    return {
        (entry.portfolio_id, entry.ex_date): entry
        for entry in entries(session, portfolio_id, instrument_id)
    }


def _said(
    check: _Check | None, entry: DividendEntry | None, dividend: Dividend
) -> UnitCheck | None:
    """What is kept of the check of ``dividend`` on its estimate ``entry``."""
    if check is not None and check.asked:
        return check.result
    # Nothing new is known. What was said of this very amount still holds.
    if (
        entry is not None
        and entry.per_share == dividend.amount
        and entry.currency == dividend.currency
    ):
        return entry.unit_check
    return None


def _estimate(dividend: Dividend, held: Decimal, said: UnitCheck | None) -> dict[str, object]:
    """What an estimate of ``dividend`` on ``held`` shares reads."""
    with maths():
        # No zeros a division left behind are stored: a hundred shares are "100".
        total = _plain(exact(dividend.amount * held))
        return {
            "currency": dividend.currency,
            "per_share": dividend.amount,
            "shares_held": _plain(held),
            "gross_total": total,
            "received_currency": dividend.currency,
            "received_total": total,
            "unit_check": said,
        }


def _plain(value: Decimal) -> Decimal:
    """``value`` without the zeros at its end."""
    with maths():
        return Decimal(0) if value.is_zero() else value.normalize()


# --- what the user says: each takes a session, and the caller commits ---------------------


def entries(
    session: Session, portfolio_id: int | None = None, instrument_id: int | None = None
) -> list[DividendEntry]:
    """The dividend entries, of one portfolio or one instrument or both, oldest ex-date first."""
    query = select(DividendEntry).order_by(
        DividendEntry.ex_date, DividendEntry.portfolio_id, DividendEntry.id
    )
    if portfolio_id is not None:
        query = query.where(DividendEntry.portfolio_id == portfolio_id)
    if instrument_id is not None:
        query = query.where(DividendEntry.instrument_id == instrument_id)
    return list(session.scalars(query))


def confirm(
    session: Session,
    entry_id: int,
    *,
    received_total: Decimal,
    received_currency: str | None = None,
    tax_withheld: Decimal | None = None,
    pay_date: date | None = None,
    now: datetime,
) -> DividendEntry:
    """Say what was really received for the entry, which makes it confirmed.

    The currency it was received in, the tax withheld and the pay date stay as they
    are unless given. A flagged estimate counts from here on: the user has looked.

    Raises ``DividendError``, having changed nothing, for an entry that is not there,
    a total or a tax below zero or written with more than 18 decimal places, a
    currency that is not one in its major unit, and a pay date before the ex-date.
    """
    entry = _stored(session, entry_id)
    _refuse_unless_an_amount("received_total", received_total)
    currency = entry.received_currency
    if received_currency is not None:
        currency = _currency("received_currency", received_currency)
    if tax_withheld is not None:
        _refuse_unless_an_amount("tax_withheld", tax_withheld)
    if pay_date is not None:
        _refuse_if_paid_too_soon(pay_date, entry.ex_date)
    entry.received_total = received_total
    entry.received_currency = currency
    if tax_withheld is not None:
        entry.tax_withheld = tax_withheld
    if pay_date is not None:
        entry.pay_date = pay_date
    entry.status = "confirmed"
    entry.updated_at = now
    session.flush()
    return entry


def ignore(session: Session, entry_id: int, *, now: datetime) -> DividendEntry:
    """Leave the entry out of every total, without deleting it.

    Raises ``DividendError`` for an entry that is not there or is ignored already.
    """
    entry = _stored(session, entry_id)
    if entry.status == "ignored":
        raise DividendError("id", _("Dividend {id} is already ignored.").format(id=entry_id))
    entry.status = "ignored"
    entry.updated_at = now
    session.flush()
    return entry


def restore(session: Session, entry_id: int, *, now: datetime) -> DividendEntry:
    """Make an ignored entry count again.

    One worked out from a provider's dividend is an estimate again, which the next
    refresh works out afresh. One typed by hand is confirmed, as it was. Raises
    ``DividendError`` for an entry that is not there or is not ignored.
    """
    entry = _stored(session, entry_id)
    if entry.status != "ignored":
        raise DividendError(
            "id",
            _("Dividend {id} is not ignored, so there is nothing to restore.").format(id=entry_id),
        )
    entry.status = "estimated" if entry.source == "auto" else "confirmed"
    entry.updated_at = now
    session.flush()
    return entry


def add_manual(
    session: Session,
    *,
    portfolio_id: int,
    instrument_id: int,
    ex_date: date,
    currency: str,
    per_share: Decimal,
    shares_held: Decimal,
    received_total: Decimal,
    received_currency: str | None = None,
    tax_withheld: Decimal = Decimal(0),
    pay_date: date | None = None,
    now: datetime,
) -> DividendEntry:
    """Store a dividend no provider reported, as the user says it was. It is confirmed.

    ``received_currency`` is ``currency`` unless given. ``now`` decides what is the
    future.

    Raises ``DividendError``, having stored nothing: when the portfolio already has an
    entry for the instrument on that ex-date (that one is corrected instead), for a
    portfolio or an instrument that is not there, an instrument that cannot be held,
    an ex-date in the future, a currency that is not one in its major unit, an amount
    below zero or written with more than 18 decimal places, shares that are not more
    than zero, and a pay date before the ex-date.
    """
    if session.get(Portfolio, portfolio_id) is None:
        raise DividendError("portfolio_id", _("That portfolio is no longer there."))
    instrument = session.get(Instrument, instrument_id)
    if instrument is None:
        raise DividendError("instrument_id", _("That instrument is not stored."))
    if instrument.kind not in HOLDABLE:
        raise DividendError(
            "instrument_id",
            _(
                "{ticker} pays no dividend here: an index or a currency pair can be "
                "watched, not held."
            ).format(ticker=instrument.ticker),
        )
    if ex_date > (now.astimezone(UTC) + _FURTHEST_AHEAD_OF_UTC).date():
        raise DividendError(
            "ex_date", _("The ex-date of a dividend you received cannot be in the future.")
        )
    currency = _currency("currency", currency)
    received_in = currency
    if received_currency is not None:
        received_in = _currency("received_currency", received_currency)
    for field, value in (
        ("per_share", per_share),
        ("shares_held", shares_held),
        ("received_total", received_total),
        ("tax_withheld", tax_withheld),
    ):
        _refuse_unless_an_amount(field, value)
    if not shares_held > 0:
        raise DividendError("shares_held", _("The shares held have to be more than zero."))
    if pay_date is not None:
        _refuse_if_paid_too_soon(pay_date, ex_date)
    taken = session.scalar(
        select(DividendEntry).where(
            DividendEntry.portfolio_id == portfolio_id,
            DividendEntry.instrument_id == instrument_id,
            DividendEntry.ex_date == ex_date,
        )
    )
    if taken is not None:
        raise DividendError(
            "ex_date",
            _(
                "There is already a dividend entry for that day, number {id}. Correct "
                "that one with `stocker dividend confirm`."
            ).format(id=taken.id),
        )
    with maths():
        gross = _plain(exact(per_share * shares_held))
    entry = DividendEntry(
        portfolio_id=portfolio_id,
        instrument_id=instrument_id,
        ex_date=ex_date,
        pay_date=pay_date,
        currency=currency,
        per_share=per_share,
        shares_held=shares_held,
        gross_total=gross,
        tax_withheld=tax_withheld,
        received_currency=received_in,
        received_total=received_total,
        source="manual",
        status="confirmed",
        unit_check=None,
        created_at=now,
        updated_at=now,
    )
    session.add(entry)
    session.flush()
    return entry


def delete_manual(session: Session, entry_id: int) -> None:
    """Delete an entry that was typed by hand.

    Raises ``DividendError`` for an entry that is not there, and for one worked out
    from a provider's dividend: deleted, it would only be made again, so it is ignored
    instead.
    """
    entry = _stored(session, entry_id)
    if entry.source != "manual":
        raise DividendError(
            "id",
            _(
                "Dividend {id} was worked out from the dividends a provider reported, "
                "and would be made again. Leave it out with `stocker dividend ignore`."
            ).format(id=entry_id),
        )
    session.delete(entry)
    session.flush()


# --- the checks -------------------------------------------------------------------------


def _stored(session: Session, entry_id: int) -> DividendEntry:
    entry = session.get(DividendEntry, entry_id)
    if entry is None:
        raise DividendError("id", _("Dividend {id} is not there.").format(id=entry_id))
    return entry


def _refuse_unless_an_amount(field: str, value: Decimal) -> None:
    """Refuse what is not a number, is below zero, or is longer than is stored exactly."""
    if not value.is_finite():
        raise DividendError(field, _("That is not a number."))
    if value < 0:
        raise DividendError(field, _("That cannot be less than zero."))
    if places(value) > MAX_PLACES:
        raise DividendError(
            field,
            _(
                "A number can have {most} decimal places at most. It is never rounded "
                "for you: write it with fewer."
            ).format(most=MAX_PLACES),
        )
    if value.adjusted() >= MAX_WHOLE_DIGITS:
        raise DividendError(
            field,
            _("A number can have {most} digits before the decimal point at most.").format(
                most=MAX_WHOLE_DIGITS
            ),
        )


def _currency(field: str, code: str) -> str:
    if major_currency_or_none(code) is None:
        raise DividendError(
            field,
            _(
                "{code} is not a currency a dividend can be in: write its three "
                "letters, like GBP, and pounds rather than pence."
            ).format(code=code),
        )
    return code


def _refuse_if_paid_too_soon(pay_date: date, ex_date: date) -> None:
    if pay_date < ex_date:
        raise DividendError("pay_date", _("A dividend cannot be paid before its ex-date."))
