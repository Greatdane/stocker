"""What the watchlists and the dashboard show of a stock that is followed: its price, a
small chart of its last closes, whether its exchange is open, and the alert its price
is nearest to.

Nothing here is worked out that a service has not worked out already: the price is the
quote's, the closes are the stored ones, and the state is the calendar's. A view only
arranges them, and says what it cannot show by leaving it out.

The small chart never costs a request. It is drawn from the daily closes that are
stored (``HistoryService.stored_bars``), which the daily job keeps filled for what is
followed: a stock with nothing stored has no chart, and no error. All the stored bars of
a series are on one share basis, so the shape they draw is right whatever that basis is.
"""

import asyncio
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, AlertDirection, Instrument, NotificationLog
from stocker.domain.exact import divide, maths
from stocker.domain.gains import Gain
from stocker.domain.lots import CostMethod
from stocker.domain.types import Quote
from stocker.i18n import _, format_number, format_when, ngettext
from stocker.providers.registry import Credit
from stocker.providers.router import InstrumentRef
from stocker.services import pins, user_settings, watchlists
from stocker.services.alert_dispatch import IN_APP_CHANNEL
from stocker.services.alert_eval import target_met
from stocker.services.calendars import ExchangeStatus
from stocker.services.holdings import Holding, Summary
from stocker.services.instruments import display_symbol, instrument_refs
from stocker.services.portfolios import PortfolioError, list_portfolios, method_name
from stocker.services.trades import held_instrument_ids
from stocker.web import figures, holdings_view
from stocker.web.alert_view import away, distance, label
from stocker.web.chrome import state_words
from stocker.web.figures import Change, Direction, Marks, Money, SoldView
from stocker.web.holdings_view import Names, Totals
from stocker.web.pages import stock_url
from stocker.web.prices import NoPrice, PriceView, quotes_and_views
from stocker.web.stock_view import counted_dividends

# The room a small chart is drawn in, and how far its line stays from the top and bottom.
SPARK_WIDTH = 110
SPARK_HEIGHT = 36
_SPARK_MARGIN = Decimal(2)
_TENTH = Decimal("0.1")
# How many daily closes a small chart shows, and how far back they are looked for:
# thirty days of trading take six weeks, and more over a holiday.
SPARK_CLOSES = 30
_SPARK_LOOK_BACK = timedelta(days=60)
# The states of an exchange in which a price of it can still change today, or may.
_MAY_CHANGE = frozenset({"open", "break", "unknown"})


def sparkline(
    closes: Sequence[Decimal], *, width: int = SPARK_WIDTH, height: int = SPARK_HEIGHT
) -> str | None:
    """The points of a line through ``closes``, for an SVG ``polyline``: "0.0,34.0 55.0,2.0".

    The first close is at the left edge and the last at the right. The highest is two
    pixels below the top and the lowest two above the bottom. Each number has one
    decimal. Closes that are all the same are a level line through the middle. None
    with fewer than two closes: one point is no line.
    """
    if len(closes) < 2:
        return None
    low, high = min(closes), max(closes)
    points = []
    with maths():
        step = Decimal(width) / (len(closes) - 1)
        room = Decimal(height) - 2 * _SPARK_MARGIN
        for n, close in enumerate(closes):
            x = step * n
            if high == low:
                y = Decimal(height) / 2
            else:
                y = _SPARK_MARGIN + (high - close) / (high - low) * room
            points.append(f"{x.quantize(_TENTH)},{y.quantize(_TENTH)}")
    return " ".join(points)


@dataclass(frozen=True)
class NearAlert:
    # What the alert is for: "Sell", "Watch", "Buy", "Warn me".
    label: str
    # Its target, as the stock's page writes it: "€76.00", "80p".
    target: str
    # "€6.64 away (9.57%)", "5.8p away (7.82%)".
    away: str
    # The distance as a part of the price, never signed, and 0 once the target is
    # reached: what "nearest" is sorted by. None when the price is nothing.
    fraction: Decimal | None


def nearest_alert(
    alerts: Sequence[Alert], quote: Quote | None, held: bool, unit_scale: int, *, locale: str
) -> NearAlert | None:
    """The active price alert whose target the price is nearest to, and how far that is.

    ``alerts`` are those of one instrument, and ``quote`` its price, in the currency
    the targets are in. ``held`` is whether any of the stock is held, which says what
    an alert is for, and ``unit_scale`` the instrument's ``quote_unit_scale``: a share
    quoted in pence has its target and its distance in pence. Of two as near as each
    other, the one made first. A target the price is at or past is nearer than any
    still to be reached, and says so: "Target reached".

    None with no active alert, and with no price: there is nothing to be near to.
    """
    if quote is None:
        return None
    waiting = [alert for alert in alerts if alert.status == "active" and alert.kind == "price"]
    if not waiting:
        return None

    def how_near(alert: Alert) -> tuple[Decimal, int]:
        if target_met(alert.direction, alert.threshold, quote.price):
            return Decimal(0), alert.id
        with maths():
            return abs(alert.threshold - quote.price), alert.id

    nearest = min(waiting, key=how_near)
    far = distance(
        nearest.direction, nearest.threshold, quote.price, quote.currency, unit_scale, locale
    )
    return NearAlert(
        label=label("price", nearest.direction, held),
        # Never rounded to the currency's decimals: a target a split made has more.
        target=figures.price(
            nearest.threshold, quote.currency, unit_scale=unit_scale, locale=locale
        ),
        away=away(
            nearest.direction, nearest.threshold, quote.price, quote.currency, unit_scale, locale
        ),
        fraction=far.fraction,
    )


@dataclass(frozen=True)
class WatchRow:
    instrument_id: int
    name: str
    ticker: str
    url: str
    # The exchange it trades on, as the row of markets calls it. None for a coin, and
    # for what was stored with no exchange.
    market: str | None
    # For the dot: True only when the exchange is trading, not on its break. None
    # where ``market`` is.
    open: bool | None
    # The exchange and its state in words: "Frankfurt (Xetra) closed". None where
    # ``market`` is.
    state: str | None
    price: PriceView | NoPrice
    # The points of the small chart. None with fewer than two closes stored.
    spark: str | None
    # Of the closes drawn, the last against the first. "flat" with no chart too.
    direction: Direction
    # What the small chart shows, for whoever cannot see it. None with no chart.
    spark_says: str | None
    alert: NearAlert | None
    note: str
    # Whether its price can still change today: its exchange is open, on its break or
    # of unknown hours, or it trades on none.
    moving: bool
    # What the price did since the previous close, as a part of that close, signed.
    # None with no price or no previous close. Only for putting rows in order.
    day_move: Decimal | None


@dataclass(frozen=True)
class _Known:
    """What is read before anything is asked for."""

    # The state of each instrument's exchange, by the instrument's id. None for what
    # trades on none.
    statuses: Mapping[int, ExchangeStatus | None]
    # The last daily closes stored for each instrument, oldest first.
    closes: Mapping[int, Sequence[Decimal]]
    # The active price alerts of each instrument, in the order they were made.
    alerts: Mapping[int, Sequence[Alert]]
    # Those of the instruments that any portfolio has a trade in.
    traded: frozenset[int]


def _read(data: DataLayer, instruments: Sequence[Instrument], now: datetime) -> _Known:
    """For a worker thread: it reads the database, and the first reading of a calendar
    takes seconds. No source is asked for anything."""
    ids = [instrument.id for instrument in instruments]
    alerts: dict[int, list[Alert]] = {}
    with data.session_factory() as session:
        waiting = session.scalars(
            select(Alert)
            .where(Alert.instrument_id.in_(ids), Alert.kind == "price", Alert.status == "active")
            .order_by(Alert.id)
        )
        for alert in waiting:
            alerts.setdefault(alert.instrument_id, []).append(alert)
        traded = frozenset(held_instrument_ids(session) & set(ids))
    by_mic: dict[str, ExchangeStatus] = {}
    statuses: dict[int, ExchangeStatus | None] = {}
    closes: dict[int, list[Decimal]] = {}
    for instrument in instruments:
        status = None
        if instrument.kind != "crypto" and instrument.mic is not None:
            status = by_mic.get(instrument.mic)
            if status is None:
                status = by_mic[instrument.mic] = data.calendars.status(instrument.mic, now)
        statuses[instrument.id] = status
        # One instrument after another: each is one short read of what is stored.
        bars = data.history.stored_bars(instrument.id, "1d", now - _SPARK_LOOK_BACK, now)
        closes[instrument.id] = [bar.close for bar in bars][-SPARK_CLOSES:]
    return _Known(statuses, closes, alerts, traded)


async def _held(
    data: DataLayer, traded: frozenset[int], display: str
) -> tuple[set[int], Summary | None]:
    """Those of ``traded`` that are held now, as the stock's own page tells it: by what
    the holdings come to, and the summary of every portfolio that says so. Nothing is
    asked for when none of them has a trade: there is then no summary."""
    if not traded:
        return set(), None
    summary = await data.holdings.summary(display)
    held = {
        holding.instrument_id
        for holding in summary.holdings
        if holding.instrument_id in traded and holding.quantity > 0
    }
    return held, summary


async def watch_rows(
    data: DataLayer,
    instruments: Sequence[Instrument],
    notes: Mapping[int, str],
    display: str,
    *,
    locale: str,
) -> list[WatchRow]:
    """A row for each of ``instruments``, in their order, with prices beside ``display``.

    ``notes`` has the note kept with an instrument, by its id, for those that have one.
    The quotes are asked for in one call and each rate once. The closes, the alerts and
    the exchanges' states are read on a worker thread, and no source is asked for a
    price history. Never raises for a price, a rate or a history that cannot be had:
    the row leaves out what it cannot show.
    """
    return (await _watch_rows(data, instruments, notes, display, locale=locale))[0]


async def _watch_rows(
    data: DataLayer,
    instruments: Sequence[Instrument],
    notes: Mapping[int, str],
    display: str,
    *,
    locale: str,
) -> tuple[list[WatchRow], Summary | None]:
    """``watch_rows``, and the summary of every portfolio that said which of them are
    held. None when none of them has a trade, and none was worked out."""
    if not instruments:
        return [], None
    known = await asyncio.to_thread(_read, data, instruments, data.clock.now())
    held, summary = await _held(data, known.traded, display)
    quotes, views = await quotes_and_views(data, instruments, display, locale=locale)
    rows = []
    for instrument in instruments:
        quote = quotes.get(instrument.id)
        if quote is not None and quote.currency != instrument.quote_currency:
            # A price in another currency is not shown, and nothing is measured from it.
            quote = None
        status = known.statuses[instrument.id]
        closes = known.closes[instrument.id]
        spark = sparkline(closes)
        direction = _drawn(closes) if spark is not None else "flat"
        rows.append(
            WatchRow(
                instrument_id=instrument.id,
                name=instrument.name,
                ticker=display_symbol(instrument),
                url=stock_url(instrument.id),
                market=None if status is None else _market(data, status),
                open=None if status is None else status.state == "open",
                state=None if status is None else state_words(status, data.exchanges),
                price=views[instrument.id],
                spark=spark,
                direction=direction,
                spark_says=None if spark is None else _spark_says(direction),
                alert=nearest_alert(
                    known.alerts.get(instrument.id, ()),
                    quote,
                    instrument.id in held,
                    instrument.quote_unit_scale,
                    locale=locale,
                ),
                note=notes.get(instrument.id, ""),
                moving=status is None or status.state in _MAY_CHANGE,
                day_move=_day_move(quote),
            )
        )
    return rows, summary


def _market(data: DataLayer, status: ExchangeStatus) -> str:
    exchange = data.exchanges.get(status.mic)
    if exchange is None:
        return status.mic
    return exchange.short_name or exchange.name


def _drawn(closes: Sequence[Decimal]) -> Direction:
    """Which way the closes went: the last against the first."""
    if closes[-1] > closes[0]:
        return "up"
    return "down" if closes[-1] < closes[0] else "flat"


def _spark_says(direction: Direction) -> str:
    if direction == "up":
        return _("Its last daily closes: it ended higher than it began.")
    if direction == "down":
        return _("Its last daily closes: it ended lower than it began.")
    return _("Its last daily closes: it ended where it began.")


def _day_move(quote: Quote | None) -> Decimal | None:
    if quote is None or quote.prev_close is None or quote.prev_close.is_zero():
        return None
    with maths():
        moved = quote.price - quote.prev_close
    return divide(moved, quote.prev_close)


# --- the pinned stocks ---------------------------------------------------------------------
#
# A card is a watched stock's row (``watch_rows``) with what is held of it beside: the
# same price, small chart, exchange and nearest alert, read the same way. What is held
# is the summary of every portfolio, worked out once for all the cards.


@dataclass(frozen=True)
class PinCard:
    instrument_id: int
    name: str
    ticker: str
    url: str
    # The exchange, as the row of markets calls it, and whether it is trading. None
    # for a coin, and for what was stored with no exchange.
    market: str | None
    open: bool | None
    # The exchange and its state in words: "Frankfurt (Xetra) closed".
    state: str | None
    price: PriceView | NoPrice
    spark: str | None
    direction: Direction
    spark_says: str | None
    # "You hold 12, up £410.20", "You hold 2,500, down £61.00", "You hold 12" when the
    # gain of some of it cannot be worked out, and "Watching" when none is held.
    position: str
    # What the gain in ``position`` is marked with: "(estimated)". Empty without a gain.
    marks: Marks
    # None prints "No alert".
    alert: NearAlert | None
    # Whether its price can still change today.
    moving: bool


def _pinned(data: DataLayer) -> tuple[list[Instrument], bool]:
    """For a worker thread: the pinned instruments in their order, and whether the
    dividends received are counted in gains."""
    with data.session_factory() as session:
        return pins.pinned(session), user_settings.count_dividends_in_gains(session)


def _position(
    held: Sequence[Holding], display: str, counted: bool, locale: str
) -> tuple[str, Marks]:
    """What is held of one stock in every portfolio together, and the gain on it.

    The gain is the stock's page's for all portfolios: the sum of the holdings' gains,
    with the dividends counted in them, rounded as a gain is printed. With any holding
    whose gain cannot be worked out, the quantity alone: a part would be a wrong figure.
    """
    unmarked = figures.marks(estimated=False, provisional=False)
    if not held:
        return _("Watching"), unmarked
    with maths():
        count = sum((holding.quantity for holding in held), Decimal(0))
    quantity = figures.quantity(count, locale=locale)
    gains = [holding.gain for holding in held]
    if any(gain is None for gain in gains):
        return _("You hold {quantity}").format(quantity=quantity), unmarked
    with maths():
        total = sum((gain for gain in gains if gain is not None), Gain.zero(display))
    dividends = counted_dividends([h for h in held if counted and not h.problems], display)
    gain = figures.gain_view(total, in_parts=False, dividends=dividends, locale=locale)
    amount = gain.total.money.text
    if gain.total.direction == "up":
        said = _("You hold {quantity}, up {amount}").format(quantity=quantity, amount=amount)
    elif gain.total.direction == "down":
        said = _("You hold {quantity}, down {amount}").format(quantity=quantity, amount=amount)
    else:
        said = _("You hold {quantity}, neither up nor down").format(quantity=quantity)
    return said, gain.marks


async def pin_cards(data: DataLayer, display: str, *, locale: str) -> list[PinCard]:
    """A card for each pinned stock, in the pins' order, with prices beside ``display``.

    The quotes are asked for in one call, and what is held is worked out once, of
    every portfolio, and only when a pinned stock has a trade. The closes, the alerts
    and the exchanges' states are read on a worker thread, and no source is asked for a
    price history. Never raises for a price, a rate or a history that cannot be had:
    the card leaves out what it cannot show.
    """
    instruments, counted = await asyncio.to_thread(_pinned, data)
    rows, summary = await _watch_rows(data, instruments, {}, display, locale=locale)
    holdings = () if summary is None else summary.holdings
    cards = []
    for row in rows:
        held = [h for h in holdings if h.instrument_id == row.instrument_id and h.quantity > 0]
        position, marks = _position(held, display, counted, locale)
        cards.append(
            PinCard(
                instrument_id=row.instrument_id,
                name=row.name,
                ticker=row.ticker,
                url=row.url,
                market=row.market,
                open=row.open,
                state=row.state,
                price=row.price,
                spark=row.spark,
                direction=row.direction,
                spark_says=row.spark_says,
                position=position,
                marks=marks,
                alert=row.alert,
                moving=row.moving,
            )
        )
    return cards


# --- the dashboard's sections --------------------------------------------------------------
#
# The totals at the top and the "All portfolios" row at the foot are one ``Totals``,
# worked out once from one ``summary(display)``: they cannot differ. Each portfolio's
# row is its own summary, rounded on its own, so the rows need not add up to the total
# row to the penny. The prices are asked for by the all-portfolios summary first, and
# each later summary finds them remembered (``QuoteService``).


@dataclass(frozen=True)
class PortfolioRow:
    # None: the "All portfolios" row.
    id: int | None
    name: str
    # "2 stocks": of the stocks something is held of. None on the "All portfolios" row.
    count: str | None
    # How its cost is worked out, as ``portfolios.method_name`` calls it. None on the
    # "All portfolios" row.
    method: str | None
    # None when no holding of it has a gain: nothing of it is in a total.
    worth: Money | None
    today: Change | None
    # The gain since bought, with its percentage, and what it is marked with.
    gain: Change | None
    gain_marks: Marks
    sold: SoldView | None
    # A sentence for each holding of it a figure is left out for. Empty on the "All
    # portfolios" row: each is said on its own portfolio's row.
    left_out: tuple[str, ...] = ()
    # What the sources of the prices its figures are built from ask to have shown.
    credits: tuple[Credit, ...] = ()


@dataclass(frozen=True)
class DashboardHoldings:
    """What the holdings come to: the totals at the top and a row for each portfolio,
    and the summary they were worked out from."""

    summary: Summary
    names: Names
    totals: Totals
    # One for each portfolio, in their order, then "All portfolios". Empty with no
    # portfolio.
    rows: tuple[PortfolioRow, ...]

    @property
    def held(self) -> frozenset[int]:
        """The instruments something is held of, in any portfolio."""
        return frozenset(
            holding.instrument_id for holding in self.summary.holdings if holding.quantity > 0
        )


def _portfolios_and_names(
    data: DataLayer, summary: Summary
) -> tuple[list[tuple[int, str, CostMethod]], Names]:
    """For a worker thread: every portfolio's id, name and way of working out cost, and
    the names ``summary`` is shown with."""
    with data.session_factory() as session:
        stored = [(row.id, row.name, row.cost_method) for row in list_portfolios(session)]
        return stored, holdings_view.load_names(session, summary)


async def dashboard_holdings(
    data: DataLayer,
    display: str,
    *,
    show_sold: bool = True,
    with_rows: bool = True,
    locale: str,
) -> DashboardHoldings:
    """The totals of every portfolio together, and a row for each and for all of them.

    Without ``with_rows`` there are no rows, and no portfolio is worked out on its own.

    The "All portfolios" row is built from the very ``Totals`` the top of the page
    shows. Without ``show_sold`` neither says what was made on shares sold. A
    portfolio deleted while this is worked out has no row.
    """
    summary = await data.holdings.summary(display)
    portfolios, names = await asyncio.to_thread(_portfolios_and_names, data, summary)
    totals = _totals_of(data, summary, names, show_sold, locale)
    rows: list[PortfolioRow] = []
    for portfolio_id, name, method in portfolios if with_rows else []:
        try:
            # One after another, after the summary of all: each price is remembered.
            own = await data.holdings.summary(display, portfolio_id)
        except PortfolioError:
            continue
        held = len({holding.instrument_id for holding in own.holdings if holding.quantity > 0})
        count = format_number(Decimal(held), locale)
        rows.append(
            _portfolio_row(
                portfolio_id,
                name,
                ngettext("{count} stock", "{count} stocks", held).format(count=count),
                method_name(method),
                _totals_of(data, own, names, show_sold, locale),
            )
        )
    if rows:
        rows.append(_portfolio_row(None, _("All portfolios"), None, None, totals, own_notes=False))
    return DashboardHoldings(summary, names, totals, tuple(rows))


async def portfolio_rows(
    data: DataLayer, display: str, *, show_sold: bool = True, locale: str
) -> tuple[Totals, list[PortfolioRow]]:
    """The totals at the top, and the rows of "Your portfolios" (``dashboard_holdings``)."""
    worked = await dashboard_holdings(data, display, show_sold=show_sold, locale=locale)
    return worked.totals, list(worked.rows)


def _totals_of(
    data: DataLayer, summary: Summary, names: Names, show_sold: bool, locale: str
) -> Totals:
    return holdings_view.totals(
        summary, names, show_sold=show_sold, credit_of=data.quotes.price_credit, locale=locale
    )


def _portfolio_row(
    portfolio_id: int | None,
    name: str,
    count: str | None,
    method: str | None,
    totals: Totals,
    *,
    own_notes: bool = True,
) -> PortfolioRow:
    gain = totals.gain
    return PortfolioRow(
        id=portfolio_id,
        name=name,
        count=count,
        method=method,
        worth=totals.worth,
        today=totals.today,
        gain=None if gain is None else gain.total,
        gain_marks=(
            figures.marks(estimated=False, provisional=False) if gain is None else gain.marks
        ),
        sold=totals.sold,
        left_out=(*totals.today_left_out, *totals.left_out) if own_notes else (),
        credits=totals.credits,
    )


@dataclass(frozen=True)
class AlertNear:
    alert_id: int
    instrument_id: int
    name: str
    ticker: str
    url: str
    # What it is for, told from its direction and whether the stock is held: "Sell".
    label: str
    direction: AlertDirection
    held: bool
    # Its target, as every page writes a price: "$400.00". The page says it in one
    # sentence keyed by the direction and whether the stock is held: "Sell at $400.00".
    target: str
    # How far the price is from the target, and what part of the price that is:
    # "$9.16 away", "2.34%". In pence for a share quoted in pence. A price already at
    # or past the target, the way the alert looks, is "Target reached", with no part.
    away: str
    percent: str | None
    # The credit the source of the price asks to have shown, when it asks for one.
    credit: Credit | None


class NearAlerts(NamedTuple):
    """What the section of alerts shows."""

    # The nearest to firing, nearest first.
    near: list[AlertNear]
    # How many alerts there are, whatever their state.
    total: int
    # How many are waiting for a price: active price alerts, with a price now or not.
    waiting: int


@dataclass(frozen=True)
class _Waiting:
    """What the database says of the alerts before any price is asked for."""

    # Every active price alert, in the order they were made.
    alerts: tuple[Alert, ...]
    instruments: Mapping[int, Instrument]
    refs: Mapping[int, InstrumentRef]
    # How many alerts there are, whatever their state.
    count: int
    # Those of the instruments that any portfolio has a trade in.
    traded: frozenset[int]
    display: str


def _read_waiting(data: DataLayer) -> _Waiting:
    """For a worker thread: it reads the database."""
    with data.session_factory() as session:
        count = session.scalar(select(func.count()).select_from(Alert)) or 0
        waiting = tuple(
            session.scalars(
                select(Alert)
                .where(Alert.kind == "price", Alert.status == "active")
                .order_by(Alert.id)
            )
        )
        ids = {alert.instrument_id for alert in waiting}
        instruments: dict[int, Instrument] = {}
        if ids:
            instruments = {
                row.id: row
                for row in session.scalars(select(Instrument).where(Instrument.id.in_(ids)))
            }
        return _Waiting(
            alerts=waiting,
            instruments=instruments,
            refs=instrument_refs(session, ids),
            count=count,
            traded=frozenset(held_instrument_ids(session) & ids),
            display=user_settings.display_currency(session),
        )


async def alerts_near(
    data: DataLayer,
    *,
    limit: int = 5,
    held: Collection[int] | None = None,
    locale: str,
) -> NearAlerts:
    """The active price alerts nearest to firing, how many alerts there are in all, and
    how many are waiting for a price.

    Nearest is by the distance as a part of the price now, the nearest first; of two
    as near, the one made first. A price already at or past its target, the way the
    alert looks, has reached it and comes first. An alert whose stock has no price
    now, or a price of nothing, is not near anything and is left out.

    ``held`` is the instruments something is held of, which says what an alert is for
    ("Sell" or "Watch"). When it is not given, it is worked out for the stocks with a
    trade only, one at a time, so that no other price is asked for.
    """
    waiting = await asyncio.to_thread(_read_waiting, data)
    if not waiting.alerts:
        return NearAlerts([], waiting.count, 0)
    quotes = (await data.quotes.get(list(waiting.refs.values()))).quotes
    if held is None:
        held = await _held_of(data, waiting.traded, waiting.display)
    found: list[tuple[Decimal, int, AlertNear]] = []
    for alert in waiting.alerts:
        instrument = waiting.instruments.get(alert.instrument_id)
        quote = quotes.get(alert.instrument_id)
        if (
            instrument is None
            or quote is None
            # A price in another currency is not measured from.
            or quote.currency != instrument.quote_currency
            or quote.price.is_zero()
        ):
            continue
        scale = instrument.quote_unit_scale
        far = distance(alert.direction, alert.threshold, quote.price, quote.currency, scale, locale)
        is_held = alert.instrument_id in held
        found.append(
            (
                # Never None: a price of nothing is passed over above.
                far.fraction or Decimal(0),
                alert.id,
                AlertNear(
                    alert_id=alert.id,
                    instrument_id=instrument.id,
                    name=instrument.name,
                    ticker=display_symbol(instrument),
                    url=stock_url(instrument.id),
                    label=label("price", alert.direction, is_held),
                    direction=alert.direction,
                    held=is_held,
                    target=figures.price(
                        alert.threshold, quote.currency, unit_scale=scale, locale=locale
                    ),
                    away=(
                        _("Target reached")
                        if far.reached
                        else _("{amount} away").format(amount=far.amount)
                    ),
                    percent=far.percent,
                    credit=data.quotes.price_credit(quote.source),
                ),
            )
        )
    found.sort(key=lambda near: (near[0], near[1]))
    return NearAlerts(
        [near for _fraction, _id, near in found[:limit]], waiting.count, len(waiting.alerts)
    )


async def _held_of(data: DataLayer, traded: frozenset[int], display: str) -> frozenset[int]:
    """Those of ``traded`` that something is held of, each worked out on its own."""
    held: set[int] = set()
    for instrument_id in sorted(traded):
        summary = await data.holdings.summary(display, instrument_id=instrument_id)
        if any(holding.quantity > 0 for holding in summary.holdings):
            held.add(instrument_id)
    return frozenset(held)


@dataclass(frozen=True)
class FiredLine:
    # The notification's own title: "Made-up Cars fell to ¥2,845".
    title: str
    # When it was sent, in the user's time zone, which is named.
    when: str
    # The stock's page. None when that cannot be told.
    url: str | None


def fired_recently(session: Session, *, limit: int = 5, locale: str) -> list[FiredLine]:
    """The alerts that fired last, the newest first: one line for each firing.

    A firing is logged once for each place it was sent to; the line is the one the app
    itself showed. A notice that is not an alert's, such as a split's, is not here.
    Reads the database on the calling thread.
    """
    zone = user_settings.time_zone(session)
    rows = session.execute(
        select(NotificationLog, Alert.instrument_id)
        .join(Alert, NotificationLog.alert_id == Alert.id)
        .where(NotificationLog.channel == IN_APP_CHANNEL)
        .order_by(NotificationLog.sent_at.desc(), NotificationLog.id.desc())
        .limit(limit)
    )
    return [
        FiredLine(
            title=log.title,
            when=format_when(log.sent_at, locale, zone),
            url=stock_url(instrument_id),
        )
        for log, instrument_id in rows
    ]


@dataclass(frozen=True)
class MoverRow:
    instrument_id: int
    name: str
    ticker: str
    url: str
    price: PriceView | NoPrice
    # What the price did since the previous close. None with no previous close.
    change: Change | None


def _watched(data: DataLayer) -> list[Instrument]:
    """For a worker thread: the stocks on any list, each once, in the lists' order."""
    with data.session_factory() as session:
        return watchlists.items(session)


async def movers(data: DataLayer, display: str, *, limit: int = 5, locale: str) -> list[MoverRow]:
    """The stocks on the watchlists that moved most today, up or down, each once.

    By the size of the day's move as a part of the previous close, the largest first;
    of two as large, the one earlier on the lists. A stock with no price or no previous
    close has no move and is not here. Quotes alone: no calendar is read and no history
    is asked for.
    """
    instruments = await asyncio.to_thread(_watched, data)
    if not instruments:
        return []
    quotes, views = await quotes_and_views(data, instruments, display, locale=locale)
    moved: list[tuple[Decimal, Instrument]] = []
    for instrument in instruments:
        quote = quotes.get(instrument.id)
        if quote is None or quote.currency != instrument.quote_currency:
            continue
        move = _day_move(quote)
        if move is not None:
            moved.append((abs(move), instrument))
    # Sorting keeps the lists' order among moves of one size.
    moved.sort(key=lambda pair: pair[0], reverse=True)
    rows = []
    for _size, instrument in moved[:limit]:
        view = views[instrument.id]
        rows.append(
            MoverRow(
                instrument_id=instrument.id,
                name=instrument.name,
                ticker=display_symbol(instrument),
                url=stock_url(instrument.id),
                price=view,
                change=view.change if isinstance(view, PriceView) else None,
            )
        )
    return rows


def credits_of(credits: Iterable[Credit | None]) -> tuple[Credit, ...]:
    """Each credit once, in the order they come: for a section to show under its rows."""
    found: list[Credit] = []
    for credit in credits:
        if credit is not None and credit not in found:
            found.append(credit)
    return tuple(found)
