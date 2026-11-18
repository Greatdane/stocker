"""A stock's own page. As things are it is the header: the name, the exchange's state
and the price. The chart, the position and the trades are added to the same sheet."""

import asyncio
from dataclasses import dataclass

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from stocker.db.models import Instrument
from stocker.services import user_settings
from stocker.services.holdings import Holding
from stocker.services.trades import held_instrument_ids
from stocker.web.pages import data_of, locale_of, render
from stocker.web.stock_view import stock_header

router = APIRouter()


@dataclass(frozen=True)
class _Asked:
    """What the database says before anybody else is asked."""

    instrument: Instrument
    display: str
    zone: str
    # Whether any portfolio has a trade in it.
    traded: bool


def _read(request: Request, instrument_id: int) -> _Asked | None:
    """For a worker thread: it reads the database. None for an instrument not stored."""
    with request.app.state.session_factory() as session:
        instrument = session.get(Instrument, instrument_id)
        if instrument is None:
            return None
        return _Asked(
            instrument=instrument,
            display=user_settings.display_currency(session),
            zone=user_settings.time_zone(session),
            traded=instrument_id in held_instrument_ids(session),
        )


@router.get("/stocks/{instrument_id}")
async def stock_page(request: Request, instrument_id: int) -> HTMLResponse:
    asked = await asyncio.to_thread(_read, request, instrument_id)
    if asked is None:
        raise HTTPException(status_code=404)
    data = data_of(request)
    held: Holding | None = None
    if asked.traded:
        # One reading of the holdings: the price in the header is the one the
        # position is valued at, at the same rate.
        summary = await data.holdings.summary(asked.display)
        held = next(
            (
                holding
                for holding in summary.holdings
                if holding.instrument_id == instrument_id and holding.quantity > 0
            ),
            None,
        )
    header = await stock_header(
        data,
        asked.instrument,
        asked.display,
        asked.zone,
        locale=locale_of(request),
        holding=held,
    )
    return render(request, "stock.html", stock=header)
