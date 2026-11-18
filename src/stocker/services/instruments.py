"""Instrument identity: which instrument a provider's symbol stands for.

An instrument is known by its canonical id, ``VENUE:TICKER``. The venue is the
market identifier code of its exchange; a pseudo-venue for what trades on no
exchange (``CRYPTO:BTC-USD``); or, when the exchange table cannot place a symbol,
the provider's id in capitals, with the symbol as that provider writes it.
Nothing is guessed.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, InstrumentSymbol
from stocker.domain.errors import ProviderError
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.types import InstrumentKind, SymbolInfo
from stocker.i18n import _
from stocker.providers.registry import Registry
from stocker.providers.router import InstrumentRef
from stocker.services.pins import pinned_instrument_ids
from stocker.services.trades import held_instrument_ids
from stocker.services.watchlists import watched_instrument_ids

logger = logging.getLogger(__name__)

# The venue of an instrument that trades on no exchange, by kind.
PSEUDO_VENUES: dict[InstrumentKind, str] = {
    "crypto": "CRYPTO",
    "fx": "FX",
    "index": "INDEX",
    "fund": "FUND",
}
_SEPARATOR = ":"
_INDEX_MARK = "^"
# Where the ticker goes in ``ProviderSpec.pseudo_formats``.
_TICKER = "{ticker}"


@dataclass(frozen=True)
class Identity:
    mic: str | None
    ticker: str
    canonical_id: str


class CanonicalTaken(Exception):
    """Another instrument, stored under another symbol, already has the canonical id."""

    def __init__(self, canonical_id: str, instrument_id: int) -> None:
        super().__init__(f"{canonical_id} is already instrument {instrument_id}")
        self.canonical_id = canonical_id
        self.instrument_id = instrument_id


@dataclass(frozen=True)
class RepairResult:
    repaired: int
    failed: int


def resolve_identity(info: SymbolInfo, provider_id: str, exchanges: ExchangeTable) -> Identity:
    """The identity of what ``provider_id`` described as ``info``."""
    venue = PSEUDO_VENUES.get(info.kind)
    if venue is None:
        # A share or an ETF: it has an exchange, if the table can tell which.
        placed = exchanges.from_symbol(provider_id, info.symbol, info.exchange_code)
        if placed is not None:
            mic, ticker = placed
            return Identity(mic, ticker, mic + _SEPARATOR + ticker)
        return _own_symbol(info, provider_id)
    if info.kind == "fx":
        if info.base_asset is None:
            return _own_symbol(info, provider_id)
        ticker = info.base_asset + info.currency
    elif info.kind == "index":
        ticker = info.symbol.removeprefix(_INDEX_MARK)
    else:
        # A fund, or crypto: the symbol carries the provider's own disambiguation.
        ticker = info.symbol
    return Identity(None, ticker, venue + _SEPARATOR + ticker)


def _own_symbol(info: SymbolInfo, provider_id: str) -> Identity:
    """The identity of a symbol nothing more is known about than who uses it."""
    return Identity(None, info.symbol, provider_id.upper() + _SEPARATOR + info.symbol)


def parse_canonical(text: str) -> tuple[str, str]:
    """Split ``VENUE:TICKER``. The venue comes back in capitals, the ticker as written.

    Raises ``ValueError`` if ``text`` is not a venue, a colon and a ticker.
    """
    venue, separator, ticker = text.strip().partition(_SEPARATOR)
    venue, ticker = venue.strip().upper(), ticker.strip()
    if not separator or not venue or not ticker:
        raise ValueError(f"{text!r} is not written VENUE:TICKER")
    return venue, ticker


def display_symbol(instrument: Instrument) -> str:
    """What a list shows beside the instrument's name."""
    return instrument.ticker


def find_instrument(session: Session, canonical_id: str) -> Instrument | None:
    return session.scalar(select(Instrument).where(Instrument.canonical_id == canonical_id))


def instrument_for_symbol(session: Session, provider_id: str, symbol: str) -> Instrument | None:
    """The instrument that ``provider_id`` calls ``symbol``, if it is stored."""
    return session.scalar(
        select(Instrument)
        .join(InstrumentSymbol, InstrumentSymbol.instrument_id == Instrument.id)
        .where(InstrumentSymbol.provider == provider_id, InstrumentSymbol.symbol == symbol)
    )


def followed_instrument_ids(session: Session) -> set[int]:
    """Every instrument somebody follows: held, watched, pinned, or with an alert.

    Held is any trade in any portfolio, sold out of since or not; watched is a place
    on any watchlist; pinned is a place on the dashboard; and an alert counts
    whatever its state.
    """
    alerted = set(session.scalars(select(Alert.instrument_id).distinct()))
    return (
        held_instrument_ids(session)
        | watched_instrument_ids(session)
        | pinned_instrument_ids(session)
        | alerted
    )


def exchanges_of(session: Session, instrument_ids: Collection[int]) -> set[str]:
    """The exchanges, by MIC, that these instruments trade on.

    A coin trades on none, whatever it was stored with, and neither does an instrument
    stored with none.
    """
    if not instrument_ids:
        return set()
    rows = session.execute(
        select(Instrument.id, Instrument.mic).where(
            Instrument.kind != "crypto", Instrument.mic.is_not(None)
        )
    )
    return {mic for instrument_id, mic in rows if mic and instrument_id in instrument_ids}


def instrument_refs(session: Session, instrument_ids: Collection[int]) -> dict[int, InstrumentRef]:
    """Each stored instrument of ``instrument_ids`` as the router needs it, by id.

    A ref carries every symbol the instrument is stored under, none if it has none.
    An id that is not stored is left out.
    """
    if not instrument_ids:
        return {}
    symbols: dict[int, dict[str, str]] = {}
    for instrument_id, provider_id, symbol in session.execute(
        select(
            InstrumentSymbol.instrument_id, InstrumentSymbol.provider, InstrumentSymbol.symbol
        ).where(InstrumentSymbol.instrument_id.in_(instrument_ids))
    ):
        symbols.setdefault(instrument_id, {})[provider_id] = symbol
    return {
        instrument_id: InstrumentRef(instrument_id, kind, mic, symbols.get(instrument_id, {}))
        for instrument_id, kind, mic in session.execute(
            select(Instrument.id, Instrument.kind, Instrument.mic).where(
                Instrument.id.in_(instrument_ids)
            )
        )
    }


def unknown_exchange(venue: str) -> str:
    """What to tell somebody who named an exchange the table does not have."""
    return _(
        "stocker doesn't know the exchange {venue}. "
        "Run `stocker exchanges` to see the ones it knows."
    ).format(venue=venue)


def ref_for_canonical(
    session: Session,
    canonical_id: str,
    registry: Registry,
    exchanges: ExchangeTable,
    *,
    unsaved_id: int = -1,
) -> InstrumentRef:
    """The instrument somebody wrote as ``VENUE:TICKER``, as the router needs it.

    A stored instrument comes back with its id and the symbols it is stored under.
    One that is not stored gets ``unsaved_id``, which must be negative and is the
    caller's way of telling several such refs apart in one call, and the symbol each
    provider of ``registry`` would write for it:

    * on an exchange the table knows, the table's way of writing it for that provider
      (kind ``share``);
    * under a pseudo-venue (``CRYPTO``, ``FX``, ``INDEX``, ``FUND``), the format the
      provider's spec gives for it;
    * under a provider's id in capitals, that provider's own symbol, as typed (kind
      ``share``): how a listing the exchange table cannot place is addressed.

    Nothing is asked of any provider: a ref is no promise that the instrument exists.
    Raises ``LookupError``, with a message for the user, for text that is not
    ``VENUE:TICKER`` or names a venue that is none of these.
    """
    if unsaved_id >= 0:
        raise ValueError(f"the id of an unsaved instrument must be negative, not {unsaved_id}")
    try:
        venue, ticker = parse_canonical(canonical_id)
    except ValueError:
        raise LookupError(
            _(
                "{text} is not an instrument stocker can look up. "
                "Write the exchange, a colon and the ticker, like XLON:VOD."
            ).format(text=canonical_id)
        ) from None
    stored = find_instrument(session, venue + _SEPARATOR + ticker)
    if stored is not None:
        return instrument_refs(session, [stored.id])[stored.id]

    specs = registry.all()
    for spec in specs:
        if venue == spec.id.upper():
            return InstrumentRef(unsaved_id, "share", None, {spec.id: ticker})
    for kind, pseudo_venue in PSEUDO_VENUES.items():
        if venue == pseudo_venue:
            symbols = {
                spec.id: spec.pseudo_formats[venue].replace(_TICKER, ticker)
                for spec in specs
                if venue in spec.pseudo_formats
            }
            return InstrumentRef(unsaved_id, kind, None, symbols)
    if exchanges.get(venue) is None:
        raise LookupError(unknown_exchange(venue))
    symbols = {}
    for spec in specs:
        symbol = exchanges.to_symbol(spec.id, venue, ticker)
        if symbol is not None:
            symbols[spec.id] = symbol
    return InstrumentRef(unsaved_id, "share", venue, symbols)


def create_instrument(
    session: Session,
    info: SymbolInfo,
    provider_id: str,
    exchanges: ExchangeTable,
    now: datetime,
) -> Instrument:
    """Store the instrument ``provider_id`` described as ``info``, or return it if stored.

    The caller holds the write lock and commits. Raises ``CanonicalTaken``, having
    written nothing, when the canonical id belongs to an instrument stored under
    another symbol. The two are never joined here: equal tickers can be a
    coincidence (two coins can share one), so a second symbol is attached to an
    instrument only on purpose, with ``link_symbol``. ``ensure_instrument`` is
    the one to call for a symbol somebody typed.
    """
    stored = instrument_for_symbol(session, provider_id, info.symbol)
    if stored is not None:
        return stored
    return _insert(session, info, provider_id, resolve_identity(info, provider_id, exchanges), now)


def instrument_to_join(
    session: Session, info: SymbolInfo, provider_id: str, exchanges: ExchangeTable
) -> Instrument | None:
    """The stored instrument that what ``provider_id`` described as ``info`` belongs to.

    That is the instrument stored under the symbol; or one stored under another
    symbol that has the same canonical id and is quoted in the same currency.
    None when the description needs an instrument of its own.

    The currency decides, because a target price means nothing in another one:
    one share can trade on one exchange in two currencies, under two symbols.
    """
    stored = instrument_for_symbol(session, provider_id, info.symbol)
    if stored is not None:
        return stored
    canonical_id = resolve_identity(info, provider_id, exchanges).canonical_id
    holder = find_instrument(session, canonical_id)
    if holder is not None and holder.quote_currency == info.currency:
        return holder
    return None


def ensure_instrument(
    session: Session,
    info: SymbolInfo,
    provider_id: str,
    exchanges: ExchangeTable,
    now: datetime,
) -> Instrument:
    """The instrument for what ``provider_id`` described as ``info``, stored now if need be.

    The caller holds the write lock and commits. Returns the instrument
    ``instrument_to_join`` names when there is one. Otherwise stores a new one:
    under its canonical id or, when an instrument quoted in another currency
    has that id, as a listing of its own under the provider's own symbol, the
    way a symbol the exchange table cannot place is stored.

    Raises ``CanonicalTaken``, having written nothing, only if that last id is
    taken as well.
    """
    joined = instrument_to_join(session, info, provider_id, exchanges)
    if joined is not None:
        return joined
    try:
        return create_instrument(session, info, provider_id, exchanges, now)
    except CanonicalTaken:
        return _insert(session, info, provider_id, _own_symbol(info, provider_id), now)


def _insert(
    session: Session, info: SymbolInfo, provider_id: str, identity: Identity, now: datetime
) -> Instrument:
    holder = find_instrument(session, identity.canonical_id)
    if holder is not None:
        raise CanonicalTaken(identity.canonical_id, holder.id)
    instrument = Instrument(
        kind=info.kind,
        mic=identity.mic,
        ticker=identity.ticker,
        canonical_id=identity.canonical_id,
        name=info.name,
        quote_currency=info.currency,
        quote_unit_scale=info.unit_scale,
        base_asset=info.base_asset,
        created_at=now,
    )
    session.add(instrument)
    session.flush()
    session.add(
        InstrumentSymbol(
            instrument_id=instrument.id,
            provider=provider_id,
            symbol=info.symbol,
            exchange_code=info.exchange_code,
        )
    )
    session.flush()
    return instrument


def link_symbol(
    session: Session,
    instrument: Instrument,
    provider_id: str,
    symbol: str,
    exchange_code: str | None = None,
) -> None:
    """Make ``symbol`` the name ``provider_id`` uses for ``instrument``. The caller commits.

    Replaces the symbol that provider had for the instrument, if any. Raises
    ``ValueError``, having written nothing, if the symbol is another instrument's.
    """
    holder = instrument_for_symbol(session, provider_id, symbol)
    if holder is not None and holder.id != instrument.id:
        raise ValueError(f"{provider_id} symbol {symbol} already belongs to instrument {holder.id}")
    row = session.get(InstrumentSymbol, (instrument.id, provider_id))
    if row is None:
        session.add(
            InstrumentSymbol(
                instrument_id=instrument.id,
                provider=provider_id,
                symbol=symbol,
                exchange_code=exchange_code,
            )
        )
    else:
        row.symbol = symbol
        row.exchange_code = exchange_code
    session.flush()


# --- instruments stored before identities existed ----------------------------------------

# An instrument's id, and each (provider, symbol) it is stored under.
_Unresolved = tuple[int, list[tuple[str, str]]]


async def repair_identities(
    session_factory: sessionmaker[Session],
    describe: Callable[[str, str], Awaitable[SymbolInfo]],
    exchanges: ExchangeTable,
    *,
    everything: bool = False,
) -> RepairResult:
    """Give every instrument that has no canonical id its identity.

    ``describe(provider_id, symbol)`` is asked about each such instrument (about
    every instrument when ``everything``), under the symbol it is stored by. Each
    instrument is its own transaction, and only what identifies it is written:
    its alerts, currency and symbols stay as they are.

    Left exactly as it was, and counted as failed, so that a later call can
    finish the job:

    - an instrument whose description is not to be had (any ``ProviderError``);
    - a share or an ETF the exchange table cannot place. The provider's own
      symbol is good enough for a symbol somebody types today, but stored here
      it would never be looked at again, and the table gets better;
    - one whose canonical id another instrument already has, which is logged.

    When nothing lacks an identity this costs one query.
    """
    pending = await asyncio.to_thread(_unresolved, session_factory, everything)
    repaired = 0
    for instrument_id, symbols in pending:
        if await _repair(session_factory, describe, exchanges, instrument_id, symbols):
            repaired += 1
    return RepairResult(repaired=repaired, failed=len(pending) - repaired)


def _unresolved(session_factory: sessionmaker[Session], everything: bool) -> list[_Unresolved]:
    with session_factory() as session:
        instruments = select(Instrument.id).order_by(Instrument.id)
        if not everything:
            instruments = instruments.where(Instrument.canonical_id.is_(None))
        found: dict[int, list[tuple[str, str]]] = {
            instrument_id: [] for instrument_id in session.scalars(instruments)
        }
        if found:
            rows = session.execute(
                select(
                    InstrumentSymbol.instrument_id,
                    InstrumentSymbol.provider,
                    InstrumentSymbol.symbol,
                )
                .where(InstrumentSymbol.instrument_id.in_(found))
                .order_by(InstrumentSymbol.instrument_id, InstrumentSymbol.provider)
            )
            for instrument_id, provider_id, symbol in rows:
                found[instrument_id].append((provider_id, symbol))
        return list(found.items())


async def _repair(
    session_factory: sessionmaker[Session],
    describe: Callable[[str, str], Awaitable[SymbolInfo]],
    exchanges: ExchangeTable,
    instrument_id: int,
    symbols: list[tuple[str, str]],
) -> bool:
    """Resolve one instrument from the first of its symbols that can be described."""
    for provider_id, symbol in symbols:
        try:
            info = await describe(provider_id, symbol)
        except ProviderError:
            continue
        identity = resolve_identity(info, provider_id, exchanges)
        return await asyncio.to_thread(
            _store_identity, session_factory, instrument_id, provider_id, symbol, info, identity
        )
    return False


def _store_identity(
    session_factory: sessionmaker[Session],
    instrument_id: int,
    provider_id: str,
    symbol: str,
    info: SymbolInfo,
    identity: Identity,
) -> bool:
    with session_factory() as session:
        # The write lock first: nobody else can take the canonical id in between.
        session.execute(sql_text("BEGIN IMMEDIATE"))
        instrument = session.get(Instrument, instrument_id)
        row = session.get(InstrumentSymbol, (instrument_id, provider_id))
        if instrument is None or row is None or row.symbol != symbol:
            # Deleted or linked anew while its description was being fetched.
            return False
        if identity.mic is None and instrument.kind not in PSEUDO_VENUES:
            # It has an exchange, and the table cannot say which: wait for a table that can.
            return False
        holder = find_instrument(session, identity.canonical_id)
        if holder is not None and holder.id != instrument.id:
            logger.warning(
                "Instrument %d (%s %s) is left without an identity: it resolves to %s, "
                "which instrument %d already has",
                instrument.id,
                provider_id,
                symbol,
                identity.canonical_id,
                holder.id,
            )
            return False
        instrument.mic = identity.mic
        instrument.ticker = identity.ticker
        instrument.canonical_id = identity.canonical_id
        instrument.name = info.name
        instrument.base_asset = info.base_asset
        row.exchange_code = info.exchange_code
        session.commit()
        return True
