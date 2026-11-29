from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, Instrument, InstrumentSymbol, NotificationLog
from stocker.domain.types import SymbolInfo
from stocker.providers.fake import FakeProvider

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)

AddAlert = Callable[..., int]
AddEntry = Callable[..., int]
AddStock = Callable[..., Instrument]


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    """A client that behaves like a browser on the same site: every request carries its Origin."""
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers={"Origin": "http://localhost"},
    ) as c:
        yield c


@pytest.fixture
def db(app: FastAPI) -> sessionmaker[Session]:
    """The running application's own session factory."""
    factory: sessionmaker[Session] = app.state.session_factory
    return factory


@pytest.fixture
def data(app: FastAPI) -> DataLayer:
    """The running application's own data layer."""
    layer: DataLayer = app.state.data
    return layer


@pytest.fixture
def add_stock(db: sessionmaker[Session]) -> AddStock:
    """Store an instrument the fake provider knows by ``symbol``, and hand it back."""

    def add(
        symbol: str,
        name: str = "Made-up",
        *,
        currency: str = "EUR",
        scale: int = 1,
        mic: str | None = None,
        kind: str = "share",
    ) -> Instrument:
        with db.begin() as session:
            instrument = Instrument(
                kind=kind,
                mic=mic,
                ticker=symbol,
                name=name,
                quote_currency=currency,
                quote_unit_scale=scale,
                created_at=NOW,
            )
            session.add(instrument)
            session.flush()
            session.add(
                InstrumentSymbol(instrument_id=instrument.id, provider="fake", symbol=symbol)
            )
            instrument_id = instrument.id
        with db() as session:
            # Read again, so that it can be used with no session.
            return session.get_one(Instrument, instrument_id)

    return add


@pytest.fixture
def vow(fake_provider: FakeProvider) -> FakeProvider:
    """The provider, knowing one share: VOW3.DE at 69.36 euros."""
    fake_provider.set_info(
        "VOW3.DE",
        SymbolInfo(
            symbol="VOW3.DE",
            name="Volkswagen AG",
            kind="share",
            currency="EUR",
            unit_scale=1,
            exchange_code="GER",
            base_asset=None,
        ),
    )
    fake_provider.set_quote("VOW3.DE", Decimal("69.36"), "EUR")
    return fake_provider


@pytest.fixture
def add_alert(db: sessionmaker[Session]) -> AddAlert:
    """Store an alert on VOW3.DE directly, creating the instrument on first use."""

    def add(
        threshold: str = "76",
        direction: Literal["rises_to", "falls_to"] = "rises_to",
        status: Literal["active", "paused", "fired"] = "active",
        note: str = "",
    ) -> int:
        with db.begin() as session:
            symbol = session.get(InstrumentSymbol, (1, "fake"))
            if symbol is None:
                instrument = Instrument(
                    id=1,
                    kind="share",
                    ticker="VOW3.DE",
                    name="Volkswagen AG",
                    quote_currency="EUR",
                    quote_unit_scale=1,
                    created_at=NOW,
                )
                session.add(instrument)
                session.flush()
                session.add(InstrumentSymbol(instrument_id=1, provider="fake", symbol="VOW3.DE"))
            alert = Alert(
                user_id=1,
                instrument_id=1,
                direction=direction,
                threshold=Decimal(threshold),
                original_threshold=Decimal(threshold),
                status=status,
                note=note,
                created_at=NOW,
                last_fired_at=NOW if status == "fired" else None,
            )
            session.add(alert)
            session.flush()
            return alert.id

    return add


@pytest.fixture
def add_entry(db: sessionmaker[Session]) -> AddEntry:
    """Store one notification log row directly."""

    def add(
        alert_id: int | None = None,
        *,
        sent_at: datetime = NOW,
        channel: str = "in_app",
        title: str = "Volkswagen AG reached €76.40",
        body: str = "VOW3.DE rose to €76.40.",
        price: str | None = "76.40",
        cause: str = "target_reached",
        instrument_id: int | None = None,
        target: str | None = None,
    ) -> int:
        with db.begin() as session:
            entry = NotificationLog(
                alert_id=alert_id,
                sent_at=sent_at,
                cause=cause,
                price=None if price is None else Decimal(price),
                target=None if target is None else Decimal(target),
                instrument_id=instrument_id,
                channel=channel,
                title=title,
                body=body,
                delivered=True,
            )
            session.add(entry)
            session.flush()
            return entry.id

    return add


@pytest.fixture(autouse=True)
def stocker_is_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test of a page is sent to the first steps for starting on an empty database.

    The dashboard asks ``user_settings.setup_wanted`` by that name, so this answers for
    every application, one a test builds itself included. It writes nothing and starts
    none. The tests of the first steps themselves replace it with a fixture of the same
    name that does nothing.
    """
    monkeypatch.setattr("stocker.services.user_settings.setup_wanted", lambda session: False)
