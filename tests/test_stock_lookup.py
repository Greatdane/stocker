"""Finding the stock that ``VENUE:TICKER`` names, or saying why it could not be found."""

from collections.abc import AsyncIterator
from datetime import datetime

import money_data
import pytest
from money_data import NOW
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.db.models import Instrument
from stocker.domain.errors import AuthError, ProviderUnavailable, RateLimited
from stocker.domain.types import SymbolInfo
from stocker.stock_lookup import StockNotFound, stored_or_described


class FixedClock:
    def now(self) -> datetime:
        return NOW


@pytest.fixture
async def data(
    settings: Settings, session_factory: sessionmaker[Session]
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, FixedClock(), session_factory)
    yield layer
    await layer.aclose()


def info(symbol: str, currency: str = "EUR") -> SymbolInfo:
    return SymbolInfo(
        symbol=symbol,
        name="Made-up Co",
        kind="share",
        currency=currency,
        unit_scale=1,
        exchange_code=None,
        base_asset=None,
        source="fake",
    )


async def test_a_stored_stock_is_found_with_nobody_asked(data: DataLayer) -> None:
    assert data.fake is not None
    with data.session_factory.begin() as session:
        stored = money_data.instrument(session, ticker="ZZZE", provider="fake").id
    found = await stored_or_described(data, "fake:ZZZE")
    # It belongs to no session, and can be read.
    assert (found.id, found.canonical_id, found.kind) == (stored, "FAKE:ZZZE", "share")
    assert data.fake.calls == []


async def test_a_stock_that_is_new_is_described_once_and_stored(data: DataLayer) -> None:
    assert data.fake is not None
    data.fake.set_info("ZZZN", info("ZZZN"))
    found = await stored_or_described(data, "FAKE:ZZZN")
    assert (found.canonical_id, found.name, found.quote_currency) == (
        "FAKE:ZZZN",
        "Made-up Co",
        "EUR",
    )
    assert (await stored_or_described(data, "FAKE:ZZZN")).id == found.id
    assert data.fake.calls == [("describe", ("ZZZN",))]
    with data.session_factory() as session:
        assert len(session.scalars(select(Instrument)).all()) == 1


async def test_what_cannot_be_found_says_why_and_stores_nothing(data: DataLayer) -> None:
    assert data.fake is not None
    with pytest.raises(StockNotFound) as not_written:
        await stored_or_described(data, "ZZZE")
    assert not_written.value.reason == "unwritten"
    assert "Write the exchange, a colon and the ticker, like XLON:VOD." in not_written.value.message
    with pytest.raises(StockNotFound) as no_exchange:
        await stored_or_described(data, "NOWHERE:ZZZE")
    assert no_exchange.value.reason == "unwritten"
    assert "stocker doesn't know the exchange NOWHERE" in no_exchange.value.message
    assert data.fake.calls == []

    with pytest.raises(StockNotFound) as unknown:
        await stored_or_described(data, "FAKE:NOPE")
    assert (unknown.value.reason, str(unknown.value)) == (
        "unknown",
        "FAKE:NOPE: no provider in use knows it. Check how it is written, "
        "or look for it with `stocker search`.",
    )

    for error, sentence in (
        (ProviderUnavailable("made-up words"), "FAKE:LATE: no provider could answer."),
        (AuthError("made-up words"), "FAKE:LATE: the key was refused."),
        # Last: a source that refused for being asked too often is rested after it.
        (RateLimited("made-up words"), "FAKE:LATE: the provider refused the request for now"),
    ):
        data.fake.fail("LATE", error)
        with pytest.raises(StockNotFound) as unanswered:
            await stored_or_described(data, "FAKE:LATE")
        assert unanswered.value.reason == "unanswered"
        assert unanswered.value.message.startswith(sentence)
        assert "made-up words" not in unanswered.value.message
    with data.session_factory() as session:
        assert session.scalars(select(Instrument)).all() == []
