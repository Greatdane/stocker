"""What the tests of stored history and of corporate actions build on.

Every provider is a ``FakeProvider`` under a made-up id, and every symbol, price,
split and dividend is made up.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal, get_args

from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Instrument, InstrumentSymbol
from stocker.domain.errors import ProviderError
from stocker.domain.types import (
    Bar,
    BarSeries,
    Capability,
    Dividend,
    Fundamentals,
    Interval,
    Split,
)
from stocker.providers.fake import FakeProvider
from stocker.providers.health import HealthBoard
from stocker.providers.ratelimit import Limits, RateLimiter
from stocker.providers.registry import ProviderSpec, Registry
from stocker.providers.router import InstrumentRef, ProviderRouter
from stocker.services.provider_config import Chains

# Noon on Thursday 12 March 2026.
NOON = datetime(2026, 3, 12, 12, 0, tzinfo=UTC)
ALL: frozenset[Capability] = frozenset(get_args(Capability))
MAIN = "made_up_main"
# Asked only when the main one cannot answer.
SECOND = "made_up_second"
# Its terms let its data be kept for a day at most.
SHORT = "made_up_short"
SYMBOL = "ZZZT"


class ManualClock:
    def __init__(self) -> None:
        self.moment = NOON

    def now(self) -> datetime:
        return self.moment

    def advance(self, *, days: float = 0, hours: float = 0, minutes: float = 0) -> None:
        self.moment += timedelta(days=days, hours=hours, minutes=minutes)


class Breakable(FakeProvider):
    """A fake of which one method at a time can be made to fail."""

    def __init__(self, clock: ManualClock) -> None:
        super().__init__(clock)
        # Method name → what calling it raises.
        self.broken: dict[str, ProviderError] = {}

    async def get_splits(self, symbol: str, since: date | None = None) -> list[Split]:
        if "get_splits" in self.broken:
            self.calls.append(("get_splits", (symbol, since)))
            raise self.broken["get_splits"]
        return await super().get_splits(symbol, since)

    async def get_dividends(self, symbol: str, since: date | None = None) -> list[Dividend]:
        if "get_dividends" in self.broken:
            self.calls.append(("get_dividends", (symbol, since)))
            raise self.broken["get_dividends"]
        return await super().get_dividends(symbol, since)

    async def get_fundamentals(self, symbol: str) -> Fundamentals:
        if "get_fundamentals" in self.broken:
            self.calls.append(("get_fundamentals", (symbol,)))
            raise self.broken["get_fundamentals"]
        return await super().get_fundamentals(symbol)


def named(provider_id: str, clock: ManualClock) -> Breakable:
    class Named(Breakable):
        id = provider_id
        display_name = provider_id.replace("_", " ").title()

    return Named(clock)


def spec(
    provider: FakeProvider, storage: Literal["permanent", "cache_24h"] = "permanent"
) -> ProviderSpec:
    return ProviderSpec(
        id=provider.id,
        display_name=provider.display_name,
        requires_api_key=False,
        capabilities=ALL,
        factory=lambda _context: provider,
        limits=Limits(per_minute=600, burst=100),
        storage=storage,
    )


def wired(
    settings: Settings, clock: ManualClock, providers: Sequence[FakeProvider]
) -> tuple[ProviderRouter, Registry]:
    """A router that asks ``providers`` in the order given, and the registry that knows them.

    The one called ``SHORT`` may keep its data for a day at most.
    """
    registry = Registry(
        [
            spec(provider, storage="cache_24h" if provider.id == SHORT else "permanent")
            for provider in providers
        ]
    )
    limiter = RateLimiter(
        clock,
        backoff_initial=timedelta(seconds=settings.backoff_initial_seconds),
        backoff_max=timedelta(seconds=settings.backoff_max_seconds),
        backoff_ceiling=timedelta(hours=settings.backoff_ceiling_hours),
    )
    chain = tuple(provider.id for provider in providers)
    router = ProviderRouter(
        {provider.id: provider for provider in providers},
        registry,
        Chains(default=dict.fromkeys(ALL, chain), per_exchange={}, per_kind={}),
        limiter,
        HealthBoard(clock),
        batch_size=settings.quote_batch_size,
    )
    return router, registry


def stored_ref(
    session_factory: sessionmaker[Session], symbol: str = SYMBOL, providers: Sequence[str] = (MAIN,)
) -> InstrumentRef:
    """A ref for an instrument that is stored, known to each of ``providers`` as ``symbol``."""
    with session_factory.begin() as session:
        instrument = Instrument(
            kind="share",
            ticker=symbol,
            name="Made-up plc",
            quote_currency="EUR",
            quote_unit_scale=1,
            created_at=NOON,
        )
        session.add(instrument)
        session.flush()
        for provider_id in providers:
            session.add(
                InstrumentSymbol(instrument_id=instrument.id, provider=provider_id, symbol=symbol)
            )
        return InstrumentRef(instrument.id, "share", None, dict.fromkeys(providers, symbol))


def day(day_of_march: int) -> datetime:
    """Midnight UTC of that day of March 2026: the moment of its daily bar."""
    return datetime(2026, 3, day_of_march, tzinfo=UTC)


def bar(ts: datetime, close: str, *, open_: str | None = None, volume: int | None = 1000) -> Bar:
    """A bar that closed at ``close``. It opened one below that unless ``open_`` says."""
    closed = Decimal(close)
    opened = closed - 1 if open_ is None else Decimal(open_)
    return Bar(
        ts=ts,
        open=opened,
        high=max(opened, closed) + 1,
        low=min(opened, closed) - 1,
        close=closed,
        volume=volume,
    )


def series(
    bars: Sequence[Bar],
    *,
    adjusted_through: date,
    interval: Interval = "1d",
    source: str = MAIN,
    symbol: str = SYMBOL,
) -> BarSeries:
    return BarSeries(
        symbol=symbol,
        interval=interval,
        currency="EUR",
        bars=tuple(bars),
        adjusted_through=adjusted_through,
        source=source,
    )
