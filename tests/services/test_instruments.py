"""Instrument identity: resolving it, storing it, and repairing rows stored without it.

Every company name and price here is made up. Ticker symbols and the exchange
a listing trades on are public facts.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import money_data
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, InstrumentSymbol
from stocker.db.session import ensure_local_user
from stocker.domain.errors import ProviderUnavailable, SymbolNotSupported
from stocker.domain.exchanges import ExchangeTable, load_exchange_table
from stocker.domain.types import InstrumentKind, SymbolInfo
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import fake_registry, load_registry
from stocker.providers.router import InstrumentRef
from stocker.services.instruments import (
    PSEUDO_VENUES,
    CanonicalTaken,
    Identity,
    RepairResult,
    create_instrument,
    display_symbol,
    ensure_instrument,
    find_instrument,
    followed_instrument_ids,
    instrument_for_symbol,
    instrument_refs,
    instrument_to_join,
    link_symbol,
    parse_canonical,
    ref_for_canonical,
    repair_identities,
    resolve_identity,
)
from stocker.services.pins import add_pin, remove_pin
from stocker.services.watchlists import add_item, create_watchlist

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
EXCHANGES = load_exchange_table()
EXCHANGES_WITHOUT_LONDON = ExchangeTable(e for e in EXCHANGES.all() if e.mic != "XLON")

Describe = Callable[[str, str], Awaitable[SymbolInfo]]


def info(
    symbol: str,
    kind: InstrumentKind = "share",
    currency: str = "USD",
    code: str | None = None,
    base: str | None = None,
    scale: int = 1,
    name: str = "Made-up plc",
) -> SymbolInfo:
    return SymbolInfo(
        symbol=symbol,
        name=name,
        kind=kind,
        currency=currency,
        unit_scale=scale,
        exchange_code=code,
        base_asset=base,
        source="yfinance",
    )


VOD = info("VOD.L", currency="GBP", code="LSE", scale=100)
AAPL = info("AAPL", code="NMS")


# --- resolving ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("symbol_info", "expected"),
    [
        (VOD, Identity("XLON", "VOD", "XLON:VOD")),
        (info("BRK-B", code="NYQ"), Identity("XNYS", "BRK.B", "XNYS:BRK.B")),
        (info("7203.T", currency="JPY", code="JPX"), Identity("XTKS", "7203", "XTKS:7203")),
        (info("0700.HK", currency="HKD", code="HKG"), Identity("XHKG", "0700", "XHKG:0700")),
        (info("VOW3.DE", currency="EUR", code="GER"), Identity("XETR", "VOW3", "XETR:VOW3")),
        (info("SPY", kind="etf", code="PCX"), Identity("ARCX", "SPY", "ARCX:SPY")),
        (info("ABC.QQ", code="???"), Identity(None, "ABC.QQ", "YFINANCE:ABC.QQ")),
        (info("VFIAX", kind="fund", code="NAS"), Identity(None, "VFIAX", "FUND:VFIAX")),
        (
            info("BTC-USD", kind="crypto", code="CCC", base="BTC"),
            Identity(None, "BTC-USD", "CRYPTO:BTC-USD"),
        ),
        (
            info("GBPJPY=X", kind="fx", currency="JPY", code="CCY", base="GBP"),
            Identity(None, "GBPJPY", "FX:GBPJPY"),
        ),
        (
            info("^FTSE", kind="index", currency="GBP", code="FGI"),
            Identity(None, "FTSE", "INDEX:FTSE"),
        ),
    ],
)
def test_resolve_identity(symbol_info: SymbolInfo, expected: Identity) -> None:
    assert resolve_identity(symbol_info, "yfinance", EXCHANGES) == expected


def test_a_provider_the_exchange_table_does_not_know_keeps_its_own_symbol() -> None:
    described = info("VOW3.DE", currency="EUR", code="GER")
    assert resolve_identity(described, "fake", EXCHANGES) == Identity(
        None, "VOW3.DE", "FAKE:VOW3.DE"
    )


def test_a_us_symbol_without_an_exchange_code_is_not_guessed() -> None:
    # No suffix and no code: Nasdaq or New York, nobody can say.
    assert resolve_identity(info("AAPL"), "yfinance", EXCHANGES) == Identity(
        None, "AAPL", "YFINANCE:AAPL"
    )


def test_a_currency_pair_without_a_base_asset_is_not_guessed() -> None:
    pair = info("GBPJPY=X", kind="fx", currency="JPY", code="CCY", base=None)
    assert resolve_identity(pair, "yfinance", EXCHANGES) == Identity(
        None, "GBPJPY=X", "YFINANCE:GBPJPY=X"
    )


def test_pseudo_venues_cover_every_kind_that_has_no_exchange() -> None:
    assert PSEUDO_VENUES == {"crypto": "CRYPTO", "fx": "FX", "index": "INDEX", "fund": "FUND"}


def test_parse_canonical() -> None:
    assert parse_canonical("XTKS:7203") == ("XTKS", "7203")
    assert parse_canonical("crypto:BTC-USD") == ("CRYPTO", "BTC-USD")
    assert parse_canonical(" FAKE:DEMO.A ") == ("FAKE", "DEMO.A")
    for bad in ("", "7203", ":7203", "XTKS:", "XTKS: ", " :7203"):
        with pytest.raises(ValueError):
            parse_canonical(bad)


# --- storing -----------------------------------------------------------------------------


def count(session: Session, model: Any) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


def test_create_instrument_stores_identity_and_exchange_code(session: Session) -> None:
    created = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    session.commit()
    session.expire_all()

    instrument = session.get_one(Instrument, created.id)
    assert (instrument.mic, instrument.ticker, instrument.canonical_id) == (
        "XLON",
        "VOD",
        "XLON:VOD",
    )
    assert (instrument.kind, instrument.name) == ("share", "Made-up plc")
    assert (instrument.quote_currency, instrument.quote_unit_scale) == ("GBP", 100)
    assert (instrument.base_asset, instrument.created_at) == (None, NOW)
    symbol = session.get_one(InstrumentSymbol, (instrument.id, "yfinance"))
    assert (symbol.symbol, symbol.exchange_code) == ("VOD.L", "LSE")
    assert display_symbol(instrument) == "VOD"
    assert find_instrument(session, "XLON:VOD") is instrument
    assert find_instrument(session, "XLON:NOPE") is None
    assert instrument_for_symbol(session, "yfinance", "VOD.L") is instrument
    assert instrument_for_symbol(session, "fake", "VOD.L") is None


def test_create_instrument_twice_returns_the_same_row(session: Session) -> None:
    first = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    second = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    session.commit()

    assert second is first
    assert count(session, Instrument) == 1
    assert count(session, InstrumentSymbol) == 1


def test_a_stored_symbol_without_an_identity_is_returned_not_duplicated(session: Session) -> None:
    session.add(
        Instrument(
            id=4,
            kind="share",
            ticker="VOD.L",
            name="MADE-UP GROUP",
            quote_currency="GBP",
            quote_unit_scale=100,
            created_at=NOW,
        )
    )
    session.flush()
    session.add(InstrumentSymbol(instrument_id=4, provider="yfinance", symbol="VOD.L"))
    session.flush()

    again = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)

    assert again.id == 4
    assert again.canonical_id is None  # repairing it is not this function's business
    assert count(session, Instrument) == 1


def test_same_canonical_under_another_symbol_is_refused(session: Session) -> None:
    first = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    session.commit()
    # London's international order book: another symbol for the same exchange and ticker.
    other = info("VOD.IL", currency="USD", code="IOB")

    with pytest.raises(CanonicalTaken) as raised:
        create_instrument(session, other, "yfinance", EXCHANGES, NOW)

    assert raised.value.instrument_id == first.id
    # Nothing was half-written: the session is still usable and holds one instrument.
    session.commit()
    assert count(session, Instrument) == 1
    assert count(session, InstrumentSymbol) == 1


def test_two_coins_with_one_ticker_are_never_joined_by_coincidence(session: Session) -> None:
    first = create_instrument(
        session, info("ZZZ-USD", kind="crypto", base="ZZZ"), "yfinance", EXCHANGES, NOW
    )
    session.commit()

    with pytest.raises(CanonicalTaken) as raised:
        create_instrument(
            session, info("ZZZ-USD", kind="crypto", base="ZZZ"), "another", EXCHANGES, NOW
        )
    assert raised.value.instrument_id == first.id
    assert instrument_for_symbol(session, "another", "ZZZ-USD") is None


def test_a_typed_symbol_the_table_cannot_place_is_stored_under_the_providers_own(
    session: Session,
) -> None:
    created = ensure_instrument(session, info("ABC.QQ", code="???"), "yfinance", EXCHANGES, NOW)
    session.commit()

    assert (created.mic, created.ticker, created.canonical_id) == (
        None,
        "ABC.QQ",
        "YFINANCE:ABC.QQ",
    )


# One share on one exchange, in two currencies: London's order book in pence and in dollars.
POUNDS = VOD
DOLLARS = info("VOD.IL", currency="USD", code="IOB")


def identities(session: Session) -> list[tuple[Any, ...]]:
    return [
        (i.canonical_id, i.mic, i.ticker, i.quote_currency, i.quote_unit_scale, s.symbol)
        for i, s in session.execute(
            select(Instrument, InstrumentSymbol)
            .join(InstrumentSymbol, InstrumentSymbol.instrument_id == Instrument.id)
            .order_by(Instrument.id)
        )
    ]


def test_a_listing_in_another_currency_is_an_instrument_of_its_own(session: Session) -> None:
    pounds = ensure_instrument(session, POUNDS, "yfinance", EXCHANGES, NOW)
    session.commit()
    assert instrument_to_join(session, DOLLARS, "yfinance", EXCHANGES) is None

    dollars = ensure_instrument(session, DOLLARS, "yfinance", EXCHANGES, NOW)
    session.commit()

    assert dollars.id != pounds.id
    assert identities(session) == [
        ("XLON:VOD", "XLON", "VOD", "GBP", 100, "VOD.L"),
        ("YFINANCE:VOD.IL", None, "VOD.IL", "USD", 1, "VOD.IL"),
    ]
    assert session.get_one(InstrumentSymbol, (dollars.id, "yfinance")).exchange_code == "IOB"


def test_a_listing_in_another_currency_the_other_way_round(session: Session) -> None:
    dollars = ensure_instrument(session, DOLLARS, "yfinance", EXCHANGES, NOW)
    session.commit()

    pounds = ensure_instrument(session, POUNDS, "yfinance", EXCHANGES, NOW)
    session.commit()

    assert pounds.id != dollars.id
    assert identities(session) == [
        ("XLON:VOD", "XLON", "VOD", "USD", 1, "VOD.IL"),
        ("YFINANCE:VOD.L", None, "VOD.L", "GBP", 100, "VOD.L"),
    ]


@pytest.mark.parametrize("first", [POUNDS, DOLLARS])
def test_typing_either_listing_again_stores_nothing_new(
    session: Session, first: SymbolInfo
) -> None:
    second = DOLLARS if first is POUNDS else POUNDS
    stored_first = ensure_instrument(session, first, "yfinance", EXCHANGES, NOW)
    stored_second = ensure_instrument(session, second, "yfinance", EXCHANGES, NOW)
    session.commit()
    before = identities(session)

    for described, expected in (
        (first, stored_first),
        (second, stored_second),
        (first, stored_first),
    ):
        assert instrument_to_join(session, described, "yfinance", EXCHANGES) is expected
        assert ensure_instrument(session, described, "yfinance", EXCHANGES, NOW) is expected
    session.commit()

    assert identities(session) == before
    assert count(session, Instrument) == 2


def test_another_symbol_in_the_same_currency_joins_the_stored_instrument(session: Session) -> None:
    pounds = ensure_instrument(session, POUNDS, "yfinance", EXCHANGES, NOW)
    session.commit()
    # Made up: the order book quoting the same share in pence under its second suffix.
    same_money = info("VOD.IL", currency="GBP", code="IOB", scale=100)

    assert instrument_to_join(session, same_money, "yfinance", EXCHANGES) is pounds
    assert ensure_instrument(session, same_money, "yfinance", EXCHANGES, NOW) is pounds
    session.commit()

    # Joined, not linked: the second symbol is attached only on purpose.
    assert identities(session) == [("XLON:VOD", "XLON", "VOD", "GBP", 100, "VOD.L")]


def test_nothing_is_stored_when_the_providers_own_symbol_is_taken_as_well(
    session: Session,
) -> None:
    ensure_instrument(session, POUNDS, "yfinance", EXCHANGES, NOW)
    squatter = ensure_instrument(session, info("VOD.IL"), "yfinance", EXCHANGES_WITHOUT_LONDON, NOW)
    link_symbol(session, squatter, "yfinance", "ELSEWHERE")
    session.commit()
    assert squatter.canonical_id == "YFINANCE:VOD.IL"

    with pytest.raises(CanonicalTaken) as raised:
        ensure_instrument(session, DOLLARS, "yfinance", EXCHANGES, NOW)

    assert raised.value.instrument_id == squatter.id
    session.commit()
    assert count(session, Instrument) == 2


def test_scale_of_a_thousand_is_storable(session: Session) -> None:
    dinar = info("ZZZK.KW", currency="KWD", code="KUW", scale=1000)
    created = create_instrument(session, dinar, "yfinance", EXCHANGES, NOW)
    session.commit()
    session.expire_all()

    assert session.get_one(Instrument, created.id).quote_unit_scale == 1000


def test_link_symbol_attaches_a_second_provider(session: Session) -> None:
    instrument = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    link_symbol(session, instrument, "another", "VOD", "L")
    session.commit()

    assert instrument_for_symbol(session, "another", "VOD") is instrument
    linked = session.get_one(InstrumentSymbol, (instrument.id, "another"))
    assert (linked.symbol, linked.exchange_code) == ("VOD", "L")


def test_link_symbol_replaces_the_symbol_that_provider_had(session: Session) -> None:
    instrument = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    link_symbol(session, instrument, "yfinance", "VOD.IL")
    session.commit()

    row = session.get_one(InstrumentSymbol, (instrument.id, "yfinance"))
    assert (row.symbol, row.exchange_code) == ("VOD.IL", None)
    assert count(session, InstrumentSymbol) == 1


def test_link_symbol_refuses_a_symbol_another_instrument_has(session: Session) -> None:
    vod = create_instrument(session, VOD, "yfinance", EXCHANGES, NOW)
    aapl = create_instrument(session, AAPL, "yfinance", EXCHANGES, NOW)
    session.commit()

    with pytest.raises(ValueError, match="AAPL"):
        link_symbol(session, vod, "yfinance", "AAPL")

    session.commit()
    assert instrument_for_symbol(session, "yfinance", "AAPL") is aapl
    assert instrument_for_symbol(session, "yfinance", "VOD.L") is vod


# --- repairing rows stored before identities existed ------------------------------------


def plan_1_row(
    session: Session,
    instrument_id: int,
    symbol: str,
    *,
    name: str,
    currency: str = "USD",
    scale: int = 1,
    provider: str = "yfinance",
) -> None:
    """An instrument as Plan 1 stored it, with one active alert on it."""
    session.add(
        Instrument(
            id=instrument_id,
            kind="share",
            mic=None,
            ticker=symbol,
            name=name,
            quote_currency=currency,
            quote_unit_scale=scale,
            created_at=NOW,
        )
    )
    session.flush()
    session.add(InstrumentSymbol(instrument_id=instrument_id, provider=provider, symbol=symbol))
    session.add(
        Alert(
            user_id=ensure_local_user(session).id,
            instrument_id=instrument_id,
            direction="rises_to",
            threshold=Decimal("76"),
            original_threshold=Decimal("76"),
            created_at=NOW,
        )
    )


@pytest.fixture
def plan_1(session_factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """A database holding two instruments as Plan 1 wrote them, each with an alert."""
    with session_factory.begin() as session:
        plan_1_row(
            session, 1, "VOD.L", name="MADE-UP GROUP PLC ORD USD0.20", currency="GBP", scale=100
        )
        plan_1_row(session, 2, "AAPL", name="Made-up Inc.")
    return session_factory


class Describer:
    """Stands in for a provider's ``describe``, and records what it was asked."""

    def __init__(self, *known: SymbolInfo, error: Exception | None = None) -> None:
        self._known = {described.symbol: described for described in known}
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, provider_id: str, symbol: str) -> SymbolInfo:
        self.calls.append((provider_id, symbol))
        if self.error is not None:
            raise self.error
        if symbol not in self._known:
            raise SymbolNotSupported(symbol)
        return self._known[symbol]


def stored(session_factory: sessionmaker[Session]) -> list[tuple[Any, ...]]:
    """Every instrument with its symbol row, as plain values."""
    with session_factory() as session:
        return [
            (i.id, i.mic, i.ticker, i.canonical_id, i.name, i.base_asset, s.symbol, s.exchange_code)
            for i, s in session.execute(
                select(Instrument, InstrumentSymbol)
                .join(InstrumentSymbol, InstrumentSymbol.instrument_id == Instrument.id)
                .order_by(Instrument.id, InstrumentSymbol.provider)
            )
        ]


def alert_statuses(session_factory: sessionmaker[Session]) -> list[tuple[int, str]]:
    with session_factory() as session:
        return [
            (instrument_id, status)
            for instrument_id, status in session.execute(
                select(Alert.instrument_id, Alert.status).order_by(Alert.id)
            )
        ]


async def test_repair_resolves_plan_1_rows(plan_1: sessionmaker[Session]) -> None:
    describe = Describer(VOD, AAPL)

    result = await repair_identities(plan_1, describe, EXCHANGES)

    assert result == RepairResult(repaired=2, failed=0)
    assert describe.calls == [("yfinance", "VOD.L"), ("yfinance", "AAPL")]
    assert stored(plan_1) == [
        (1, "XLON", "VOD", "XLON:VOD", "Made-up plc", None, "VOD.L", "LSE"),
        (2, "XNAS", "AAPL", "XNAS:AAPL", "Made-up plc", None, "AAPL", "NMS"),
    ]
    # The alerts still hang on the same instruments, and the symbols they are checked by.
    assert alert_statuses(plan_1) == [(1, "active"), (2, "active")]
    with plan_1() as session:
        vod = session.get_one(Instrument, 1)
        assert (vod.kind, vod.quote_currency, vod.quote_unit_scale) == ("share", "GBP", 100)
        assert vod.created_at == NOW


async def test_repair_survives_an_outage_and_finishes_later(plan_1: sessionmaker[Session]) -> None:
    before = stored(plan_1)
    describe = Describer(VOD, AAPL, error=ProviderUnavailable("made-up outage"))

    assert await repair_identities(plan_1, describe, EXCHANGES) == RepairResult(
        repaired=0, failed=2
    )
    assert stored(plan_1) == before
    assert alert_statuses(plan_1) == [(1, "active"), (2, "active")]

    describe.error = None
    assert await repair_identities(plan_1, describe, EXCHANGES) == RepairResult(
        repaired=2, failed=0
    )
    assert [row[3] for row in stored(plan_1)] == ["XLON:VOD", "XNAS:AAPL"]
    assert alert_statuses(plan_1) == [(1, "active"), (2, "active")]


async def test_repair_carries_on_past_a_symbol_the_provider_no_longer_knows(
    plan_1: sessionmaker[Session],
) -> None:
    describe = Describer(AAPL)

    assert await repair_identities(plan_1, describe, EXCHANGES) == RepairResult(
        repaired=1, failed=1
    )
    assert [row[3] for row in stored(plan_1)] == [None, "XNAS:AAPL"]


async def test_repair_leaves_resolved_rows_alone(plan_1: sessionmaker[Session]) -> None:
    await repair_identities(plan_1, Describer(VOD, AAPL), EXCHANGES)
    before = stored(plan_1)
    describe = Describer(VOD, AAPL)

    assert await repair_identities(plan_1, describe, EXCHANGES) == RepairResult(
        repaired=0, failed=0
    )
    assert describe.calls == []
    assert stored(plan_1) == before


async def test_repairing_everything_describes_resolved_rows_again(
    plan_1: sessionmaker[Session],
) -> None:
    await repair_identities(plan_1, Describer(VOD, AAPL), EXCHANGES)
    renamed = VOD.model_copy(update={"name": "Made-up Group plc"})
    describe = Describer(renamed, AAPL)

    result = await repair_identities(plan_1, describe, EXCHANGES, everything=True)

    assert result == RepairResult(repaired=2, failed=0)
    assert len(describe.calls) == 2
    assert stored(plan_1)[0] == (
        1,
        "XLON",
        "VOD",
        "XLON:VOD",
        "Made-up Group plc",
        None,
        "VOD.L",
        "LSE",
    )


async def test_repair_does_not_merge_two_rows_into_one_canonical(
    plan_1: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with plan_1.begin() as session:
        plan_1_row(session, 3, "VOD.IL", name="MADE-UP GROUP PLC")
    before = stored(plan_1)
    describe = Describer(VOD, AAPL, info("VOD.IL", currency="USD", code="IOB"))

    with caplog.at_level(logging.WARNING, logger="stocker.services.instruments"):
        result = await repair_identities(plan_1, describe, EXCHANGES)

    assert result == RepairResult(repaired=2, failed=1)
    after = stored(plan_1)
    assert after[2] == before[2]  # the row that lost is exactly as it was
    assert [row[3] for row in after] == ["XLON:VOD", "XNAS:AAPL", None]
    assert alert_statuses(plan_1) == [(1, "active"), (2, "active"), (3, "active")]
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    assert "XLON:VOD" in message and "Instrument 3" in message and "instrument 1" in message


async def test_repair_uses_the_symbol_of_whichever_provider_stored_the_row(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        plan_1_row(session, 1, "DEMO-USD", name="Made-up Coin", provider="fake")
        session.get_one(Instrument, 1).kind = "crypto"
    described = info("DEMO-USD", kind="crypto", base="DEMO", name="Made-up Coin")
    describe = Describer(described)

    assert await repair_identities(session_factory, describe, EXCHANGES) == RepairResult(
        repaired=1, failed=0
    )
    assert describe.calls == [("fake", "DEMO-USD")]
    assert stored(session_factory)[0][1:4] == (None, "DEMO-USD", "CRYPTO:DEMO-USD")


@pytest.mark.parametrize("kind", ["share", "etf"])
async def test_repair_leaves_what_the_table_cannot_place_for_a_later_start(
    session_factory: sessionmaker[Session], kind: InstrumentKind
) -> None:
    with session_factory.begin() as session:
        plan_1_row(session, 1, "AAPL", name="MADE-UP INC")
        session.get_one(Instrument, 1).kind = kind
    before = stored(session_factory)
    # No exchange code and no suffix: the table cannot say which exchange.
    unplaced = Describer(info("AAPL", kind=kind))

    for _ in range(2):
        assert await repair_identities(session_factory, unplaced, EXCHANGES) == RepairResult(
            repaired=0, failed=1
        )
        assert stored(session_factory) == before
    # It was looked at again the second time, not written off.
    assert unplaced.calls == [("yfinance", "AAPL")] * 2

    placed = Describer(info("AAPL", kind=kind, code="NMS"))
    assert await repair_identities(session_factory, placed, EXCHANGES) == RepairResult(
        repaired=1, failed=0
    )
    assert stored(session_factory)[0][1:4] == ("XNAS", "AAPL", "XNAS:AAPL")


async def test_repairing_everything_keeps_the_id_a_typed_symbol_was_stored_under(
    session_factory: sessionmaker[Session],
) -> None:
    unplaced = info("ABC.QQ", code="???")
    with session_factory.begin() as session:
        ensure_instrument(session, unplaced, "yfinance", EXCHANGES, NOW)
    before = stored(session_factory)
    assert before[0][3] == "YFINANCE:ABC.QQ"

    result = await repair_identities(
        session_factory, Describer(unplaced), EXCHANGES, everything=True
    )

    assert result == RepairResult(repaired=0, failed=1)
    assert stored(session_factory) == before


async def test_repair_counts_an_instrument_without_any_symbol_as_failed(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        session.add(
            Instrument(
                id=1,
                kind="share",
                ticker="LOST",
                name="Made-up",
                quote_currency="USD",
                quote_unit_scale=1,
                created_at=NOW,
            )
        )
    describe = Describer()

    assert await repair_identities(session_factory, describe, EXCHANGES) == RepairResult(
        repaired=0, failed=1
    )
    assert describe.calls == []


async def test_repair_does_not_swallow_a_bug(plan_1: sessionmaker[Session]) -> None:
    describe = Describer(error=RuntimeError("a bug, not an outage"))
    with pytest.raises(RuntimeError):
        await repair_identities(plan_1, describe, EXCHANGES)


async def test_repair_stores_the_base_asset_of_a_currency_pair(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        plan_1_row(session, 1, "GBPJPY=X", name="GBP/JPY", currency="JPY")
        session.get_one(Instrument, 1).kind = "fx"
    pair = info("GBPJPY=X", kind="fx", currency="JPY", code="CCY", base="GBP", name="GBP/JPY")

    await repair_identities(session_factory, Describer(pair), EXCHANGES)

    assert stored(session_factory) == [
        (1, None, "GBPJPY", "FX:GBPJPY", "GBP/JPY", "GBP", "GBPJPY=X", "CCY")
    ]


def test_instrument_refs_carry_every_symbol_an_instrument_is_stored_under(
    session: Session,
) -> None:
    share = create_instrument(
        session, info("VOD.L", currency="GBP", code="LSE"), "yfinance", EXCHANGES, NOW
    )
    link_symbol(session, share, "finnhub", "VOD.L")
    coin = create_instrument(
        session, info("ZZZ-USD", kind="crypto", base="ZZZ"), "yfinance", EXCHANGES, NOW
    )
    bare = Instrument(
        kind="share",
        ticker="ZZZT",
        name="Made-up plc",
        quote_currency="EUR",
        quote_unit_scale=1,
        created_at=NOW,
    )
    session.add(bare)
    session.flush()

    refs = instrument_refs(session, {share.id, coin.id, bare.id, 999})

    assert refs == {
        share.id: InstrumentRef(
            share.id, "share", "XLON", {"yfinance": "VOD.L", "finnhub": "VOD.L"}
        ),
        coin.id: InstrumentRef(coin.id, "crypto", None, {"yfinance": "ZZZ-USD"}),
        # Stored under no symbol at all: a ref nobody can be asked about.
        bare.id: InstrumentRef(bare.id, "share", None, {}),
    }
    assert instrument_refs(session, []) == {}


# --- a ref for what somebody typed -------------------------------------------------------


def test_a_ref_for_a_stored_instrument_carries_its_stored_symbols(session: Session) -> None:
    stored = create_instrument(session, info("VOD.L", code="LSE"), "yfinance", EXCHANGES, NOW)
    ref = ref_for_canonical(session, "xlon:VOD", load_registry(), EXCHANGES)
    assert ref == InstrumentRef(stored.id, "share", "XLON", {"yfinance": "VOD.L"})


def test_a_ref_for_an_exchange_listing_writes_the_symbol_each_provider_would(
    session: Session,
) -> None:
    ref = ref_for_canonical(session, "XLON:VOD", load_registry(), EXCHANGES)
    assert (ref.instrument_id, ref.kind, ref.mic) == (-1, "share", "XLON")
    assert ref.symbols["yfinance"] == "VOD.L"
    # Only providers the exchange table has a way of writing for.
    assert "frankfurter" not in ref.symbols
    assert ref_for_canonical(session, "XLON:VOD", fake_registry(FakeProvider()), EXCHANGES) == (
        InstrumentRef(-1, "share", "XLON", {})
    )


@pytest.mark.parametrize(
    ("canonical_id", "kind", "symbol"),
    [
        ("INDEX:FTSE", "index", "^FTSE"),
        ("FX:GBPJPY", "fx", "GBPJPY=X"),
        ("CRYPTO:BTC-USD", "crypto", "BTC-USD"),
        ("FUND:VFIAX", "fund", "VFIAX"),
    ],
)
def test_a_ref_for_what_trades_on_no_exchange_follows_each_providers_format(
    session: Session, canonical_id: str, kind: InstrumentKind, symbol: str
) -> None:
    ref = ref_for_canonical(session, canonical_id, load_registry(), EXCHANGES, unsaved_id=-7)
    assert ref == InstrumentRef(-7, kind, None, {"yfinance": symbol})


def test_a_ref_under_a_providers_own_name_is_that_providers_symbol(session: Session) -> None:
    ref = ref_for_canonical(session, "YFINANCE:ABC.QQ", load_registry(), EXCHANGES)
    assert ref == InstrumentRef(-1, "share", None, {"yfinance": "ABC.QQ"})
    fake = ref_for_canonical(session, "FAKE:DEMO.A", fake_registry(FakeProvider()), EXCHANGES)
    assert fake.symbols == {"fake": "DEMO.A"}


def test_a_ref_is_refused_with_words_for_the_user(session: Session) -> None:
    with pytest.raises(LookupError, match="doesn't know the exchange XQQQ"):
        ref_for_canonical(session, "XQQQ:ABC", load_registry(), EXCHANGES)
    with pytest.raises(LookupError, match="7203"):
        ref_for_canonical(session, "7203", load_registry(), EXCHANGES)
    with pytest.raises(ValueError, match="unsaved"):
        ref_for_canonical(session, "XLON:VOD", load_registry(), EXCHANGES, unsaved_id=1)


# --- the instruments somebody follows ----------------------------------------------------


def test_followed_is_held_or_watched_or_alerted(session: Session) -> None:
    assert followed_instrument_ids(session) == set()
    held = money_data.instrument(session, ticker="ZZZH")
    watched = money_data.instrument(session, kind="index", ticker="ZZZW")
    alerted = money_data.instrument(session, ticker="ZZZA")
    money_data.instrument(session, ticker="ZZZN")
    portfolio = money_data.portfolio(session)
    # Sold out of since: it is still one somebody follows.
    money_data.trade(session, portfolio, held, "buy", money_data.TODAY, 1, 20)
    money_data.trade(session, portfolio, held, "sell", money_data.TODAY, 1, 25)
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    add_item(session, watchlist.id, watched.id, now=NOW)
    session.add(
        Alert(
            user_id=1,
            instrument_id=alerted.id,
            direction="rises_to",
            threshold=Decimal("10"),
            original_threshold=Decimal("10"),
            # Whatever its state: an alert that has fired is still an alert.
            status="fired",
            created_at=NOW,
        )
    )
    session.flush()
    assert followed_instrument_ids(session) == {held.id, watched.id, alerted.id}


def test_a_pinned_instrument_is_followed(session: Session) -> None:
    # So the daily sync covers what is pinned to the dashboard and nothing else holds.
    pinned = money_data.instrument(session, kind="index", ticker="ZZZP")
    money_data.instrument(session, ticker="ZZZN")
    add_pin(session, pinned.id)
    assert followed_instrument_ids(session) == {pinned.id}
    remove_pin(session, pinned.id)
    assert followed_instrument_ids(session) == set()


def test_an_instrument_followed_three_ways_is_followed_once(session: Session) -> None:
    share = money_data.instrument(session)
    money_data.trade(session, money_data.portfolio(session), share, "buy", money_data.TODAY, 1, 20)
    watchlist = create_watchlist(session, "Made-up list", now=NOW)
    add_item(session, watchlist.id, share.id, now=NOW)
    assert followed_instrument_ids(session) == {share.id}
