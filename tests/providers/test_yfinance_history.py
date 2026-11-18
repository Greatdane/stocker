"""Price history, splits and dividends from Yahoo, with yfinance replaced by the stubs
in ``yahoo_stubs``.

Nothing here touches the network and every value is made up. A price written with
many digits, such as ``74.19999694824219``, is what a float32 (here 74.2) becomes
when widened to a double: that is how Yahoo's chart sends every price.
"""

import asyncio
import logging
import struct
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar

import curl_cffi.requests.exceptions as curl_errors
import pandas as pd
import pytest
import yfinance
from contract import floats_in
from yahoo_stubs import TRADED, Stub, StubYahoo, from_the_session
from yfinance.data import YfData
from yfinance.exceptions import YFRateLimitError

from stocker.domain.types import Bar, Dividend, Interval, QuoteRequest, Split
from stocker.providers.base import (
    DividendsProvider,
    HistoryProvider,
    ProviderUnavailable,
    RateLimited,
    SplitsProvider,
    SymbolNotSupported,
)
from stocker.providers.market import yahoo_session, yfinance_provider
from stocker.providers.market.yfinance_provider import (
    ACTIONS_KEPT,
    INTRADAY_REACH,
    SPEC,
    YFinanceProvider,
)
from stocker.providers.ratelimit import LocallyThrottled

# The provider's clock: 14:00 UTC on Sunday 15 November 2026.
NOW = datetime.fromtimestamp(TRADED, UTC) + timedelta(days=2)
START = datetime(2026, 11, 1, tzinfo=UTC)
END = NOW
BATCH_SIZE = 50
LOGGER = "stocker.providers.market.yfinance_provider"


def float32(number: float) -> float:
    """``number`` as Yahoo's chart sends it: a float32 widened to a double."""
    widened: float = struct.unpack("f", struct.pack("f", number))[0]
    return widened


class FixedClock:
    def __init__(self) -> None:
        # A test that needs time to pass sets this.
        self.moment = NOW

    def now(self) -> datetime:
        return self.moment


class CountingThrottle:
    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> None:
        self.count += 1


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> StubYahoo:
    """The batched call, which is asked what a symbol is when its chart did not come."""
    yahoo = StubYahoo()
    yahoo.install(monkeypatch)
    return yahoo


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch, yahoo: StubYahoo) -> Stub:
    stub = Stub()
    stub.install(monkeypatch)
    return stub


@pytest.fixture
def throttle() -> CountingThrottle:
    return CountingThrottle()


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def provider(
    clock: FixedClock, throttle: CountingThrottle, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> YFinanceProvider:
    monkeypatch.setattr(yahoo_session, "_fallback_warned", False)
    monkeypatch.setattr(yahoo_session, "_frame_warned", False)
    return YFinanceProvider(clock, throttle, batch_size=BATCH_SIZE)


def known(yahoo: StubYahoo, symbol: str, currency: str = "USD") -> None:
    """Make Yahoo know ``symbol`` when asked what it is."""
    yahoo.add(symbol, quoteType="EQUITY", currency=currency, longName="Made-up Company")


def warnings_in(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------------------


async def test_daily_bars_are_split_adjusted_closes_in_major_units(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    stub.add_history(
        "ZZZP.L",
        currency="GBp",
        price_hint=2,
        tz="Europe/London",
        rows=[
            # The last value is the adjusted close, which must be ignored.
            ("2026-11-10", 73.0, 75.5, 72.25, 74.19999694824219, 1000, 55.0),
            ("2026-11-11", 74.5, 76.0, 74.0, 75.0, 1200, 56.0),
        ],
    )
    series = await provider.get_history("ZZZP.L", "1d", START, END)
    assert series.currency == "GBP" and series.source == "yfinance"
    assert series.adjusted_through == clock.now().date()
    assert (series.symbol, series.interval) == ("ZZZP.L", "1d")
    assert series.bars[0] == Bar(
        ts=datetime(2026, 11, 10, tzinfo=UTC),
        open=Decimal("0.73"),
        high=Decimal("0.755"),
        low=Decimal("0.7225"),
        close=Decimal("0.742"),
        volume=1000,
    )
    assert series.bars[1] == Bar(
        ts=datetime(2026, 11, 11, tzinfo=UTC),
        open=Decimal("0.745"),
        high=Decimal("0.76"),
        low=Decimal("0.74"),
        close=Decimal("0.75"),
        volume=1200,
    )
    assert len(series.bars) == 2
    assert stub.history_kwargs["auto_adjust"] is False


async def test_history_is_asked_for_unadjusted_for_dividends_and_without_extras(
    provider: YFinanceProvider, stub: Stub, throttle: CountingThrottle
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    await provider.get_history("ZZZT", "1d", START, END)
    assert stub.history_calls == [
        (
            "ZZZT",
            {
                # Whole days, the last one included: yfinance stops before its ``end``.
                "start": date(2026, 11, 1),
                "end": date(2026, 11, 16),
                "interval": "1d",
                "auto_adjust": False,
                "actions": False,
                "prepost": False,
                "repair": False,
            },
        )
    ]
    # One turn, and the metadata is what that one download left behind.
    assert throttle.count == 1 and stub.metadata_reads == ["ZZZT"]


async def test_nothing_that_leaves_is_a_float(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        rows=[("2026-11-10", 12.1, 12.5, 12.0, float32(12.34), 1000)],
    )
    series = await provider.get_history("ZZZT", "1d", START, END)
    assert floats_in(series) == []
    bar = series.bars[0]
    for value in (bar.open, bar.high, bar.low, bar.close):
        assert type(value) is Decimal
    assert type(bar.volume) is int and type(bar.ts) is datetime and bar.ts.tzinfo is UTC
    assert bar.close == Decimal("12.34")


@pytest.mark.parametrize("close", [None, 0.0, -3.0, float("inf")])
async def test_a_day_without_a_close_is_a_gap_not_a_zero(
    provider: YFinanceProvider, stub: Stub, close: float | None
) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        rows=[
            ("2026-11-10", 12.0, 12.5, 11.5, 12.25, 100),
            ("2026-11-11", 12.0, 12.5, 11.5, close, 100),
            ("2026-11-12", 13.0, 13.5, 12.5, 13.25, 100),
        ],
    )
    series = await provider.get_history("ZZZT", "1d", START, END)
    assert [bar.ts.day for bar in series.bars] == [10, 12]
    assert [bar.close for bar in series.bars] == [Decimal("12.25"), Decimal("13.25")]


async def test_missing_open_high_low_take_the_close(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        rows=[
            ("2026-11-10", None, None, None, 12.25, 100),
            ("2026-11-11", 0.0, -1.0, float("nan"), 12.5, 100),
        ],
    )
    series = await provider.get_history("ZZZT", "1d", START, END)
    for bar, close in zip(series.bars, (Decimal("12.25"), Decimal("12.5")), strict=True):
        assert (bar.open, bar.high, bar.low, bar.close) == (close, close, close, close)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        # (open, high, low, close) -> the same, with the high and the low around the rest.
        ((12.0, None, None, 12.5), ("12", "12.5", "12", "12.5")),
        ((12.5, None, None, 12.0), ("12.5", "12.5", "12", "12")),
        ((12.0, 12.25, 12.1, 12.5), ("12", "12.5", "12", "12.5")),
        ((None, 13.0, 11.0, 12.5), ("12.5", "13", "11", "12.5")),
    ],
)
async def test_the_high_and_the_low_always_hold_the_open_and_the_close(
    provider: YFinanceProvider,
    stub: Stub,
    row: tuple[float | None, ...],
    expected: tuple[str, ...],
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", *row, 100)])
    bar = (await provider.get_history("ZZZT", "1d", START, END)).bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == tuple(Decimal(x) for x in expected)


async def test_missing_volume_is_none(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        rows=[
            ("2026-11-10", 12.0, 12.5, 11.5, 12.25, None),
            ("2026-11-11", 12.0, 12.5, 11.5, 12.25, 0),
            ("2026-11-12", 12.0, 12.5, 11.5, 12.25, 1500.0),
            ("2026-11-13", 12.0, 12.5, 11.5, 12.25, -5),
        ],
    )
    series = await provider.get_history("ZZZT", "1d", START, END)
    assert [bar.volume for bar in series.bars] == [None, 0, 1500, None]


async def test_a_volume_yfinance_counted_is_a_plain_int(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "ZZZT", currency="USD", rows=[("2026-11-10", 12.0, 12.5, 11.5, 12.25, 3_000_000_000)]
    )
    bar = (await provider.get_history("ZZZT", "1d", START, END)).bars[0]
    assert bar.volume == 3_000_000_000 and type(bar.volume) is int


async def test_tokyo_daily_bar_keeps_its_local_date(provider: YFinanceProvider, stub: Stub) -> None:
    # Midnight on the 13th in Tokyo is 15:00 on the 12th in UTC.
    stub.add_history(
        "9999.T",
        currency="JPY",
        tz="Asia/Tokyo",
        rows=[("2026-11-13", 2800.0, 2850.0, 2790.0, 2845.5, 100)],
    )
    series = await provider.get_history("9999.T", "1d", START, END)
    assert [bar.ts for bar in series.bars] == [datetime(2026, 11, 13, tzinfo=UTC)]
    assert series.bars[0].close == Decimal("2845.5") and series.currency == "JPY"


@pytest.mark.parametrize("zone", ["Pacific/Auckland", "Asia/Tokyo", "America/Los_Angeles", "UTC"])
async def test_the_first_and_the_last_day_asked_for_are_served_wherever_the_exchange_is(
    provider: YFinanceProvider, stub: Stub, zone: str
) -> None:
    days = ["2026-11-01", "2026-11-02", "2026-11-12", "2026-11-13", "2026-11-14"]
    stub.add_history(
        "ZZZT", currency="USD", tz=zone, rows=[(day, 1.0, 1.0, 1.0, 1.0, 1) for day in days]
    )
    series = await provider.get_history(
        "ZZZT", "1d", datetime(2026, 11, 2, tzinfo=UTC), datetime(2026, 11, 13, tzinfo=UTC)
    )
    assert [bar.ts.day for bar in series.bars] == [2, 12, 13]


async def test_a_daily_bar_before_the_start_or_after_the_end_is_left_out(
    provider: YFinanceProvider, stub: Stub
) -> None:
    days = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]
    stub.add_history("ZZZT", currency="USD", rows=[(day, 1.0, 1.0, 1.0, 1.0, 1) for day in days])
    # A bar is its day's midnight in UTC, and the 10th's is before noon on the 10th.
    series = await provider.get_history(
        "ZZZT", "1d", datetime(2026, 11, 10, 12, tzinfo=UTC), datetime(2026, 11, 12, tzinfo=UTC)
    )
    assert [bar.ts.day for bar in series.bars] == [11, 12]


async def test_intraday_bars_are_utc_moments(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        interval="5m",
        rows=[
            ("2026-11-13 09:30", 12.0, 12.5, 11.5, 12.25, 100),
            ("2026-11-13 09:35", 12.25, 12.75, 12.0, 12.5, 200),
        ],
    )
    start = datetime(2026, 11, 13, tzinfo=UTC)
    series = await provider.get_history("ZZZT", "5m", start, END)
    # New York is five hours behind UTC in November.
    assert [bar.ts for bar in series.bars] == [
        datetime(2026, 11, 13, 14, 30, tzinfo=UTC),
        datetime(2026, 11, 13, 14, 35, tzinfo=UTC),
    ]
    assert series.interval == "5m"
    assert all(type(bar.ts) is datetime and bar.ts.tzinfo is UTC for bar in series.bars)
    # Moments, as they were asked for.
    assert stub.history_kwargs["start"] == start and stub.history_kwargs["end"] == END
    assert stub.history_kwargs["interval"] == "5m"
    assert stub.history_kwargs["prepost"] is False


@pytest.mark.parametrize("interval", ["5m", "30m"])
async def test_intraday_start_is_clamped_to_59_days(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock, interval: Interval
) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        interval=interval,
        rows=[("2026-11-13 09:30", 12.0, 12.5, 11.5, 12.25, 100)],
    )
    series = await provider.get_history("ZZZT", interval, NOW - timedelta(days=90), END)
    assert timedelta(days=59) == INTRADAY_REACH
    assert stub.history_kwargs["start"] == clock.now() - timedelta(days=59)
    assert len(series.bars) == 1

    # A start that Yahoo still serves is left alone.
    await provider.get_history("ZZZT", interval, NOW - timedelta(days=58), END)
    assert stub.history_kwargs["start"] == NOW - timedelta(days=58)


async def test_a_daily_start_is_never_clamped(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2020-03-02", 1.0, 1.0, 1.0, 1.0, 1)])
    series = await provider.get_history("ZZZT", "1d", datetime(2020, 1, 1, tzinfo=UTC), END)
    assert stub.history_kwargs["start"] == date(2020, 1, 1)
    assert [bar.ts for bar in series.bars] == [datetime(2020, 3, 2, tzinfo=UTC)]


async def test_an_intraday_window_older_than_yahoo_serves_is_empty_and_asks_for_no_chart(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, throttle: CountingThrottle
) -> None:
    known(yahoo, "ZZZP.L", currency="GBp")
    series = await provider.get_history(
        "ZZZP.L", "5m", NOW - timedelta(days=90), NOW - timedelta(days=80)
    )
    assert series.bars == () and series.currency == "GBP"
    assert (series.symbol, series.interval, series.source) == ("ZZZP.L", "5m", "yfinance")
    # What the symbol is, and so its currency, was the one thing asked.
    assert stub.history_calls == [] and yahoo.requests == 1 and throttle.count == 1

    with pytest.raises(SymbolNotSupported):
        await provider.get_history("NOPE", "5m", NOW - timedelta(days=90), NOW - timedelta(days=80))
    assert stub.history_calls == []


async def test_a_start_after_the_end_is_empty(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZT")
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    series = await provider.get_history("ZZZT", "1d", END, START)
    assert series.bars == () and series.currency == "USD"
    assert stub.history_calls == []


async def test_crypto_bars_keep_their_digits(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZ-USD",
        currency="USD",
        price_hint=8,
        tz="UTC",
        rows=[("2026-11-10", 0.0000042, 0.0000044, 0.0000041, 0.00000433, 123456789012)],
    )
    series = await provider.get_history("ZZZ-USD", "1d", START, END)
    bar = series.bars[0]
    assert bar.close == Decimal("0.00000433") and str(bar.close) == "0.00000433"
    assert (bar.open, bar.high, bar.low) == (
        Decimal("0.0000042"),
        Decimal("0.0000044"),
        Decimal("0.0000041"),
    )
    assert bar.volume == 123456789012


async def test_a_price_that_splits_made_finer_than_the_hint_is_not_rounded_to_it(
    provider: YFinanceProvider, stub: Stub
) -> None:
    # A close of 12.0535 before two splits of ten for one, as Yahoo then sends it.
    stub.add_history(
        "ZZZT",
        currency="USD",
        price_hint=2,
        rows=[
            (
                "2001-03-02",
                float32(0.1198),
                float32(0.1250),
                float32(0.004),
                float32(0.120535),
                100,
            ),
            ("2001-03-05", float32(17.192667), float32(17.5), float32(17.0), float32(17.25), 100),
        ],
    )
    series = await provider.get_history("ZZZT", "1d", datetime(2001, 1, 1, tzinfo=UTC), END)
    first, second = series.bars
    assert (first.open, first.high, first.low, first.close) == (
        Decimal("0.1198"),
        Decimal("0.125"),
        Decimal("0.004"),
        Decimal("0.120535"),
    )
    assert (second.open, second.close) == (Decimal("17.192667"), Decimal("17.25"))


async def test_fils_become_dinars(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_history(
        "ZZZ.KW",
        currency="KWF",
        tz="Asia/Kuwait",
        rows=[("2026-11-10", 1010.0, 1015.0, 1005.0, 1012.0, 100)],
    )
    series = await provider.get_history("ZZZ.KW", "1d", START, END)
    assert series.currency == "KWD"
    assert series.bars[0].close == Decimal("1.012") and series.bars[0].low == Decimal("1.005")


@pytest.mark.parametrize("currency", ["XQZ", "GBx", "usd", "", 826])
async def test_history_in_a_currency_stocker_cannot_price_in_is_unsupported(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, currency: Any
) -> None:
    stub.add_history("ZZZT", currency=currency, rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    with pytest.raises(SymbolNotSupported):
        await provider.get_history("ZZZT", "1d", START, END)
    # Yahoo said what the currency is: there is nothing more to ask.
    assert yahoo.requests == 0


async def test_empty_history_is_an_empty_series(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, clock: FixedClock
) -> None:
    stub.add_history("ZZZP.L", currency="GBp", rows=[])
    series = await provider.get_history("ZZZP.L", "1d", START, END)
    assert series.bars == () and series.currency == "GBP"
    assert series.adjusted_through == clock.now().date()
    assert yahoo.requests == 0

    # Bars there are, and none of them in the days asked for.
    stub.add_history("ZZZT", currency="USD", rows=[("2026-10-01", 1.0, 1.0, 1.0, 1.0, 1)])
    assert (await provider.get_history("ZZZT", "1d", START, END)).bars == ()


async def test_unknown_symbol_history_is_unsupported(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, throttle: CountingThrottle
) -> None:
    with pytest.raises(SymbolNotSupported):
        await provider.get_history("NOPE", "1d", START, END)
    # yfinance hides why no chart came, so Yahoo was asked what the symbol is.
    assert len(stub.history_calls) == 1 and yahoo.asked() == [["NOPE"]]
    assert throttle.count == 2


async def test_a_chart_that_did_not_come_for_a_symbol_yahoo_knows_is_an_outage_not_a_gap(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZT")
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.lose_chart("ZZZT")
    with pytest.raises(ProviderUnavailable) as raised:
        await provider.get_history("ZZZT", "1d", START, END)
    assert not isinstance(raised.value, SymbolNotSupported)
    assert yahoo.requests == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (YFRateLimitError(), RateLimited),
        (ConnectionError("no route to the made-up host"), ProviderUnavailable),
        (curl_errors.Timeout("slow"), ProviderUnavailable),
    ],
)
async def test_when_no_chart_came_and_yahoo_cannot_say_what_the_symbol_is(
    provider: YFinanceProvider,
    stub: Stub,
    yahoo: StubYahoo,
    error: Exception,
    expected: type[Exception],
) -> None:
    stub.lose_chart("ZZZT")
    yahoo.error = error
    with pytest.raises(expected):
        await provider.get_history("ZZZT", "1d", START, END)
    with pytest.raises(expected):
        await provider.get_splits("ZZZT")
    with pytest.raises(expected):
        await provider.get_dividends("ZZZT")


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("no route to the made-up host"),
        TimeoutError("slow"),
        curl_errors.ConnectionError("refused"),
        # Whatever yfinance raises while reading a chart says nothing about the symbol:
        # for a symbol Yahoo does not know it raises nothing at all.
        KeyError("instrumentType"),
        ValueError("no JSON"),
        IndexError("list index out of range"),
        TypeError("'NoneType' object is not subscriptable"),
        from_the_session(KeyError("value")),
        RuntimeError("anything else"),
    ],
)
async def test_an_error_while_fetching_is_an_outage_never_an_unknown_symbol(
    provider: YFinanceProvider,
    stub: Stub,
    yahoo: StubYahoo,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.add_actions("ZZZT", currency="USD", dividends=[("2026-06-05", 0.5)], splits=[])
    stub.fail("ZZZT", error)
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    for ask in (
        lambda: provider.get_history("ZZZT", "1d", START, END),
        lambda: provider.get_history("ZZZT", "5m", START, END),
        lambda: provider.get_splits("ZZZT"),
        lambda: provider.get_dividends("ZZZT"),
    ):
        with pytest.raises(ProviderUnavailable) as raised:
            await ask()
        assert not isinstance(raised.value, SymbolNotSupported | RateLimited)
    assert yahoo.requests == 0
    # What was really raised is in the log, for whoever has to find out.
    assert any(type(error).__name__ in r.getMessage() for r in caplog.records)
    assert warnings_in(caplog) == []


async def test_a_refusal_is_rate_limited(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.fail("ZZZT", YFRateLimitError())
    for ask in (
        lambda: provider.get_history("ZZZT", "1d", START, END),
        lambda: provider.get_splits("ZZZT"),
        lambda: provider.get_dividends("ZZZT"),
    ):
        with pytest.raises(RateLimited) as raised:
            await ask()
        assert not isinstance(raised.value, LocallyThrottled)
    assert yahoo.requests == 0


async def test_a_throttle_that_refuses_sends_nothing(stub: Stub, yahoo: StubYahoo) -> None:
    async def throttle() -> None:
        raise LocallyThrottled("yfinance is not asked again yet")

    provider = YFinanceProvider(FixedClock(), throttle, batch_size=BATCH_SIZE)
    with pytest.raises(LocallyThrottled):
        await provider.get_history("ZZZT", "1d", START, END)
    with pytest.raises(LocallyThrottled):
        await provider.get_splits("ZZZT")
    with pytest.raises(LocallyThrottled):
        await provider.get_dividends("ZZZT")
    assert stub.history_calls == [] and stub.actions_reads == 0 and yahoo.requests == 0


async def test_without_a_throttle_history_and_actions_are_still_fetched(stub: Stub) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.add_actions("ZZZT", currency="USD", dividends=[("2026-06-05", 0.5)], splits=[])
    provider = YFinanceProvider(FixedClock(), batch_size=BATCH_SIZE)
    assert len((await provider.get_history("ZZZT", "1d", START, END)).bars) == 1
    assert len(await provider.get_dividends("ZZZT")) == 1


async def test_bars_come_out_in_order_each_moment_once(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history(
        "ZZZT",
        currency="USD",
        rows=[
            ("2026-11-12", 3.0, 3.0, 3.0, 3.0, 3),
            ("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1),
            ("2026-11-12", 9.0, 9.0, 9.0, 9.0, 9),
            ("2026-11-11", 2.0, 2.0, 2.0, 2.0, 2),
        ],
    )
    series = await provider.get_history("ZZZT", "1d", START, END)
    assert [(bar.ts.day, bar.close) for bar in series.bars] == [
        (10, Decimal(1)),
        (11, Decimal(2)),
        (12, Decimal(3)),
    ]


async def test_a_bar_from_the_future_is_not_believed(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    later = NOW + timedelta(days=30)
    # It is the 15th here and in London, and already the 16th in Auckland.
    for symbol, zone in (("ZZZP.L", "Europe/London"), ("ZZZ.NZ", "Pacific/Auckland")):
        stub.add_history(
            symbol,
            currency="USD",
            tz=zone,
            rows=[(f"2026-11-{day}", 1.0, 1.0, 1.0, 1.0, 1) for day in (13, 15, 16, 17)],
        )
    london = await provider.get_history("ZZZP.L", "1d", START, later)
    assert [bar.ts.day for bar in london.bars] == [13, 15]
    auckland = await provider.get_history("ZZZ.NZ", "1d", START, later)
    assert [bar.ts.day for bar in auckland.bars] == [13, 15, 16]

    stub.add_history(
        "ZZZT",
        currency="USD",
        tz="UTC",
        interval="5m",
        rows=[
            ("2026-11-15 13:55", 1.0, 1.0, 1.0, 1.0, 1),
            ("2026-11-15 14:04", 2.0, 2.0, 2.0, 2.0, 1),
            ("2026-11-15 14:06", 3.0, 3.0, 3.0, 3.0, 1),
        ],
    )
    series = await provider.get_history("ZZZT", "5m", START, later)
    assert [bar.close for bar in series.bars] == [Decimal(1), Decimal(2)]


async def test_a_start_at_the_first_second_of_1970_still_fetches_everything(
    provider: YFinanceProvider, stub: Stub
) -> None:
    # yfinance takes that second for "no start" and would begin a month before the end.
    stub.add_history(
        "ZZZ-USD",
        currency="USD",
        tz="UTC",
        rows=[("2001-03-02", 1.0, 1.0, 1.0, 1.0, 1), ("2026-11-10", 2.0, 2.0, 2.0, 2.0, 1)],
    )
    series = await provider.get_history("ZZZ-USD", "1d", datetime(1970, 1, 1, tzinfo=UTC), END)
    assert [bar.ts.year for bar in series.bars] == [2001, 2026]
    assert stub.history_kwargs["start"] == date(1969, 12, 31)


async def test_history_without_a_time_zone_is_not_an_answer(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_history("ZZZT", currency="USD", tz=None, rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    with pytest.raises(ProviderUnavailable):
        await provider.get_history("ZZZT", "1d", START, END)


async def test_history_is_fetched_anew_every_time(
    provider: YFinanceProvider, stub: Stub, throttle: CountingThrottle
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    await provider.get_history("ZZZT", "1d", START, END)
    await provider.get_history("ZZZT", "1d", START, END)
    assert len(stub.history_calls) == 2 and throttle.count == 2


async def test_no_time_zone_found_is_an_outage_not_an_empty_series(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZT")
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.add_actions("ZZZT", currency="USD", dividends=[("2026-06-05", 0.5)], splits=[])
    stub.lose_time_zone("ZZZT")
    for ask in (
        lambda: provider.get_history("ZZZT", "1d", START, END),
        lambda: provider.get_history("ZZZT", "5m", START, END),
        lambda: provider.get_splits("ZZZT"),
        lambda: provider.get_dividends("ZZZT"),
    ):
        with pytest.raises(ProviderUnavailable) as raised:
            await ask()
        assert not isinstance(raised.value, SymbolNotSupported)

    # Nothing was kept as "no splits, no dividends": found again, they are fetched.
    stub.zoneless.clear()
    reads = stub.actions_reads
    assert len(await provider.get_dividends("ZZZT")) == 1
    assert stub.actions_reads == reads + 1
    assert len((await provider.get_history("ZZZT", "1d", START, END)).bars) == 1


async def test_no_time_zone_found_for_a_symbol_yahoo_does_not_know_is_unsupported(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    stub.add_history("NOPE", currency="USD", rows=[])
    stub.lose_time_zone("NOPE")
    with pytest.raises(SymbolNotSupported):
        await provider.get_history("NOPE", "1d", START, END)


@pytest.mark.parametrize(
    ("zone", "moment", "today"),
    [
        # 21:00 in New York on the 12th: the 13th has begun in UTC, and not there.
        ("America/New_York", datetime(2026, 11, 13, 2, 0, tzinfo=UTC), date(2026, 11, 12)),
        ("America/New_York", datetime(2026, 11, 13, 4, 55, tzinfo=UTC), date(2026, 11, 13)),
        # 09:00 in Auckland on the 14th: still the 13th in UTC.
        ("Pacific/Auckland", datetime(2026, 11, 13, 20, 0, tzinfo=UTC), date(2026, 11, 14)),
        ("Europe/London", datetime(2026, 11, 13, 20, 0, tzinfo=UTC), date(2026, 11, 13)),
    ],
)
async def test_history_is_adjusted_through_the_day_it_is_at_the_exchange(
    provider: YFinanceProvider,
    stub: Stub,
    clock: FixedClock,
    zone: str,
    moment: datetime,
    today: date,
) -> None:
    clock.moment = moment
    stub.add_history("ZZZT", currency="USD", tz=zone, rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    # A split that goes ex on the 13th.
    stub.add_actions("ZZZT", currency="USD", tz=zone, dividends=[], splits=[("2026-11-13", 2.0)])
    series = await provider.get_history("ZZZT", "1d", START, moment)
    assert series.adjusted_through == today
    # The one rule for both: a series is adjusted through a split's day exactly when
    # that split is given as having happened.
    happened = [split.ex_date for split in await provider.get_splits("ZZZT")]
    assert (happened == [date(2026, 11, 13)]) is (series.adjusted_through >= date(2026, 11, 13))

    # With no bar to show the zone, the metadata names it.
    stub.add_history("ZZZT", currency="USD", tz=zone, rows=[])
    assert (await provider.get_history("ZZZT", "1d", START, moment)).adjusted_through == today


async def test_with_no_exchange_known_history_is_adjusted_through_the_earliest_today(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, clock: FixedClock
) -> None:
    known(yahoo, "ZZZT")
    # 09:00 UTC on the 13th: the 12th still, far enough west.
    clock.moment = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
    series = await provider.get_history("ZZZT", "1d", END, START)
    assert series.bars == () and series.adjusted_through == date(2026, 11, 12)


async def test_a_frame_that_cannot_be_read_is_an_outage_and_is_said_once(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    chart = stub.charts["ZZZT", "1d"]
    # A yfinance that calls the column something else.
    chart.frame = chart.frame.rename(columns={"Close": "Last"})
    stub.add_actions("ZZZT", currency="USD", tz=None, dividends=[("2026-06-05", 0.5)], splits=[])
    for ask in (
        lambda: provider.get_history("ZZZT", "1d", START, END),
        lambda: provider.get_dividends("ZZZT"),
        lambda: provider.get_history("ZZZT", "1d", START, END),
    ):
        with pytest.raises(ProviderUnavailable) as raised:
            await ask()
        assert not isinstance(raised.value, SymbolNotSupported | RateLimited)
    said = warnings_in(caplog)
    assert len(said) == 1 and "yfinance may have changed" in said[0] and "Close" in said[0]
    assert yahoo.requests == 0


async def test_a_frame_yfinance_cannot_even_take_apart_is_said_too(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    class Odd:
        """A frame whose columns no longer answer as they did."""

        index: ClassVar[list[Any]] = [1]

        @property
        def columns(self) -> Any:
            raise KeyError("columns")

    stub.add_actions("ZZZT", currency="USD", dividends=[("2026-06-05", 0.5)], splits=[])
    stub.actions["ZZZT"] = Odd()  # type: ignore[assignment]
    with pytest.raises(ProviderUnavailable):
        await provider.get_splits("ZZZT")
    said = warnings_in(caplog)
    assert len(said) == 1 and "KeyError" in said[0]


async def test_an_outage_is_not_said_to_be_a_changed_yfinance(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_history("ZZZT", currency="USD", rows=[("2026-11-10", 1.0, 1.0, 1.0, 1.0, 1)])
    stub.fail("ZZZT", KeyError("chart"))
    with pytest.raises(ProviderUnavailable):
        await provider.get_history("ZZZT", "1d", START, END)
    assert warnings_in(caplog) == []


async def test_the_high_and_the_low_hold_the_rest_among_neighbouring_float32s(
    provider: YFinanceProvider, stub: Stub
) -> None:
    def above(number: float, steps: int) -> float:
        bits: int = struct.unpack("I", struct.pack("f", number))[0]
        moved: float = struct.unpack("f", struct.pack("I", bits + steps))[0]
        return moved

    rows = []
    for n, base in enumerate([123456.8, 0.0000043, 17.19, 9999.99]):
        low = float32(base)
        for step in range(6):
            day = f"2026-10-{1 + n * 7 + step:02d}"
            rows.append(
                (
                    day,
                    above(low, step + 1),
                    above(low, step + 3),
                    above(low, step),
                    above(low, 2),
                    1,
                )
            )
    stub.add_history("ZZZT", currency="USD", rows=rows)
    series = await provider.get_history("ZZZT", "1d", datetime(2026, 9, 1, tzinfo=UTC), END)
    assert len(series.bars) == len(rows)
    for bar in series.bars:
        assert bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high


# ---------------------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (4.0, (1, 4)),
        (0.1, (10, 1)),
        (1.5, (2, 3)),
        (0.05, (20, 1)),
        (3.0, (1, 3)),
        (6 / 11, (11, 6)),
    ],
)
async def test_split_ratios(
    provider: YFinanceProvider, stub: Stub, value: float, expected: tuple[int, int]
) -> None:
    stub.add_actions("ZZZT", currency="USD", dividends=[], splits=[("2025-06-02", value)])
    splits = await provider.get_splits("ZZZT")
    assert splits == [
        Split(
            ex_date=date(2025, 6, 2),
            ratio_from=expected[0],
            ratio_to=expected[1],
            source="yfinance",
        )
    ]
    assert type(splits[0].ratio_from) is int and type(splits[0].ratio_to) is int
    assert type(splits[0].ex_date) is date
    # A split is a count of shares: it is in no currency.
    assert not hasattr(splits[0], "currency")
    assert floats_in(splits) == []


async def test_splits_skip_noise_and_honour_since(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_actions(
        "ZZZT",
        currency="USD",
        # A day with a dividend has 0 in the column of splits.
        dividends=[("2024-03-01", 0.5)],
        splits=[
            ("2020-01-02", 2.0),
            ("2021-01-04", None),
            ("2022-01-03", 0.0),
            ("2023-01-02", 1.0),
            ("2023-06-01", -2.0),
            ("2025-06-02", 0.5),
        ],
    )
    splits = await provider.get_splits("ZZZT")
    assert [(s.ex_date, s.ratio_from, s.ratio_to) for s in splits] == [
        (date(2020, 1, 2), 1, 2),
        (date(2025, 6, 2), 2, 1),
    ]
    assert [s.ex_date for s in await provider.get_splits("ZZZT", since=date(2020, 1, 3))] == [
        date(2025, 6, 2)
    ]
    # ``since`` is the first day wanted.
    assert len(await provider.get_splits("ZZZT", since=date(2025, 6, 2))) == 1
    assert await provider.get_splits("ZZZT", since=date(2025, 6, 3)) == []
    assert warnings_in(caplog) == []


async def test_a_ratio_that_is_not_whole_numbers_is_refused_and_said(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_actions(
        "ZZZT",
        currency="USD",
        dividends=[],
        splits=[("2020-01-02", 3.14159265), ("2021-01-04", 2.0), ("2022-01-03", 123456.0)],
    )
    splits = await provider.get_splits("ZZZT")
    # Not rounded into 22 for 7: left out, and the others kept.
    assert [(s.ex_date, s.ratio_from, s.ratio_to) for s in splits] == [(date(2021, 1, 4), 1, 2)]
    said = warnings_in(caplog)
    assert len(said) == 2
    assert "ZZZT" in said[0] and "2020-01-02" in said[0] and "3.14159265" in said[0]


async def test_a_split_is_dated_by_the_exchange(provider: YFinanceProvider, stub: Stub) -> None:
    for symbol, zone in (("9999.T", "Asia/Tokyo"), ("ZZZT", "America/Los_Angeles")):
        stub.add_actions(
            symbol,
            currency="USD",
            tz=zone,
            dividends=[("2025-06-02", 0.5)],
            splits=[("2025-06-02", 5.0)],
        )
        assert [s.ex_date for s in await provider.get_splits(symbol)] == [date(2025, 6, 2)]
        assert [d.ex_date for d in await provider.get_dividends(symbol)] == [date(2025, 6, 2)]


async def test_a_split_or_dividend_that_has_not_happened_yet_is_left_out(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    # It is the 15th here and in London, and already the 16th in Auckland.
    for symbol, zone in (("ZZZP.L", "Europe/London"), ("ZZZ.NZ", "Pacific/Auckland")):
        stub.add_actions(
            symbol,
            currency="USD",
            tz=zone,
            dividends=[(f"2026-11-{day}", 0.5) for day in (15, 16, 17)],
            splits=[(f"2026-11-{day}", 2.0) for day in (15, 16, 17)],
        )
    assert [s.ex_date.day for s in await provider.get_splits("ZZZP.L")] == [15]
    assert [s.ex_date.day for s in await provider.get_splits("ZZZ.NZ")] == [15, 16]
    # No dividend up to a split that is listed and not yet a day behind us.
    assert await provider.get_dividends("ZZZP.L") == []
    assert await provider.get_dividends("ZZZ.NZ") == []

    # Its day comes, and what is kept is not kept past it.
    clock.moment = NOW + timedelta(days=2)
    assert [s.ex_date.day for s in await provider.get_splits("ZZZP.L")] == [15, 16, 17]
    clock.moment = NOW + timedelta(days=3)
    assert [d.ex_date.day for d in await provider.get_dividends("ZZZP.L")] == [15, 16, 17]


async def test_a_dividend_dated_ahead_of_today_is_left_out(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_actions(
        "ZZZP.L",
        currency="USD",
        dividends=[(f"2026-11-{day}", 0.5) for day in (13, 15, 16)],
        splits=[],
    )
    assert [d.ex_date.day for d in await provider.get_dividends("ZZZP.L")] == [13, 15]


def _new_york(day: int, hour: int, minute: int, month: int = 8) -> datetime:
    """A moment in 2020 as New York's clocks showed it, four hours behind UTC."""
    return datetime(2020, month, day, hour, minute, tzinfo=UTC) + timedelta(hours=4)


@pytest.mark.parametrize(
    ("ratio", "stated", "paid", "kind"),
    [
        # Four for one: Yahoo states a quarter of what was paid, once it has divided.
        (4.0, (0.205, 0.205), ("0.82", "0.82"), (1, 4)),
        # One for ten: ten times what was paid.
        (0.1, (8.2, 8.2), ("0.82", "0.82"), (10, 1)),
    ],
)
async def test_no_dividend_is_given_out_by_a_split_until_its_day_is_over(
    provider: YFinanceProvider,
    stub: Stub,
    clock: FixedClock,
    caplog: pytest.LogCaptureFixture,
    ratio: float,
    stated: tuple[float, float],
    paid: tuple[str, str],
    kind: tuple[int, int],
) -> None:
    def yahoo_has(divided: bool) -> None:
        # Before it divides them, Yahoo still states the two dividends as paid.
        amounts = stated if divided else tuple(float(x) for x in paid)
        stub.add_actions(
            "ZZZT",
            currency="USD",
            tz="America/New_York",
            dividends=[("2020-05-08", amounts[0]), ("2020-08-07", amounts[1])],
            splits=[("2020-08-31", ratio)],
        )

    async def dividends() -> list[Decimal]:
        return [d.amount for d in await provider.get_dividends("ZZZT")]

    async def splits() -> list[tuple[int, int]]:
        return [(s.ratio_from, s.ratio_to) for s in await provider.get_splits("ZZZT")]

    caplog.set_level(logging.DEBUG, logger=LOGGER)
    as_paid = [Decimal(x) for x in paid]

    # Three weeks before, and two days: the split is announced, and listed by Yahoo.
    # Yahoo has divided nothing by it yet. The dividends are given as they were paid:
    # not withheld, and not multiplied by a split that has not happened.
    yahoo_has(divided=False)
    for moment in (_new_york(10, 12, 0), _new_york(29, 12, 0)):
        clock.moment = moment
        assert await dividends() == as_paid, moment
        assert await splits() == [], moment

    # 23:57 the evening before: within what a slow clock is allowed, so the split is
    # listed as happened. For the dividends it is still tomorrow's.
    clock.moment = _new_york(30, 23, 57)
    assert await dividends() == as_paid
    assert await splits() == [kind]
    assert not any("withheld" in r.getMessage() for r in caplog.records)

    # The morning and the evening of the day itself: whether or not Yahoo has
    # divided yet, no dividend is given, and so none can be out by the ratio.
    for moment in (_new_york(31, 0, 5), _new_york(31, 9, 30), _new_york(31, 23, 50)):
        for divided in (False, True):
            yahoo_has(divided)
            clock.moment = moment + timedelta(minutes=6 * divided)
            assert await dividends() == [], moment
            assert await splits() == [kind], moment
    assert warnings_in(caplog) == []
    assert any("withheld" in r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG)

    # The day after: Yahoo has divided them, and they are back as they were paid.
    yahoo_has(divided=True)
    clock.moment = _new_york(1, 0, 1, month=9)
    assert await dividends() == as_paid
    assert await splits() == [kind]


async def test_a_split_still_to_come_changes_no_dividend_and_one_long_past_is_undone(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    # Yahoo's figures on the eve of the four-for-one: divided by the seven-for-one of
    # 2014 where they are older than it, and by nothing else.
    stub.add_actions(
        "ZZZT",
        currency="USD",
        tz="America/New_York",
        dividends=[("2014-05-08", 0.47), ("2020-05-08", 0.82), ("2020-08-31", 0.1)],
        splits=[("2014-06-09", 7.0), ("2020-08-31", 4.0), ("2020-09-21", 3.14159265)],
    )
    clock.moment = _new_york(30, 23, 57)
    # The dividend dated tomorrow is listed by the same allowance as the split is.
    assert [d.amount for d in await provider.get_dividends("ZZZT")] == [
        Decimal("3.29"),
        Decimal("0.82"),
        Decimal("0.1"),
    ]
    assert [s.ex_date.year for s in await provider.get_splits("ZZZT")] == [2014, 2020]

    # On the day, all three are on or before the split, and wait for tomorrow.
    clock.moment = _new_york(31, 9, 30)
    assert await provider.get_dividends("ZZZT") == []


# ---------------------------------------------------------------------------------------
# Dividends
# ---------------------------------------------------------------------------------------


async def test_dividends_are_per_share_in_major_units(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_actions("ZZZP.L", currency="GBp", dividends=[("2026-06-05", 4.5)], splits=[])
    assert await provider.get_dividends("ZZZP.L") == [
        Dividend(
            ex_date=date(2026, 6, 5), amount=Decimal("0.045"), currency="GBP", source="yfinance"
        )
    ]


async def test_dividends_skip_noise_and_honour_since(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_actions(
        "ZZZT",
        currency="USD",
        dividends=[
            ("2020-01-02", 0.24),
            ("2021-01-04", None),
            ("2022-01-03", 0.0),
            ("2023-01-02", -0.5),
            # What arithmetic leaves of 0.3, and an amount written with six places.
            ("2024-01-02", 0.30000000000000004),
            ("2025-06-02", 0.000536),
        ],
        splits=[("2023-06-01", 2.0)],
    )
    dividends = await provider.get_dividends("ZZZT")
    assert [(d.ex_date, d.amount) for d in dividends] == [
        # Yahoo states it halved by the split of 2023: 0.48 was paid.
        (date(2020, 1, 2), Decimal("0.48")),
        (date(2024, 1, 2), Decimal("0.3")),
        (date(2025, 6, 2), Decimal("0.000536")),
    ]
    assert all(type(d.amount) is Decimal and d.currency == "USD" for d in dividends)
    assert floats_in(dividends) == []
    assert [
        d.ex_date.year for d in await provider.get_dividends("ZZZT", since=date(2024, 1, 2))
    ] == [
        2024,
        2025,
    ]
    assert await provider.get_dividends("ZZZT", since=date(2025, 6, 3)) == []


async def test_a_dividend_is_what_was_paid_not_what_splits_have_made_of_it(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    # As Yahoo states them: each divided by every split since.
    stub.add_actions(
        "ZZZT",
        currency="USD",
        dividends=[
            ("1987-05-11", 0.000536),
            ("2000-03-01", 0.002143),
            ("2014-05-08", 0.1175),
            ("2020-08-07", 0.205),
            ("2020-11-06", 0.205),
        ],
        splits=[
            ("1987-06-16", 2.0),
            ("2000-06-21", 2.0),
            ("2005-02-28", 2.0),
            ("2014-06-09", 7.0),
            ("2020-08-31", 4.0),
        ],
    )
    dividends = await provider.get_dividends("ZZZT")
    assert [(d.ex_date.year, d.amount) for d in dividends] == [
        (1987, Decimal("0.12")),
        (2000, Decimal("0.24")),
        (2014, Decimal("3.29")),
        (2020, Decimal("0.82")),
        (2020, Decimal("0.205")),
    ]
    assert all(type(d.amount) is Decimal for d in dividends) and floats_in(dividends) == []
    assert warnings_in(caplog) == []
    # ``since`` is still by the day, and the amounts are the same whichever are asked for.
    since = await provider.get_dividends("ZZZT", since=date(2020, 8, 7))
    assert [d.amount for d in since] == [Decimal("0.82"), Decimal("0.205")]


async def test_a_dividend_on_the_day_of_a_split_was_paid_on_the_shares_before_it(
    provider: YFinanceProvider, stub: Stub
) -> None:
    # Yahoo divides a dividend by a split of its own day: where a share goes
    # ex-dividend and splits five for one on one day, it states a fifth of what was paid.
    stub.add_actions(
        "9999.T",
        currency="JPY",
        tz="Asia/Tokyo",
        dividends=[("2021-03-30", 27.0), ("2021-09-29", 24.0), ("2022-03-30", 28.0)],
        splits=[("2021-09-29", 5.0)],
    )
    dividends = await provider.get_dividends("9999.T")
    assert [d.amount for d in dividends] == [Decimal("135"), Decimal("120"), Decimal("28")]


async def test_a_dividend_before_shares_were_put_together_is_restored_too(
    provider: YFinanceProvider, stub: Stub
) -> None:
    # One for ten, then six for eleven: Yahoo states what was paid times 55/3.
    stub.add_actions(
        "ZZZP.L",
        currency="GBp",
        dividends=[("2010-06-01", 82.5), ("2013-06-03", 8.25), ("2015-06-01", 6.0)],
        splits=[("2012-01-02", 0.1), ("2014-02-24", 6 / 11)],
    )
    dividends = await provider.get_dividends("ZZZP.L")
    # In pounds: 4.5p, 4.5p and 6p were paid.
    assert [(d.amount, d.currency) for d in dividends] == [
        (Decimal("0.045"), "GBP"),
        (Decimal("0.045"), "GBP"),
        (Decimal("0.06"), "GBP"),
    ]


async def test_dividends_from_before_a_split_that_was_refused_are_left_out_with_one_warning(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_actions(
        "ZZZT",
        currency="USD",
        dividends=[
            ("2010-06-01", 0.1),
            ("2011-06-01", 0.1),
            ("2012-01-02", 0.1),
            ("2013-06-03", 0.2),
            ("2021-06-01", 0.5),
        ],
        # The second is no ratio of whole numbers, so nobody knows what Yahoo divided by.
        splits=[("2009-01-02", 2.0), ("2012-01-02", 3.14159265), ("2020-08-31", 4.0)],
    )
    dividends = await provider.get_dividends("ZZZT")
    # Those after it are restored as ever; those before it, and on its day, are not
    # given half-restored.
    assert [(d.ex_date.year, d.amount) for d in dividends] == [
        (2013, Decimal("0.8")),
        (2021, Decimal("0.5")),
    ]
    assert [s.ex_date.year for s in await provider.get_splits("ZZZT")] == [2009, 2020]
    said = warnings_in(caplog)
    assert len(said) == 2
    assert "split" in said[0] and "3.14159265" in said[0]
    assert "3 dividends of ZZZT up to 2012-01-02 are left out" in said[1]


async def test_a_dividend_in_fils_is_in_dinars(provider: YFinanceProvider, stub: Stub) -> None:
    stub.add_actions("ZZZ.KW", currency="KWF", dividends=[("2026-06-05", 25.0)], splits=[])
    dividend = (await provider.get_dividends("ZZZ.KW"))[0]
    assert (dividend.amount, dividend.currency) == (Decimal("0.025"), "KWD")


async def test_a_dividend_yahoo_says_is_in_another_currency_is_in_that_currency(
    provider: YFinanceProvider, stub: Stub, caplog: pytest.LogCaptureFixture
) -> None:
    stub.add_actions(
        "ZZZP.L",
        currency="GBp",
        dividends=[
            ("2023-06-05", 4.5),
            ("2024-06-05", 0.045),
            ("2025-06-05", 150.0),
            ("2026-06-05", 9.0),
            ("2026-08-05", 3.0),
        ],
        splits=[],
        own_currencies={
            "2024-06-05": "EUR",
            "2025-06-05": "ZAc",
            "2026-06-05": "XQZ",
            "2026-08-05": "GBp",
        },
    )
    dividends = await provider.get_dividends("ZZZP.L")
    assert [(d.ex_date.year, d.ex_date.month, d.amount, d.currency) for d in dividends] == [
        (2023, 6, Decimal("0.045"), "GBP"),
        (2024, 6, Decimal("0.045"), "EUR"),
        (2025, 6, Decimal("1.5"), "ZAR"),
        (2026, 8, Decimal("0.03"), "GBP"),
    ]
    # An amount in a currency nobody can name is not passed off as pence.
    said = warnings_in(caplog)
    assert len(said) == 1 and "ZZZP.L" in said[0] and "2026-06-05" in said[0]


@pytest.mark.parametrize("currency", ["XQZ", "GBx", "usd", ""])
async def test_actions_in_a_currency_stocker_cannot_price_in_are_unsupported(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo, currency: str
) -> None:
    stub.add_actions(
        "ZZZT", currency=currency, dividends=[("2026-06-05", 4.5)], splits=[("2025-06-02", 2.0)]
    )
    with pytest.raises(SymbolNotSupported):
        await provider.get_dividends("ZZZT")
    with pytest.raises(SymbolNotSupported):
        await provider.get_splits("ZZZT")
    assert yahoo.requests == 0


# ---------------------------------------------------------------------------------------
# Splits and dividends: one download
# ---------------------------------------------------------------------------------------


def _both(stub: Stub, symbol: str = "ZZZT") -> None:
    stub.add_actions(
        symbol, currency="USD", dividends=[("2026-06-05", 0.5)], splits=[("2025-06-02", 2.0)]
    )


async def test_splits_and_dividends_share_one_download(
    provider: YFinanceProvider, stub: Stub, throttle: CountingThrottle
) -> None:
    _both(stub)
    assert len(await provider.get_splits("ZZZT")) == 1
    assert len(await provider.get_dividends("ZZZT")) == 1
    assert len(await provider.get_splits("ZZZT", since=date(2020, 1, 1))) == 1
    assert stub.actions_reads == 1 and throttle.count == 1
    # And the currency came with that download.
    assert stub.metadata_reads == ["ZZZT"] and stub.history_calls == []


async def test_asked_for_at_the_same_time_they_still_share_one_download(
    provider: YFinanceProvider, stub: Stub, throttle: CountingThrottle
) -> None:
    _both(stub)
    stub.fetch_seconds = 0.05
    splits, dividends, again = await asyncio.gather(
        provider.get_splits("ZZZT"), provider.get_dividends("ZZZT"), provider.get_splits("ZZZT")
    )
    assert len(splits) == 1 and len(dividends) == 1 and again == splits
    assert stub.actions_reads == 1 and throttle.count == 1


async def test_what_was_downloaded_is_kept_for_five_minutes(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    assert timedelta(minutes=5) == ACTIONS_KEPT
    _both(stub)
    await provider.get_splits("ZZZT")
    clock.moment = NOW + timedelta(minutes=4, seconds=59)
    await provider.get_dividends("ZZZT")
    assert stub.actions_reads == 1

    clock.moment = NOW + timedelta(minutes=5)
    stub.add_actions(
        "ZZZT",
        currency="USD",
        dividends=[("2026-06-05", 0.5)],
        splits=[("2025-06-02", 2.0), ("2026-11-12", 3.0)],
    )
    assert len(await provider.get_splits("ZZZT")) == 2
    assert stub.actions_reads == 2
    await provider.get_dividends("ZZZT")
    assert stub.actions_reads == 2


async def test_what_is_kept_is_kept_for_each_symbol(provider: YFinanceProvider, stub: Stub) -> None:
    _both(stub, "ZZZT")
    stub.add_actions("ZZZP.L", currency="GBp", dividends=[("2026-06-05", 4.5)], splits=[])
    assert len(await provider.get_splits("ZZZT")) == 1
    assert await provider.get_splits("ZZZP.L") == []
    assert (await provider.get_dividends("ZZZP.L"))[0].currency == "GBP"
    assert (await provider.get_dividends("ZZZT"))[0].currency == "USD"
    assert stub.actions_reads == 2


async def test_a_clock_set_back_does_not_keep_an_answer_for_longer(
    provider: YFinanceProvider, stub: Stub, clock: FixedClock
) -> None:
    _both(stub)
    await provider.get_splits("ZZZT")
    clock.moment = NOW - timedelta(hours=3)
    await provider.get_splits("ZZZT")
    assert stub.actions_reads == 2


async def test_a_failure_is_not_kept(provider: YFinanceProvider, stub: Stub) -> None:
    _both(stub)
    stub.fail("ZZZT", YFRateLimitError())
    with pytest.raises(RateLimited):
        await provider.get_splits("ZZZT")
    del stub.errors["ZZZT"]
    assert len(await provider.get_splits("ZZZT")) == 1
    assert stub.actions_reads == 2


async def test_no_splits_and_no_dividends_are_two_empty_lists(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    # A crypto pair: Yahoo knows it, and nothing ever happened to it.
    stub.add_actions("ZZZ-USD", currency="USD", tz="UTC", dividends=[], splits=[])
    assert await provider.get_splits("ZZZ-USD") == []
    assert await provider.get_dividends("ZZZ-USD") == []
    assert stub.actions_reads == 1 and yahoo.requests == 0


async def test_unknown_symbol_actions_are_unsupported(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    with pytest.raises(SymbolNotSupported):
        await provider.get_splits("NOPE")
    with pytest.raises(SymbolNotSupported):
        await provider.get_dividends("NOPE")
    assert yahoo.asked() == [["NOPE"], ["NOPE"]]


async def test_actions_that_did_not_come_for_a_symbol_yahoo_knows_are_an_outage(
    provider: YFinanceProvider, stub: Stub, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZT")
    _both(stub)
    stub.lose_chart("ZZZT")
    for ask in (lambda: provider.get_splits("ZZZT"), lambda: provider.get_dividends("ZZZT")):
        with pytest.raises(ProviderUnavailable) as raised:
            await ask()
        assert not isinstance(raised.value, SymbolNotSupported)


async def test_actions_without_a_time_zone_are_not_an_answer(
    provider: YFinanceProvider, stub: Stub
) -> None:
    stub.add_actions("ZZZT", currency="USD", tz=None, dividends=[("2026-06-05", 0.5)], splits=[])
    with pytest.raises(ProviderUnavailable):
        await provider.get_dividends("ZZZT")


# ---------------------------------------------------------------------------------------
# The installed yfinance, with only its requests to Yahoo replaced
# ---------------------------------------------------------------------------------------


class _Body:
    """An answer from Yahoo, as yfinance's HTTP client hands it over."""

    status_code = 200
    text = ""

    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


def _seconds(local: str, zone: str) -> int:
    return int(pd.Timestamp(local, tz=zone).timestamp())


class MadeUpYahoo:
    """Yahoo's chart endpoint, answering with a made-up share that trades in London.

    This is the shape of a real answer and none of its content. It stands in for
    ``YfData.get``, so everything else that runs is the yfinance that is installed:
    a release that reads charts another way fails the tests that use this.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.requests: list[dict[str, Any]] = []
        # Raised by every request, when set.
        self.error: Exception | None = None
        self.known = True
        # How many of the next requests fail to connect.
        self.fail_next = 0
        # Sent as the whole answer to every request, when set.
        self.body: Any = None
        made_up = self

        def get(_data: YfData, url: str, params: Any = None, timeout: int = 30) -> _Body:
            made_up.requests.append(dict(params or {}))
            if made_up.error is not None:
                raise made_up.error
            if made_up.fail_next:
                made_up.fail_next -= 1
                raise ConnectionError("no route to the made-up host")
            if made_up.body is not None:
                return _Body(made_up.body)
            if not made_up.known:
                return _Body(made_up.not_found())
            chart = made_up.chart()
            # Yahoo names the range it was asked for by name, and none otherwise.
            chart["chart"]["result"][0]["meta"]["range"] = dict(params or {}).get("range", "")
            return _Body(chart)

        monkeypatch.setattr(YfData, "get", get)
        # yfinance remembers each symbol's time zone in a file of its own. Not here.
        monkeypatch.setattr(yfinance.cache, "get_tz_cache", yfinance.cache._TzCacheDummy)
        # When it finds no time zone it asks for the symbol's whole description, twice
        # in the life of a process. Those two are spent.
        monkeypatch.setattr(yfinance.base, "_tz_info_fetch_ctr", 2)
        YfData.cache_get.cache_clear()

    @staticmethod
    def not_found() -> dict[str, Any]:
        error = {"code": "Not Found", "description": "No data found, symbol may be delisted"}
        return {"chart": {"result": None, "error": error}}

    @staticmethod
    def chart() -> dict[str, Any]:
        zone = "Europe/London"
        days = ["2026-11-10 08:00", "2026-11-11 08:00", "2026-11-12 08:00"]
        opened = _seconds("2026-11-13 08:00", zone)
        period = {"timezone": "GMT", "gmtoffset": 0, "start": opened, "end": opened + 30600}
        meta = {
            "currency": "GBp",
            "symbol": "ZZZP.L",
            "exchangeName": "LSE",
            "fullExchangeName": "LSE",
            "instrumentType": "EQUITY",
            "firstTradeDate": _seconds("2001-03-02 08:00", zone),
            "regularMarketTime": _seconds("2026-11-13 16:35", zone),
            "hasPrePostMarketData": False,
            "gmtoffset": 0,
            "timezone": "GMT",
            "exchangeTimezoneName": zone,
            "regularMarketPrice": 75.25,
            "longName": "Made-up Company",
            "shortName": "MADE-UP CO",
            "chartPreviousClose": 73.5,
            "priceHint": 2,
            "currentTradingPeriod": {"pre": period, "regular": period, "post": period},
            "dataGranularity": "1d",
            "range": "",
            "validRanges": ["1d", "5d", "1mo", "max"],
        }
        quote = {
            "open": [73.0, 74.5, None],
            "high": [75.5, 76.0, None],
            "low": [72.25, 74.0, None],
            "close": [74.19999694824219, 75.0, None],
            "volume": [1000, 1200, None],
        }
        # yfinance drops what happened before the first bar it was sent.
        dividend_day = _seconds("2026-11-11 08:00", zone)
        split_day = _seconds("2026-11-10 08:00", zone)
        events = {
            "dividends": {str(dividend_day): {"amount": 4.5, "date": dividend_day}},
            "splits": {
                str(split_day): {
                    "date": split_day,
                    "numerator": 3.0,
                    "denominator": 2.0,
                    "splitRatio": "3:2",
                }
            },
        }
        result = {
            "meta": meta,
            "timestamp": [_seconds(day, zone) for day in days],
            "events": events,
            "indicators": {
                "quote": [quote],
                "adjclose": [{"adjclose": [55.0, 56.0, None]}],
            },
        }
        return {"chart": {"result": [result], "error": None}}


@pytest.fixture
def made_up_yahoo(monkeypatch: pytest.MonkeyPatch, yahoo: StubYahoo) -> MadeUpYahoo:
    return MadeUpYahoo(monkeypatch)


@pytest.fixture
def stub_free() -> None:
    """Marks a test that runs the installed yfinance, not the ``Stub``."""


@pytest.fixture
def real(clock: FixedClock, throttle: CountingThrottle, made_up_yahoo: MadeUpYahoo) -> Any:
    """The provider over the installed yfinance, which is over ``MadeUpYahoo``."""
    return YFinanceProvider(clock, throttle, batch_size=BATCH_SIZE)


async def test_the_installed_yfinance_hands_history_over_the_way_the_provider_reads_it(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo
) -> None:
    series = await real.get_history("ZZZP.L", "1d", START, END)
    assert series.currency == "GBP"
    # The day Yahoo has no close for is a gap.
    assert series.bars == (
        Bar(
            ts=datetime(2026, 11, 10, tzinfo=UTC),
            open=Decimal("0.73"),
            high=Decimal("0.755"),
            low=Decimal("0.7225"),
            close=Decimal("0.742"),
            volume=1000,
        ),
        Bar(
            ts=datetime(2026, 11, 11, tzinfo=UTC),
            open=Decimal("0.745"),
            high=Decimal("0.76"),
            low=Decimal("0.74"),
            close=Decimal("0.75"),
            volume=1200,
        ),
    )
    # Whole days at the exchange, the last one included.
    chart = made_up_yahoo.requests[-1]
    assert chart["period1"] == _seconds("2026-11-01 00:00", "Europe/London")
    assert chart["period2"] == _seconds("2026-11-16 00:00", "Europe/London")
    assert chart["interval"] == "1d" and chart["includePrePost"] is False


async def test_the_installed_yfinance_hands_actions_over_the_way_the_provider_reads_them(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo
) -> None:
    assert await real.get_splits("ZZZP.L") == [
        Split(ex_date=date(2026, 11, 10), ratio_from=2, ratio_to=3, source="yfinance")
    ]
    assert await real.get_dividends("ZZZP.L") == [
        Dividend(
            ex_date=date(2026, 11, 11), amount=Decimal("0.045"), currency="GBP", source="yfinance"
        )
    ]
    # Both from the one download, after the one that finds the exchange's time zone.
    assert len(made_up_yahoo.requests) == 2


async def test_the_installed_yfinance_hides_a_lost_answer_and_the_provider_finds_it_out(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZP.L", currency="GBp")
    made_up_yahoo.error = ConnectionError("no route to the made-up host")
    for ask in (
        lambda: real.get_history("ZZZP.L", "1d", START, END),
        lambda: real.get_splits("ZZZP.L"),
        lambda: real.get_dividends("ZZZP.L"),
    ):
        with pytest.raises(ProviderUnavailable) as raised:
            await ask()
        assert not isinstance(raised.value, SymbolNotSupported)

    # And the next request is not answered from what yfinance kept of the failure.
    made_up_yahoo.error = None
    assert len((await real.get_history("ZZZP.L", "1d", START, END)).bars) == 2
    assert len(await real.get_splits("ZZZP.L")) == 1


async def test_an_answer_that_is_no_chart_is_an_outage_and_is_not_kept_by_yfinance(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo
) -> None:
    known(yahoo, "ZZZP.L", currency="GBp")
    made_up_yahoo.body = {"finance": {"result": None, "error": {"code": "Bad Gateway"}}}
    with pytest.raises(ProviderUnavailable):
        await real.get_history("ZZZP.L", "1d", START, END)
    with pytest.raises(ProviderUnavailable):
        await real.get_dividends("ZZZP.L")

    # yfinance keeps what it was sent for a request for days gone by, this too. The
    # provider has it forgotten, or the same request would never be answered again.
    made_up_yahoo.body = None
    assert len((await real.get_history("ZZZP.L", "1d", START, END)).bars) == 2
    assert len(await real.get_dividends("ZZZP.L")) == 1


async def test_a_first_request_that_fails_is_an_outage_though_yfinance_then_finds_a_currency(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo, stub_free: None
) -> None:
    # The first thing yfinance asks about a symbol new to it is its time zone. When
    # that fails it asks for no history at all, and its metadata, when read, is a
    # request of its own for five days, which is answered: a currency, and no rows.
    known(yahoo, "ZZZP.L", currency="GBp")
    made_up_yahoo.fail_next = 1
    with pytest.raises(ProviderUnavailable) as raised:
        await real.get_history("ZZZP.L", "1d", START, END)
    assert not isinstance(raised.value, SymbolNotSupported)
    # yfinance did make that request of its own, and it was answered.
    assert made_up_yahoo.requests[-1].get("range") == "5d"
    assert len((await real.get_history("ZZZP.L", "1d", START, END)).bars) == 2

    made_up_yahoo.fail_next = 1
    with pytest.raises(ProviderUnavailable):
        await real.get_dividends("ZZZP.L")
    assert made_up_yahoo.requests[-1].get("range") == "5d"
    # Nothing was kept of that: the next to ask gets the dividend and the split.
    assert len(await real.get_dividends("ZZZP.L")) == 1
    assert len(await real.get_splits("ZZZP.L")) == 1


async def test_the_installed_yfinance_says_nothing_of_an_unknown_symbol_and_the_provider_asks(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo
) -> None:
    made_up_yahoo.known = False
    with pytest.raises(SymbolNotSupported):
        await real.get_history("NOPE", "1d", START, END)
    with pytest.raises(SymbolNotSupported):
        await real.get_splits("NOPE")
    assert yahoo.asked() == [["NOPE"], ["NOPE"]]


async def test_the_installed_yfinance_passes_a_refusal_on(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo
) -> None:
    made_up_yahoo.error = YFRateLimitError()
    with pytest.raises(RateLimited):
        await real.get_history("ZZZP.L", "1d", START, END)
    with pytest.raises(RateLimited):
        await real.get_dividends("ZZZP.L")
    assert yahoo.requests == 0


async def test_a_quote_in_fallback_is_built_from_the_request_made_for_it_and_no_other(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, yahoo: StubYahoo
) -> None:
    # The batched call is gone, so prices are asked for symbol by symbol.
    yahoo.remove()
    asked = [QuoteRequest(instrument_id=1, symbol="ZZZP.L")]

    # The time-zone lookup fails. The installed yfinance still asks for the year of
    # prices the quote is read from, and the metadata is that request's.
    made_up_yahoo.fail_next = 1
    batch = await real.get_quotes(asked)
    assert batch.quotes[1].price == Decimal("0.7525") and batch.quotes[1].currency == "GBP"
    ranges = [request.get("range") for request in made_up_yahoo.requests]
    own = yfinance_provider._RANGE_YFINANCE_ASKS_FOR_ITSELF
    assert ranges[-1] == "1y" and own not in ranges

    # The request for the prices fails: nothing came, and alone that is an outage.
    made_up_yahoo.requests.clear()
    made_up_yahoo.fail_next = 2
    batch = await real.get_quotes(asked)
    assert batch.quotes == {} and type(batch.failures[1]) is ProviderUnavailable


async def test_the_range_yfinance_asks_for_by_itself_is_the_one_the_provider_knows(
    made_up_yahoo: MadeUpYahoo,
) -> None:
    # Metadata asked of a ticker that has downloaded nothing: its own request.
    metadata = yfinance.Ticker("ZZZP.L").get_history_metadata()
    own = yfinance_provider._RANGE_YFINANCE_ASKS_FOR_ITSELF
    assert made_up_yahoo.requests[-1]["range"] == own and metadata.get("range") == own

    # And the request a quote is read from names another range, or the fallback
    # would take every quote for one of those.
    made_up_yahoo.requests.clear()
    assert yfinance.Ticker("ZZZP.L").fast_info.last_price == 75.25
    assert own not in [request.get("range") for request in made_up_yahoo.requests]


async def test_the_installed_yfinance_misreads_the_first_second_of_1970_and_is_not_sent_it(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo
) -> None:
    await real.get_history("ZZZP.L", "1d", datetime(1970, 1, 1, tzinfo=UTC), END)
    # The day before, at the exchange: London was an hour ahead of UTC that winter.
    assert made_up_yahoo.requests[-1]["period1"] == _seconds("1969-12-31 00:00", "Europe/London")

    # What yfinance does with that second itself: it starts a month before the end.
    ticker = yfinance.Ticker("ZZZP.L")
    ticker.history(start=datetime(1970, 1, 1, tzinfo=UTC), end=date(2026, 11, 16), interval="1d")
    sent = made_up_yahoo.requests[-1]
    assert sent["period1"] == _seconds("2026-10-16 00:00", "Europe/London")


async def test_the_installed_yfinance_hands_intraday_bars_over_as_moments(
    real: YFinanceProvider, made_up_yahoo: MadeUpYahoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = MadeUpYahoo.chart()
    result = whole["chart"]["result"][0]
    result["timestamp"] = [
        _seconds("2026-11-13 08:00", "Europe/London"),
        _seconds("2026-11-13 08:05", "Europe/London"),
    ]
    result["indicators"] = {
        "quote": [
            {
                "open": [73.0, 74.5],
                "high": [75.5, 76.0],
                "low": [72.25, 74.0],
                "close": [74.19999694824219, 75.0],
                "volume": [1000, 0],
            }
        ]
    }
    result["meta"]["dataGranularity"] = "5m"
    opened = _seconds("2026-11-13 08:00", "Europe/London")
    result["meta"]["tradingPeriods"] = [
        [{"timezone": "GMT", "gmtoffset": 0, "start": opened, "end": opened + 30600}]
    ]
    del result["events"]
    monkeypatch.setattr(made_up_yahoo, "chart", lambda: whole)
    series = await real.get_history("ZZZP.L", "5m", datetime(2026, 11, 13, tzinfo=UTC), END)
    assert [(bar.ts, bar.close, bar.volume) for bar in series.bars] == [
        (datetime(2026, 11, 13, 8, 0, tzinfo=UTC), Decimal("0.742"), 1000),
        (datetime(2026, 11, 13, 8, 5, tzinfo=UTC), Decimal("0.75"), 0),
    ]
    assert made_up_yahoo.requests[-1]["interval"] == "5m"


# ---------------------------------------------------------------------------------------
# What the provider says it can do
# ---------------------------------------------------------------------------------------


def test_the_spec_declares_history_splits_and_dividends() -> None:
    assert frozenset({"history_daily", "history_intraday", "splits", "dividends"}) <= (
        SPEC.capabilities
    )


def test_the_provider_fulfils_the_protocols(provider: YFinanceProvider) -> None:
    history: HistoryProvider = provider
    splits: SplitsProvider = provider
    dividends: DividendsProvider = provider
    assert history is splits is dividends
