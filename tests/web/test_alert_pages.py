import dataclasses
from collections.abc import Callable, Iterator
from decimal import Decimal
from html import unescape

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, InstrumentSymbol, QuoteCache
from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import SymbolInfo
from stocker.providers import fake as fake_module
from stocker.providers.fake import FakeProvider
from stocker.providers.registry import Credit, ProviderSpec

HTMX = {"HX-Request": "true"}


def stored_alerts(db: sessionmaker[Session]) -> list[Alert]:
    with db() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


async def test_root_is_the_dashboard_and_no_longer_sends_to_alerts(client: AsyncClient) -> None:
    r = await client.get("/")
    assert r.status_code == 200 and "location" not in r.headers
    assert '<a href="/" class="here" aria-current="page">Dashboard</a>' in r.text


async def test_page_uses_the_agreed_wording(client: AsyncClient) -> None:
    r = await client.get("/alerts")
    assert r.status_code == 200
    page = unescape(r.text)
    assert '<html lang="en-GB" dir="ltr">' in page
    for wording in ("Add an alert", "Rises to", "Falls to", "Note to self", "Save alert"):
        assert wording in page
    assert "Yahoo symbol, like VOW3.DE or BTC-USD" in page


async def test_keep_alerting_is_not_offered(client: AsyncClient) -> None:
    page = (await client.get("/alerts")).text
    assert "after_fire" not in page


async def test_create_alert_then_see_it(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts",
        data={"symbol": " vow3.de ", "direction": "rises_to", "price": "€76", "note": "Sell half"},
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/alerts"
    page = (await client.get("/alerts")).text
    assert "Volkswagen AG" in page and "€76.00" in page and "Sell half" in page
    assert "<b>Watch</b>" in page and "<b>Buy</b>" not in page

    (alert,) = stored_alerts(db)
    assert alert.threshold == alert.original_threshold == Decimal("76")
    assert (alert.direction, alert.status, alert.user_id) == ("rises_to", "active", 1)
    with db() as session:
        instrument = session.get_one(Instrument, alert.instrument_id)
        symbol = session.get_one(InstrumentSymbol, (instrument.id, "fake"))
    assert (instrument.name, instrument.kind, instrument.quote_currency) == (
        "Volkswagen AG",
        "share",
        "EUR",
    )
    assert symbol.symbol == "VOW3.DE"
    # The exchange table has no entry for the fake provider, so its own symbol is the identity.
    assert (instrument.mic, instrument.ticker, instrument.canonical_id) == (
        None,
        "VOW3.DE",
        "FAKE:VOW3.DE",
    )
    assert symbol.exchange_code == "GER"


async def test_a_falls_to_alert_is_labelled_buy(client: AsyncClient, vow: FakeProvider) -> None:
    await client.post("/alerts", data={"symbol": "VOW3.DE", "direction": "falls_to", "price": "62"})
    page = (await client.get("/alerts")).text
    assert "<b>Buy</b>" in page and "€62.00" in page and "<b>Watch</b>" not in page


async def test_keep_is_stored_as_spend_whatever_is_sent(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts",
        data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "76", "after_fire": "keep"},
    )
    assert r.status_code == 303
    assert [a.after_fire for a in stored_alerts(db)] == ["spend"]


async def test_second_alert_reuses_the_instrument(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    for price in ("76", "80"):
        await client.post(
            "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": price}
        )
    assert len(stored_alerts(db)) == 2
    with db() as session:
        assert len(session.scalars(select(Instrument)).all()) == 1


async def test_typing_a_stored_symbol_again_makes_no_second_instrument(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session], add_alert: Callable[..., int]
) -> None:
    # The instrument as Plan 1 stored it: no canonical id yet, and nobody has repaired it.
    add_alert()
    described_before = [call for call in vow.calls if call[0] == "describe"]

    r = await client.post(
        "/alerts", data={"symbol": "vow3.de", "direction": "falls_to", "price": "62"}
    )

    assert r.status_code == 303
    assert [a.instrument_id for a in stored_alerts(db)] == [1, 1]
    with db() as session:
        (instrument,) = session.scalars(select(Instrument)).all()
        assert session.scalars(select(InstrumentSymbol.symbol)).all() == ["VOW3.DE"]
    assert (instrument.id, instrument.canonical_id) == (1, None)
    # A stored symbol is not described again, so it can be typed while the provider is away.
    assert [call for call in vow.calls if call[0] == "describe"] == described_before


async def test_a_symbol_with_the_identity_of_a_stored_instrument_joins_it(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    await client.post("/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "76"})
    with db.begin() as session:
        # As if the instrument had been stored under another of the provider's symbols.
        session.get_one(InstrumentSymbol, (1, "fake")).symbol = "VOW3.XX"

    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "falls_to", "price": "62"}
    )

    assert r.status_code == 303
    assert [a.instrument_id for a in stored_alerts(db)] == [1, 1]
    with db() as session:
        assert len(session.scalars(select(Instrument)).all()) == 1
        assert session.scalars(select(InstrumentSymbol.symbol)).all() == ["VOW3.XX"]


async def test_a_joined_instrument_is_checked_at_its_own_price(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    await client.post("/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "90"})
    with db.begin() as session:
        # As if the instrument had been stored under another of the provider's symbols.
        session.get_one(InstrumentSymbol, (1, "fake")).symbol = "VOW3.XX"
    # The stored symbol is what the alert will be checked by, and it trades higher.
    vow.set_quote("VOW3.XX", Decimal("80"), "EUR")
    form = {"symbol": "VOW3.DE", "direction": "rises_to", "price": "75"}

    r = await client.post("/alerts", data=form)

    # 69.36, the typed symbol's price, would not have asked.
    assert r.status_code == 200
    assert "VOW3.DE is already at €80.00, so this alert would fire straight away." in unescape(
        r.text
    )
    assert len(stored_alerts(db)) == 1

    r = await client.post("/alerts", data=form | {"confirm_met": "1"})
    assert r.status_code == 303
    assert [a.instrument_id for a in stored_alerts(db)] == [1, 1]
    with db() as session:
        assert len(session.scalars(select(Instrument)).all()) == 1


async def test_a_price_in_another_currency_than_the_joined_instrument_saves_nothing(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    await client.post("/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "90"})
    with db.begin() as session:
        session.get_one(InstrumentSymbol, (1, "fake")).symbol = "VOW3.XX"
    vow.set_quote("VOW3.XX", Decimal("80"), "USD")

    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "75"}
    )

    assert r.status_code == 422
    assert "came in USD, not in EUR" in unescape(r.text)
    assert len(stored_alerts(db)) == 1


async def test_htmx_create_returns_only_the_panel(client: AsyncClient, vow: FakeProvider) -> None:
    r = await client.post(
        "/alerts",
        data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "76"},
        headers=HTMX,
    )
    assert r.status_code == 200
    assert "<html" not in r.text
    assert "Volkswagen AG" in r.text and "Add an alert" in r.text


@pytest.mark.parametrize("price", ["", "abc", "76,50", "0", "-5"])
async def test_bad_price_saves_nothing(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session], price: str
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": price}
    )
    assert r.status_code == 422
    assert "Enter a price above zero" in r.text
    assert "<details" in r.text and "open" in r.text
    assert stored_alerts(db) == []
    with db() as session:
        assert session.scalars(select(Instrument)).all() == []


async def test_bad_price_over_htmx_returns_only_the_panel(
    client: AsyncClient, vow: FakeProvider
) -> None:
    r = await client.post(
        "/alerts",
        data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "abc", "note": "Sell half"},
        headers=HTMX,
    )
    assert r.status_code == 422
    assert "<html" not in r.text
    assert "Enter a price above zero" in r.text
    # What was typed is still there to correct.
    assert 'value="VOW3.DE"' in r.text and 'value="abc"' in r.text and 'value="Sell half"' in r.text


async def test_unknown_symbol_saves_nothing(
    client: AsyncClient, fake_provider: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": "nope", "direction": "rises_to", "price": "76"}
    )
    assert r.status_code == 422
    assert "Yahoo doesn't know the symbol NOPE." in unescape(r.text)
    assert stored_alerts(db) == []


@pytest.mark.parametrize("symbol", ["", "   ", "X" * 40, "VOW3 DE", "<b>"])
async def test_empty_or_malformed_symbol_saves_nothing(
    client: AsyncClient, fake_provider: FakeProvider, db: sessionmaker[Session], symbol: str
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": symbol, "direction": "rises_to", "price": "76"}
    )
    assert r.status_code == 422
    assert "<b>" not in r.text
    assert stored_alerts(db) == []


async def test_unknown_direction_saves_nothing(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "sideways", "price": "76"}
    )
    assert r.status_code == 422
    assert stored_alerts(db) == []


async def test_provider_outage_saves_nothing(
    client: AsyncClient, fake_provider: FakeProvider, db: sessionmaker[Session]
) -> None:
    fake_provider.fail_all(ProviderUnavailable("connection refused by 10.0.0.1"))
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "76"}
    )
    assert r.status_code == 422
    page = unescape(r.text)
    assert "Couldn't reach Yahoo just now. Try again in a minute." in page
    assert "connection refused" not in page
    assert stored_alerts(db) == []


async def test_already_met_target_asks_first(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    form = {"symbol": "VOW3.DE", "direction": "rises_to", "price": "60"}
    r = await client.post("/alerts", data=form)
    assert r.status_code == 200
    page = unescape(r.text)
    assert (
        "VOW3.DE is already at €69.36, so this alert would fire straight away. "
        "Price from Fake. Save it anyway?" in page
    )
    # The fake asks for no credit, so none is shown.
    assert 'class="credit"' not in page
    assert "Save anyway" in page and 'name="confirm_met"' in page
    assert stored_alerts(db) == []
    with db() as session:
        assert session.scalars(select(Instrument)).all() == []

    r = await client.post("/alerts", data={**form, "confirm_met": "1"})
    assert r.status_code == 303
    assert [a.threshold for a in stored_alerts(db)] == [Decimal("60")]


async def test_target_not_yet_met_is_saved_without_asking(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "falls_to", "price": "60"}
    )
    assert r.status_code == 303
    assert len(stored_alerts(db)) == 1


async def test_alert_is_saved_unchecked_when_the_symbol_has_no_quote(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    vow._quotes.clear()
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "60"}
    )
    assert r.status_code == 303
    assert len(stored_alerts(db)) == 1


async def test_alert_on_a_known_stock_is_saved_unchecked_during_an_outage(
    client: AsyncClient,
    fake_provider: FakeProvider,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    add_alert()
    fake_provider.fail_all(ProviderUnavailable("down"))
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "60"}
    )
    assert r.status_code == 303
    assert len(stored_alerts(db)) == 2


async def test_delete_sticks(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(note="Sell half")
    assert "Sell half" in (await client.get("/alerts")).text

    r = await client.delete(f"/alerts/{alert_id}")
    assert r.status_code == 200
    assert r.text == ""
    assert "Sell half" not in (await client.get("/alerts")).text
    assert stored_alerts(db) == []


async def test_deleting_an_alert_that_is_gone_is_a_404(client: AsyncClient) -> None:
    assert (await client.delete("/alerts/999")).status_code == 404
    assert (await client.post("/alerts/999/pause")).status_code == 404


async def test_pause_and_resume(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert()

    r = await client.post(f"/alerts/{alert_id}/pause")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == ["paused"]
    page = (await client.get("/alerts")).text
    assert "Paused" in page and f"/alerts/{alert_id}/resume" in page

    r = await client.post(f"/alerts/{alert_id}/resume", headers=HTMX)
    assert r.status_code == 200
    assert "<html" not in r.text
    assert f"/alerts/{alert_id}/pause" in r.text
    assert [a.status for a in stored_alerts(db)] == ["active"]


async def test_rearm_a_fired_alert(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(status="fired")
    page = (await client.get("/alerts")).text
    assert "Fired" in page and f"/alerts/{alert_id}/rearm" in page

    r = await client.post(f"/alerts/{alert_id}/rearm")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == ["active"]


@pytest.mark.parametrize(
    ("status", "action"),
    [("fired", "pause"), ("fired", "resume"), ("paused", "rearm"), ("active", "rearm")],
)
async def test_an_action_that_does_not_fit_the_status_changes_nothing(
    client: AsyncClient,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
    status: str,
    action: str,
) -> None:
    alert_id = add_alert(status=status)
    r = await client.post(f"/alerts/{alert_id}/{action}")
    assert r.status_code == 303
    assert [a.status for a in stored_alerts(db)] == [status]


async def test_note_is_escaped(client: AsyncClient, vow: FakeProvider) -> None:
    await client.post(
        "/alerts",
        data={
            "symbol": "VOW3.DE",
            "direction": "rises_to",
            "price": "76",
            "note": "<script>x</script>",
        },
    )
    page = (await client.get("/alerts")).text
    assert "<script>x</script>" not in page
    assert "&lt;script&gt;x&lt;/script&gt;" in page


async def test_too_long_a_note_saves_nothing(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    r = await client.post(
        "/alerts",
        data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "76", "note": "x" * 201},
    )
    assert r.status_code == 422
    assert stored_alerts(db) == []


async def test_pages_work_without_the_built_stylesheet(client: AsyncClient) -> None:
    """The stylesheet is a build output; the vendored scripts and fonts are always there."""
    for path in (
        "/static/vendor/htmx.min.js",
        "/static/vendor/alpine.min.js",
        "/static/fonts/IBMPlexSans-Regular-Latin1.woff2",
    ):
        assert (await client.get(path)).status_code == 200


@pytest.mark.parametrize("price", ["9" * 35, "1" + "0" * 12, "0." + "0" * 18 + "1"])
async def test_price_too_long_to_be_a_price_saves_nothing(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session], price: str
) -> None:
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "falls_to", "price": price}
    )
    assert r.status_code == 422
    assert "Enter a price above zero" in r.text
    assert stored_alerts(db) == []
    assert (await client.get("/alerts")).status_code == 200


async def test_stored_target_too_long_to_be_a_price_still_shows_and_can_be_deleted(
    client: AsyncClient, add_alert: Callable[..., int], db: sessionmaker[Session]
) -> None:
    alert_id = add_alert(threshold="9" * 35, direction="falls_to")
    r = await client.get("/alerts")
    assert r.status_code == 200
    assert "€" + ",".join(["99"] + ["999"] * 11) + ".00" in r.text
    assert f'hx-delete="/alerts/{alert_id}"' in r.text

    assert (await client.delete(f"/alerts/{alert_id}")).status_code == 200
    assert stored_alerts(db) == []


async def test_fired_time_names_its_zone(
    client: AsyncClient, add_alert: Callable[..., int]
) -> None:
    add_alert(status="fired")
    page = unescape((await client.get("/alerts")).text)
    assert "Fired 2 Jan 2026, 15:00 UTC" in page


async def test_quote_in_another_currency_saves_nothing_and_says_so(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    # The stock is described in euros, and its price then arrives in dollars.
    vow.set_quote("VOW3.DE", Decimal("69.36"), "USD")
    for direction in ("rises_to", "falls_to"):
        r = await client.post(
            "/alerts", data={"symbol": "VOW3.DE", "direction": direction, "price": "60"}
        )
        assert r.status_code == 422
        page = unescape(r.text)
        assert (
            "The price of VOW3.DE came in USD, not in EUR, so the alert was not saved. "
            "Try again in a minute."
        ) in page
        assert "already at" not in page
    assert stored_alerts(db) == []
    with db() as session:
        assert session.scalars(select(Instrument)).all() == []


async def test_quote_in_another_currency_than_a_stored_stock_saves_nothing(
    client: AsyncClient,
    vow: FakeProvider,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    add_alert()
    vow.set_quote("VOW3.DE", Decimal("6936"), "EUX")
    r = await client.post(
        "/alerts",
        data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "7000"},
        headers=HTMX,
    )
    assert r.status_code == 422
    assert "came in EUX, not in EUR" in unescape(r.text)
    assert len(stored_alerts(db)) == 1


async def test_symbols_not_yet_stored_are_each_checked_at_their_own_price(
    client: AsyncClient, vow: FakeProvider, db: sessionmaker[Session]
) -> None:
    vow.set_info(
        "ZZZT.DE",
        SymbolInfo(
            symbol="ZZZT.DE",
            name="Made-up AG",
            kind="share",
            currency="EUR",
            unit_scale=1,
            exchange_code="GER",
            base_asset=None,
        ),
    )
    vow.set_quote("ZZZT.DE", Decimal("5.00"), "EUR")

    # One straight after the other: the second is not answered with the price of the first.
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "4"}
    )
    assert "VOW3.DE is already at €69.36" in unescape(r.text)
    r = await client.post(
        "/alerts", data={"symbol": "ZZZT.DE", "direction": "rises_to", "price": "4"}
    )
    assert "ZZZT.DE is already at €5.00" in unescape(r.text)

    # And a stock that is not stored leaves no price behind.
    with db() as session:
        assert session.scalars(select(QuoteCache)).all() == []
    assert stored_alerts(db) == []


async def test_a_stored_stock_is_checked_at_a_price_that_is_then_kept(
    client: AsyncClient,
    vow: FakeProvider,
    add_alert: Callable[..., int],
    db: sessionmaker[Session],
) -> None:
    add_alert()
    r = await client.post(
        "/alerts", data={"symbol": "VOW3.DE", "direction": "rises_to", "price": "60"}
    )
    assert "VOW3.DE is already at €69.36" in unescape(r.text)
    with db() as session:
        (row,) = session.scalars(select(QuoteCache)).all()
    assert (row.instrument_id, row.price, row.provider) == (1, Decimal("69.36"), "fake")


@pytest.fixture
def credited(monkeypatch: pytest.MonkeyPatch) -> Iterator[Credit]:
    """The application's provider asks for a credit beside its prices. Ask for this fixture
    before any that starts the application."""
    credit = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")
    spec_of = fake_module.fake_spec

    def with_credit(fake: FakeProvider) -> ProviderSpec:
        return dataclasses.replace(spec_of(fake), credit=credit)

    monkeypatch.setattr(fake_module, "fake_spec", with_credit)
    yield credit


@pytest.mark.parametrize("headers", [{}, HTMX])
async def test_the_question_credits_a_source_that_asks_for_it_beside_its_prices(
    credited: Credit,
    client: AsyncClient,
    vow: FakeProvider,
    db: sessionmaker[Session],
    headers: dict[str, str],
) -> None:
    form = {"symbol": "VOW3.DE", "direction": "rises_to", "price": "60"}
    r = await client.post("/alerts", data=form, headers=headers)
    assert r.status_code == 200
    page = unescape(r.text)
    assert "VOW3.DE is already at €69.36" in page and "Price from Fake." in page
    assert (
        '<p class="credit"><a href="https://example.invalid" rel="noopener noreferrer">'
        "Prices by Nobody</a></p>" in page
    )
    assert stored_alerts(db) == []

    # Once the question is answered there is no price on the page, and no credit.
    r = await client.post("/alerts", data={**form, "confirm_met": "1"}, headers=HTMX)
    assert "Prices by Nobody" not in r.text
    assert len(stored_alerts(db)) == 1
