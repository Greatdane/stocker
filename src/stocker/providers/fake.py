"""In-memory stand-ins for a market data provider and a notifier.

Tests and local development use these: they never touch the network and
answer only what they were told to.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import DeliveryError, ProviderError, SymbolNotSupported
from stocker.domain.minor_units import to_major
from stocker.domain.types import InstrumentKind, Quote, QuoteBatch, QuoteRequest, SymbolInfo

if TYPE_CHECKING:
    from stocker.providers.base import MarketDataProvider, Notifier

# The quote time when no clock is given: fixed, so results never depend on the wall clock.
DEFAULT_AS_OF = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _StoredQuote:
    price: Decimal
    currency: str
    # None for a price that is always current: quoted at the time it is asked for.
    as_of: datetime | None
    prev_close: Decimal | None


# What ``STOCKER_PROVIDER=fake`` offers for trying Stocker out: (symbol, name, kind,
# currency, price). Invented, and named so that nobody takes them for the real thing.
DEMO_STOCKS: tuple[tuple[str, str, InstrumentKind, str, Decimal], ...] = (
    ("DEMO.A", "Made-up Company A", "share", "EUR", Decimal("100.00")),
    ("DEMO.B", "Made-up Company B", "share", "GBP", Decimal("2.50")),
    ("DEMO-USD", "Made-up Coin", "crypto", "USD", Decimal("25000.00")),
)


class FakeProvider:
    id: ClassVar[str] = "fake"
    display_name: ClassVar[str] = "Fake"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock
        self._quotes: dict[str, _StoredQuote] = {}
        self._infos: dict[str, SymbolInfo] = {}
        self._errors: dict[str, ProviderError] = {}
        self._outage: ProviderError | None = None

    def set_quote(
        self,
        symbol: str,
        price: Decimal,
        currency: str = "USD",
        as_of: datetime | None = None,
        prev_close: Decimal | None = None,
    ) -> None:
        """Make ``symbol`` quote at ``price``, clearing any failure set for it.

        ``currency`` may be a minor unit ("GBp"); the quote is then served in
        the major unit, as a real provider must. ``as_of`` defaults to the
        clock's current time.
        """
        major, major_price, scale = to_major(currency, price)
        if as_of is None:
            as_of = self._now()
        self._quotes[symbol] = _StoredQuote(
            price=major_price,
            currency=major,
            as_of=as_of,
            prev_close=None if prev_close is None else prev_close / scale,
        )
        self._errors.pop(symbol, None)

    def add_demo_stocks(self) -> None:
        """Make the provider know ``DEMO_STOCKS``, each at a fixed price that never goes stale."""
        for symbol, name, kind, currency, price in DEMO_STOCKS:
            self._infos[symbol] = SymbolInfo(
                symbol=symbol,
                name=name,
                kind=kind,
                currency=currency,
                unit_scale=1,
                exchange_code=None,
                base_asset="DEMO" if kind == "crypto" else None,
            )
            self._quotes[symbol] = _StoredQuote(
                price=price, currency=currency, as_of=None, prev_close=None
            )

    def _now(self) -> datetime:
        return self._clock.now() if self._clock else DEFAULT_AS_OF

    def set_info(self, symbol: str, info: SymbolInfo) -> None:
        """Make ``describe(symbol)`` return ``info``."""
        self._infos[symbol] = info

    def fail(self, symbol: str, error: ProviderError) -> None:
        """Make ``symbol`` fail with ``error`` until a new quote is set for it."""
        self._errors[symbol] = error

    def fail_all(self, error: ProviderError) -> None:
        """Make the whole provider unusable: every call raises ``error`` from now on."""
        self._outage = error

    async def get_quotes(self, requests: list[QuoteRequest]) -> QuoteBatch:
        if self._outage is not None:
            raise self._outage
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
                    market_state=None,
                    source=self.id,
                )
        return QuoteBatch(quotes=quotes, failures=failures)

    async def describe(self, symbol: str) -> SymbolInfo:
        if self._outage is not None:
            raise self._outage
        if symbol in self._errors:
            raise self._errors[symbol]
        if symbol not in self._infos:
            raise SymbolNotSupported(symbol)
        return self._infos[symbol]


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

    async def send(self, title: str, body: str, *, url: str | None = None) -> None:
        if self._fail_with is not None:
            raise self._fail_with
        self.sent.append((title, body, url))


if TYPE_CHECKING:
    # Type-checked proof that the fakes fulfil the contracts.
    _provider: MarketDataProvider = FakeProvider()
    _notifier: Notifier = FakeNotifier()
