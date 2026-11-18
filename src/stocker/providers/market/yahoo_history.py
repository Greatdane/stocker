"""Price history is yfinance's ``Ticker.history``, asked for with the splits worked
in and the dividends not: the ``Close`` column, never ``Adj Close``. Splits and
dividends are its ``Ticker.actions``, one download for both. yfinance hides
what goes wrong in either, a refusal excepted: for an answer that never came it
hands back the same nothing as for a symbol Yahoo does not know. So when nothing
came, not even the currency, Yahoo is asked what the symbol is, and the answer
to that says which of the two it was (``_no_chart_came``).

Yahoo divides a dividend by every split since, as of the day it is asked. A
dividend leaves here as it was paid: the same download holds every split, and
the division is undone (``_actions_in``).
"""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn
from zoneinfo import ZoneInfo

from stocker.domain.actions import split_ratio
from stocker.domain.errors import ProviderUnavailable, SymbolNotSupported
from stocker.domain.minor_units import to_major
from stocker.domain.types import Bar, BarSeries, Dividend, Interval, Split
from stocker.providers.market import MAX_AHEAD_OF_CLOCK, earliest_today, today_at
from stocker.providers.market.yahoo_numbers import (
    amount_before_splits,
    currency_code,
    history_price,
    positive_decimal,
    stated_amount,
    utc_moment,
)
from stocker.providers.market.yahoo_session import (
    YahooSession,
    _forget_fetched_answers,
    _FrameChanged,
    _text,
    logger,
)

if TYPE_CHECKING:
    from stocker.domain.types import SymbolInfo

# Yahoo serves bars shorter than a day for about its last sixty days and no further back.
INTRADAY_REACH = timedelta(days=59)
# How long the splits and dividends downloaded for a symbol are kept, so that asking for
# the one and then the other costs one request.
ACTIONS_KEPT = timedelta(minutes=5)

_DAILY: Interval = "1d"
_ONE_DAY = timedelta(days=1)
# yfinance takes a start or an end at the first second of 1970 for none at all.
_DAY_YFINANCE_MISREADS = date(1970, 1, 1)


@dataclass(frozen=True)
class _ChartRows:
    """A price history as yfinance handed it over, taken apart."""

    # For each bar: when it starts, then its open, high, low, close and volume.
    rows: list[tuple[object, ...]]
    # From the metadata that came with it. All are missing when nothing came.
    currency: object
    price_hint: object
    # The name of the exchange's time zone.
    zone: object


@dataclass(frozen=True)
class _ActionRows:
    """The splits and dividends of a symbol as yfinance handed them over, taken apart."""

    # For each day something happened: the day, the dividend, the currency Yahoo says
    # that dividend is in when it is not the one prices are in, and the split.
    rows: list[tuple[object, ...]]
    currency: object


def _column(frame: Any, name: str) -> list[object]:
    """One column of a frame from yfinance, or as many times None if it has none such."""
    if name in frame.columns:
        return list(frame[name])
    return [None] * len(frame.index)


def _taken_apart(
    frame: Any, metadata: Mapping[str, Any], columns: Sequence[str], needed: str | None
) -> tuple[list[tuple[object, ...]], Mapping[str, Any]]:
    """The rows of a frame yfinance handed back, each its time and then ``columns``,
    and the metadata that came with that same download: none, if none did.

    When a download leaves no metadata, asking yfinance for it makes it send a
    request of its own, for the last few days. If that one is answered there is a
    currency although nothing came of what was asked. It is told by the ``range``
    it names: a download made here asks for days by their dates, and names none.
    Metadata beside an empty frame that names a range is therefore not this
    download's, and is not believed.

    Raises ``_FrameChanged`` if the frame is not laid out as it is read here: it
    cannot be taken apart, a row has no time with a zone, or there are rows and
    no column ``needed``.
    """
    try:
        times = list(frame.index)
        if times and needed is not None and needed not in frame.columns:
            raise _FrameChanged(f"no column {needed}")
        rows = list(zip(times, *(_column(frame, name) for name in columns), strict=True))
        if not rows and _text(metadata.get("range")):
            metadata = {}
        came_with = {
            name: metadata.get(name) for name in ("currency", "priceHint", "exchangeTimezoneName")
        }
    except _FrameChanged:
        raise
    except Exception as error:
        raise _FrameChanged(f"{type(error).__name__}: {error}") from error
    for when in times:
        if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
            raise _FrameChanged("a row without a time in a time zone")
    return rows, came_with


def _fetch_history(symbol: str, interval: Interval, start: object, end: object) -> _ChartRows:
    """Read the bars of ``symbol`` from ``start`` up to ``end`` from Yahoo. Blocking.

    One download, and the metadata is what came with that same answer. The prices
    are as they were traded, divided by every split since and by nothing else:
    ``auto_adjust`` would work the dividends in as well. For a symbol Yahoo does not
    know, and for an answer that did not come, there are no rows and no currency.
    A refusal is raised, and ``_FrameChanged`` for a frame that cannot be read.
    """
    import yfinance

    _forget_fetched_answers()
    ticker = yfinance.Ticker(symbol)
    frame = ticker.history(
        start=start,
        end=end,
        interval=interval,
        auto_adjust=False,
        actions=False,
        prepost=False,
        repair=False,
    )
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    rows, came_with = _taken_apart(
        frame, metadata, ("Open", "High", "Low", "Close", "Volume"), needed="Close"
    )
    return _ChartRows(
        rows=rows,
        currency=came_with["currency"],
        price_hint=came_with["priceHint"],
        zone=came_with["exchangeTimezoneName"],
    )


def _fetch_actions(symbol: str) -> _ActionRows:
    """Read every split and dividend of ``symbol`` from Yahoo. Blocking.

    One download for both, and the metadata is what came with that same answer.
    What is missing and what is raised are as in ``_fetch_history``.
    """
    import yfinance

    _forget_fetched_answers()
    ticker = yfinance.Ticker(symbol)
    frame = ticker.actions
    metadata: Mapping[str, Any] = ticker.get_history_metadata() or {}
    # No column is needed: one in which nothing ever happened is left out by yfinance.
    rows, came_with = _taken_apart(
        frame, metadata, ("Dividends", "Dividends FX", "Stock Splits"), needed=None
    )
    return _ActionRows(rows=rows, currency=came_with["currency"])


def _whole_days(start: datetime, end: datetime) -> tuple[date, date]:
    """The days to ask yfinance for so that every daily bar from ``start`` to ``end`` comes.

    A daily bar is known by its calendar day at its own exchange, and yfinance takes
    a day to start at that exchange's midnight and stops before the last one it is
    given. Asked with moments instead, an exchange east of Greenwich would lose its
    first day: its day begins before the same day does in UTC.
    """
    first = start.astimezone(UTC).date()
    beyond = end.astimezone(UTC).date() + _ONE_DAY
    if first == _DAY_YFINANCE_MISREADS:
        first -= _ONE_DAY
    if beyond == _DAY_YFINANCE_MISREADS:
        beyond += _ONE_DAY
    return first, beyond


def _exchange_day(what: str, when: object) -> tuple[date, tzinfo]:
    """The calendar day ``when`` falls on at its own exchange, and that exchange's zone.

    Raises ``ProviderUnavailable`` if ``when`` is not a time with a zone: yfinance
    gives every row one, so an answer without is not one that can be read.
    """
    if not isinstance(when, datetime) or when.tzinfo is None or when.utcoffset() is None:
        raise ProviderUnavailable(f"{what}: a row came without a time that can be read")
    return date(when.year, when.month, when.day), when.tzinfo


def _exchange_zone(chart: _ChartRows) -> tzinfo | None:
    """The time zone of the exchange a price history is from, or None if it names none."""
    for when, *_values in chart.rows:
        if isinstance(when, datetime) and when.tzinfo is not None:
            return when.tzinfo
    name = _text(chart.zone)
    if name is None:
        return None
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        # No such zone here, or no name of one at all.
        return None


def _is_a_split(value: object) -> bool:
    """Whether Yahoo's ``value`` for a day says that a share was split on it."""
    sent = positive_decimal(value)
    return sent is not None and sent != 1


def _whole_number(value: object) -> int | None:
    """A volume from Yahoo, or None if it is not a count of anything."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        return None
    return int(number)


def _bar(
    ts: datetime, values: Sequence[object], price_hint: object, currency: str, scale: int
) -> Bar | None:
    """The bar in one row of a price history, or None if the row has no close.

    ``values`` are its open, high, low, close and volume, the prices in the quoted
    unit: ``scale`` of those make one of ``currency``. A day without a close is a
    gap, and is never made up. An open, high or low that is missing is the close,
    and the high and the low are never inside the open and the close.
    """

    def price(value: object) -> Decimal | None:
        read = history_price(value, price_hint, currency)
        return read if read is None or scale == 1 else read / scale

    opened, high, low, closed, volume = values
    close = price(closed)
    if close is None:
        return None
    open_ = price(opened) or close
    return Bar(
        ts=ts,
        open=open_,
        high=max(price(high) or close, open_, close),
        low=min(price(low) or close, open_, close),
        close=close,
        volume=_whole_number(volume),
    )


@dataclass(frozen=True)
class _Actions:
    """Every split and dividend of a symbol, each kind by its day."""

    splits: tuple[Split, ...]
    dividends: tuple[Dividend, ...]


class YahooHistory(YahooSession):
    """The price-history, splits and dividends half of ``YFinanceProvider``, which is the
    only class this is for: it supplies everything named under ``TYPE_CHECKING`` below."""

    if TYPE_CHECKING:
        _actions: dict[str, tuple[datetime, _Actions]]
        _actions_locks: dict[str, asyncio.Lock]

        async def describe(self, symbol: str) -> SymbolInfo: ...

    async def _no_chart_came(self, symbol: str) -> NoReturn:
        """Raise the reason no chart of ``symbol`` came, not even its currency.

        yfinance does not say. Either Yahoo does not know the symbol or the answer
        got lost, and the second must never pass for the first, nor for a symbol
        with no history. So Yahoo is asked what the symbol is. That raises
        ``SymbolNotSupported`` if it does not know it, and ``RateLimited`` or
        ``ProviderUnavailable`` if it cannot be asked now. If Yahoo knows the
        symbol, its chart should have come: that is ``ProviderUnavailable`` too.
        """
        await self.describe(symbol)
        raise ProviderUnavailable(f"{symbol}: Yahoo knows it, and no chart of it came")

    async def get_history(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        """The bars of ``symbol`` from ``start`` to ``end``, for one request to Yahoo.

        Prices are adjusted for every split up to ``adjusted_through``, which is
        today's date at the symbol's exchange, and for no dividend. A bar
        without a usable close is left out: a gap, never a zero. A daily bar is
        timed at midnight UTC of its own calendar day at its exchange, any other at
        its start. Bars shorter than a day reach back ``INTRADAY_REACH`` and no
        further: an earlier ``start`` is moved up to that.

        Empty when Yahoo knows the symbol and has no bars in those days. Raises
        ``SymbolNotSupported`` if it does not know the symbol or prices it in a
        currency Stocker does not handle, ``RateLimited`` if it refuses and
        ``ProviderUnavailable`` if no answer came.
        """
        now = self._clock.now()
        if interval != _DAILY:
            start = max(start, now - INTRADAY_REACH)
        if start > end:
            # Nothing lies between them, so no chart is asked for. A series still names
            # its currency, and that is asked: one request, which also tells whether
            # Yahoo knows the symbol.
            info = await self.describe(symbol)
            return self._series(symbol, interval, info.currency, {}, earliest_today(now))
        asked: tuple[object, object] = (start, end)
        if interval == _DAILY:
            asked = _whole_days(start, end)
        chart = await self._download(symbol, partial(_fetch_history, symbol, interval, *asked))
        if chart.currency is None:
            await self._no_chart_came(symbol)
        quoted_currency = currency_code(chart.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(symbol)
        currency, _one, scale = to_major(quoted_currency, Decimal(1))
        bars: dict[datetime, Bar] = {}
        for when, *values in chart.rows:
            ts = self._bar_time(symbol, interval, when, now)
            if ts is None or not start <= ts <= end or ts in bars:
                continue
            bar = _bar(ts, values, chart.price_hint, currency, scale)
            if bar is not None:
                bars[ts] = bar
        zone = _exchange_zone(chart)
        # The same day a split is counted as having happened by, in ``_actions_in``.
        today = earliest_today(now) if zone is None else today_at(zone, now)
        return self._series(symbol, interval, currency, bars, today)

    def _series(
        self,
        symbol: str,
        interval: Interval,
        currency: str,
        bars: Mapping[datetime, Bar],
        today: date,
    ) -> BarSeries:
        return BarSeries(
            symbol=symbol,
            interval=interval,
            currency=currency,
            bars=tuple(bars[ts] for ts in sorted(bars)),
            # Yahoo's chart is adjusted for every split up to the moment it is fetched,
            # and a split happens on its day at the exchange.
            adjusted_through=today,
            source=self.id,
        )

    def _bar_time(
        self, symbol: str, interval: Interval, when: object, now: datetime
    ) -> datetime | None:
        """The ``ts`` of the bar yfinance times at ``when``, or None for a bar that our
        clock says cannot have begun yet.

        Raises ``ProviderUnavailable`` if ``when`` is not a time with a zone.
        """
        day, zone = _exchange_day(symbol, when)
        if interval == _DAILY:
            if day > today_at(zone, now):
                return None
            return datetime(day.year, day.month, day.day, tzinfo=UTC)
        moment = utc_moment(when)
        if moment is None or moment > now + MAX_AHEAD_OF_CLOCK:
            return None
        return moment

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        """The splits of ``symbol`` with an ex-date on or after ``since``, the earliest
        first. They and its dividends are one request to Yahoo, kept ``ACTIONS_KEPT``.

        Raises as ``get_history`` does.
        """
        actions = await self._actions_of(symbol)
        return [split for split in actions.splits if since is None or split.ex_date >= since]

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        """The dividends of ``symbol`` with an ex-date on or after ``since``, the earliest
        first. They and its splits are one request to Yahoo, kept ``ACTIONS_KEPT``.

        An amount is what was paid for one share on the ex-date, as shares were
        counted then: it is not adjusted for the splits since. Yahoo states it
        divided by them, and that is undone with the splits of the same download. A
        dividend from before a split whose ratio could not be trusted cannot be
        restored, and is left out. Raises as ``get_history`` does.
        """
        actions = await self._actions_of(symbol)
        return [paid for paid in actions.dividends if since is None or paid.ex_date >= since]

    def _still_kept(self, fetched_at: datetime, now: datetime) -> bool:
        # The first half is for a clock that was set back: nothing is kept for longer.
        return timedelta(0) <= now - fetched_at < ACTIONS_KEPT

    async def _actions_of(self, symbol: str) -> _Actions:
        """Every split and dividend of ``symbol`` that has happened, downloaded now or
        within the last ``ACTIONS_KEPT``. An answer that failed is not kept."""
        async with self._actions_locks.setdefault(symbol, asyncio.Lock()):
            now = self._clock.now()
            kept = self._actions.get(symbol)
            if kept is not None and self._still_kept(kept[0], now):
                return kept[1]
            try:
                rows = await self._download(symbol, partial(_fetch_actions, symbol))
                actions = await self._actions_in(symbol, rows, now)
                self._actions[symbol] = (now, actions)
            finally:
                # Nothing is held for a symbol nobody is asking about any more.
                self._actions = {
                    name: (at, answer)
                    for name, (at, answer) in self._actions.items()
                    if self._still_kept(at, now)
                }
                self._actions_locks = {
                    name: lock
                    for name, lock in self._actions_locks.items()
                    if lock.locked() or name in self._actions
                }
            return actions

    async def _actions_in(self, symbol: str, answer: _ActionRows, now: datetime) -> _Actions:
        """The splits and dividends in what yfinance handed over, those that have
        happened by today at the exchange.

        Yahoo states a dividend divided by every split with an ex-date on that
        dividend's own day or later. (On the same day too: where a share splits on
        the day it goes ex-dividend, Yahoo gives a fifth of what was paid on a
        five-for-one.) Each dividend is multiplied back by exactly those splits.

        That holds once a split's day is over, and an amount out by the ratio of a
        split must never leave here. So, by a split's ex-date and today at the
        exchange (by the clock as it stands):

        - before today: Yahoo has divided by it, and it is undone;
        - after today (a split announced, or one listed a few minutes early): Yahoo
          has divided nothing by it yet, and it is left out of the sum altogether;
        - today: nobody can tell whether Yahoo has divided yet. The dividends up to
          and on that day are withheld from this answer, and are in tomorrow's, as
          paid.

        The split itself is listed by its own rule in all three.
        """
        if answer.currency is None:
            await self._no_chart_came(symbol)
        quoted_currency = currency_code(answer.currency)
        if quoted_currency is None:
            raise SymbolNotSupported(symbol)
        happened: list[tuple[date, object, object, object]] = []
        # Today at the exchange by our clock as it stands, with nothing allowed for a
        # clock that is slow: this is not about believing a time, but about whether
        # Yahoo has had a split's whole day to work it in.
        today: date | None = None
        for when, amount, own_currency, ratio in answer.rows:
            day, zone = _exchange_day(symbol, when)
            today = now.astimezone(zone).date()
            if day > today_at(zone, now):
                # Announced, and not yet happened: nothing is adjusted for it.
                continue
            happened.append((day, amount, own_currency, ratio))

        splits: list[Split] = []
        # The day of the latest split whose ratio could not be trusted.
        unknown_through: date | None = None
        # Today, if a split is listed for today: the one day nobody can tell.
        pending_through: date | None = None
        for day, _amount, _own_currency, value in happened:
            if day == today and _is_a_split(value):
                pending_through = day
            ratio = split_ratio(value)
            if ratio is not None:
                splits.append(
                    Split(ex_date=day, ratio_from=ratio[0], ratio_to=ratio[1], source=self.id)
                )
            elif _is_a_split(value):
                logger.warning(
                    "Yahoo gives a split of %s on %s as %s new shares for each old one, which "
                    "is not the ratio of two whole numbers: it is left out.",
                    symbol,
                    day,
                    value,
                )
                if today is not None and day < today:
                    unknown_through = day if unknown_through is None else max(unknown_through, day)

        dividends: list[Dividend] = []
        not_restored = 0
        withheld = 0
        for day, value, own_currency, _ratio in happened:
            stated = stated_amount(value)
            if stated is None:
                continue
            if pending_through is not None and day <= pending_through:
                withheld += 1
                continue
            if unknown_through is not None and day <= unknown_through:
                not_restored += 1
                continue
            splits_since = Fraction(1)
            for split in splits:
                if today is not None and day <= split.ex_date < today:
                    splits_since *= Fraction(split.ratio_to, split.ratio_from)
            paid = self._dividend(
                symbol,
                day,
                amount_before_splits(stated, splits_since),
                _text(own_currency) or quoted_currency,
            )
            if paid is not None:
                dividends.append(paid)
        if withheld:
            logger.debug(
                "%d dividends of %s up to %s are withheld for today: a split is listed for "
                "today, and Yahoo may or may not have divided them by it yet.",
                withheld,
                symbol,
                pending_through,
            )
        if not_restored:
            logger.warning(
                "%d dividends of %s up to %s are left out: Yahoo states them divided by a "
                "split whose ratio could not be trusted, so what was paid cannot be told.",
                not_restored,
                symbol,
                unknown_through,
            )
        return _Actions(
            splits=tuple(sorted(splits, key=lambda split: split.ex_date)),
            dividends=tuple(sorted(dividends, key=lambda paid: paid.ex_date)),
        )

    def _dividend(
        self, symbol: str, day: date, amount: Decimal, quoted_currency: str
    ) -> Dividend | None:
        """The dividend of ``amount`` for each share, in the quoted unit it is said to be
        in, or None if its currency cannot be told."""
        if currency_code(quoted_currency) is None:
            logger.warning(
                "Yahoo gives a dividend of %s on %s in a currency Stocker cannot price in: "
                "it is left out.",
                symbol,
                day,
            )
            return None
        currency, in_major, _scale = to_major(quoted_currency, amount)
        return Dividend(ex_date=day, amount=in_major, currency=currency, source=self.id)
