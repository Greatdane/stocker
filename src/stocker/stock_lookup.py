"""Finding the stock that ``VENUE:TICKER`` names, and storing it when it is new: what
``stocker trade add`` and a file of trades brought in share.

A stock that is stored is found without asking anybody. One that is not is described
once, by the first source in use that has a symbol for it and knows it, and stored as
described. Nothing is ever looked for by name or guessed from a search: the wrong
stock is a wrong number in every total.

Nothing is said here. What could not be found is raised as ``StockNotFound``, which
carries a sentence for the user and why, by the class of the failure and never in a
source's own words: they may hold a key.
"""

import asyncio
from typing import Literal

from sqlalchemy import text

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    RateLimited,
    SymbolNotSupported,
)
from stocker.domain.types import SymbolInfo
from stocker.i18n import _
from stocker.providers.router import InstrumentRef
from stocker.services.instruments import CanonicalTaken, ensure_instrument, ref_for_canonical

# Why a stock could not be found or stored:
# ``unwritten``: the text is not VENUE:TICKER, or names a venue stocker does not know;
# ``unknown``: no source in use knows it;
# ``unanswered``: a source could not answer just now, and may later;
# ``taken``: another stored instrument has that name, in another currency.
Reason = Literal["unwritten", "unknown", "unanswered", "taken"]


class StockNotFound(LookupError):
    """The stock could not be found or stored. ``message`` is a sentence for the user."""

    def __init__(self, message: str, reason: Reason) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


def problem(subject: str, error: Exception) -> str:
    """Why ``subject`` could not be had, by the class of ``error`` and never in its words."""
    if isinstance(error, SymbolNotSupported):
        return _(
            "{subject}: no provider in use knows it. Check how it is written, "
            "or look for it with `stocker search`."
        ).format(subject=subject)
    if isinstance(error, RateLimited):
        # A refusal by the provider, or one it is still being rested after.
        return _(
            "{subject}: the provider refused the request for now and is being rested. "
            "Try again later."
        ).format(subject=subject)
    if isinstance(error, AuthError):
        return _(
            "{subject}: the key was refused. Save it again with `stocker providers key`."
        ).format(subject=subject)
    if isinstance(error, CapabilityNotSupported):
        return _("{subject}: no provider in use can do this.").format(subject=subject)
    return _("{subject}: no provider could answer. Check the connection, then try again.").format(
        subject=subject
    )


async def stored_or_described(data: DataLayer, canonical: str) -> Instrument:
    """The stored instrument written ``canonical`` (``XLON:VOD``), stored now if it is not yet.

    One that is not stored is described by the first provider in use that has a
    symbol for it and knows it, and stored as described: one request to each provider
    asked, which waits its turn at the router as any other does. Raises
    ``StockNotFound`` when it cannot be: the text names no instrument, no provider
    could describe it, or what was described cannot be stored. The instrument
    returned belongs to no session.
    """
    try:
        ref, stored = await asyncio.to_thread(_look_up, data, canonical)
    except LookupError as error:
        # Its message is written for the user.
        raise StockNotFound(str(error), "unwritten") from None
    if stored is not None:
        return stored
    # Nobody in use has a symbol for it: nobody knows it.
    refusal: ProviderError = SymbolNotSupported(canonical)
    described: tuple[SymbolInfo, str] | None = None
    in_use = data.router.usable("describe", mic=ref.mic, kind=ref.kind)
    for position, provider_id in enumerate(p for p in in_use if p in ref.symbols):
        try:
            info = await data.router.describe(ref.symbols[provider_id], provider_id)
        except ProviderError as error:
            if position == 0:
                refusal = error
            continue
        described = (info, info.source or provider_id)
        break
    if described is None:
        reason: Reason = "unknown" if isinstance(refusal, SymbolNotSupported) else "unanswered"
        raise StockNotFound(problem(canonical, refusal), reason)
    try:
        return await asyncio.to_thread(_store, data, *described)
    except CanonicalTaken:
        raise StockNotFound(
            _(
                "{id} cannot be stored: another stored instrument already has that "
                "name, in another currency."
            ).format(id=canonical),
            "taken",
        ) from None


def _look_up(data: DataLayer, canonical: str) -> tuple[InstrumentRef, Instrument | None]:
    with data.session_factory() as session:
        ref = ref_for_canonical(session, canonical, data.registry, data.exchanges)
        stored = session.get(Instrument, ref.instrument_id) if ref.instrument_id > 0 else None
        if stored is not None:
            session.expunge(stored)
        return ref, stored


def _store(data: DataLayer, info: SymbolInfo, provider_id: str) -> Instrument:
    with data.session_factory() as session:
        # The write lock first, so two callers cannot both store the instrument.
        session.execute(text("BEGIN IMMEDIATE"))
        instrument = ensure_instrument(session, info, provider_id, data.exchanges, data.clock.now())
        session.commit()
        session.refresh(instrument)
        session.expunge(instrument)
        return instrument
