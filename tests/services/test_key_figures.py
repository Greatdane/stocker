"""A stock's key figures: what its quote and its stored daily bars say, and the yield
of a year of stored dividends.

The clock stands at 15:00 UTC on Friday 2 January 2026. Every symbol, price, split
and dividend is made up.
"""

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from fractions import Fraction
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import CorporateAction, Instrument, InstrumentSymbol
from stocker.domain.types import Bar, BarSeries, Quote
from stocker.providers.fake import FakeProvider
from stocker.providers.router import InstrumentRef
from stocker.services.alert_eval import SplitToday
from stocker.services.history import DAILY_START
from stocker.services.key_figures import KeyFigures, key_figures
from stocker.services.splits import split_today_of

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)
TODAY = NOW.date()
# When the made-up market closed today: before the bars here are fetched.
CLOSE = NOW - timedelta(minutes=25)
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
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
async def data(
    settings: Settings, session_factory: sessionmaker[Session], clock: FixedClock
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, clock, session_factory)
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
    await data.history.get(ref_of(instrument), "1d", DAILY_START, data.clock.now())


def quote(
    instrument: Instrument,
    price: str,
    *,
    prev_close: str | None = None,
    as_of: datetime = CLOSE,
    currency: str | None = None,
    state: Any = "closed",
) -> Quote:
    return Quote(
        instrument_id=instrument.id,
        price=D(price),
        currency=currency or instrument.quote_currency,
        prev_close=None if prev_close is None else D(prev_close),
        as_of=as_of,
        market_state=state,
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
            # A day too long ago to count: 365 days before today.
            bar(date(2025, 1, 2), "1", "500"),
            # 364 days before today: the first of the 365 that count, today included.
            bar(date(2025, 1, 3), "40", "45"),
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
        day=TODAY,
        day_is_today=True,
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
    assert (got.day, got.day_is_today) == (TODAY, True)


async def test_on_the_day_of_a_split_the_previous_close_is_as_shares_count_today(
    data: DataLayer, session_factory: sessionmaker[Session]
) -> None:
    # T14-c5: the page measures today's change across the split, and names the close it
    # measures from.
    zzzk = stock(session_factory)
    as_given = await key_figures(data, zzzk, quote(zzzk, "61", prev_close="120"))
    assert as_given.previous_close == D("120")

    split(session_factory, zzzk, TODAY, 2)
    old_basis = await key_figures(data, zzzk, quote(zzzk, "61", prev_close="120"))
    new_basis = await key_figures(data, zzzk, quote(zzzk, "61", prev_close="60"))
    assert (old_basis.previous_close, new_basis.previous_close) == (D("60"), D("60"))


@pytest.mark.parametrize("adjusted_through", [date(2025, 12, 30), TODAY])
async def test_the_close_of_before_a_split_is_read_as_shares_count_today(
    data: DataLayer,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    adjusted_through: date,
) -> None:
    # G3 review M2. The last daily bar of before today closed at 120 for a share of
    # yesterday, which is 60 for one of today. It is stored either way: with the split
    # not worked in yet, or fetched again since and worked in.
    zzzk = stock(session_factory)
    worked_in = adjusted_through == TODAY
    await keep(
        data,
        fake,
        zzzk,
        [
            bar(date(2025, 12, 29), "50", "65" if worked_in else "130"),
            bar(date(2025, 12, 30), "50", "60" if worked_in else "120"),
            bar(TODAY, "59", "61"),
        ],
        adjusted_through=adjusted_through,
    )
    split(session_factory, zzzk, TODAY, 2)
    with session_factory() as session:
        found = split_today_of(
            session, zzzk.id, "share", "XETR", NOW, data.exchanges, data.calendars
        )
        assert split_today_of(session, zzzk.id, "crypto", None, NOW, data.exchanges) is None
        # Without the calendars the session before is taken for the day before, the 1st,
        # which has no bar.
        blind = split_today_of(session, zzzk.id, "share", "XETR", NOW, data.exchanges)
    assert blind is not None and blind.close_before is None
    # Frankfurt did not trade on 31 December or 1 January: the session before Friday the
    # 2nd was the 30th. Its day began at 23:00 UTC the evening before.
    assert found == SplitToday(
        Fraction(1, 2), close_before=D("60"), began=datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    )

    # A real fall of 40% to 36, with the source's close on either basis: measured from 60.
    for prev_close in ("120", "60"):
        got = await key_figures(data, zzzk, quote(zzzk, "36", prev_close=prev_close))
        assert got.previous_close == D("60")


async def test_a_bar_older_than_the_session_before_is_not_the_close_of_before(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # G3 re-check N1: the history stopped a week ago, at 37 for a share of today. The
    # stock has gone anywhere since, and that bar says nothing about yesterday's close.
    zzzk = stock(session_factory)
    await keep(
        data,
        fake,
        zzzk,
        [bar(date(2025, 12, 22), "50", "76"), bar(date(2025, 12, 23), "50", "74")],
        adjusted_through=date(2025, 12, 23),
    )
    split(session_factory, zzzk, TODAY, 2)
    with session_factory() as session:
        found = split_today_of(
            session, zzzk.id, "share", "XETR", NOW, data.exchanges, data.calendars
        )
    assert found is not None and (found.factor, found.close_before) == (Fraction(1, 2), None)
    # So a split alone is no move: the source's close is 100 already, the price 102.
    got = await key_figures(data, zzzk, quote(zzzk, "102", prev_close="100"))
    assert got.previous_close == D("100")
    # Where the hours are not known there is no saying which session came before.
    kuwait = stock(session_factory, "ZZZQ", mic="XKUW")
    await keep(data, fake, kuwait, [bar(date(2026, 1, 1), "50", "120")], adjusted_through=TODAY)
    split(session_factory, kuwait, TODAY, 2)
    with session_factory() as session:
        unknown = split_today_of(
            session, kuwait.id, "share", "XKUW", NOW, data.exchanges, data.calendars
        )
    assert unknown is not None and unknown.close_before is None


async def test_with_no_daily_close_stored_there_is_none_to_tell_the_readings_apart(
    data: DataLayer, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    split(session_factory, zzzk, TODAY, 2)
    with session_factory() as session:
        found = split_today_of(session, zzzk.id, "share", "XETR", NOW, data.exchanges)
    assert found is not None and (found.factor, found.close_before) == (Fraction(1, 2), None)


async def test_a_split_of_another_day_leaves_the_previous_close_as_it_is(
    data: DataLayer, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    split(session_factory, zzzk, date(2025, 12, 30), 2)
    got = await key_figures(data, zzzk, quote(zzzk, "61", prev_close="120"))
    assert got.previous_close == D("120")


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

    # Not one of 365 days back, which is the 366th day, nor one whose ex-date is to come.
    dividend(session_factory, zzzs, date(2025, 1, 2), "0.90")
    dividend(session_factory, zzzs, date(2026, 1, 3), "0.90")
    assert (await key_figures(data, zzzs, quote(zzzs, "30"))).dividend_yield == D("0.03")


async def test_the_year_of_dividends_is_365_days_with_today_in_it(
    data: DataLayer, session_factory: sessionmaker[Session]
) -> None:
    # Exactly 365 days back: outside. This is no leap year, so it is the same date last year.
    out = stock(session_factory, "ZZZO")
    dividend(session_factory, out, date(2025, 1, 2), "0.60")
    assert (await key_figures(data, out, quote(out, "30"))).dividend_yield is None

    # 364 days back is the first of the 365, and today is the last.
    first = stock(session_factory, "ZZZF")
    dividend(session_factory, first, date(2025, 1, 3), "0.60")
    dividend(session_factory, first, TODAY, "0.30")
    assert (await key_figures(data, first, quote(first, "30"))).dividend_yield == D("0.03")


async def test_a_dividend_a_hundred_times_out_gives_no_yield(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # Pence stored as pounds: 60 a share on a share that closed at 30 that day.
    wrong = stock(session_factory, "ZZZW")
    await keep(data, fake, wrong, [bar(date(2025, 9, 1), "29", "30")])
    dividend(session_factory, wrong, date(2025, 9, 1), "60")
    dividend(session_factory, wrong, date(2025, 10, 1), "0.30")
    assert (await key_figures(data, wrong, quote(wrong, "30"))).dividend_yield is None

    # With no close for its day it is set beside the price of now.
    bare = stock(session_factory, "ZZZX")
    dividend(session_factory, bare, date(2025, 9, 1), "60")
    assert (await key_figures(data, bare, quote(bare, "30"))).dividend_yield is None

    # And one a hundred times too small is as wrong.
    small = stock(session_factory, "ZZZY")
    dividend(session_factory, small, date(2025, 9, 1), "0.002")
    assert (await key_figures(data, small, quote(small, "30"))).dividend_yield is None


async def test_a_dividend_is_checked_against_the_close_of_its_own_day_as_traded_then(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    # 40 a share when the share stood at 100, before a 10-for-1. Beside the price of
    # now, 12, even a tenth of it would not be believed; beside its own day it is.
    zzzs = stock(session_factory, "ZZZS")
    await keep(data, fake, zzzs, [bar(date(2025, 3, 3), "9.9", "10")])
    dividend(session_factory, zzzs, date(2025, 3, 3), "40")
    split(session_factory, zzzs, date(2025, 6, 2), 10)

    got = await key_figures(data, zzzs, quote(zzzs, "5"))

    # 4 a share of today, over 5.
    assert got.dividend_yield == D("0.8")


async def test_a_bar_from_the_middle_of_the_day_is_widened_by_a_later_price(
    data: DataLayer,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
) -> None:
    zzzk = stock(session_factory)
    # Fetched at 10:00: the day so far.
    clock.moment = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", open_="59.5", volume=400)])
    clock.moment = NOW

    # The market is open and the price has gone above that morning's high.
    above = await key_figures(data, zzzk, quote(zzzk, "62", as_of=NOW, state="regular"))
    assert (above.open, above.day_low, above.day_high) == (D("59.5"), D("59"), D("62"))
    # How many changed hands by ten is not how many did today.
    assert above.volume is None
    below = await key_figures(data, zzzk, quote(zzzk, "58.5", as_of=NOW, state="regular"))
    assert (below.day_low, below.day_high, below.volume) == (D("58.5"), D("61"), None)
    # A source that does not say where the market is in its day: the same.
    unsaid = await key_figures(data, zzzk, quote(zzzk, "62", as_of=NOW, state=None))
    assert (unsaid.day_high, unsaid.volume) == (D("62"), None)

    # Closed since, and the bar is still the morning's: it is not the whole day's.
    closed = await key_figures(data, zzzk, quote(zzzk, "62", as_of=CLOSE))
    assert (closed.day_low, closed.day_high, closed.volume) == (D("59"), D("62"), None)


async def test_an_answer_with_no_bars_does_not_make_a_mornings_bar_the_whole_day(
    data: DataLayer,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
) -> None:
    zzzk = stock(session_factory)
    morning = datetime(2026, 1, 2, 10, 0, tzinfo=UTC)
    clock.moment = morning
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", open_="59.5", volume=400)])

    # After the close the source answers, but with nothing: the morning's bar is all there is.
    clock.moment = NOW
    await keep(data, fake, zzzk, [])
    await data.history.refresh(ref_of(zzzk), "1d")
    assert data.history.answered_at(zzzk.id, "1d") == morning

    got = await key_figures(data, zzzk, quote(zzzk, "62"))
    assert (got.day_low, got.day_high, got.volume) == (D("59"), D("62"), None)


async def test_when_a_source_answered_is_read_before_the_bars_it_vouches_for(
    data: DataLayer,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fetch that ends between the two reads then leaves the bars newer than the time
    # says, never a time that vouches for bars older than it.
    zzzk = stock(session_factory)
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61")])
    read: list[str] = []
    history = data.history
    stored_bars, answered_at = history.stored_bars, history.answered_at

    def bars_read(*args: Any) -> list[Bar]:
        read.append("bars")
        return stored_bars(*args)

    def time_read(*args: Any) -> datetime | None:
        read.append("answered")
        return answered_at(*args)

    monkeypatch.setattr(history, "stored_bars", bars_read)
    monkeypatch.setattr(history, "answered_at", time_read)
    await key_figures(data, zzzk, quote(zzzk, "60"))
    assert read == ["answered", "bars"]


async def test_a_bar_answered_after_the_close_is_the_days_own(
    data: DataLayer, fake: FakeProvider, session_factory: sessionmaker[Session]
) -> None:
    zzzk = stock(session_factory)
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", volume=400)])

    # The closing price is within it, and nothing is widened by anything.
    got = await key_figures(data, zzzk, quote(zzzk, "60"))
    assert (got.day_low, got.day_high, got.volume) == (D("59"), D("61"), 400)


async def test_on_a_saturday_the_days_figures_are_fridays_and_say_so(
    data: DataLayer,
    fake: FakeProvider,
    session_factory: sessionmaker[Session],
    clock: FixedClock,
) -> None:
    zzzk = stock(session_factory)
    clock.moment = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
    await keep(data, fake, zzzk, [bar(TODAY, "59", "61", volume=400)])

    got = await key_figures(data, zzzk, quote(zzzk, "60"))

    assert (got.day, got.day_is_today) == (TODAY, False)
    assert (got.day_low, got.day_high, got.volume) == (D("59"), D("61"), 400)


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
