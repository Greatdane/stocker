"""Alerts, kept from the pages: the list, the form that adds one or edits one, and
pause, resume, switch back on and delete.

The form opens in place, on a stock's own page or on the Alerts page, and without
scripts on a page of its own. It is sent and answered: nothing is stored before the
server has said so. What was stored is answered with the part of the page the form
was opened on, read again from the database; what is refused, with 422 and the form as
it was typed, the sentence saying why beside its field.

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
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.after_trade import alerts_follow
from stocker.db.models import Alert, AlertDirection, AlertKind, AlertStatus, Instrument
from stocker.i18n import _
from stocker.services import user_settings
from stocker.services.alert_eval import target_met
from stocker.services.alerts import (
    AlertError,
    NewAlert,
    StatusAction,
    create_alert,
    delete_alerts,
    edit_alert,
    set_status,
)
from stocker.services.instruments import display_symbol
from stocker.services.portfolios import list_portfolios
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
from stocker.web.pages import data_of, is_htmx, locale_of, render, see_other, writing
from stocker.web.prices import quote_and_rate
from stocker.web.questions import Question

router = APIRouter()

# The ``id`` of the list's part of the Alerts page.
PANEL_ID = "alerts-panel"
# A field of a form, as it was typed. One that was not sent is empty.
_Typed = Annotated[str, Form()]
# An id, as it is sent: no longer than any that is one.
_NUMBER = re.compile(r"[0-9]{1,9}")


@dataclass(frozen=True)
class AlertRow:
    """One alert as the list shows it."""

    id: int
    name: str
    ticker: str
    currency: str
    kind: AlertKind
    direction: AlertDirection
    # What it is for, and what it waits for: of a price target, the price as every
    # page writes a price per share.
    label: str
    target: str
    status: AlertStatus
    note: str
    last_fired_at: datetime | None


def _row(alert: Alert, instrument: Instrument, locale: str) -> AlertRow:
    currency = instrument.quote_currency
    scale = instrument.quote_unit_scale
    if alert.kind == "price":
        target = figures.price(alert.threshold, currency, unit_scale=scale, locale=locale)
    else:
        target = alert_view.target_text(alert, currency, scale, locale=locale)
    return AlertRow(
        id=alert.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        currency=currency,
        kind=alert.kind,
        direction=alert.direction,
        label=alert_view.label(alert.kind, alert.direction, held=False),
        target=target,
        status=alert.status,
        note=alert.note,
        last_fired_at=alert.last_fired_at,
    )


def _load_rows(session_factory: sessionmaker[Session], locale: str) -> list[AlertRow]:
    with session_factory() as session:
        found = session.execute(
            select(Alert, Instrument)
            .join(Instrument, Instrument.id == Alert.instrument_id)
            .order_by(Alert.id)
        ).all()
        return [_row(alert, instrument, locale) for alert, instrument in found]


@router.get(ALERTS_PATH)
def alerts_page(request: Request) -> HTMLResponse:
    rows = _load_rows(request.app.state.session_factory, locale_of(request))
    return render(request, "alerts.html", alerts=rows)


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


def _panel(request: Request) -> HTMLResponse:
    """For a worker thread: it reads the database. The list of the Alerts page."""
    rows = _load_rows(request.app.state.session_factory, locale_of(request))
    return render(request, "_alerts_panel.html", alerts=rows)


async def _saved(request: Request, instrument_id: int, where: Where) -> Response:
    """Answer an alert that was stored with the part of the page its form was opened
    on, read back after it. Without scripts, by sending the browser to that page."""
    if not is_htmx(request):
        return see_other(back(instrument_id, where))
    if where == "stock":
        return await routes_stock.alerts_changed(request, instrument_id)
    page = await asyncio.to_thread(_panel, request)
    # The form asked for its own place, for what is refused. This is the whole list.
    page.headers["HX-Retarget"] = f"#{PANEL_ID}"
    page.headers["HX-Reswap"] = "outerHTML"
    return page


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
                    "{ticker} is already at {price}, so this alert would fire straight away. "
                    "Price from {source}. Save it anyway?"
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
    return await _saved(request, instrument.id, where)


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

# What each address asks of the one writer of alerts.
_ACTIONS: dict[str, StatusAction] = {
    "pause": "pause",
    "resume": "resume",
    "rearm": "switch_on",
}


@router.post(ALERTS_PATH + "/{alert_id}/{action}")
def change_status(
    request: Request, alert_id: str, action: Literal["pause", "resume", "rearm"]
) -> Response:
    """Pause an alert, resume it, or switch it back on after it fired. Each applies
    only from the status it starts from. A 404 for an alert that is not there."""
    changed = _id(alert_id)
    if changed is None:
        raise HTTPException(status_code=404)
    with writing(request) as session:
        try:
            alert = set_status(session, changed, _ACTIONS[action])
        except LookupError:
            raise HTTPException(status_code=404) from None
        row = _row(alert, session.get_one(Instrument, alert.instrument_id), locale_of(request))
    if is_htmx(request):
        return render(request, "_alert_row.html", alert=row)
    return see_other(ALERTS_PATH)


@router.delete(ALERTS_PATH + "/{alert_id}")
def delete_alert(request: Request, alert_id: str) -> Response:
    """Delete an alert. A 404 for one that is not there, so that a delete sent twice
    brings nothing back."""
    deleted = _id(alert_id)
    if deleted is None:
        raise HTTPException(status_code=404)
    with writing(request) as session:
        if not delete_alerts(session, [deleted]):
            raise HTTPException(status_code=404)
    return Response(status_code=200)
