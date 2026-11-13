"""The alerts page: the list, the "Add an alert" form, and pause, resume, re-arm and delete."""

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, cast

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, AlertDirection, AlertStatus, Instrument, InstrumentSymbol
from stocker.db.session import LOCAL_USER_ID
from stocker.domain.errors import ProviderError, SymbolNotSupported
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import Quote, QuoteRequest, SymbolInfo
from stocker.i18n import PriceError, _, format_money, format_number, parse_price
from stocker.providers.base import MarketDataProvider
from stocker.services.alert_eval import target_met
from stocker.services.instruments import (
    display_symbol,
    ensure_instrument,
    instrument_for_symbol,
    instrument_to_join,
)
from stocker.web.pages import is_htmx, render, see_other

router = APIRouter()

ALERTS_PATH = "/alerts"
MAX_NOTE_LENGTH = 200
# What a Yahoo symbol is made of: VOW3.DE, BTC-USD, EURUSD=X, ^FTSE.
_SYMBOL = re.compile(r"[A-Z0-9.^=-]{1,32}")
_DIRECTIONS = ("rises_to", "falls_to")
# The instrument id a quote is asked under before the instrument has been saved.
_UNSAVED = 0


@dataclass(frozen=True)
class AlertRow:
    """One alert as the list shows it."""

    id: int
    name: str
    ticker: str
    currency: str
    direction: AlertDirection
    threshold: Decimal
    status: AlertStatus
    note: str
    last_fired_at: datetime | None


@dataclass(frozen=True)
class AlertForm:
    """The "Add an alert" form: what was typed, and what is wrong with it."""

    symbol: str = ""
    direction: str = "rises_to"
    price: str = ""
    note: str = ""
    # Message by field name.
    errors: dict[str, str] = field(default_factory=dict)
    # The question to answer before an alert whose target is already met is saved.
    confirm: str | None = None

    @property
    def unfolded(self) -> bool:
        return bool(self.errors) or self.confirm is not None


@dataclass(frozen=True)
class _Stock:
    """What the form needs to know about the stock a symbol names."""

    ticker: str
    currency: str
    # Set when the symbol is not stored yet: the alert's instrument is settled when it is saved.
    info: SymbolInfo | None
    # The provider's symbol the stock's current price is asked under.
    quote_symbol: str


def _row(alert: Alert, instrument: Instrument) -> AlertRow:
    return AlertRow(
        id=alert.id,
        name=instrument.name,
        ticker=display_symbol(instrument),
        currency=instrument.quote_currency,
        direction=alert.direction,
        threshold=alert.threshold,
        status=alert.status,
        note=alert.note,
        last_fired_at=alert.last_fired_at,
    )


def _load_rows(session_factory: sessionmaker[Session]) -> list[AlertRow]:
    with session_factory() as session:
        found = session.execute(
            select(Alert, Instrument)
            .join(Instrument, Instrument.id == Alert.instrument_id)
            .order_by(Alert.id)
        ).all()
        return [_row(alert, instrument) for alert, instrument in found]


def _stored_stock(
    session_factory: sessionmaker[Session], provider_id: str, symbol: str
) -> _Stock | None:
    with session_factory() as session:
        instrument = instrument_for_symbol(session, provider_id, symbol)
        if instrument is None:
            return None
        return _Stock(
            ticker=display_symbol(instrument),
            currency=instrument.quote_currency,
            info=None,
            quote_symbol=symbol,
        )


def _described_stock(
    session_factory: sessionmaker[Session],
    provider_id: str,
    info: SymbolInfo,
    exchanges: ExchangeTable,
) -> _Stock:
    """The stock a symbol that is not stored was described as.

    When its alert will go on an instrument stored under another symbol, the
    stock is that instrument, and its price is the price of that symbol.
    """
    with session_factory() as session:
        joined = instrument_to_join(session, info, provider_id, exchanges)
        if joined is None:
            return _Stock(
                ticker=info.symbol, currency=info.currency, info=info, quote_symbol=info.symbol
            )
        own = session.get(InstrumentSymbol, (joined.id, provider_id))
        return _Stock(
            ticker=display_symbol(joined),
            currency=joined.quote_currency,
            info=info,
            quote_symbol=info.symbol if own is None else own.symbol,
        )


def _save_alert(
    session_factory: sessionmaker[Session],
    provider_id: str,
    symbol: str,
    info: SymbolInfo | None,
    exchanges: ExchangeTable,
    direction: AlertDirection,
    threshold: Decimal,
    note: str,
    now: datetime,
) -> None:
    """Store the alert, and its instrument too if this is the first alert on it."""
    with session_factory() as session:
        # Take the write lock first, so two requests cannot both create the instrument.
        session.execute(text("BEGIN IMMEDIATE"))
        instrument = instrument_for_symbol(session, provider_id, symbol)
        if instrument is None:
            if info is None:
                raise LookupError(f"the instrument for {symbol} is gone")
            # The one stored under another of the provider's symbols, or a new one.
            instrument = ensure_instrument(session, info, provider_id, exchanges, now)
        session.add(
            Alert(
                user_id=LOCAL_USER_ID,
                instrument_id=instrument.id,
                direction=direction,
                threshold=threshold,
                original_threshold=threshold,
                # "Keep alerting" is not offered yet: every alert is spent when it fires.
                after_fire="spend",
                note=note,
                created_at=now,
            )
        )
        session.commit()


async def _find_stock(
    session_factory: sessionmaker[Session],
    provider: MarketDataProvider,
    exchanges: ExchangeTable,
    symbol: str,
) -> tuple[_Stock | None, str | None]:
    """The stock ``symbol`` names, or the message saying why there is none."""
    unknown = _("Yahoo doesn't know the symbol {symbol}.")
    if not symbol:
        return None, _("Enter a Yahoo symbol, like VOW3.DE or BTC-USD.")
    if not _SYMBOL.fullmatch(symbol):
        return None, unknown.format(symbol=symbol)
    stored = await run_in_threadpool(_stored_stock, session_factory, provider.id, symbol)
    if stored is not None:
        return stored, None
    try:
        info = await provider.describe(symbol)
    except SymbolNotSupported:
        return None, unknown.format(symbol=symbol)
    except ProviderError:
        return None, _("Couldn't reach Yahoo just now. Try again in a minute.")
    described = await run_in_threadpool(
        _described_stock, session_factory, provider.id, info, exchanges
    )
    return described, None


async def _current_quote(provider: MarketDataProvider, symbol: str) -> Quote | None:
    """The quote for ``symbol`` as it trades now, or None when none is to be had."""
    try:
        batch = await provider.get_quotes([QuoteRequest(instrument_id=_UNSAVED, symbol=symbol)])
    except ProviderError:
        return None
    return batch.quotes.get(_UNSAVED)


def _form_response(request: Request, form: AlertForm, status_code: int) -> HTMLResponse:
    """The form again, with its messages: in its panel for HTMX, in the whole page otherwise."""
    rows = _load_rows(request.app.state.session_factory)
    template = "_alerts_panel.html" if is_htmx(request) else "alerts.html"
    return render(request, template, status_code, alerts=rows, form=form)


@router.get("/")
def home() -> RedirectResponse:
    return RedirectResponse(ALERTS_PATH)


@router.get(ALERTS_PATH)
def alerts_page(request: Request) -> HTMLResponse:
    rows = _load_rows(request.app.state.session_factory)
    return render(request, "alerts.html", alerts=rows, form=AlertForm())


@router.post(ALERTS_PATH)
async def create_alert(
    request: Request,
    symbol: Annotated[str, Form()] = "",
    direction: Annotated[str, Form()] = "",
    price: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
    confirm_met: Annotated[str, Form()] = "",
) -> Response:
    state = request.app.state
    locale: str = state.settings.locale
    provider: MarketDataProvider = state.provider
    symbol = symbol.strip().upper()
    note = note.strip()

    errors: dict[str, str] = {}
    if direction not in _DIRECTIONS:
        errors["direction"] = _("Choose Rises to or Falls to.")
    threshold: Decimal | None = None
    try:
        threshold = parse_price(price, locale)
    except PriceError as error:
        errors["price"] = error.message
    if len(note) > MAX_NOTE_LENGTH:
        errors["note"] = _("Keep the note to {limit} characters or fewer.").format(
            limit=format_number(Decimal(MAX_NOTE_LENGTH), locale)
        )
    stock, symbol_error = await _find_stock(
        state.session_factory, provider, state.exchanges, symbol
    )
    if symbol_error is not None:
        errors["symbol"] = symbol_error

    typed = AlertForm(
        symbol=symbol,
        direction=direction if direction in _DIRECTIONS else "rises_to",
        price=price.strip(),
        note=note,
        errors=errors,
    )
    if errors or stock is None or threshold is None:
        return await run_in_threadpool(_form_response, request, typed, 422)

    if not confirm_met:
        current = await _current_quote(provider, stock.quote_symbol)
        if current is not None and current.currency != stock.currency:
            # The target is in the stock's currency: a price in another cannot be held against it.
            mismatch = _(
                "The price of {ticker} came in {quoted}, not in {expected}, so the alert "
                "was not saved. Try again in a minute."
            ).format(ticker=stock.ticker, quoted=current.currency, expected=stock.currency)
            refused = replace(typed, errors={"symbol": mismatch})
            return await run_in_threadpool(_form_response, request, refused, 422)
        if current is not None and target_met(direction, threshold, current.price):
            question = _(
                "{ticker} is already at {price}, so this alert would fire straight away. "
                "Save it anyway?"
            ).format(ticker=stock.ticker, price=format_money(current.price, stock.currency, locale))
            asking = replace(typed, confirm=question)
            return await run_in_threadpool(_form_response, request, asking, 200)

    await run_in_threadpool(
        _save_alert,
        state.session_factory,
        provider.id,
        symbol,
        stock.info,
        state.exchanges,
        cast(AlertDirection, direction),
        threshold,
        note,
        state.clock.now(),
    )
    if not is_htmx(request):
        return see_other(ALERTS_PATH)
    rows = await run_in_threadpool(_load_rows, state.session_factory)
    return render(request, "_alerts_panel.html", alerts=rows, form=AlertForm())


# Each action applies only to an alert in the status it starts from.
_ACTIONS: dict[str, tuple[AlertStatus, AlertStatus]] = {
    "pause": ("active", "paused"),
    "resume": ("paused", "active"),
    "rearm": ("fired", "active"),
}


@router.post(ALERTS_PATH + "/{alert_id}/{action}")
def change_status(
    request: Request, alert_id: int, action: Literal["pause", "resume", "rearm"]
) -> Response:
    before, after = _ACTIONS[action]
    with request.app.state.session_factory() as session:
        session.execute(text("BEGIN IMMEDIATE"))
        alert = session.get(Alert, alert_id)
        if alert is None:
            raise HTTPException(status_code=404)
        if alert.status == before:
            alert.status = after
        session.commit()
        row = _row(alert, session.get_one(Instrument, alert.instrument_id))
    if is_htmx(request):
        return render(request, "_alert_row.html", alert=row)
    return see_other(ALERTS_PATH)


@router.delete(ALERTS_PATH + "/{alert_id}")
def delete_alert(request: Request, alert_id: int) -> Response:
    with request.app.state.session_factory.begin() as session:
        alert = session.get(Alert, alert_id)
        if alert is None:
            raise HTTPException(status_code=404)
        session.delete(alert)
    return Response(status_code=200)
