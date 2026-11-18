"""What a stock's own page shows: its name, whether its exchange is open, and its price.

Nothing here works a figure out. The exchange's state is the calendar service's, and
the price is ``web/prices.py``'s.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.exchanges import Exchange
from stocker.i18n import _, format_time, format_weekday
from stocker.services.calendars import ExchangeStatus
from stocker.services.holdings import Holding
from stocker.services.instruments import display_symbol
from stocker.services.user_settings import DEFAULT_TIME_ZONE
from stocker.web.prices import NoPrice, PriceView, price_view, price_views


@dataclass(frozen=True)
class StockHeader:
    instrument_id: int
    name: str
    ticker: str
    # "Frankfurt (Xetra), closed. Opens 09:00 there, 08:00 for you." None for a coin
    # and for an instrument with no exchange.
    state_line: str | None
    price: PriceView | NoPrice


def stock_url(instrument_id: int) -> str:
    """Where a stored instrument's own page is."""
    return f"/stocks/{instrument_id}"


async def stock_header(
    data: DataLayer,
    instrument: Instrument,
    display: str,
    zone: str,
    *,
    locale: str,
    holding: Holding | None = None,
) -> StockHeader:
    """The top of a stock's page, with times in ``zone`` beside the exchange's own.

    ``holding`` is the stock as somebody holds it, from one ``HoldingsService.summary``
    in ``display``: the price is then the one that holding was valued at, at the rate it
    was valued at, and nothing is asked for again. Without it the quote and the rate
    are asked for here.

    The exchange's state is asked for on a worker thread: a calendar's first reading
    takes seconds.
    """
    now = data.clock.now()
    status = await asyncio.to_thread(data.calendars.status_of, instrument.kind, instrument.mic, now)
    exchange = None if instrument.mic is None else data.exchanges.get(instrument.mic)
    if holding is None:
        price = (await price_views(data, [instrument], display, locale=locale))[instrument.id]
    else:
        price = price_view(
            holding.quote, instrument, display, holding.live_rate, data=data, locale=locale
        )
    return StockHeader(
        instrument_id=instrument.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        state_line=state_line(status, exchange, zone, now, locale=locale),
        price=price,
    )


def state_line(
    status: ExchangeStatus | None,
    exchange: Exchange | None,
    zone: str,
    now: datetime,
    *,
    locale: str,
) -> str | None:
    """Whether the exchange is open, and when that next changes: there, and in ``zone``.

    None for what trades on no exchange (``status`` is None). ``zone`` is the reader's
    time zone setting. Until one is set it is UTC, and the second time is then named
    as UTC and not as the reader's own. When both zones give the same time it is said
    once. When the change is on another day than today, in either zone, each time
    carries the day it falls on in its own zone.
    """
    if status is None:
        return None
    if exchange is None or status.state == "unknown":
        name = status.mic if exchange is None else _name(exchange)
        return _("{exchange}: opening hours unknown.").format(exchange=name)
    state = _state(status).format(exchange=_name(exchange))
    change = status.next_change
    if change is None:
        return state
    there_zone = exchange.timezone
    with_day = _another_day(change, now, there_zone) or _another_day(change, now, zone)
    said = {
        "there": _clock(change, there_zone, with_day, locale),
        "here": _clock(change, zone, with_day, locale),
    }
    if _wall(change, there_zone) == _wall(change, zone):
        pattern = _change_there(status)
    elif zone == DEFAULT_TIME_ZONE:
        # No zone of the reader's own to go by: the time is named as what it is.
        pattern = _change_in_utc(status)
    else:
        pattern = _change_for_you(status)
    # Two sentences, each whole: the state, then when it changes.
    return _("{state} {change}").format(state=state, change=pattern.format(**said))


def _name(exchange: Exchange) -> str:
    """As the row of markets calls it: usually its city."""
    return exchange.short_name or exchange.name


def _wall(moment: datetime, zone: str) -> datetime:
    """What a clock on the wall in ``zone`` shows at ``moment``."""
    return moment.astimezone(ZoneInfo(zone)).replace(tzinfo=None)


def _another_day(moment: datetime, now: datetime, zone: str) -> bool:
    return _wall(moment, zone).date() != _wall(now, zone).date()


def _clock(moment: datetime, zone: str, with_day: bool, locale: str) -> str:
    time = format_time(moment, locale, zone)
    if not with_day:
        return time
    return _("{weekday} {time}").format(weekday=format_weekday(moment, locale, zone), time=time)


def _state(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("{exchange}, open.")
    if status.state == "break":
        return _("{exchange}, on its break.")
    if status.state == "holiday":
        return _("{exchange}, closed for a holiday.")
    return _("{exchange}, closed.")


def _change_for_you(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there, {here} for you.")
    if status.state == "break":
        return _("Reopens {there} there, {here} for you.")
    return _("Opens {there} there, {here} for you.")


def _change_in_utc(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there, {here} UTC.")
    if status.state == "break":
        return _("Reopens {there} there, {here} UTC.")
    return _("Opens {there} there, {here} UTC.")


def _change_there(status: ExchangeStatus) -> str:
    if status.state == "open":
        return _("Closes {there} there.")
    if status.state == "break":
        return _("Reopens {there} there.")
    return _("Opens {there} there.")
