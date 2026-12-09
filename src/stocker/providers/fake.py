"""In-memory stand-ins for a market data provider and a notifier.

Tests and local development use these: they never touch the network and
answer only what they were told to.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar, get_args

from stocker.clock import Clock
from stocker.domain.errors import DeliveryError, ProviderError, SymbolNotSupported
from stocker.domain.minor_units import to_major
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    ExtendedSession,
    Fundamentals,
    FxRate,
    InstrumentKind,
    Interval,
    MarketState,
    Quote,
    QuoteBatch,
    QuoteRequest,
    SearchHit,
    Split,
    SymbolInfo,
)
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import (
        DividendsProvider,
        FundamentalsProvider,
        FxHistoricalProvider,
        FxLiveProvider,
        HistoryProvider,
        MarketDataProvider,
        Notifier,
        SearchProvider,
        SplitsProvider,
    )

# The quote time when no clock is given: fixed, so results never depend on the wall clock.
DEFAULT_AS_OF = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _StoredQuote:
    price: Decimal
    currency: str
    # None for a price that is always current: quoted at the time it is asked for.
    as_of: datetime | None
    prev_close: Decimal | None
    market_state: MarketState | None = None
    # In the major unit, like ``price``.
    extended_price: Decimal | None = None
    extended_as_of: datetime | None = None
    extended_session: ExtendedSession | None = None


# What ``STOCKER_PROVIDER=fake`` offers for trying Stocker out: (symbol, name, kind,
# currency, price). Invented, and named so that nobody takes them for the real thing.
DEMO_STOCKS: tuple[tuple[str, str, InstrumentKind, str, Decimal], ...] = (
    ("DEMO.A", "Made-up Company A", "share", "EUR", Decimal("100.00")),
    ("DEMO.B", "Made-up Company B", "share", "GBP", Decimal("2.50")),
    ("DEMO-USD", "Made-up Coin", "crypto", "USD", Decimal("25000.00")),
)

# What each closed at the day before, as invented as its price: without one a page has
# no day's change to show. The bars below know nothing of it: they climb to the price.
DEMO_PREVIOUS_CLOSES: dict[str, Decimal] = {
    "DEMO.A": Decimal("98.00"),
    "DEMO.B": Decimal("2.55"),
    "DEMO-USD": Decimal("24750.00"),
}

# The rest of the demo data, as invented as the prices. ``add_demo_stocks`` dates the
# bars and rates from the clock; everything else is fixed here.
DEMO_BAR_COUNT = 30
# (symbol, ex-date, old shares, new shares): DEMO.A gave 2 shares for every 1.
DEMO_SPLITS: tuple[tuple[str, date, int, int], ...] = (("DEMO.A", date(2025, 6, 2), 1, 2),)
# (symbol, ex-date, amount per share), in the symbol's currency. The coin pays none.
DEMO_DIVIDENDS: tuple[tuple[str, date, Decimal], ...] = (
    ("DEMO.A", date(2025, 9, 15), Decimal("0.50")),
    ("DEMO.B", date(2025, 10, 13), Decimal("0.04")),
)
# (symbol, market value, its currency, price to earnings). The second company has no
# price to earnings, and the coin, which is not listed here, has neither figure.
DEMO_FUNDAMENTALS: tuple[tuple[str, Decimal, str, Decimal | None], ...] = (
    ("DEMO.A", Decimal("38190000000"), "EUR", Decimal("32.31")),
    ("DEMO.B", Decimal("20000000000"), "GBP", None),
)
# (base, quote, rate), served both live and for each of the last ``DEMO_RATE_DAYS`` days.
DEMO_RATES: tuple[tuple[str, str, Decimal], ...] = (
    ("EUR", "GBP", Decimal("0.85")),
    ("USD", "GBP", Decimal("0.79")),
)
DEMO_RATE_DAYS = 30
# A search for this finds all the demo stocks, in the order above. Any other part of
# a demo stock's ticker or name, in any letter case, finds that stock too.
DEMO_SEARCH = "demo"


def _demo_bars(price: Decimal, today: date) -> tuple[Bar, ...]:
    """``DEMO_BAR_COUNT`` daily bars ending today, climbing 0.1% of ``price`` a day to reach it.

    Each price is to the cent, as a share's is: a page writes a price with every decimal
    it has, up to four, and a made-up low of 96.129 would be shown as just that.
    """
    places = Decimal("0.01")
    bars = []
    for i in range(DEMO_BAR_COUNT):
        days_ago = DEMO_BAR_COUNT - 1 - i
        close = price * (1000 - days_ago) / 1000
        day = today - timedelta(days=days_ago)
        bars.append(
            Bar(
                ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
                open=(close * Decimal("0.995")).quantize(places),
                high=(close * Decimal("1.010")).quantize(places),
                low=(close * Decimal("0.990")).quantize(places),
                close=close.quantize(places),
                volume=1000 + 10 * i,
            )
        )
    return tuple(bars)


class FakeProvider:
    id: ClassVar[str] = "fake"
    display_name: ClassVar[str] = "Fake"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock
        self._quotes: dict[str, _StoredQuote] = {}
        self._infos: dict[str, SymbolInfo] = {}
        self._history: dict[tuple[str, Interval], BarSeries] = {}
        self._splits: dict[str, list[Split]] = {}
        self._dividends: dict[str, list[Dividend]] = {}
        # (market value, its currency, price to earnings) by symbol.
        self._fundamentals: dict[str, tuple[Decimal | None, str | None, Decimal | None]] = {}
        self._searches: dict[str, list[SearchHit]] = {}
        # The demo stocks, found by any part of their ticker or name once added.
        self._demo_hits: list[SearchHit] = []
        self._rates: dict[tuple[str, str], tuple[Decimal, date | None, bool]] = {}
        self._historical_rates: dict[tuple[str, str, date], tuple[Decimal, date]] = {}
        self._errors: dict[str, ProviderError] = {}
        self._outage: ProviderError | None = None
        # Every call made, in order, as (method name, arguments): ("get_quotes", ("AAA", "BBB")).
        # A call that fails is recorded too.
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def set_quote(
        self,
        symbol: str,
        price: Decimal,
        currency: str = "USD",
        as_of: datetime | None = None,
        prev_close: Decimal | None = None,
        *,
        market_state: MarketState | None = None,
        extended_price: Decimal | None = None,
        extended_as_of: datetime | None = None,
        extended_session: ExtendedSession | None = None,
    ) -> None:
        """Make ``symbol`` quote at ``price``, clearing any failure set for it.

        ``currency`` may be a minor unit ("GBp"); the quote is then served in
        the major unit, as a real provider must. ``as_of`` defaults to the
        clock's current time.

        ``market_state`` is where the market is in its day, and the three ``extended``
        values are a price from before the open or after the close, in the unit of
        ``price``. All are served as they are given: nothing is worked out from them.
        """
        major, major_price, scale = to_major(currency, price)
        if as_of is None:
            as_of = self._now()
        self._quotes[symbol] = _StoredQuote(
            price=major_price,
            currency=major,
            as_of=as_of,
            prev_close=None if prev_close is None else prev_close / scale,
            market_state=market_state,
            extended_price=None if extended_price is None else extended_price / scale,
            extended_as_of=extended_as_of,
            extended_session=extended_session,
        )
        self._errors.pop(symbol, None)

    def add_demo_stocks(self) -> None:
        """Make the provider know ``DEMO_STOCKS`` and the demo data that goes with them.

        Each stock quotes at a fixed price that never goes stale, against a fixed
        previous close. The bars and the rates are dated from the clock's time when
        this is called.
        """
        today = self._today()
        hits = []
        for symbol, name, kind, currency, price in DEMO_STOCKS:
            self._infos[symbol] = SymbolInfo(
                symbol=symbol,
                name=name,
                kind=kind,
                currency=currency,
                unit_scale=1,
                exchange_code=None,
                base_asset="DEMO" if kind == "crypto" else None,
                source=self.id,
            )
            self._quotes[symbol] = _StoredQuote(
                price=price,
                currency=currency,
                as_of=None,
                prev_close=DEMO_PREVIOUS_CLOSES[symbol],
            )
            self.set_history(
                symbol,
                BarSeries(
                    symbol=symbol,
                    interval="1d",
                    currency=currency,
                    bars=_demo_bars(price, today),
                    adjusted_through=today,
                    source=self.id,
                ),
            )
            hits.append(
                SearchHit(
                    symbol=symbol,
                    name=name,
                    kind=kind,
                    exchange_code=None,
                    exchange_name=None,
                    source=self.id,
                )
            )
        for symbol, ex_date, ratio_from, ratio_to in DEMO_SPLITS:
            split = Split(ex_date=ex_date, ratio_from=ratio_from, ratio_to=ratio_to, source=self.id)
            self.set_splits(symbol, [split])
        for symbol, ex_date, amount in DEMO_DIVIDENDS:
            dividend = Dividend(
                ex_date=ex_date,
                amount=amount,
                currency=self._infos[symbol].currency,
                source=self.id,
            )
            self.set_dividends(symbol, [dividend])
        for symbol, market_cap, currency, trailing_pe in DEMO_FUNDAMENTALS:
            self.set_fundamentals(
                symbol, market_cap=market_cap, currency=currency, trailing_pe=trailing_pe
            )
        for base, quote, rate in DEMO_RATES:
            self.set_rate(base, quote, rate, rate_date=today)
            for days_ago in range(DEMO_RATE_DAYS + 1):
                on = today - timedelta(days=days_ago)
                self.set_historical_rate(base, quote, on, rate, rate_date=on - timedelta(days=1))
        self.set_search(DEMO_SEARCH, hits)
        self._demo_hits = hits

    def _now(self) -> datetime:
        return DEFAULT_AS_OF if self._clock is None else self._clock.now()

    def _today(self) -> date:
        return self._now().astimezone(UTC).date()

    def set_info(self, symbol: str, info: SymbolInfo) -> None:
        """Make ``describe(symbol)`` return ``info``."""
        self._infos[symbol] = info

    def set_history(self, symbol: str, series: BarSeries) -> None:
        """Make ``get_history(symbol, series.interval, ...)`` serve the bars of ``series``."""
        self._history[symbol, series.interval] = series

    def set_splits(self, symbol: str, splits: list[Split]) -> None:
        """Make ``get_splits(symbol)`` return ``splits``."""
        self._splits[symbol] = list(splits)

    def set_dividends(self, symbol: str, dividends: list[Dividend]) -> None:
        """Make ``get_dividends(symbol)`` return ``dividends``."""
        self._dividends[symbol] = list(dividends)

    def set_fundamentals(
        self,
        symbol: str,
        *,
        market_cap: Decimal | None,
        currency: str | None,
        trailing_pe: Decimal | None,
    ) -> None:
        """Make ``get_fundamentals(symbol)`` answer these, dated when it is asked.

        ``market_cap`` is in the major unit of ``currency``, and each is None exactly
        when the other is. Raises ``ValueError`` otherwise.
        """
        if (market_cap is None) != (currency is None):
            raise ValueError("a market value and its currency come together or not at all")
        self._fundamentals[symbol] = (market_cap, currency, trailing_pe)

    def set_search(self, query: str, hits: list[SearchHit]) -> None:
        """Make a search for ``query``, in any letter case, find ``hits``."""
        self._searches[_search_key(query)] = list(hits)

    def set_rate(
        self,
        base: str,
        quote: str,
        rate: Decimal,
        rate_date: date | None = None,
        live: bool = True,
    ) -> None:
        """Make ``get_rates`` say one ``base`` buys ``rate`` of ``quote``.

        ``rate_date`` defaults to the clock's date when the rate is asked for.
        """
        self._rates[base, quote] = (rate, rate_date, live)

    def set_historical_rate(
        self, base: str, quote: str, on: date, rate: Decimal, rate_date: date | None = None
    ) -> None:
        """Make ``get_historical(base, quote, on)`` answer ``rate``, dated ``on`` unless told."""
        self._historical_rates[base, quote, on] = (rate, on if rate_date is None else rate_date)

    def fail(self, symbol: str, error: ProviderError) -> None:
        """Make ``symbol`` fail with ``error`` until a new quote is set for it."""
        self._errors[symbol] = error

    def fail_all(self, error: ProviderError | None) -> None:
        """Make the whole provider unusable: every call raises ``error`` from now on.

        ``None`` ends that: the provider answers again, as it would have before.
        """
        self._outage = error

    def _called(self, method: str, *args: object) -> None:
        """Record the call, then fail it if the whole provider was told to fail."""
        self.calls.append((method, args))
        if self._outage is not None:
            raise self._outage

    def _check_symbol(self, symbol: str) -> None:
        """Raise what ``symbol`` was told to fail with, or that nothing is known about it."""
        if symbol in self._errors:
            raise self._errors[symbol]
        known = (
            symbol in self._quotes
            or symbol in self._infos
            or symbol in self._splits
            or symbol in self._dividends
            or symbol in self._fundamentals
            or any(stored == symbol for stored, _ in self._history)
        )
        if not known:
            raise SymbolNotSupported(symbol)

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        self._called("get_quotes", *(request.symbol for request in requests))
        quotes: dict[int, Quote] = {}
        failures: dict[int, ProviderError] = {}
        for request in requests:
            error = self._errors.get(request.symbol)
            stored = self._quotes.get(request.symbol)
            if error is not None:
                failures[request.instrument_id] = error
            elif stored is None:
                failures[request.instrument_id] = SymbolNotSupported(request.symbol)
            else:
                quotes[request.instrument_id] = Quote(
                    instrument_id=request.instrument_id,
                    price=stored.price,
                    currency=stored.currency,
                    prev_close=stored.prev_close,
                    as_of=self._now() if stored.as_of is None else stored.as_of,
                    market_state=stored.market_state,
                    source=self.id,
                    extended_price=stored.extended_price,
                    extended_as_of=stored.extended_as_of,
                    extended_session=stored.extended_session,
                )
        return QuoteBatch(quotes=quotes, failures=failures)

    async def describe(self, symbol: str) -> SymbolInfo:
        self._called("describe", symbol)
        if symbol in self._errors:
            raise self._errors[symbol]
        if symbol not in self._infos:
            raise SymbolNotSupported(symbol)
        return self._infos[symbol]

    async def search(self, query: str, limit: int = 10) -> list[SearchHit]:
        self._called("search", query, limit)
        key = _search_key(query)
        if key in self._searches:
            return self._searches[key][:limit]
        if not key:
            return []
        hits = [
            hit
            for hit in self._demo_hits
            if key in hit.symbol.casefold() or key in hit.name.casefold()
        ]
        return hits[:limit]

    async def get_history(
        self, symbol: str, interval: Interval, start: datetime, end: datetime
    ) -> BarSeries:
        self._called("get_history", symbol, interval, start, end)
        self._check_symbol(symbol)
        series = self._history.get((symbol, interval))
        if series is None:
            raise SymbolNotSupported(symbol)
        bars = tuple(bar for bar in series.bars if start <= bar.ts <= end)
        return series.model_copy(update={"bars": bars})

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        self._called("get_splits", symbol, since)
        self._check_symbol(symbol)
        return [s for s in self._splits.get(symbol, []) if since is None or s.ex_date >= since]

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        self._called("get_dividends", symbol, since)
        self._check_symbol(symbol)
        return [d for d in self._dividends.get(symbol, []) if since is None or d.ex_date >= since]

    async def get_fundamentals(self, symbol: str) -> Fundamentals:
        self._called("get_fundamentals", symbol)
        self._check_symbol(symbol)
        # A symbol known by anything else, and told no figures, answers with none.
        market_cap, currency, trailing_pe = self._fundamentals.get(symbol, (None, None, None))
        return Fundamentals(
            market_cap=market_cap,
            market_cap_currency=currency,
            trailing_pe=trailing_pe,
            as_of=self._now(),
            source=self.id,
        )

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        self._called("get_rates", base, *quotes)
        rates = []
        for quote in quotes:
            if (base, quote) not in self._rates:
                continue
            rate, rate_date, live = self._rates[base, quote]
            rates.append(
                FxRate(
                    base=base,
                    quote=quote,
                    rate=rate,
                    rate_date=self._today() if rate_date is None else rate_date,
                    live=live,
                    source=self.id,
                    fetched_at=self._now(),
                )
            )
        return rates

    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        self._called("get_historical", base, quote, on)
        if (base, quote, on) not in self._historical_rates:
            raise SymbolNotSupported(f"{base}/{quote}")
        rate, rate_date = self._historical_rates[base, quote, on]
        return FxRate(
            base=base,
            quote=quote,
            rate=rate,
            rate_date=rate_date,
            live=False,
            source=self.id,
            fetched_at=self._now(),
        )


def _search_key(query: str) -> str:
    return query.strip().casefold()


# More than any test or demonstration asks for: the fake is never the one to hold back.
FAKE_LIMITS = Limits(per_minute=60_000, burst=10_000)


def fake_spec(fake: FakeProvider) -> ProviderSpec:
    """The spec under which ``fake`` is registered: it can do everything, and is handed
    out as it is, so what a test told it is what is served."""
    return ProviderSpec(
        id=fake.id,
        display_name=fake.display_name,
        requires_api_key=fake.requires_api_key,
        capabilities=frozenset(get_args(Capability)),
        factory=lambda _context: fake,
        limits=FAKE_LIMITS,
        # Every symbol is written just as the fake was told it.
        pseudo_formats={
            "CRYPTO": "{ticker}",
            "FX": "{ticker}",
            "INDEX": "{ticker}",
            "FUND": "{ticker}",
        },
    )


class FakeNotifier:
    def __init__(
        self,
        channel: str = "fake",
        address: str | None = None,
        fail_with: DeliveryError | None = None,
    ) -> None:
        self.channel = channel
        self.address = address
        self._fail_with = fail_with
        # Each delivered message as (title, body, url).
        self.sent: list[tuple[str, str, str | None]] = []
        # The payload each of them came with, in the same order.
        self.payloads: list[Mapping[str, Any] | None] = []

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.sent.append((title, body, url))
        self.payloads.append(payload)


if TYPE_CHECKING:
    # Type-checked proof that the fakes fulfil the contracts.
    _provider: MarketDataProvider = FakeProvider()
    _search: SearchProvider = FakeProvider()
    _history: HistoryProvider = FakeProvider()
    _splits: SplitsProvider = FakeProvider()
    _dividends: DividendsProvider = FakeProvider()
    _fundamentals: FundamentalsProvider = FakeProvider()
    _fx_live: FxLiveProvider = FakeProvider()
    _fx_historical: FxHistoricalProvider = FakeProvider()
    _notifier: Notifier = FakeNotifier()
