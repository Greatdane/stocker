"""What a stock's chart is drawn from: its bars, your trades, your cost and the alerts.

Everything a reader sees is written here: each point's hover, each line's name, the
name of the picture and the one sentence under it. The script that draws the chart
holds no words and formats no date: it draws numbers, and shows these strings.

Every value is a decimal written out in full, never a float. Prices are in the unit
the market quotes them in, so a share quoted in pence is charted in pence. A bar that
is not stored is not a point: nothing is ever filled in with a zero.

The stored bars have the splits up to their series' ``adjusted_through`` worked in.
Until they are fetched again after a split, they are on the share basis of before it,
while the cost per share, an alert's target and every other figure a page shows are as
shares are counted today. So the chart is drawn on today's basis throughout: bars that
a split is not worked into yet are divided by it (and their volume multiplied), the
previous close is the live quote's and is on today's basis as it comes, a
trade is put at its price over every split since its day, and the cost and the alerts
are the user's own numbers, unchanged. Known limit: a split typed by hand that the
source of the bars does not know is taken to be in them once its day is past the day
they are adjusted through.
"""

import asyncio
import calendar
from bisect import bisect_left
from collections.abc import Callable, Hashable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any, Literal, get_args
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import select

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, AlertDirection, Instrument, Portfolio
from stocker.domain.errors import ProviderError
from stocker.domain.exact import divide, from_fraction, maths
from stocker.domain.exchanges import Exchange
from stocker.domain.gains import Rate
from stocker.domain.lots import Side, Trade, split_factor
from stocker.domain.types import Bar, Interval, Quote, Split
from stocker.i18n import (
    QUOTED_PATTERNS,
    _,
    format_date,
    format_day,
    format_month,
    format_percent,
    format_quoted,
    format_time,
    format_when,
    format_zone,
)
from stocker.providers.router import InstrumentRef
from stocker.services.corporate_actions import applying_splits, exchange_day
from stocker.services.history import DAILY_START, NotStorable
from stocker.services.holdings import Holding
from stocker.services.instruments import instrument_refs
from stocker.services.portfolios import PortfolioError
from stocker.services.ratebook import RateBook
from stocker.services.trades import as_trade, trades_of
from stocker.web import figures
from stocker.web.figures import Direction
from stocker.web.pages import stock_url
from stocker.web.prices import converted_price

Range = Literal["1D", "5D", "1M", "6M", "YTD", "1Y", "5Y", "MAX"]
RANGES: tuple[Range, ...] = get_args(Range)
# What a chart shows until another range is asked for.
DEFAULT_RANGE: Range = "6M"
# How the price is drawn.
Kind = Literal["line", "candles"]

# The bars each range is drawn from: five minutes for a day, half an hour for five.
_INTERVALS: dict[Range, Interval] = {"1D": "5m", "5D": "30m"}
# How many of the latest sessions the ranges within a day show.
_SESSIONS: dict[Range, int] = {"1D": 1, "5D": 5}
# How many months back the ranges of daily bars begin.
_MONTHS: dict[Range, int] = {"1M": 1, "6M": 6, "1Y": 12, "5Y": 60}
# The ranges drawn with one bar for more than a day.
_THINNED: dict[Range, Literal["week", "month"]] = {"5Y": "week", "MAX": "month"}
# A day's bar is stamped midnight UTC of its own date, which at an exchange east of
# Greenwich is still ahead when its day has begun.
_AHEAD = timedelta(days=1)
_PERCENT_PLACES = Decimal("0.01")
_NO_EXCHANGE_ZONE = "UTC"


@dataclass(frozen=True)
class Point:
    # ISO date, or date and time for 1D and 5D.
    t: str
    # Decimal strings, in the unit the market quotes in.
    o: str
    h: str
    l: str  # noqa: E741  (open, high, low, close: the names every chart has for them)
    c: str
    v: int | None
    # "3 Jul 2026 · €64.20 ≈ £54.57" (the second half only with a rate).
    label: str
    # What the axis says under it: "3 Jul", "Jul 2026", "14:05". Empty where the axis
    # is to say nothing: on 5D only the first bar of each day is named.
    tick: str


@dataclass(frozen=True)
class Marker:
    # The ``t`` of the point it sits on.
    t: str
    # As shares are counted today: the trade's price over the splits since.
    price: str
    side: Side
    # "Bought 40", "Sold 5", "Received 2": the count as shares are counted today.
    label: str


@dataclass(frozen=True)
class Line:
    kind: Literal["cost", "alert", "previous_close"]
    price: str
    # "Cost €64.20", "Sell €76.00", "Previous close €68.84".
    label: str


@dataclass(frozen=True)
class Compared:
    name: str
    # This stock's change since the first point both have, in percent, one per point.
    own: tuple[str, ...]
    # The other's, on the same points; None where it has no bar.
    other: tuple[str | None, ...]
    # "3 Jul 2026 · Volkswagen ▲ 4.12% · DAX ▲ 1.98%".
    labels: tuple[str, ...]


@dataclass(frozen=True)
class ChartData:
    range: Range
    # The last close against the first of the range; against the previous close for 1D.
    direction: Direction
    points: tuple[Point, ...]
    markers: tuple[Marker, ...]
    lines: tuple[Line, ...]
    compared: Compared | None
    # The sentence to show when there are no points.
    empty: str | None
    # Why what was asked to be compared with is not there.
    note: str | None
    # What the picture is, for whoever cannot see it.
    title: str
    # "From €64.20 on 2 Jul 2025 to €69.36 on 2 Jan 2026." None when there are no points.
    summary: str | None


@dataclass(frozen=True)
class _Asked:
    """What the database says before any source is asked."""

    ref: InstrumentRef | None
    trades: tuple[Trade, ...]
    # The splits that apply today, oldest first.
    splits: tuple[Split, ...]
    # Active and paused, in the order they were made.
    alerts: tuple[tuple[AlertDirection, Decimal], ...]
    # What to compare with, when it is stored and is another instrument.
    other: Instrument | None
    other_ref: InstrumentRef | None


async def chart_data(
    data: DataLayer,
    instrument: Instrument,
    range_: Range,
    display: str,
    *,
    portfolio_id: int | None = None,
    compare_id: int | None = None,
    locale: str,
    holdings: Sequence[Holding] | None = None,
) -> ChartData:
    """The chart of ``instrument`` over ``range_``, its second currency being ``display``.

    The trades marked and the cost are those of ``portfolio_id``, or of every portfolio.
    ``holdings`` is what one ``HoldingsService.summary`` in ``display`` came to, when the
    caller has it already: nothing is then asked for a second time, and the hover's
    second currency is at the rate the holding was valued at. Without it the summary is
    asked for here, when there is a trade to have a cost.

    ``compare_id`` lays another stored instrument over it, both as percentages; one
    that is not stored, and the instrument itself, are not compared with.

    Never raises for a price history or a rate that cannot be had: the answer says so.
    Raises ``PortfolioError`` for a portfolio that is not there.
    """
    now = data.clock.now()
    interval = _INTERVALS.get(range_, "1d")
    asked = await asyncio.to_thread(_read, data, instrument, portfolio_id, compare_id, now)
    exchange = _exchange(instrument, data)
    zone = _NO_EXCHANGE_ZONE if exchange is None else exchange.timezone
    start = _start(range_, now.astimezone(ZoneInfo(zone)).date())
    key = _key_of(range_)

    bars = _shaped(await _bars(data, asked.ref, interval, start, now), range_, zone)
    if bars:
        through = await asyncio.to_thread(data.history.adjusted_through, instrument.id, interval)
        # The splits that apply and are not worked into these bars yet.
        behind = Fraction(1) if through is None else split_factor(asked.splits, through)
        bars = [_as_counted_today(bar, behind) for bar in bars]
    if not bars:
        return ChartData(
            range=range_,
            direction="flat",
            points=(),
            markers=(),
            lines=(),
            compared=None,
            empty=_("There is no price history to show just now."),
            note=None,
            title=chart_title(instrument.name, None, range_),
            summary=None,
        )

    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    # What a price is multiplied by to be in the unit its market quotes in.
    unit = scale if (currency, scale) in QUOTED_PATTERNS else 1
    whens = [_when(bar, interval, zone, exchange, locale) for bar in bars]

    compared: Compared | None = None
    note: str | None = None
    if asked.other is not None:
        theirs = _shaped(await _bars(data, asked.other_ref, interval, start, now), range_, zone)
        compared = _compared(instrument.name, asked.other.name, bars, theirs, key, whens, locale)
        if compared is None:
            note = _("There is no price history of {name} to compare with just now.").format(
                name=asked.other.name
            )

    mine: list[Holding] = []
    if asked.trades and compared is None:
        if holdings is None:
            holdings = (
                await data.holdings.summary(display, portfolio_id, instrument_id=instrument.id)
            ).holdings
        mine = [
            holding
            for holding in holdings
            if holding.instrument_id == instrument.id
            and (portfolio_id is None or holding.portfolio_id == portfolio_id)
        ]
    rate = await _rate(data, currency, display, mine)
    quote = await _quote(data, asked.ref, mine, currency) if range_ == "1D" else None
    # A quote is as shares are counted today already: only stored bars can lag a split.
    previous_close = None if quote is None else quote.prev_close

    points = tuple(
        Point(
            t=_t(bar, interval),
            o=_plain(bar.open, unit),
            h=_plain(bar.high, unit),
            l=_plain(bar.low, unit),
            c=_plain(bar.close, unit),
            v=bar.volume,
            label=_label(when, bar.close, currency, scale, display, rate, locale),
            tick=tick,
        )
        for bar, when, tick in zip(bars, whens, _ticks(bars, range_, zone, locale), strict=True)
    )

    markers: tuple[Marker, ...] = ()
    lines: tuple[Line, ...] = ()
    if compared is None:
        if interval == "1d":
            # A trade has a date and no time: it is marked where a point is a day or more.
            markers = _markers(asked.trades, asked.splits, bars, key, unit, interval, locale)
        lines = _lines(mine, asked.alerts, previous_close, currency, scale, locale)

    first, last = bars[0], bars[-1]
    return ChartData(
        range=range_,
        direction=_direction(last.close, first.close if previous_close is None else previous_close),
        points=points,
        markers=markers,
        lines=lines,
        compared=compared,
        empty=None,
        note=note,
        title=chart_title(instrument.name, None if compared is None else compared.name, range_),
        summary=_("From {first} on {first_day} to {last} on {last_day}.").format(
            first=format_quoted(first.close, currency, scale, locale),
            first_day=whens[0],
            last=format_quoted(last.close, currency, scale, locale),
            last_day=whens[-1],
        ),
    )


def thin(bars: Sequence[Bar], by: Literal["week", "month"]) -> list[Bar]:
    """One bar for each week or month that has any, in the place of its days' bars.

    It opens where the first opened and closes where the last closed, with the highest
    high and the lowest low between, and is stamped as the last one is. Its volume is
    the sum of theirs, and unknown when any of theirs is.
    """
    key = _week if by == "week" else _month
    groups: dict[Hashable, list[Bar]] = {}
    for bar in bars:
        groups.setdefault(key(bar.ts.date()), []).append(bar)
    thinned = []
    for group in groups.values():
        volumes = [bar.volume for bar in group]
        thinned.append(
            Bar(
                ts=group[-1].ts,
                open=group[0].open,
                high=max(bar.high for bar in group),
                low=min(bar.low for bar in group),
                close=group[-1].close,
                # A sum with a part missing would be a wrong figure.
                volume=None if None in volumes else sum(v for v in volumes if v is not None),
            )
        )
    return thinned


def alert_label(direction: AlertDirection, held: bool) -> str:
    """What an alert is for, told from its direction and whether the stock is held."""
    if direction == "rises_to":
        return _("Sell") if held else _("Watch")
    return _("Warn me") if held else _("Buy")


def cost_per_share(holdings: Sequence[Holding]) -> Decimal | None:
    """What a share held cost, over every holding together, in the quote currency.

    The total cost over the total of shares, as shares are counted today. None when
    nothing is held, and when the cost of any holding cannot be worked out: a part of
    the cost over all of the shares would be a wrong figure.
    """
    totals = cost_and_shares(holdings)
    if totals is None:
        return None
    return divide(*totals)


# --- the controls around the chart ---------------------------------------------------------


@dataclass(frozen=True)
class Choice:
    """One of the links around a chart: what it says, where it goes, whether it is chosen."""

    label: str
    url: str
    on: bool


@dataclass(frozen=True)
class ChartView:
    """A chart and the links that change it. Each link keeps every other choice."""

    data: ChartData
    # The stock's own name, beside the other's when two are compared.
    name: str
    # Where the script fetches what it draws.
    data_url: str
    kind: Kind
    ranges: tuple[Choice, ...]
    # Line or candles. Empty while comparing: two lines of percentages have no candles.
    kinds: tuple[Choice, ...]
    # Switches the volume pane on, or off when it is on.
    volume: Choice
    # What the search is told, so that what is picked there is compared with here.
    then: str
    # None unless something was asked to be compared with.
    stop_comparing: str | None


def chart_view(
    chart: ChartData,
    instrument: Instrument,
    *,
    kind: Kind = "line",
    volume: bool = False,
    compare_id: int | None = None,
    portfolio_id: int | None = None,
) -> ChartView:
    """``chart`` with the links around it, as the page at these choices has them."""
    if compare_id == instrument.id:
        compare_id = None
    page = stock_url(instrument.id)

    def url(
        range_: Range = chart.range,
        kind_: Kind = kind,
        volume_: bool = volume,
        compare: int | None = compare_id,
    ) -> str:
        return _url(page, range_, kind_, volume_, compare, portfolio_id)

    comparing = chart.compared is not None
    return ChartView(
        data=chart,
        name=instrument.name,
        data_url=_url(f"{page}/chart.json", chart.range, "line", False, compare_id, portfolio_id),
        kind="line" if comparing else kind,
        ranges=tuple(
            Choice(_range_tab(range_), url(range_=range_), range_ == chart.range)
            for range_ in RANGES
        ),
        kinds=()
        if comparing
        else (
            Choice(_("Line"), url(kind_="line"), kind == "line"),
            Choice(_("Candles"), url(kind_="candles"), kind == "candles"),
        ),
        volume=Choice(_("Volume"), url(volume_=not volume), volume),
        then=f"compare:{instrument.id}",
        stop_comparing=None if compare_id is None else url(compare=None),
    )


def compare_url(instrument_id: int, other_id: int) -> str:
    """The page of one stored instrument with another laid over its chart."""
    return _url(stock_url(instrument_id), None, "line", False, other_id, None)


def _url(
    path: str,
    range_: Range | None,
    kind: Kind,
    volume: bool,
    compare_id: int | None,
    portfolio_id: int | None,
) -> str:
    """``path`` with the choices that are not the usual ones, always in the same order."""
    asked: dict[str, Any] = {}
    if range_ is not None:
        asked["range"] = range_
    if kind != "line":
        asked["kind"] = kind
    if volume:
        asked["volume"] = 1
    if compare_id is not None:
        asked["compare"] = compare_id
    if portfolio_id is not None:
        asked["portfolio"] = portfolio_id
    return f"{path}?{urlencode(asked)}"


def _range_tab(range_: Range) -> str:
    """What the link to a range says. Each is spelt out, so that each can be translated."""
    if range_ == "1D":
        # Translators: a chart range, one day. Keep it as short as this.
        return _("1D")
    if range_ == "5D":
        # Translators: a chart range, five days.
        return _("5D")
    if range_ == "1M":
        # Translators: a chart range, one month.
        return _("1M")
    if range_ == "6M":
        # Translators: a chart range, six months.
        return _("6M")
    if range_ == "YTD":
        # Translators: a chart range, from the first of January until today.
        return _("YTD")
    if range_ == "1Y":
        # Translators: a chart range, one year.
        return _("1Y")
    if range_ == "5Y":
        # Translators: a chart range, five years.
        return _("5Y")
    # Translators: a chart range, everything there is.
    return _("Max")


def chart_title(name: str, other: str | None, range_: Range) -> str:
    """What the picture is, for whoever cannot see it: a whole sentence for each range.

    With ``other`` it is the two compared. No range is put into a sentence as a
    fragment: a language may say each one differently.
    """
    if other is None:
        alone = {
            "1D": _("Price chart of {name} over the last day"),
            "5D": _("Price chart of {name} over the last 5 days"),
            "1M": _("Price chart of {name} over the last month"),
            "6M": _("Price chart of {name} over the last 6 months"),
            "YTD": _("Price chart of {name} since the start of the year"),
            "1Y": _("Price chart of {name} over the last year"),
            "5Y": _("Price chart of {name} over the last 5 years"),
            "MAX": _("Price chart of {name} over all the time there are prices for"),
        }
        return alone[range_].format(name=name)
    compared = {
        "1D": _("Change of {name} and {other} over the last day, in percent"),
        "5D": _("Change of {name} and {other} over the last 5 days, in percent"),
        "1M": _("Change of {name} and {other} over the last month, in percent"),
        "6M": _("Change of {name} and {other} over the last 6 months, in percent"),
        "YTD": _("Change of {name} and {other} since the start of the year, in percent"),
        "1Y": _("Change of {name} and {other} over the last year, in percent"),
        "5Y": _("Change of {name} and {other} over the last 5 years, in percent"),
        "MAX": _("Change of {name} and {other} over all the time there are prices for, in percent"),
    }
    return compared[range_].format(name=name, other=other)


# --- what is stored ------------------------------------------------------------------------


def _read(
    data: DataLayer,
    instrument: Instrument,
    portfolio_id: int | None,
    compare_id: int | None,
    now: datetime,
) -> _Asked:
    """For a worker thread: it reads the database."""
    with data.session_factory() as session:
        if portfolio_id is not None and session.get(Portfolio, portfolio_id) is None:
            raise PortfolioError(_("That portfolio is no longer there."))
        other = None
        if compare_id is not None and compare_id != instrument.id:
            other = session.get(Instrument, compare_id)
        ids = [instrument.id] if other is None else [instrument.id, other.id]
        refs = instrument_refs(session, ids)
        today = exchange_day(now, instrument.mic, data.exchanges)
        alerts = session.execute(
            select(Alert.direction, Alert.threshold)
            .where(
                Alert.instrument_id == instrument.id,
                Alert.kind == "price",
                Alert.status.in_(("active", "paused")),
            )
            .order_by(Alert.id)
        )
        return _Asked(
            ref=refs.get(instrument.id),
            trades=tuple(as_trade(row) for row in trades_of(session, portfolio_id, instrument.id)),
            splits=tuple(applying_splits(session, instrument.id, today)),
            alerts=tuple((direction, threshold) for direction, threshold in alerts),
            other=other,
            other_ref=None if other is None else refs.get(other.id),
        )


def _exchange(instrument: Instrument, data: DataLayer) -> Exchange | None:
    """The exchange whose days and times the chart keeps. A coin has none: its day is UTC's."""
    if instrument.kind == "crypto" or instrument.mic is None:
        return None
    return data.exchanges.get(instrument.mic)


# --- the bars ------------------------------------------------------------------------------


def _start(range_: Range, today: date) -> datetime:
    """The moment the range begins, ``today`` being the day where the stock trades."""
    if range_ == "YTD":
        first = date(today.year, 1, 1)
    elif range_ in _MONTHS:
        first = _months_before(today, _MONTHS[range_])
    else:
        # Everything stored: all of the daily bars, and the few days kept of the others.
        return DAILY_START
    return datetime(first.year, first.month, first.day, tzinfo=DAILY_START.tzinfo)


def _months_before(day: date, months: int) -> date:
    """The same day of the month that many months earlier, or that month's last day."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


async def _bars(
    data: DataLayer, ref: InstrumentRef | None, interval: Interval, start: datetime, now: datetime
) -> list[Bar]:
    """The stored bars from ``start`` on, brought up to date first. None when none can be had."""
    if ref is None:
        return []
    try:
        return await data.history.get(ref, interval, start, now + _AHEAD)
    except (ProviderError, NotStorable):
        return []


def _shaped(bars: list[Bar], range_: Range, zone: str) -> list[Bar]:
    """The bars the range draws: the latest sessions within a day, a bar a week or a month."""
    if range_ in _SESSIONS:
        local = ZoneInfo(zone)
        days = sorted({bar.ts.astimezone(local).date() for bar in bars})[-_SESSIONS[range_] :]
        return [bar for bar in bars if bar.ts.astimezone(local).date() in days]
    if range_ in _THINNED:
        return thin(bars, _THINNED[range_])
    return bars


def _as_counted_today(bar: Bar, behind: Fraction) -> Bar:
    """``bar`` as it would be stored once the splits it is ``behind`` by are worked in.

    Each price is divided by them and the volume multiplied, to the nearest share.
    """
    if behind == 1:
        return bar
    with maths():
        return Bar(
            ts=bar.ts,
            open=from_fraction(Fraction(bar.open) / behind),
            high=from_fraction(Fraction(bar.high) / behind),
            low=from_fraction(Fraction(bar.low) / behind),
            close=from_fraction(Fraction(bar.close) / behind),
            volume=None if bar.volume is None else round(Fraction(bar.volume) * behind),
        )


def _week(day: date) -> tuple[int, int]:
    year, week, _weekday = day.isocalendar()
    return year, week


def _month(day: date) -> tuple[int, int]:
    return day.year, day.month


def _key_of(range_: Range) -> Callable[[datetime], Any]:
    """What tells which point a moment belongs to: its week, its month, its day, itself.

    The keys of a range's points rise with time, and two instruments' points with one
    key are the same week, month, day or moment, whichever day each one's last bar
    was on.
    """
    if range_ in _SESSIONS:
        return lambda moment: moment
    by = _THINNED.get(range_)
    if by == "week":
        return lambda moment: _week(moment.date())
    if by == "month":
        return lambda moment: _month(moment.date())
    return lambda moment: moment.date()


# --- the points ----------------------------------------------------------------------------


def _plain(value: Decimal, unit: int = 1) -> str:
    """``value`` times ``unit`` with every digit it has, and never as a power of ten."""
    with maths():
        scaled = (value * unit).normalize()
    if scaled.is_zero():
        return "0"
    return format(scaled, "f")


def _t(bar: Bar, interval: Interval) -> str:
    return bar.ts.date().isoformat() if interval == "1d" else bar.ts.isoformat()


def _when(bar: Bar, interval: Interval, zone: str, exchange: Exchange | None, locale: str) -> str:
    """The day of a daily bar. Of one within a day, its time too, in the exchange's own."""
    if interval == "1d":
        return format_date(bar.ts.date(), locale)
    if exchange is not None and format_zone(bar.ts, locale, zone) is None:
        # The locale would write the zone's name out in full: the exchange names it.
        time = _("{time} {exchange} time").format(
            time=format_time(bar.ts, locale, zone), exchange=exchange.short_name or exchange.name
        )
        day = format_date(bar.ts.astimezone(ZoneInfo(zone)).date(), locale)
        return _("{day}, {time}").format(day=day, time=time)
    return format_when(bar.ts, locale, zone)


def _ticks(bars: Sequence[Bar], range_: Range, zone: str, locale: str) -> list[str]:
    """What the axis says under each point."""
    if range_ == "1D":
        return [format_time(bar.ts, locale, zone) for bar in bars]
    if range_ == "5D":
        local = ZoneInfo(zone)
        ticks = []
        named: date | None = None
        for bar in bars:
            day = bar.ts.astimezone(local).date()
            ticks.append("" if day == named else format_day(day, locale))
            named = day
        return ticks
    if range_ in _THINNED:
        return [format_month(bar.ts.date(), locale) for bar in bars]
    return [format_day(bar.ts.date(), locale) for bar in bars]


def _label(
    when: str,
    close: Decimal,
    currency: str,
    scale: int,
    display: str,
    rate: Rate | None,
    locale: str,
) -> str:
    """What the hover says of a point: when, its close, and that in the display currency."""
    price = format_quoted(close, currency, scale, locale)
    converted, same_money, _note = converted_price(close, currency, scale, display, rate, locale)
    if converted is None:
        return _("{when} · {price}").format(when=when, price=price)
    if same_money:
        # Pence, and the same money in pounds: not a conversion.
        return _("{when} · {price} · {same}").format(when=when, price=price, same=converted)
    return _("{when} · {price} ≈ {converted}").format(when=when, price=price, converted=converted)


def _direction(last: Decimal, since: Decimal) -> Direction:
    if last == since:
        return "flat"
    return "up" if last > since else "down"


async def _rate(
    data: DataLayer, currency: str, display: str, mine: Sequence[Holding]
) -> Rate | None:
    """The current rate to the display currency: the one a holding was valued at, if any."""
    if currency == display:
        return None
    for holding in mine:
        if holding.live_rate is not None:
            return holding.live_rate
    book = RateBook(data.fx)
    await book.load([(currency, display, None)])
    return book.live(currency, display)


async def _quote(
    data: DataLayer, ref: InstrumentRef | None, mine: Sequence[Holding], currency: str
) -> Quote | None:
    """The quote the previous close is read from: a holding's, or one asked for now."""
    quote = next((holding.quote for holding in mine if holding.quote is not None), None)
    if quote is None and ref is not None:
        quote = (await data.quotes.get([ref])).quotes.get(ref.instrument_id)
    # One in another currency than the stock's says nothing about these bars.
    return quote if quote is not None and quote.currency == currency else None


# --- your trades, your cost, the alerts ----------------------------------------------------


def _markers(
    trades: Sequence[Trade],
    splits: Sequence[Split],
    bars: Sequence[Bar],
    key: Callable[[datetime], Any],
    unit: int,
    interval: Interval,
    locale: str,
) -> tuple[Marker, ...]:
    """A marker for each trade whose day a point holds, or the next point after it.

    A trade before the first point's day, week or month is left out, and so is one
    after the last point: the bar it belongs on is not there yet.
    """
    keys = [key(bar.ts) for bar in bars]
    markers = []
    for trade in trades:
        day = trade.trade_date
        wanted = key(datetime(day.year, day.month, day.day, tzinfo=DAILY_START.tzinfo))
        at = bisect_left(keys, wanted)
        if at == len(keys) or (at == 0 and keys[0] != wanted):
            continue
        with maths():
            # Both as shares are counted today, as the bars are drawn.
            since = split_factor(splits, day)
            price = from_fraction(Fraction(trade.price) / since)
            count = from_fraction(Fraction(trade.quantity) * since)
        markers.append(
            Marker(
                t=_t(bars[at], interval),
                price=_plain(price, unit),
                side=trade.side,
                label=_traded(trade.side).format(count=figures.quantity(count, locale=locale)),
            )
        )
    return tuple(markers)


def _traded(side: Side) -> str:
    if side == "buy":
        return _("Bought {count}")
    if side == "sell":
        return _("Sold {count}")
    return _("Received {count}")


def cost_and_shares(holdings: Sequence[Holding]) -> tuple[Decimal, Decimal] | None:
    """The cost of what is held and how many shares that is. None as ``cost_per_share`` says."""
    held = [holding for holding in holdings if holding.quantity > 0]
    if not held or any(holding.cost_in_quote is None for holding in held):
        return None
    with maths():
        cost = sum(
            (holding.cost_in_quote.value for holding in held if holding.cost_in_quote is not None),
            Decimal(0),
        )
        shares = sum((holding.quantity for holding in held), Decimal(0))
    return cost, shares


def _lines(
    mine: Sequence[Holding],
    alerts: Sequence[tuple[AlertDirection, Decimal]],
    previous_close: Decimal | None,
    currency: str,
    scale: int,
    locale: str,
) -> tuple[Line, ...]:
    """The cost, then each alert, then the previous close when it was asked for.

    The cost and the targets are the user's own figures, per share as shares are
    counted today, which is the basis the bars are drawn on.
    """
    unit = scale if (currency, scale) in QUOTED_PATTERNS else 1
    lines = []
    totals = cost_and_shares(mine)
    if totals is not None:
        each = divide(*totals)
        cut, _full = figures.per_share(each, currency, unit_scale=scale, locale=locale)
        lines.append(Line("cost", _plain(each, unit), _("Cost {price}").format(price=cut)))
    held = any(holding.quantity > 0 for holding in mine)
    for direction, target in alerts:
        said = _alert_line(direction, held).format(
            price=format_quoted(target, currency, scale, locale)
        )
        lines.append(Line("alert", _plain(target, unit), said))
    if previous_close is not None:
        said = _("Previous close {price}").format(
            price=format_quoted(previous_close, currency, scale, locale)
        )
        lines.append(Line("previous_close", _plain(previous_close, unit), said))
    return tuple(lines)


def _alert_line(direction: AlertDirection, held: bool) -> str:
    """``alert_label`` with the price after it, each one whole for a translator."""
    if direction == "rises_to":
        return _("Sell {price}") if held else _("Watch {price}")
    return _("Warn me {price}") if held else _("Buy {price}")


# --- comparing -----------------------------------------------------------------------------


def _compared(
    name: str,
    other_name: str,
    bars: Sequence[Bar],
    theirs: Sequence[Bar],
    key: Callable[[datetime], Any],
    whens: Sequence[str],
    locale: str,
) -> Compared | None:
    """Both as percentages of where each stood at the first point both have.

    None when they share no point, or a close to measure from is zero.
    """
    other_close = {key(bar.ts): bar.close for bar in theirs}
    shared = next((bar for bar in bars if key(bar.ts) in other_close), None)
    if shared is None:
        return None
    own_first, other_first = shared.close, other_close[key(shared.ts)]
    if own_first.is_zero() or other_first.is_zero():
        return None
    own: list[str] = []
    other: list[str | None] = []
    labels: list[str] = []
    for bar, when in zip(bars, whens, strict=True):
        mine = _percent(bar.close, own_first)
        close = other_close.get(key(bar.ts))
        its = None if close is None else _percent(close, other_first)
        own.append(str(mine))
        other.append(None if its is None else str(its))
        said = {"when": when, "name": name, "change": _moved(mine, locale)}
        if its is None:
            labels.append(_("{when} · {name} {change}").format(**said))
        else:
            labels.append(
                _("{when} · {name} {change} · {other} {other_change}").format(
                    **said, other=other_name, other_change=_moved(its, locale)
                )
            )
    return Compared(other_name, tuple(own), tuple(other), tuple(labels))


def _percent(close: Decimal, first: Decimal) -> Decimal:
    """How far ``close`` is from ``first``, in percent of it, to two places."""
    with maths():
        moved = (divide(close, first) - 1) * 100
        rounded = moved.quantize(_PERCENT_PLACES)
    # Never a zero below nothing.
    return abs(rounded) if rounded.is_zero() else rounded


def _moved(percent: Decimal, locale: str) -> str:
    """A change as an arrow and its size: the arrow says which way, so the size has no sign."""
    size = format_percent(abs(percent), locale)
    if percent.is_zero():
        return size
    if percent > 0:
        return _("▲ {percent}").format(percent=size)
    return _("▼ {percent}").format(percent=size)
