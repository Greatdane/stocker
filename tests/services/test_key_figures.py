"""A stock's key figures: what its quote and its stored daily bars say, and the yield
of a year of stored dividends.

The clock stands at 15:00 UTC on Friday 2 January 2026. Every symbol, price, split
and dividend is made up.
"""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import CorporateAction, Instrument, InstrumentSymbol
from stocker.domain.types import Bar, BarSeries, Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.router import InstrumentRef
from stocker.services.history import DAILY_START
from stocker.services.key_figures import KeyFigures, key_figures

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
TODAY = NOW.date()
NOTHING = KeyFigures(
    open=None,
    previous_close=None,
    day_low=None,
    day_high=None,
    year_low=None,
    year_high=None,
    volume=None,
    dividend_yield=None,
)


class FixedClock:
    def __init__(self) -> None:
        self.moment = NOW

    def now(self) -> datetime:
        return self.moment


@pytest.fixture
async def data(
    settings: Settings, session_factory: sessionmaker[Session]
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, FixedClock(), session_factory)
    yield layer
    await layer.aclose()


@pytest.fixture
def fake(data: DataLayer) -> FakeProvider:
    assert data.fake is not None
    return data.fake


def stock(
    db: sessionmaker[Session],
    symbol: str = "ZZZK",
    *,
    currency: str = "EUR",
    mic: str | None = "XETR",
    kind: str = "share",
) -> Instrument:
    with db.begin() as session:
        instrument = Instrument(
            kind=kind,
            mic=mic,
            ticker=symbol,
            name="Made-up",
            quote_currency=currency,
            quote_unit_scale=1,
            created_at=NOW,
        )
        session.add(instrument)
        session.flush()
        session.add(InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol=symbol))
        instrument_id = instrument.id
    with db() as session:
        return session.get_one(Instrument, instrument_id)


def ref_of(instrument: Instrument) -> InstrumentRef:
    return InstrumentRef(
        instrument.id, instrument.kind, instrument.mic, {"fake": instrument.ticker}
    )


def bar(
    day: date, low: str, high: str, *, open_: str | None = None, volume: int | None = 100
) -> Bar:
    return Bar(
        ts=datetime(day.year, day.month, day.day, tzinfo=UTC),
        open=D(open_ or low),
        high=D(high),
        low=D(low),
        close=D(high),
        volume=volume,
    )


async def keep(
    data: DataLayer,
    fake: FakeProvider,
    instrument: Instrument,
    bars: list[Bar],
    *,
    adjusted_through: date = TODAY,
) -> None:
    """Have ``bars`` stored as the instrument's daily history."""
    fake.set_history(
        instrument.ticker,
        BarSeries(
            symbol=instrument.ticker,
            interval="1d",
            currency=instrument.quote_currency,
            bars=tuple(bars),
            adjusted_through=adjusted_through,
            source="fake",
        ),
    )
    await data.history.get(ref_of(instrument), "1d", DAILY_START, NOW)


def quote(
    instrument: Instrument,
    price: str,
    *,
    prev_close: str | None = None,
    as_of: datetime = NOW,
    currency: str | None = None,
) -> Quote:
    return Quote(
        instrument_id=instrument.id,
        price=D(price),
        currency=currency or instrument.quote_currency,
        prev_close=None if prev_close is None else D(prev_close),
        as_of=as_of,
        market_state=None,
        source="fake",
    )


def action(db: sessionmaker[Session], instrument: Instrument, day: date, **what: object) -> None:
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument.id,
                ex_date=day,
                source="fake",
                status="applied",
                detected_at=NOW,
                **what,
            )
        )


def split(db: sessionmaker[Session], instrument: Instrument, day: date, to: int) -> None:
    action(db, instrument, day, type="split", ratio_from=1, ratio_to=to)


def dividend(
    db: sessionmaker[Session],
    instrument: Instrument,
    day: date,
    amount: str,
    currency: str | None = None,
) -> None:
    action(
        db,
        instrument,
        day,
        type="dividend",
        amount=D(amount),
        currency=currency or instrument.quote_currency,
    )


def history_calls(fake: FakeProvider) -> int:
    return sum(1 for method, _ in fake.calls if method == "get_history")


async def test_figures_come_from_the_quote_and_the_stored_bars(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    await keep(
        data,
        fake,
        zzzk,
        [
            # A day too long ago to count: 366 days before today.
            bar(date(2025, 1, 1), "1", "500"),
            # 365 days before today: the first that counts.
            bar(date(2025, 1, 2), "40", "45"),
            bar(date(2025, 6, 10), "70", "75"),
            bar(TODAY, "59", "61", open_="59.5", volume=1_240_000),
        ],
    )
    asked = history_calls(fake)

    got = await key_figures(data, zzzk, quote(zzzk, "60", prev_close="59.40"))

    assert got == KeyFigures(
        open=D("59.5"),
        previous_close=D("59.40"),
        day_low=D("59"),
        day_high=D("61"),
        year_low=D("40"),
        year_high=D("75"),
        volume=1_240_000,
        dividend_yield=None,
    )
    # Only what is stored was read: no source was asked for the bars again.
    assert history_calls(fake) == asked


async def test_nothing_stored_is_never_fetched_for_the_figures(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    fake.set_history(
        "ZZZK",
        BarSeries(
            symbol="ZZZK",
            interval="1d",
            currency="EUR",
            bars=(bar(TODAY, "59", "61"),),
            adjusted_through=TODAY,
            source="fake",
        ),
    )

    got = await key_figures(data, zzzk, quote(zzzk, "60"))

    assert (got.open, got.year_low, got.year_high) == (None, None, None)
    assert history_calls(fake) == 0


async def test_bars_a_split_is_not_worked_into_yet_are_as_shares_count_today(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    # Stored as adjusted through the 30th; a 2-for-1 came on the 2nd.
    await keep(
        data,
        fake,
        zzzk,
        [bar(date(2025, 12, 30), "100", "130"), bar(TODAY, "118", "122", open_="120", volume=500)],
        adjusted_through=date(2025, 12, 30),
    )
    split(session_factory, zzzk, TODAY, 2)

    got = await key_figures(data, zzzk, quote(zzzk, "60"))

    assert (got.open, got.day_low, got.day_high) == (D("60"), D("59"), D("61"))
    assert (got.year_low, got.year_high, got.volume) == (D("50"), D("65"), 1000)


async def test_a_trailing_yield_counts_a_year_of_dividends_as_shares_count_today(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # 1.20 a share paid before a 2-for-1 split, price now 30: 0.60 / 30 = 0.02.
    zzzs = stock(session_factory, "ZZZS")
    dividend(session_factory, zzzs, date(2025, 3, 1), "1.20")
    split(session_factory, zzzs, date(2025, 6, 1), 2)
    assert (await key_figures(data, zzzs, quote(zzzs, "30"))).dividend_yield == D("0.02")

    # One paid after the split counts as it is, and they add up: (0.60 + 0.30) / 30.
    dividend(session_factory, zzzs, date(2025, 9, 1), "0.30")
    assert (await key_figures(data, zzzs, quote(zzzs, "30"))).dividend_yield == D("0.03")

    # Not one of more than a year ago, nor one whose ex-date is still to come.
    dividend(session_factory, zzzs, date(2025, 1, 1), "9")
    dividend(session_factory, zzzs, date(2026, 1, 3), "9")
    assert (await key_figures(data, zzzs, quote(zzzs, "30"))).dividend_yield == D("0.03")


async def test_the_demo_shares_yield(
    data: DataLayer, session_factory: sessionmaker[Session]
) -> None:
    # DEMO.A: 0.50 on 2025-09-15, after its split of 2025-06-02, price 100.
    demo = stock(session_factory, "DEMO.A", mic=None)
    await data.actions.sync(ref_of(demo))

    got = await key_figures(data, demo, quote(demo, "100"))

    assert got.dividend_yield == D("0.005")


async def test_what_cannot_be_known_is_none(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # No bars and no quote: nothing at all.
    zzzk = stock(session_factory)
    dividend(session_factory, zzzk, date(2025, 9, 1), "0.30")
    assert await key_figures(data, zzzk, None) == NOTHING

    # A quote in another currency than the stock's is no price of it.
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", volume=None)])
    odd = await key_figures(data, zzzk, quote(zzzk, "60", prev_close="59", currency="USD"))
    assert (odd.previous_close, odd.open, odd.dividend_yield) == (None, None, None)
    # The year's range is the bars' own, and needs no quote.
    assert (odd.year_low, odd.year_high) == (D("59"), D("61"))

    # A day's bar with no volume, and no previous close.
    bare = await key_figures(data, zzzk, quote(zzzk, "60"))
    assert (bare.open, bare.volume, bare.previous_close) == (D("59"), None, None)

    # No dividend in the year.
    none_paid = stock(session_factory, "ZZZN")
    assert (await key_figures(data, none_paid, quote(none_paid, "30"))).dividend_yield is None

    # A coin pays none, whatever is stored for it.
    coin = stock(session_factory, "ZZZC-USD", currency="USD", mic=None, kind="crypto")
    dividend(session_factory, coin, date(2025, 9, 1), "1")
    assert (await key_figures(data, coin, quote(coin, "30"))).dividend_yield is None

    # A dividend in another currency than the stock's: no sum can be made.
    mixed = stock(session_factory, "ZZZM")
    dividend(session_factory, mixed, date(2025, 9, 1), "0.30")
    dividend(session_factory, mixed, date(2025, 10, 1), "0.30", "USD")
    assert (await key_figures(data, mixed, quote(mixed, "30"))).dividend_yield is None


async def test_a_volume_of_nothing_is_not_a_figure(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", volume=0)])
    assert (await key_figures(data, zzzk, quote(zzzk, "60"))).volume is None


async def test_the_days_bar_must_be_of_the_quotes_own_day(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    await keep(data, fake, zzzk, [bar(date(2025, 12, 30), "55", "58", open_="56")])

    got = await key_figures(data, zzzk, quote(zzzk, "60", prev_close="57"))

    # The newest bar is of another day than the quote: it is not today's.
    assert (got.open, got.day_low, got.day_high, got.volume) == (None, None, None, None)
    assert (got.year_low, got.year_high, got.previous_close) == (D("55"), D("58"), D("57"))

    # A quote of the 30th itself, from before the market closed that day.
    then = datetime(2025, 12, 30, 15, 0, tzinfo=UTC)
    earlier = await key_figures(data, zzzk, quote(zzzk, "57", as_of=then))
    assert (earlier.open, earlier.day_low, earlier.day_high) == (D("56"), D("55"), D("58"))


async def test_the_quotes_day_is_the_day_at_the_exchange(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # 23:30 UTC on Thursday is 08:30 on Friday in Tokyo.
    zzzj = stock(session_factory, "ZZZJ", currency="JPY", mic="XTKS")
    await keep(data, fake, zzzj, [bar(TODAY, "2490", "2510", open_="2500")])
    late = datetime(2026, 1, 1, 23, 30, tzinfo=UTC)

    got = await key_figures(data, zzzj, quote(zzzj, "2500", as_of=late))

    assert got.open == D("2500")
