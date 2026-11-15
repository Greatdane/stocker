"""Exchange rates from Yahoo, as part of the Yahoo provider.

Yahoo lists a currency pair as a symbol like any other, so a rate is that symbol's
price and nothing here asks Yahoo in a way of its own. A current rate is a quote, read
through the provider's ``get_quotes``: one request for many pairs, the same fallback
when that request breaks, the same reading of Yahoo's numbers and times, and the same
search for a pair that Yahoo answers under another spelling. A rate for a day in the
past is the close of a daily bar, read through its ``get_history``.

Only a current rate is marked live: it moves through the day. Its day is the day in
UTC of the moment Yahoo says it was traded.
"""

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar

from stocker.domain.errors import SymbolNotSupported
from stocker.domain.types import FxRate, QuoteRequest
from stocker.providers.fx import latest_believable_day, refuse_unless_currencies
from stocker.providers.ratelimit import one_failure

if TYPE_CHECKING:
    from stocker.clock import Clock
    from stocker.domain.types import BarSeries, Interval, QuoteBatch

# How far back from the day asked for a daily bar is looked for. Currency markets shut
# for a weekend and now and then for a day more, never for this long.
HISTORICAL_REACH = timedelta(days=7)


class YFinanceFx:
    """The exchange-rate half of ``YFinanceProvider``, which is the only class this is
    for: it supplies everything named under ``TYPE_CHECKING`` below."""

    if TYPE_CHECKING:
        id: ClassVar[str]
        _clock: Clock

        def _fx_symbol(self, base: str, quote: str) -> str: ...

        async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch: ...

        async def get_history(
            self, symbol: str, interval: Interval, start: datetime, end: datetime
        ) -> BarSeries: ...

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        """Yahoo's current rate from ``base`` to each of ``quotes`` it lists the pair
        for, with one request to Yahoo for every batch of them.

        A pair Yahoo does not list, or prices in another currency than the one asked
        for, is left out. Raises ``RateLimited`` if Yahoo refuses and
        ``ProviderUnavailable`` if it cannot be reached.
        """
        refuse_unless_currencies(base, *quotes)
        wanted = list(dict.fromkeys(quotes))
        if not wanted:
            return []
        batch = await self.get_quotes(
            [
                QuoteRequest(instrument_id=n, symbol=self._fx_symbol(base, quote))
                for n, quote in enumerate(wanted)
            ]
        )
        now = self._clock.now()
        rates = []
        for n, quote in enumerate(wanted):
            found = batch.quotes.get(n)
            # The price of a pair is in the currency it is quoted in. One that is not
            # is some other thing under that symbol.
            if found is None or found.currency != quote:
                continue
            rates.append(
                FxRate(
                    base=base,
                    quote=quote,
                    rate=found.price,
                    rate_date=found.as_of.astimezone(UTC).date(),
                    live=True,
                    source=self.id,
                    fetched_at=now,
                )
            )
        # When pairs are asked for one by one, a refusal or an outage comes back as a
        # failure for each of them. If no pair was priced, that is a refusal or an
        # outage of this call too, not an empty answer: the one error that stands for
        # them is raised, chosen as the router chooses it for quotes, so that a
        # refusal by Yahoo is never hidden behind a pair our own limiter held back or
        # one Yahoo does not know. Only when every failure is "no such pair" is the
        # answer empty.
        of_yahoo = [
            failure
            for failure in batch.failures.values()
            if not isinstance(failure, SymbolNotSupported)
        ]
        if of_yahoo and not batch.quotes:
            raise one_failure(of_yahoo)[0]
        return rates

    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        """Yahoo's closing rate from ``base`` to ``quote`` on the day ``on``, or on the
        nearest earlier day within ``HISTORICAL_REACH`` that has one, dated as that
        day. One request to Yahoo.

        Raises ``SymbolNotSupported`` if Yahoo does not list the pair or has no such
        day, ``RateLimited`` if it refuses and ``ProviderUnavailable`` if no answer came.
        A day so far ahead that none of the days looked at has begun has no rate, and
        Yahoo is not asked: it would answer nothing, which reads as an outage.
        """
        refuse_unless_currencies(base, quote)
        symbol = self._fx_symbol(base, quote)
        now = self._clock.now()
        try:
            end = datetime(on.year, on.month, on.day, tzinfo=UTC)
            start = end - HISTORICAL_REACH
        except OverflowError:
            raise SymbolNotSupported(f"{symbol} on {on.isoformat()}") from None
        if start.date() > latest_believable_day(now):
            raise SymbolNotSupported(f"{symbol} on {on.isoformat()}")
        # Daily bars, each timed at midnight UTC of its own day, none after ``end``.
        series = await self.get_history(symbol, "1d", start, end)
        if series.currency != quote or not series.bars:
            raise SymbolNotSupported(f"{symbol} on {on.isoformat()}")
        last = series.bars[-1]
        return FxRate(
            base=base,
            quote=quote,
            rate=last.close,
            rate_date=last.ts.date(),
            live=False,
            source=self.id,
            fetched_at=now,
        )
