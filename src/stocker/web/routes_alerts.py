"""Alerts, kept from the pages: the list, the form that adds one or edits one, and
pause, resume, switch back on and delete, of one alert or of several.

The Alerts page is built around how far each alert is from firing. A row says the
stock, what the alert is for and its target, the price now and when that price is
from, the gap in money and as a part of the price, when the alert was made and last
fired, and its note. The alerts that are switched on come first, the nearest first
(``alert_view.order``); then the paused; then those that fired, the last fired first.
How near is said by the one view every page uses (web/alert_view.py), with the splits
of the day and the day the price is from, so that a move on a split day is read as
the check reads it. A row can say "Target reached" of an alert that does not fire as
it is, one that waits to be armed again or whose price is from outside the session:
its status and the time of its price say so beside it. An alert is added on a stock
that is followed already, or on one found with the search.

While the price of a stock with an alert that is switched on can still move, the
list asks for its rows again every ``Settings.page_refresh_seconds``. Each row of
figures is answered by its id, for its own place: the form open under a row, the one
that adds an alert and what is ticked are never touched. The order of the rows is
that of the page as it was read. With nothing left that can move, 286 says to stop.

The form opens in place, on a stock's own page or on the Alerts page, and without
scripts on a page of its own. It is sent and answered: nothing is stored before the
server has said so. An alert that was added is answered with the part of the page the
form was opened on, read again from the database; what is refused, with 422 and the
form as it was typed, the sentence saying why beside its field.

What changes or deletes alerts that are there is answered with no more than changed:
the row of the alert, the rows taken out, and the few parts that speak of all the
alerts, each for its own place (``_changed`` here, ``routes_stock.alerts_changed`` on
a stock's page). The form that adds an alert and a form open under another row are
never in such an answer, so what was typed into one is not lost.

An alert is on a stored stock: the form is opened for one, and reads its price, the
cost of what is held of it and its year's range. Two questions are asked before a
doubtful target is stored, in this order, each answered before anything is written:
whether a price far above the latest of a share quoted in pence was meant in pence,
and whether a target the price has met already should be saved all the same. Neither
is asked of an edit that leaves the target alone.

A route that stores awaits first, the price, the cost and the followed target, and
then writes once, in one transaction on a worker thread. Then the targets that follow
a cost are worked out again.
"""

import asyncio
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.after_trade import alerts_follow
from stocker.datalayer import DataLayer
from stocker.db.models import Alert, AlertStatus, Instrument
from stocker.domain.types import Quote
from stocker.i18n import _, format_date, format_when, ngettext
from stocker.providers.registry import Credit
from stocker.services import user_settings
from stocker.services.alert_eval import SplitToday, target_met
from stocker.services.alerts import (
    AlertError,
    NewAlert,
    StatusAction,
    create_alert,
    delete_alerts,
    edit_alert,
    set_status,
)
from stocker.services.corporate_actions import day_zone
from stocker.services.instruments import (
    display_symbol,
    followed_instrument_ids,
    instrument_refs,
)
from stocker.services.portfolios import list_portfolios
from stocker.services.splits import split_today
from stocker.services.trades import held_instrument_ids
from stocker.services.user_settings import AlertDefaults
from stocker.web import alert_view, figures, routes_stock
from stocker.web.alert_form import (
    ALERTS_PATH,
    AlertForm,
    AlertTyped,
    Confirm,
    NoAlertForm,
    Refused,
    Where,
    alert_form,
    alert_gone,
    back,
    beside,
    followed_target,
    pence_question,
    read,
    same_target,
    stock_gone,
    stored_typed,
)
from stocker.web.alert_view import Progress
from stocker.web.pages import (
    data_of,
    is_htmx,
    locale_of,
    render,
    see_other,
    stock_url,
    writing,
)
from stocker.web.prices import NoPrice, PriceView, quote_and_rate, quotes_and_views
from stocker.web.questions import Question

router = APIRouter()

# The ``id`` of the list's part of the Alerts page, which asks for its rows again.
PANEL_ID = "alerts-panel"
# The ``id`` of its rows and what deletes the ticked ones: all but what adds an alert.
LIST_ID = "alerts-list"
# The ``id`` of the form that deletes the alerts that are ticked.
BULK_ID = "alerts-bulk"
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]
# An id, as it is sent: no longer than any that is one.
_NUMBER = re.compile(r"[0-9]{1,9}")
# What HTMX takes as "put this in its place, and do not ask again".
_STOP_ASKING = 286
# The states of an exchange in which a price can still change today.
_MAY_CHANGE = frozenset({"open", "break", "unknown"})
# Before any alert fired: an alert that fired and says no time comes last of them.
_NEVER = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class AlertRow:
    """One alert as the list shows it."""

    id: int
    name: str
    ticker: str
    # The stock's own page.
    url: str
    # What it is for: "Sell", "Watch", "Buy", "Warn me", "Moves".
    label: str
    # What it waits for: "€76.00", "80p", "5% in a day", "€72.00, 20% above your cost".
    target: str
    # The price now, as every page writes a price per share. None when none could be
    # had, and when it came in another currency than the stock's.
    price: str | None
    # When that price is from, in the user's time zone, which is named. None with no price.
    price_when: str | None
    # What the price's source asks to have shown beside it, if anything.
    credit: Credit | None
    # How near it is: the gap in money and as a part of the price, or the one
    # sentence that stands for them.
    progress: Progress
    # The day it was made, and when it last fired: in the user's time zone.
    created: str
    last_fired: str | None
    status: AlertStatus
    # What it is doing when that is not simply waiting for its target: "Paused",
    # "Fired …", "Fired …; waits for the price to go back past €58.80". None otherwise.
    state: str | None
    note: str
    # What can be done to it, as the addresses say it: "pause", "resume" or
    # "switch_on", then "edit" and "delete".
    can: tuple[str, ...]


@dataclass(frozen=True)
class Followed:
    """A stock an alert can be added on from the Alerts page."""

    id: int
    name: str
    ticker: str


@dataclass(frozen=True)
class _Known:
    """What is read of the alerts before any price is asked for."""

    # In the order they were made.
    alerts: Sequence[Alert]
    instruments: Mapping[int, Instrument]
    # For each instrument a split takes effect on today: see ``splits.split_today``.
    splits_today: Mapping[int, SplitToday]
    # Those of the instruments any portfolio has a trade in.
    traded: frozenset[int]
    # The user's time zone and display currency.
    zone: str
    display: str
    # Whether the price of a stock with an alert that is switched on can still change today.
    moving: bool
    followed: Sequence[Followed]


@dataclass(frozen=True)
class _Listed:
    """The Alerts page's list, read and worked out."""

    rows: Sequence[AlertRow]
    followed: Sequence[Followed]
    # How many seconds until the rows are asked for again. None: nothing can move.
    refresh: int | None


def _followed(session: Session) -> list[Followed]:
    """The stocks an alert can be added on from the Alerts page: those followed, by name."""
    followed_ids = followed_instrument_ids(session)
    return sorted(
        (
            Followed(instrument.id, instrument.name, display_symbol(instrument))
            for instrument in session.scalars(
                select(Instrument).where(Instrument.id.in_(followed_ids))
            )
        ),
        key=lambda stock: (stock.name.casefold(), stock.id),
    )


def _read(data: DataLayer, now: datetime, only: int | None) -> _Known:
    """For a worker thread: it reads the database, and the first reading of a calendar
    takes seconds. Every alert, or the one alert ``only``. No source is asked for anything."""
    with data.session_factory() as session:
        wanted = select(Alert).order_by(Alert.id)
        if only is not None:
            wanted = wanted.where(Alert.id == only)
        alerts = list(session.scalars(wanted))
        ids = {alert.instrument_id for alert in alerts}
        instruments = {
            instrument.id: instrument
            for instrument in session.scalars(select(Instrument).where(Instrument.id.in_(ids)))
        }
        # Only a day's move is read differently on the day of a split.
        refs = instrument_refs(
            session, {alert.instrument_id for alert in alerts if alert.kind == "pct_day"}
        )
        splits_today = {
            instrument_id: factor
            for instrument_id, ref in refs.items()
            if (factor := split_today(session, ref, now, data.exchanges, data.calendars))
            is not None
        }
        followed = _followed(session) if only is None else []
        known = _Known(
            alerts=alerts,
            instruments=instruments,
            splits_today=splits_today,
            traded=frozenset(held_instrument_ids(session) & ids),
            zone=user_settings.time_zone(session),
            display=user_settings.display_currency(session),
            moving=False,
            followed=followed,
        )
    waited_on = {alert.instrument_id for alert in alerts if alert.status == "active"}
    return replace(
        known, moving=_may_change(data, [instruments[one] for one in sorted(waited_on)], now)
    )


def _may_change(data: DataLayer, instruments: Sequence[Instrument], now: datetime) -> bool:
    """Whether a price of any of ``instruments`` can still change today: its exchange is
    open, or its hours are not known, or it is a coin, which trades at every hour."""
    asked: set[str] = set()
    for instrument in instruments:
        if instrument.kind == "crypto" or instrument.mic is None:
            return True
        if instrument.mic in asked:
            continue
        asked.add(instrument.mic)
        if data.calendars.status(instrument.mic, now).state in _MAY_CHANGE:
            return True
    return False


async def _held(data: DataLayer, traded: Collection[int], display: str) -> set[int]:
    """Those of ``traded`` that are held now, which says what an alert is for. Nothing
    is asked for when none of them has a trade, and no price is asked for either way."""
    if not traded:
        return set()
    summary = await data.holdings.summary(display, priced=False)
    return {
        holding.instrument_id
        for holding in summary.holdings
        if holding.instrument_id in traded and holding.quantity > 0
    }


def _row(
    alert: Alert,
    instrument: Instrument,
    quote: Quote | None,
    view: PriceView | NoPrice | None,
    *,
    held: bool,
    split: SplitToday | None,
    zone: str,
    data: DataLayer,
    now: datetime,
    locale: str,
) -> AlertRow:
    """``alert`` as the list shows it, measured from ``quote``.

    ``view`` is that quote as a page writes a price. ``split`` is what a price from
    before today's splits is multiplied by, None with none today. ``zone`` is the
    user's time zone: every time in the row is in it, and names it.
    """
    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    quote_day = None
    if quote is not None:
        its_zone = day_zone(instrument.kind, instrument.mic, data.exchanges)
        quote_day = alert_view.quote_day(quote.as_of, its_zone, now)
    progress = alert_view.progress(
        alert, quote, currency, scale, locale=locale, split_today=split, quote_day=quote_day
    )
    # A price that is not shown is said by the gap: "No price just now".
    shown = view if isinstance(view, PriceView) and quote is not None else None
    waits = alert.status != "active" or not alert.armed
    return AlertRow(
        id=alert.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        url=stock_url(instrument.id),
        label=alert_view.label(alert.kind, alert.direction, held),
        target=alert_view.target_text(alert, currency, scale, locale=locale),
        price=None if shown is None else shown.own,
        price_when=None
        if shown is None or quote is None
        else format_when(quote.as_of, locale, zone),
        credit=None if shown is None else shown.credit,
        progress=progress,
        created=format_date(alert.created_at.astimezone(ZoneInfo(zone)).date(), locale),
        last_fired=None
        if alert.last_fired_at is None
        else format_when(alert.last_fired_at, locale, zone),
        status=alert.status,
        state=alert_view.status_text(alert, zone, currency, scale, locale=locale)
        if waits
        else None,
        note=alert.note,
        can=(alert_view.next_action(alert.status), "edit", "delete"),
    )


def _in_order(rows: Sequence[tuple[Alert, AlertRow]]) -> list[AlertRow]:
    """The rows as the page lists them: those switched on, the nearest first; then the
    paused, likewise; then those that fired, the last fired first."""

    def near(pair: tuple[Alert, AlertRow]) -> tuple[int, Decimal, int]:
        return alert_view.order(pair[1].progress, pair[0].id)

    def fired_when(pair: tuple[Alert, AlertRow]) -> datetime:
        return pair[0].last_fired_at or _NEVER

    def of(status: AlertStatus) -> list[tuple[Alert, AlertRow]]:
        return [pair for pair in rows if pair[0].status == status]

    # ``rows`` come in the order made, which a sort keeps among equals.
    ordered = [
        *sorted(of("active"), key=near),
        *sorted(of("paused"), key=near),
        *sorted(of("fired"), key=fired_when, reverse=True),
    ]
    return [row for _alert, row in ordered]


async def _listed(request: Request, only: int | None = None) -> _Listed:
    """The list of the Alerts page, or of it the one alert ``only``.

    The alerts, the day's splits and the exchanges' states are read on a worker
    thread; then the prices are asked for in one call. Never raises for a price that
    cannot be had: the row says so.
    """
    data = data_of(request)
    locale = locale_of(request)
    now = data.clock.now()
    known = await asyncio.to_thread(_read, data, now, only)
    held = await _held(data, known.traded, known.display)
    quotes, views = await quotes_and_views(
        data,
        [known.instruments[one] for one in sorted(known.instruments)],
        known.display,
        locale=locale,
    )
    rows = [
        (
            alert,
            _row(
                alert,
                known.instruments[alert.instrument_id],
                quotes.get(alert.instrument_id),
                views.get(alert.instrument_id),
                held=alert.instrument_id in held,
                split=known.splits_today.get(alert.instrument_id),
                zone=known.zone,
                data=data,
                now=now,
                locale=locale,
            ),
        )
        for alert in known.alerts
    ]
    refresh: int | None = None
    if known.moving:
        refresh = request.app.state.settings.page_refresh_seconds
    return _Listed(rows=_in_order(rows), followed=known.followed, refresh=refresh)


def _shown(listed: _Listed, *, problem: str | None = None) -> dict[str, Any]:
    """What the templates of the list are given. ``problem`` is why deleting the ticked
    alerts was refused. Nothing was just done, so nothing is said of it: that is sent
    to its own place by what does something (``_changed``)."""
    return {
        "alerts": listed.rows,
        "followed": listed.followed,
        "refresh": listed.refresh,
        "said": None,
        "problem": problem,
    }


@router.get(ALERTS_PATH)
async def alerts_page(request: Request) -> HTMLResponse:
    return render(request, "alerts.html", **_shown(await _listed(request)))


@router.get(ALERTS_PATH + "/rows")
async def rows_again(request: Request) -> HTMLResponse:
    """What the list is answered with when it asks for itself again: each row of
    figures, for its own place. With nothing left that can move, 286 with them."""
    listed = await _listed(request)
    status_code = 200 if listed.refresh else _STOP_ASKING
    return render(request, "_alerts_refreshed.html", status_code, alerts=listed.rows)


# --- the form ------------------------------------------------------------------------------


def _where(where: str) -> Where:
    """The page a form says it was opened on: the Alerts page unless it is a stock's."""
    return "stock" if where.strip() == "stock" else "alerts"


def _id(typed: str) -> int | None:
    """An id as a form sends it. None for what is none."""
    return int(typed) if _NUMBER.fullmatch(typed.strip()) else None


@dataclass(frozen=True)
class _Stored:
    """What the database has of what a form is for."""

    instrument: Instrument
    # None for a new alert.
    alert: Alert | None


def _stock(request: Request, instrument_id: int) -> _Stored | None:
    """For a worker thread: it reads the database. None for a stock that is not stored."""
    with request.app.state.session_factory() as session:
        instrument = session.get(Instrument, instrument_id)
        return None if instrument is None else _Stored(instrument, None)


def _stored_alert(request: Request, alert_id: int) -> _Stored | None:
    """For a worker thread: it reads the database. None for an alert that is not there."""
    with request.app.state.session_factory() as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            return None
        # The table keeps the stock there as long as the alert is.
        return _Stored(session.get_one(Instrument, alert.instrument_id), alert)


def _settled(request: Request) -> tuple[AlertDefaults, frozenset[int]]:
    """For a worker thread: it reads the database. What a new alert starts with, and
    the ids of the portfolios there are."""
    with request.app.state.session_factory() as session:
        return (
            user_settings.alert_defaults(session),
            frozenset(row.id for row in list_portfolios(session)),
        )


def _answer(
    request: Request, form: AlertForm | NoAlertForm, status_code: int = 200
) -> HTMLResponse:
    """The form, or what stands in its place: alone for HTMX, which puts it where the
    form is, and otherwise on a page of its own."""
    template = "_alert_form.html" if is_htmx(request) else "alert.html"
    return render(request, template, status_code, form=form)


@router.get(ALERTS_PATH + "/form")
async def form_page(
    request: Request,
    instrument_id: str = "",
    alert_id: str = "",
    where: str = "",
    switched: str = "",
    direction: str = "",
    price: str = "",
    percent: str = "",
    follow: str = "",
    follow_pct: str = "",
    portfolio: str = "",
    after_fire: str = "",
    margin: str = "",
    cooldown: str = "",
    note: str = "",
) -> HTMLResponse:
    """The form that adds an alert on the stock ``instrument_id``, or edits ``alert_id``.

    It is also what the form itself asks while it is typed into, with its fields in
    the address: when the direction is changed (``switched``), when the price is
    left, and when what is followed is chosen. The suggestions of that direction, the
    followed target and the price in the display currency come back written.

    With no direction in the address the form is opened: an alert that is edited is
    then written into it. For a stock or an alert that is no longer there, the
    sentence saying so in the form's place: to HTMX with 200, so that it is shown,
    and otherwise on a page with 404. A 404 too when neither is named.
    """
    edited = _id(alert_id)
    wanted = _id(instrument_id)
    stored: _Stored | None = None
    if edited is not None:
        stored = await asyncio.to_thread(_stored_alert, request, edited)
    elif wanted is not None:
        stored = await asyncio.to_thread(_stock, request, wanted)
    elif not alert_id.strip():
        raise HTTPException(status_code=404)
    if stored is None:
        gone = alert_gone() if alert_id.strip() else stock_gone()
        return _answer(request, gone, 200 if is_htmx(request) else 404)
    if stored.alert is not None and not direction:
        typed = stored_typed(stored.alert, locale_of(request))
    else:
        typed = AlertTyped(
            direction=direction.strip(),
            price=price.strip(),
            percent=percent.strip(),
            follow=follow.strip(),
            follow_pct=follow_pct.strip(),
            portfolio=portfolio.strip(),
            after_fire=after_fire.strip(),
            margin=margin.strip(),
            cooldown=cooldown.strip(),
            note=note.strip(),
        )
    form = await alert_form(
        request,
        stored.instrument,
        typed,
        alert=stored.alert,
        where=_where(where),
        switched=bool(switched.strip()),
    )
    return _answer(request, form)


# --- saving --------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Answers:
    """What a form that was asked something sends back with what was typed."""

    # The price a question about pence was asked of, and its answer: the smaller
    # price to store in its place, or that the price is meant as it is typed.
    asked: str = ""
    price_meant: str = ""
    confirmed: bool = False
    # The target that was said to be met already, and that it is to be saved anyway.
    met_asked: str = ""
    confirm_met: bool = False
    # Neither: the form again, to change what was typed.
    change: bool = False


def _met_key(new: NewAlert) -> str:
    """What names a target that was asked about: an answer is for that one only."""
    return f"{new.direction} {new.threshold.normalize():f}"


def _store(request: Request, alert_id: int | None, new: NewAlert) -> None:
    """For a worker thread: the one write that adds an alert, or changes the stored one."""
    now = data_of(request).clock.now()
    with writing(request) as session:
        if alert_id is None:
            create_alert(session, new, now)
        else:
            edit_alert(session, alert_id, new, now)


async def _panel(request: Request) -> HTMLResponse:
    """The list of the Alerts page, read again, for the place of the old one: whatever
    asked for it asked for a smaller place, for what is refused."""
    page = render(request, "_alerts_table.html", **_shown(await _listed(request)))
    page.headers["HX-Retarget"] = f"#{PANEL_ID}"
    page.headers["HX-Reswap"] = "outerHTML"
    return page


@dataclass(frozen=True)
class _Left:
    """What is read after alerts were deleted, for what the Alerts page is answered with."""

    # Whether any alert at all is left.
    alerts: bool
    followed: Sequence[Followed]


def _left(session: Session) -> _Left:
    return _Left(session.scalar(select(Alert.id).limit(1)) is not None, _followed(session))


async def _changed(
    request: Request,
    *,
    said: str | None = None,
    left: _Left | None = None,
    picked: int | None = None,
    gone: Collection[int] = (),
    edited: int | None = None,
    bulk: bool = False,
) -> HTMLResponse:
    """What a change to alerts that are there is answered with on the Alerts page: no
    more than changed, each part for its own place (_alerts_changed.html).

    ``said`` is what was done, which takes the place of what was said before: nothing
    does, when nothing is given. ``left`` is given when alerts were deleted: the stocks
    an alert can be added on are sent again, ``picked`` still chosen, and the rows of
    ``gone`` are taken out. With no alert left the list is answered instead, for its
    own place, which says there is none. ``edited`` is an alert whose form was saved:
    the place of the form is answered, empty, and the row of figures is sent to its
    own. ``bulk`` is for the form that deletes the ticked alerts, which asked for its
    own place: itself again.
    """
    emptied = left is not None and not left.alerts
    row = None
    if edited is not None:
        # One deleted since it was saved has no row: only its form is closed.
        row = next(iter((await _listed(request, only=edited)).rows), None)
    page = render(
        request,
        "_alerts_changed.html",
        said=said,
        picker=left is not None,
        followed=() if left is None else left.followed,
        picked=picked,
        gone=() if emptied else sorted(gone),
        alert=row,
        closes=edited is not None,
        listed=emptied,
        bulk=bulk and not emptied,
        # The list, when it is answered, says there is no alert.
        alerts=(),
        problem=None,
    )
    if emptied:
        page.headers["HX-Retarget"] = f"#{LIST_ID}"
        page.headers["HX-Reswap"] = "outerHTML"
    return page


async def _saved(
    request: Request, instrument_id: int, where: Where, edited: int | None = None
) -> Response:
    """Answer an alert that was stored. Without scripts, by sending the browser to the
    page its form was opened on. With them, an alert that was added with that part of
    the page, read back after it; one that was there (``edited``) with its own row
    and what else speaks of it, so that every other form that is open stays open."""
    if not is_htmx(request):
        return see_other(back(instrument_id, where))
    if where == "stock":
        if edited is None:
            return await routes_stock.alerts_changed(request, instrument_id)
        return await routes_stock.alerts_changed(request, instrument_id, edited=edited)
    if edited is None:
        return await _panel(request)
    return await _changed(request, edited=edited)


async def _save(
    request: Request, stored: _Stored, typed: AlertTyped, where: Where, said: _Answers
) -> Response:
    """Store the alert the form says, or change the stored one into it, and answer."""
    instrument, alert = stored.instrument, stored.alert
    data = data_of(request)
    locale = locale_of(request)
    currency = instrument.quote_currency
    ticker = display_symbol(instrument)

    # Each answer is for the price it was asked of: once another is in the field, it
    # answers nothing.
    asked = said.asked.strip()
    same_price = bool(asked) and asked == typed.price.strip()
    kept = ""
    if same_price and said.price_meant.strip():
        typed = replace(typed, price=said.price_meant.strip())
    elif same_price and said.confirmed:
        kept = asked

    async def answer(
        status_code: int = 200,
        *,
        errors: Mapping[str, str] | None = None,
        question: Question | None = None,
        confirm: Confirm | None = None,
    ) -> HTMLResponse:
        form = await alert_form(
            request,
            instrument,
            typed,
            alert=alert,
            where=where,
            errors=errors,
            question=question,
            confirm=confirm,
            kept=kept,
        )
        return _answer(request, form, status_code)

    if said.change:
        return await answer()
    defaults, portfolio_ids = await asyncio.to_thread(_settled, request)
    try:
        what = read(typed, defaults, locale=locale)
    except Refused as refused:
        return await answer(422, errors=refused.errors)
    if what.portfolio_id is not None and what.portfolio_id not in portfolio_ids:
        # Before its cost is asked for: nothing is held in a portfolio that is not there.
        no_portfolio = {"portfolio": _("That portfolio is no longer there.")}
        return await answer(422, errors=no_portfolio)

    # An edit of the note, or of what happens after a firing: the target stays the
    # one in use, whatever a cost would make of it now, and nothing is asked of it.
    unchanged = alert is not None and same_target(alert, what)
    target: Decimal | None = None
    if what.kind == "pct_cost":
        if alert is not None and unchanged:
            target = alert.threshold
        else:
            assert what.follow_pct is not None
            found = await followed_target(
                data, instrument, what.direction, what.follow_pct, what.portfolio_id
            )
            if isinstance(found, str):
                return await answer(422, errors={"follow": found})
            target = found
    new = what.new(instrument.id, target)

    if not unchanged:
        # Asked for before either question: the latest price is what both are about.
        quote, _rate = await quote_and_rate(data, instrument, currency)
        if what.kind == "price" and not kept:
            latest = data.quotes.remembered(instrument.id)
            question = pence_question(
                new.threshold,
                None if latest is None or latest.currency != currency else latest.price,
                currency,
                instrument.quote_unit_scale,
                locale=locale,
            )
            if question is not None:
                return await answer(question=replace(question, asked=typed.price.strip()))
        met = _met_key(new)
        if what.kind != "pct_day" and not (said.confirm_met and said.met_asked == met):
            if quote is not None and quote.currency != currency:
                # The target is in the stock's currency: a price in another cannot be
                # held against it.
                mismatch = _(
                    "The price of {ticker} came in {quoted}, not in {expected}, so the alert "
                    "was not saved. Try again in a minute."
                ).format(ticker=ticker, quoted=quote.currency, expected=currency)
                beside_what = "follow" if what.kind == "pct_cost" else "price"
                return await answer(422, errors={beside_what: mismatch})
            if quote is not None and target_met(new.direction, new.threshold, quote.price):
                sentence = _(
                    "{ticker} is already at {price}, so this alert would fire at the first "
                    "price it can be judged on. Price from {source}. Save it anyway?"
                ).format(
                    ticker=ticker,
                    price=figures.price(
                        quote.price,
                        currency,
                        unit_scale=instrument.quote_unit_scale,
                        locale=locale,
                    ),
                    source=data.quotes.source_name(quote.source),
                )
                return await answer(
                    confirm=Confirm(sentence, data.quotes.price_credit(quote.source), met)
                )

    try:
        await asyncio.to_thread(_store, request, None if alert is None else alert.id, new)
    except AlertError as error:
        return await answer(422, errors={beside(error, typed): error.message})
    except LookupError:
        # Deleted since the form was read.
        gone = stock_gone() if alert is None else alert_gone()
        return _answer(request, gone, 422)
    # Its target may follow a cost: worked out again from what is held now.
    await alerts_follow(data, instrument.id)
    return await _saved(request, instrument.id, where, None if alert is None else alert.id)


@router.post(ALERTS_PATH)
async def add(
    request: Request,
    instrument_id: _Typed = "",
    where: _Typed = "",
    direction: _Typed = "",
    price: _Typed = "",
    percent: _Typed = "",
    follow: _Typed = "",
    follow_pct: _Typed = "",
    portfolio: _Typed = "",
    after_fire: _Typed = "",
    margin: _Typed = "",
    cooldown: _Typed = "",
    note: _Typed = "",
    asked: _Typed = "",
    price_meant: _Typed = "",
    confirmed: _Typed = "",
    met_asked: _Typed = "",
    confirm_met: _Typed = "",
    change: _Typed = "",
) -> Response:
    """Add an alert on a stored stock. For a stock that is not stored, 422 and the
    sentence saying so in the form's place."""
    wanted = _id(instrument_id)
    stored = None if wanted is None else await asyncio.to_thread(_stock, request, wanted)
    if stored is None:
        return _answer(request, stock_gone(), 422)
    typed = AlertTyped(
        direction=direction.strip(),
        price=price.strip(),
        percent=percent.strip(),
        follow=follow.strip(),
        follow_pct=follow_pct.strip(),
        portfolio=portfolio.strip(),
        after_fire=after_fire.strip(),
        margin=margin.strip(),
        cooldown=cooldown.strip(),
        note=note.strip(),
    )
    said = _Answers(
        asked, price_meant, confirmed == "1", met_asked, confirm_met == "1", change == "1"
    )
    return await _save(request, stored, typed, _where(where), said)


def _delete(request: Request, alert_ids: Collection[int]) -> tuple[int, _Left]:
    """For a worker thread: the one write that deletes alerts. How many there were, and
    what is left."""
    with writing(request) as session:
        count = delete_alerts(session, alert_ids)
        return count, _left(session)


def _delete_one(request: Request, alert_id: int) -> tuple[int, _Left] | None:
    """For a worker thread: the one write that deletes one alert. The stock it was on
    and what is left, None for an alert that is not there."""
    with writing(request) as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            return None
        instrument_id = alert.instrument_id
        delete_alerts(session, [alert_id])
        return instrument_id, _left(session)


# Before the addresses of one alert: "delete" is no alert's id.
@router.post(ALERTS_PATH + "/delete")
async def delete_selected(
    request: Request,
    alert: Annotated[list[str] | None, Form()] = None,
    instrument_id: _Typed = "",
) -> Response:
    """Delete the alerts that are ticked. What they sent stays in the log.

    With none ticked nothing is deleted: 422, and the sentence saying so beside the
    button. To HTMX that is the button's form alone, so that no row and no open form
    is lost. An id of no alert, and of one deleted meanwhile, is passed over.

    To HTMX what was deleted is answered with the button's form again, and beside it
    (``_changed``) how many went, the row of each ticked alert taken out, and the
    stocks an alert can be added on, with ``instrument_id`` still chosen: the one the
    page had chosen. No row that is left is sent. With no alert left it is the list,
    which says there is none.
    """
    ticked = {found for typed in alert or () if (found := _id(typed)) is not None}
    if not ticked:
        problem = _("Select at least one alert.")
        if is_htmx(request):
            return render(request, "_alerts_bulk.html", 422, problem=problem)
        shown = _shown(await _listed(request), problem=problem)
        return render(request, "alerts.html", 422, **shown)
    count, left = await asyncio.to_thread(_delete, request, ticked)
    if not is_htmx(request):
        return see_other(ALERTS_PATH)
    if count:
        said = ngettext("{count} alert was deleted.", "{count} alerts were deleted.", count).format(
            count=count
        )
    else:
        said = _("Those alerts were deleted already.")
    return await _changed(
        request, said=said, left=left, picked=_id(instrument_id), gone=ticked, bulk=True
    )


@router.post(ALERTS_PATH + "/{alert_id}")
async def edit(
    request: Request,
    alert_id: str,
    where: _Typed = "",
    direction: _Typed = "",
    price: _Typed = "",
    percent: _Typed = "",
    follow: _Typed = "",
    follow_pct: _Typed = "",
    portfolio: _Typed = "",
    after_fire: _Typed = "",
    margin: _Typed = "",
    cooldown: _Typed = "",
    note: _Typed = "",
    asked: _Typed = "",
    price_meant: _Typed = "",
    confirmed: _Typed = "",
    met_asked: _Typed = "",
    confirm_met: _Typed = "",
    change: _Typed = "",
) -> Response:
    """Change a stored alert into what the form says. It stays on its stock, whatever
    is sent. For an alert that is no longer there, 422 and the sentence saying so in
    the form's place."""
    edited = _id(alert_id)
    if edited is None:
        # No id of an alert at all: nothing a form could have sent.
        raise HTTPException(status_code=404)
    stored = await asyncio.to_thread(_stored_alert, request, edited)
    if stored is None:
        return _answer(request, alert_gone(), 422)
    typed = AlertTyped(
        direction=direction.strip(),
        price=price.strip(),
        percent=percent.strip(),
        follow=follow.strip(),
        follow_pct=follow_pct.strip(),
        portfolio=portfolio.strip(),
        after_fire=after_fire.strip(),
        margin=margin.strip(),
        cooldown=cooldown.strip(),
        note=note.strip(),
    )
    said = _Answers(
        asked, price_meant, confirmed == "1", met_asked, confirm_met == "1", change == "1"
    )
    return await _save(request, stored, typed, _where(where), said)


# --- pause, resume, switch back on, delete -------------------------------------------------


def _set(request: Request, alert_id: int, action: StatusAction) -> int | None:
    """For a worker thread: the one write that changes an alert's status. The stock
    the alert is on, None for an alert that is not there."""
    with writing(request) as session:
        try:
            return set_status(session, alert_id, action).instrument_id
        except LookupError:
            return None


@router.post(ALERTS_PATH + "/{alert_id}/{action}")
async def change_status(
    request: Request, alert_id: str, action: StatusAction, where: _Typed = ""
) -> Response:
    """Pause an alert, resume it, or switch it back on after it fired. Each applies
    only from the status it starts from. A 404 for an alert that is not there.

    To HTMX the answer is the alert's row, read again, for the place of the old one.
    From a stock's own page (``where``) the track goes with the row, for its own
    place, and the chart is told: both show the targets that are waited for.
    """
    changed = _id(alert_id)
    instrument_id = None
    if changed is not None:
        instrument_id = await asyncio.to_thread(_set, request, changed, action)
    if changed is None or instrument_id is None:
        raise HTTPException(status_code=404)
    if not is_htmx(request):
        return see_other(back(instrument_id, _where(where)))
    if _where(where) == "stock":
        return await routes_stock.alerts_changed(request, instrument_id, row=changed)
    listed = await _listed(request, only=changed)
    if not listed.rows:
        # Deleted since it was changed: nothing takes the row's place.
        return Response(status_code=200)
    return render(request, "_alert_row.html", alert=listed.rows[0])


@router.delete(ALERTS_PATH + "/{alert_id}")
async def delete_alert(
    request: Request, alert_id: str, where: str = "", instrument_id: str = ""
) -> Response:
    """Delete an alert. A 404 for one that is not there, so that a delete sent twice
    brings nothing back. What it sent stays in the log.

    Nothing takes the row's place, on either page, until the last alert goes: then the
    answer is the list, which says there is none, in place of a table with no rows.

    From a stock's own page (``where``, in the address: a delete carries no form) the
    track of that stock's alerts goes with it, for its own place. On the Alerts page
    (``_changed``) what was said of an earlier delete is taken away, and the stocks an
    alert can be added on are sent again, since the stock may have been followed
    through this alert alone; ``instrument_id`` is the one the page had chosen, and
    stays chosen. No answer holds the form that adds an alert or another alert's row:
    a form that is open stays open, with what was typed into it.
    """
    deleted = _id(alert_id)
    gone = None
    if deleted is not None:
        gone = await asyncio.to_thread(_delete_one, request, deleted)
    if gone is None:
        raise HTTPException(status_code=404)
    on_stock, left = gone
    if not is_htmx(request):
        return Response(status_code=200)
    if _where(where) == "stock":
        return await routes_stock.alerts_changed(request, on_stock, deleted=True)
    return await _changed(request, left=left, picked=_id(instrument_id))
