"""The alert form through its pages: opened, asked again as it is typed into, sent,
asked about, refused and stored.

Every symbol, name, price and rate is made up. The clock stands at a Monday afternoon.
"""

import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
import time_machine
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, Transaction
from stocker.domain.errors import ProviderUnavailable
from stocker.providers.fake import FakeProvider
from stocker.services import portfolios, user_settings
from stocker.services.user_settings import AlertDefaults

NOW = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
HX = {"HX-Request": "true"}

AddStock = Callable[..., Instrument]


@pytest.fixture(autouse=True)
def monday() -> Iterator[None]:
    # Before the application starts: its calendars are read from the clock's day.
    with time_machine.travel(NOW, tick=False):
        yield


def words(html: str) -> str:
    """What a page says, with its tags taken out and its spaces made single."""
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(html)).split())


def field(html: str, name: str) -> str:
    """The tag of the visible field of that name."""
    found = re.search(rf'<(?:input|select)[^>]*\bname="{name}"[^>]*>', html)
    assert found is not None, name
    return found[0]


def alerts(db: sessionmaker[Session]) -> list[Alert]:
    with db() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


def account(db: sessionmaker[Session], name: str = "Broker A", display: str = "GBP") -> int:
    with db.begin() as session:
        user_settings.set_display_currency(session, display)
        found = portfolios.find_portfolio(session, name)
        return (found or portfolios.create_portfolio(session, name, now=NOW)).id


def bought(
    db: sessionmaker[Session], portfolio_id: int, stock: Instrument, quantity: str, price: str
) -> None:
    with db.begin() as session:
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio_id,
                instrument_id=stock.id,
                side="buy",
                trade_date=date(2025, 1, 10),
                quantity=D(quantity),
                price=D(price),
                fee_currency=stock.quote_currency,
                paid_currency=stock.quote_currency,
                created_at=NOW,
            )
        )


def stored(db: sessionmaker[Session], stock: Instrument, **more: Any) -> int:
    """An alert put straight into the table: rises to 76 unless told otherwise."""
    values: dict[str, Any] = {
        "direction": "rises_to",
        "threshold": D("76"),
        "created_at": datetime(2026, 3, 3, 12, 0, tzinfo=UTC),
    } | more
    values.setdefault("original_threshold", values["threshold"])
    with db.begin() as session:
        row = Alert(user_id=1, instrument_id=stock.id, **values)
        session.add(row)
        session.flush()
        return row.id


@pytest.fixture
def vow(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share in euros at 69.36."""
    fake_provider.set_quote("VOWX.DE", D("69.36"), "EUR")
    return add_stock("VOWX.DE", "Made-up Wagen")


@pytest.fixture
def penny(add_stock: AddStock, fake_provider: FakeProvider) -> Instrument:
    """A share quoted in pence, at 74.2p."""
    fake_provider.set_quote("PNNY.L", D("74.2"), "GBp")
    return add_stock("PNNY.L", "Made-up Penny", currency="GBP", scale=100)


def rise(stock: Instrument, price: str = "76", **more: str) -> dict[str, str]:
    return {
        "instrument_id": str(stock.id),
        "where": "stock",
        "direction": "rises_to",
        "price": price,
    } | more


# --- the form, opened ----------------------------------------------------------------------


async def test_the_form_opens_with_the_defaults_for_new_alerts(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    with db.begin() as session:
        user_settings.set_alert_defaults(session, AlertDefaults("keep", D(3), 30))
    r = await client.get(f"/alerts/form?instrument_id={vow.id}&where=stock", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    said = words(r.text)
    for wording in (
        "Rises to",
        "Falls to",
        "Moves in a day",
        "Price",
        "Note to self",
        "Stop after it fires once",
        "Keep alerting",
        "Fire again once the price has gone back by this much, in percent",
        "and this many minutes have passed",
        "Save alert",
        "Cancel",
    ):
        assert wording in said, wording
    assert re.search(r'name="after_fire" value="keep"[^>]* checked', r.text)
    assert not re.search(r'name="after_fire" value="spend"[^>]* checked', r.text)
    assert re.search(r'name="direction" value="rises_to"[^>]* checked', r.text)
    assert 'value="3"' in field(r.text, "margin")
    assert 'value="30"' in field(r.text, "cooldown")


async def test_the_form_suggests_prices_with_one_click(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    bought(db, account(db), vow, "20", "50")
    r = await client.get(f"/alerts/form?instrument_id={vow.id}&where=stock", headers=HX)
    said = words(r.text)
    for text in ("+5% €72.83", "+10% €76.30", "+20% €83.23", "20% above your cost €60.00"):
        assert text in said, text
    # A click asks for the form again with the price as it would be typed, and with
    # how far from the cost for the one worked out from it.
    assert '"follow_pct": "", "price": "72.83"' in r.text
    assert '"follow_pct": "20", "price": "60"' in r.text
    # Nothing is followed, and the choice to is not offered yet.
    assert "Follow my cost" not in said

    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=rises_to"
        "&price=60&follow_pct=20",
        headers=HX,
    )
    said = words(r.text)
    assert 'value="60"' in field(r.text, "price")
    assert "Follow my cost if I buy or sell more" in said
    assert not re.search(r'name="follow"[^>]* checked', r.text)
    # Whose cost is asked once it is followed.
    assert "All portfolios" not in said
    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=rises_to"
        "&price=60&follow_pct=20&follow=1",
        headers=HX,
    )
    assert re.search(r'name="follow"[^>]* checked', r.text)
    assert "All portfolios" in words(r.text) and "Broker A" in words(r.text)

    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=falls_to", headers=HX
    )
    said = words(r.text)
    for text in ("\N{MINUS SIGN}5% €65.89", "20% below your cost €40.00"):
        assert text in said, text
    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=moves", headers=HX
    )
    assert "above your cost" not in words(r.text) and "Percent" in words(r.text)


async def test_without_scripts_the_form_is_a_page_of_its_own(
    client: AsyncClient, vow: Instrument
) -> None:
    r = await client.get(f"/alerts/form?instrument_id={vow.id}&where=stock")
    assert r.status_code == 200 and "<html" in r.text and "Save alert" in r.text
    assert f'href="/stocks/{vow.id}#stock-alerts"' in r.text


async def test_a_typed_price_shows_its_value_in_the_display_currency(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    """G22."""
    account(db)
    fake_provider.set_rate("EUR", "GBP", D("0.90"))
    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=rises_to&price=76", headers=HX
    )
    assert "≈ £68.40" in words(r.text)
    assert 'value="76"' in field(r.text, "price")


async def test_a_pence_share_says_which_unit_and_shows_the_target_in_pence(
    client: AsyncClient, db: sessionmaker[Session], penny: Instrument
) -> None:
    account(db)
    r = await client.get(
        f"/alerts/form?instrument_id={penny.id}&where=stock&direction=rises_to&price=0.80",
        headers=HX,
    )
    said = words(r.text)
    assert "This share is quoted in a smaller unit: 74.2p is £0.742." in said
    assert "80p" in said and "≈" not in said


async def test_the_form_of_a_stored_alert_is_filled_with_it(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    alert_id = stored(
        db,
        vow,
        threshold=D("13.333333"),
        original_threshold=D("40"),
        after_fire="keep",
        rearm_margin_pct=D("2.5"),
        cooldown_minutes=45,
        note="Sell half",
    )
    r = await client.get(f"/alerts/form?alert_id={alert_id}&where=alerts", headers=HX)
    assert r.status_code == 200
    assert f'action="/alerts/{alert_id}"' in r.text
    # Every stored digit, not the price as a page writes it (G29: US$13.3333).
    assert 'value="13.333333"' in field(r.text, "price")
    assert 'value="2.5"' in field(r.text, "margin") and 'value="45"' in field(r.text, "cooldown")
    assert 'value="Sell half"' in field(r.text, "note")
    assert re.search(r'name="after_fire" value="keep"[^>]* checked', r.text)


async def test_the_form_of_a_days_move_and_of_a_followed_cost(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    bought(db, account(db), vow, "20", "50")
    moves = stored(db, vow, kind="pct_day", direction="moves", threshold=D("5"))
    follows = stored(db, vow, kind="pct_cost", threshold=D("60"), follow_pct=D("20"))
    r = await client.get(f"/alerts/form?alert_id={moves}&where=alerts", headers=HX)
    assert re.search(r'name="direction" value="moves"[^>]* checked', r.text)
    assert 'value="5"' in field(r.text, "percent")
    r = await client.get(f"/alerts/form?alert_id={follows}&where=alerts", headers=HX)
    assert re.search(r'name="follow"[^>]* checked', r.text)
    assert 'value="20"' in field(r.text, "follow_pct")
    assert "€60.00" in words(r.text)


async def test_a_followed_cost_shows_the_target_it_will_have_not_the_suggestion(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    # 7 at 10.01: 20% above is 12.012, and the suggestion, rounded, is 12.01.
    bought(db, account(db), vow, "7", "10.01")
    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=rises_to"
        "&price=12.01&follow=1&follow_pct=20",
        headers=HX,
    )
    assert "20% above your cost €12.01" in words(r.text)
    assert re.search(r"<output[^>]*>€12.012</output>", unescape(r.text))


async def test_a_stock_or_an_alert_that_is_gone_has_a_sentence_for_a_form(
    client: AsyncClient, vow: Instrument
) -> None:
    r = await client.get("/alerts/form?instrument_id=999&where=stock", headers=HX)
    assert r.status_code == 200 and "That stock is no longer there." in words(r.text)
    r = await client.get("/alerts/form?alert_id=999&where=alerts", headers=HX)
    assert r.status_code == 200 and "That alert is no longer there." in words(r.text)
    assert (await client.get("/alerts/form?alert_id=999")).status_code == 404
    assert (await client.get("/alerts/form")).status_code == 404


async def test_switching_direction_clears_a_price_it_already_meets(
    client: AsyncClient, vow: Instrument
) -> None:
    base = f"/alerts/form?instrument_id={vow.id}&where=stock&switched=1"
    r = await client.get(base + "&direction=falls_to&price=76", headers=HX)
    assert (
        "The price is already at or below that, so it was cleared. "
        "Type the price it should fall to." in words(r.text)
    )
    assert 'value=""' in field(r.text, "price")
    r = await client.get(base + "&direction=rises_to&price=60", headers=HX)
    assert (
        "The price is already at or above that, so it was cleared. "
        "Type the price it should rise to." in words(r.text)
    )
    assert 'value=""' in field(r.text, "price")
    # One the new direction does not meet stays, and so does any when only the price was left.
    r = await client.get(base + "&direction=falls_to&price=60", headers=HX)
    assert 'value="60"' in field(r.text, "price") and "so it was cleared" not in words(r.text)
    r = await client.get(
        f"/alerts/form?instrument_id={vow.id}&where=stock&direction=falls_to&price=76", headers=HX
    )
    assert 'value="76"' in field(r.text, "price")


# --- saving --------------------------------------------------------------------------------


async def test_saving_from_a_stocks_page_answers_with_its_alerts(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow, note=" Sell half "), headers=HX)
    assert r.status_code == 200
    assert r.headers["HX-Retarget"] == "#stock-alerts" and r.headers["HX-Reswap"] == "outerHTML"
    assert '<section id="stock-alerts"' in r.text and "<html" not in r.text
    assert "when it rises to €76.00" in words(r.text)
    (alert,) = alerts(db)
    assert (alert.kind, alert.direction, alert.threshold) == ("price", "rises_to", D("76"))
    assert (alert.note, alert.status, alert.armed) == ("Sell half", "active", True)
    assert alert.original_threshold == D("76")
    assert alert.created_at == alert.target_typed_at == NOW
    assert (alert.after_fire, alert.rearm_margin_pct, alert.cooldown_minutes) == ("spend", 2, 60)


async def test_a_stocks_page_opens_the_form_in_place(client: AsyncClient, vow: Instrument) -> None:
    page = unescape((await client.get(f"/stocks/{vow.id}")).text)
    address = f"/alerts/form?instrument_id={vow.id}&where=stock"
    assert f'href="{address}" hx-get="{address}" hx-target="next .alert-form"' in page
    assert '<div class="alert-form"></div>' in page
    # And so does the part an alert that was saved is answered with.
    r = await client.post("/alerts", data=rise(vow), headers=HX)
    assert f'hx-get="{address}"' in unescape(r.text)
    assert r.headers["HX-Trigger"] == "alerts-changed"


async def test_saving_from_the_alerts_page_answers_with_its_list(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow) | {"where": "alerts"}, headers=HX)
    assert r.status_code == 200 and r.headers["HX-Retarget"] == "#alerts-panel"
    assert 'id="alerts-panel"' in r.text and "Made-up Wagen" in r.text and "€76.00" in r.text
    assert len(alerts(db)) == 1


async def test_saving_without_scripts_goes_back_to_where_the_form_was(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow))
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{vow.id}#stock-alerts"
    r = await client.post("/alerts", data=rise(vow) | {"where": "alerts"})
    assert r.status_code == 303 and r.headers["location"] == "/alerts"
    assert len(alerts(db)) == 2


async def test_what_happens_after_it_fires_is_stored(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post(
        "/alerts", data=rise(vow, after_fire="keep", margin="3.5", cooldown="90"), headers=HX
    )
    assert r.status_code == 200
    (alert,) = alerts(db)
    assert (alert.after_fire, alert.rearm_margin_pct, alert.cooldown_minutes) == (
        "keep",
        D("3.5"),
        90,
    )


async def test_saving_stores_pounds_for_a_pence_share(
    client: AsyncClient, db: sessionmaker[Session], penny: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(penny, "0.80"), headers=HX)
    assert r.status_code == 200
    assert [a.threshold for a in alerts(db)] == [D("0.80")]
    assert "when it rises to 80p" in words(r.text)


async def test_typing_80_for_a_pence_share_stores_nothing_and_asks(
    client: AsyncClient, db: sessionmaker[Session], penny: Instrument
) -> None:
    """G18."""
    r = await client.post("/alerts", data=rise(penny, "80"), headers=HX)
    assert r.status_code == 200
    said = words(r.text)
    assert "£80.00 a share is far above its latest price of £0.742. Did you mean £0.80?" in said
    assert "Use £0.80" in said and "Keep £80.00" in said
    assert alerts(db) == []

    r = await client.post(
        "/alerts", data=rise(penny, "80", asked="80", price_meant="0.8"), headers=HX
    )
    assert r.status_code == 200 and "Did you mean" not in words(r.text)
    r = await client.post("/alerts", data=rise(penny, "80", asked="80", confirmed="1"), headers=HX)
    assert r.status_code == 200 and "Did you mean" not in words(r.text)
    assert [a.threshold for a in alerts(db)] == [D("0.8"), D("80")]


@pytest.mark.parametrize(("typed", "asked"), [("0.80", False), ("37.1", True), ("37", False)])
async def test_only_a_price_at_least_half_a_hundred_times_the_latest_is_asked_about(
    client: AsyncClient, db: sessionmaker[Session], penny: Instrument, typed: str, asked: bool
) -> None:
    """G19."""
    r = await client.post("/alerts", data=rise(penny, typed), headers=HX)
    assert ("Did you mean" in words(r.text)) is asked
    assert len(alerts(db)) == (0 if asked else 1)


async def test_an_answer_is_for_the_price_it_was_asked_about(
    client: AsyncClient, db: sessionmaker[Session], penny: Instrument
) -> None:
    # "Keep" was said of 80; 90 was typed since.
    r = await client.post("/alerts", data=rise(penny, "90", asked="80", confirmed="1"), headers=HX)
    assert "£90.00 a share is far above" in words(r.text)
    r = await client.post(
        "/alerts", data=rise(penny, "90", asked="80", price_meant="0.8"), headers=HX
    )
    assert "£90.00 a share is far above" in words(r.text)
    assert alerts(db) == []


async def test_a_target_already_met_is_asked_about_on_add_and_on_edit(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    form = rise(vow, "60")
    r = await client.post("/alerts", data=form, headers=HX)
    assert r.status_code == 200
    said = words(r.text)
    assert (
        "VOWX.DE is already at €69.36, so this alert would fire at the first price it "
        "can be judged on. Price from Fake. Save it anyway?" in said
    )
    assert "Save it anyway" in said and "Change it" in said
    assert 'class="credit"' not in r.text
    assert alerts(db) == []
    met = re.search(r'name="met_asked" value="([^"]*)"', r.text)
    assert met is not None

    # "Change it" gives the form back with nothing asked and nothing stored.
    r = await client.post("/alerts", data=form | {"change": "1"}, headers=HX)
    assert r.status_code == 200 and "Save alert" in words(r.text)
    assert "already at" not in words(r.text) and alerts(db) == []

    r = await client.post(
        "/alerts", data=form | {"confirm_met": "1", "met_asked": unescape(met[1])}, headers=HX
    )
    assert r.status_code == 200
    assert [a.threshold for a in alerts(db)] == [D("60")]

    # On an edit that makes the target one already met.
    alert_id = stored(db, vow)
    edit = {"where": "stock", "direction": "rises_to", "price": "65"}
    r = await client.post(f"/alerts/{alert_id}", data=edit, headers=HX)
    assert r.status_code == 200 and "VOWX.DE is already at €69.36" in words(r.text)
    assert alerts(db)[1].threshold == D("76")
    met = re.search(r'name="met_asked" value="([^"]*)"', r.text)
    assert met is not None
    r = await client.post(
        f"/alerts/{alert_id}",
        data=edit | {"confirm_met": "1", "met_asked": unescape(met[1])},
        headers=HX,
    )
    assert alerts(db)[1].threshold == D("65")


async def test_saying_save_it_anyway_is_for_the_target_it_was_said_of(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow, "60"), headers=HX)
    met = re.search(r'name="met_asked" value="([^"]*)"', r.text)
    assert met is not None
    r = await client.post(
        "/alerts",
        data=rise(vow, "65") | {"confirm_met": "1", "met_asked": unescape(met[1])},
        headers=HX,
    )
    assert "so this alert would fire at the first price it can be judged on" in words(r.text)
    assert alerts(db) == []


async def test_an_edit_that_leaves_the_target_alone_asks_nothing(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, penny: Instrument
) -> None:
    met = stored(db, vow, threshold=D("60"), armed=False, after_fire="keep")
    r = await client.post(
        f"/alerts/{met}",
        data={"where": "stock", "direction": "rises_to", "price": "60", "note": "still"},
        headers=HX,
    )
    assert r.status_code == 200 and "already at" not in words(r.text)
    in_pounds = stored(db, penny, threshold=D("80"))
    r = await client.post(
        f"/alerts/{in_pounds}",
        data={"where": "stock", "direction": "rises_to", "price": "80", "note": "meant"},
        headers=HX,
    )
    assert r.status_code == 200 and "Did you mean" not in words(r.text)
    first, second = alerts(db)
    assert (first.note, first.armed, second.note) == ("still", False, "meant")


async def test_the_question_credits_a_source_that_asks_for_it(
    client: AsyncClient, vow: Instrument, monkeypatch: pytest.MonkeyPatch, data: Any
) -> None:
    from stocker.providers.registry import Credit

    credit = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")
    monkeypatch.setattr(data.quotes, "price_credit", lambda source: credit)
    r = await client.post("/alerts", data=rise(vow, "60"), headers=HX)
    assert (
        '<p class="credit"><a href="https://example.invalid" rel="noopener noreferrer">'
        "Prices by Nobody</a></p>" in r.text
    )


async def test_a_price_in_another_currency_stores_nothing_and_says_so(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("VOWX.DE", D("69.36"), "USD")
    r = await client.post("/alerts", data=rise(vow, "60"), headers=HX)
    assert r.status_code == 422
    assert (
        "The price of VOWX.DE came in USD, not in EUR, so the alert was not saved. "
        "Try again in a minute." in words(r.text)
    )
    assert alerts(db) == []


async def test_with_no_price_to_be_had_the_alert_is_saved_unasked(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    unpriced = add_stock("NOPR.DE")
    r = await client.post("/alerts", data=rise(unpriced, "60"), headers=HX)
    assert r.status_code == 200 and len(alerts(db)) == 1


async def test_while_no_source_answers_the_alert_is_saved_unasked(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.fail_all(ProviderUnavailable("down"))
    r = await client.post("/alerts", data=rise(vow, "60"), headers=HX)
    assert r.status_code == 200 and len(alerts(db)) == 1


async def test_a_followed_cost_is_stored_with_its_target_worked_out(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    """G15."""
    bought(db, account(db), vow, "20", "50")
    r = await client.post(
        "/alerts", data=rise(vow, "60", follow="1", follow_pct="20") | {"confirm_met": "1"}
    )
    # 60 is below the price: asked first, as any target already met.
    assert r.status_code == 200 and "already at €69.36" in words(r.text)
    met = re.search(r'name="met_asked" value="([^"]*)"', r.text)
    assert met is not None
    r = await client.post(
        "/alerts",
        data=rise(vow, "", follow="1", follow_pct="20")
        | {"confirm_met": "1", "met_asked": unescape(met[1])},
        headers=HX,
    )
    assert r.status_code == 200
    (alert,) = alerts(db)
    assert (alert.kind, alert.direction, alert.follow_pct, alert.threshold) == (
        "pct_cost",
        "rises_to",
        D("20"),
        D("60"),
    )
    assert alert.portfolio_id is None and alert.target_known


async def test_following_one_portfolio(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    """G17."""
    fake_provider.set_quote("VOWX.DE", D("55"), "EUR")
    first, second = account(db, "A"), account(db, "B")
    bought(db, first, vow, "20", "50")
    bought(db, second, vow, "20", "70")
    for portfolio in (first, second, ""):
        r = await client.post(
            "/alerts",
            data=rise(vow, "", follow="1", follow_pct="20", portfolio=str(portfolio)),
            headers=HX,
        )
        assert r.status_code == 200, words(r.text)
    assert [(a.portfolio_id, a.threshold) for a in alerts(db)] == [
        (first, D("60")),
        (second, D("84")),
        (None, D("72")),
    ]


async def test_following_with_nothing_held_is_refused_beside_the_checkbox(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    empty = account(db)
    for portfolio in ("", str(empty)):
        r = await client.post(
            "/alerts",
            data=rise(vow, "60", follow="1", follow_pct="20", portfolio=portfolio),
            headers=HX,
        )
        assert r.status_code == 422
        assert "Nothing is held of VOWX.DE, so there is no cost to follow." in words(r.text)
    assert alerts(db) == []


async def test_a_days_move_is_stored_as_a_percentage(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post(
        "/alerts",
        # A price left in the field from before is not read.
        data={"instrument_id": str(vow.id), "direction": "moves", "percent": "5", "price": "1"},
        headers=HX,
    )
    assert r.status_code == 200
    (alert,) = alerts(db)
    assert (alert.kind, alert.direction, alert.threshold) == ("pct_day", "moves", D("5"))
    assert "<b>Moves</b>" in r.text and "5% in a day" in words(r.text)


# --- editing -------------------------------------------------------------------------------


async def test_editing_the_note_keeps_a_target_a_split_moved(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    """G8 through the page: 300 typed, 3-for-1 since, 100 in use."""
    fake_provider.set_quote("VOWX.DE", D("90"), "EUR")
    typed_at = datetime(2026, 3, 3, 12, 0, tzinfo=UTC)
    alert_id = stored(
        db,
        vow,
        threshold=D("100"),
        original_threshold=D("300"),
        split_adjusted_through=date(2026, 3, 4),
        target_typed_at=typed_at,
        armed=False,
        after_fire="keep",
    )
    opened = await client.get(f"/alerts/form?alert_id={alert_id}&where=stock", headers=HX)
    assert 'value="100"' in field(opened.text, "price")
    r = await client.post(
        f"/alerts/{alert_id}",
        data={
            "where": "stock",
            "direction": "rises_to",
            "price": "100",
            "after_fire": "keep",
            "note": "Sell half",
        },
        headers=HX,
    )
    assert r.status_code == 200 and f'id="stock-alert-row-{alert_id}"' in r.text
    (alert,) = alerts(db)
    assert (alert.threshold, alert.original_threshold) == (D("100"), D("300"))
    assert (alert.split_adjusted_through, alert.target_typed_at) == (date(2026, 3, 4), typed_at)
    assert (alert.note, alert.armed) == ("Sell half", False)


async def test_what_the_form_shows_of_a_scaled_target_is_read_back_as_it_is_stored(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    """G29: 40 after a 3-for-1 is 13.333333, shown as US$13.3333."""
    stock = add_stock("SPLT", currency="USD")
    alert_id = stored(db, stock, threshold=D("13.333333"), original_threshold=D("40"))
    opened = await client.get(f"/alerts/form?alert_id={alert_id}&where=alerts", headers=HX)
    shown = re.search(r'value="([^"]*)"', field(opened.text, "price"))
    assert shown is not None
    r = await client.post(
        f"/alerts/{alert_id}",
        data={"where": "alerts", "direction": "rises_to", "price": shown[1], "note": "x"},
        headers=HX,
    )
    assert r.status_code == 200
    (alert,) = alerts(db)
    assert (alert.threshold, alert.original_threshold, alert.note) == (
        D("13.333333"),
        D("40"),
        "x",
    )


async def test_editing_the_target_types_it_today(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    """G9 through the page."""
    alert_id = stored(
        db,
        vow,
        threshold=D("100"),
        original_threshold=D("300"),
        split_adjusted_through=date(2026, 3, 4),
        armed=False,
    )
    r = await client.post(
        f"/alerts/{alert_id}",
        data={"where": "stock", "direction": "rises_to", "price": "120"},
        headers=HX,
    )
    assert r.status_code == 200
    (alert,) = alerts(db)
    assert (alert.threshold, alert.original_threshold) == (D("120"), D("120"))
    assert (alert.split_adjusted_through, alert.target_typed_at, alert.armed) == (None, NOW, True)
    assert alert.created_at == datetime(2026, 3, 3, 12, 0, tzinfo=UTC)


async def test_editing_the_note_of_a_followed_cost_is_no_new_target(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    # Nothing is held any more: the last target stays, and the alert waits for a cost.
    account(db)
    alert_id = stored(
        db,
        vow,
        kind="pct_cost",
        threshold=D("60"),
        follow_pct=D("20"),
        armed=False,
        target_known=False,
    )
    r = await client.post(
        f"/alerts/{alert_id}",
        data={
            "where": "alerts",
            "direction": "rises_to",
            "follow": "1",
            "follow_pct": "20",
            "note": "later",
        },
        headers=HX,
    )
    assert r.status_code == 200, words(r.text)
    (alert,) = alerts(db)
    assert (alert.note, alert.threshold, alert.armed, alert.target_known) == (
        "later",
        D("60"),
        False,
        False,
    )


# --- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "sentence"),
    [
        ({"direction": "sideways"}, "Choose Rises to, Falls to or Moves in a day."),
        ({"price": "abc"}, "Enter a price above zero"),
        ({"price": "9" * 35}, "Enter a price above zero"),
        ({"price": "1" + "0" * 12}, "Enter a price above zero"),
        ({"price": "0." + "0" * 18 + "1"}, "Enter a price above zero"),
        ({"price": ""}, "Enter a price above zero"),
        ({"direction": "moves", "percent": "0"}, "Enter a percentage above 0, up to 1,000."),
        ({"direction": "moves", "percent": "1001"}, "Enter a percentage above 0, up to 1,000."),
        ({"follow": "1", "follow_pct": "1001"}, "Enter a percentage above 0, up to 1,000."),
        (
            {"direction": "falls_to", "follow": "1", "follow_pct": "100"},
            "Enter a percentage above 0 and below 100.",
        ),
        ({"note": "x" * 201}, "Keep the note to 200 characters or fewer."),
        ({"margin": "abc"}, "Enter an amount"),
        ({"margin": "51"}, "How far back the price has to move is from 0 to 50 percent."),
        ({"cooldown": "soon"}, "Enter a whole number of minutes, like 60."),
        ({"cooldown": "9" * 5000}, "Enter a whole number of minutes, like 60."),
        (
            {"cooldown": "10081"},
            "The time between two alerts is from 0 to 10080 minutes, which is a week.",
        ),
        ({"after_fire": "never"}, "Choose Stop after it fires once or Keep alerting."),
        ({"follow": "1", "follow_pct": "20", "portfolio": "999"}, "That portfolio is no longer"),
    ],
)
async def test_each_refusal_is_422_beside_its_field(
    client: AsyncClient,
    db: sessionmaker[Session],
    vow: Instrument,
    typed: dict[str, str],
    sentence: str,
) -> None:
    bought(db, account(db), vow, "20", "50")
    r = await client.post("/alerts", data=rise(vow) | typed, headers=HX)
    assert r.status_code == 422, words(r.text)
    assert "<html" not in r.text
    found = re.search(r'<p class="error" id="[^"]+-error">([^<]*)</p>', r.text)
    assert found is not None and sentence in unescape(found[1])
    assert 'aria-invalid="true"' in r.text
    assert alerts(db) == []


async def test_what_was_typed_is_still_there_to_correct(
    client: AsyncClient, vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow, "abc", note="Sell half", cooldown="45"))
    assert r.status_code == 422 and "<html" in r.text
    assert 'value="abc"' in field(r.text, "price")
    assert 'value="Sell half"' in field(r.text, "note")
    assert 'value="45"' in field(r.text, "cooldown")


async def test_what_cannot_be_held_has_no_cost_to_follow(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    index = add_stock("^MADE", kind="index")
    r = await client.get(f"/alerts/form?instrument_id={index.id}&where=stock", headers=HX)
    assert r.status_code == 200 and "Follow my cost" not in words(r.text)
    r = await client.post(
        "/alerts", data=rise(index, "60", follow="1", follow_pct="20"), headers=HX
    )
    assert r.status_code == 422 and alerts(db) == []
    found = re.search(r'<p class="error" id="[^"]+-follow-error">([^<]*)</p>', r.text)
    assert found is not None
    assert unescape(found[1]) == "Nothing is held of ^MADE, so there is no cost to follow."


async def test_a_days_move_and_a_followed_cost_saved_on_a_stocks_page_are_in_the_answer(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("VOWX.DE", D("55"), "EUR")
    bought(db, account(db), vow, "20", "50")
    r = await client.post(
        "/alerts",
        data={"instrument_id": str(vow.id), "where": "stock", "direction": "moves", "percent": "5"},
        headers=HX,
    )
    assert r.status_code == 200 and '<section id="stock-alerts"' in r.text
    assert "Moves 5% in a day" in words(r.text)
    assert "There are no alerts on this." not in words(r.text)
    r = await client.post("/alerts", data=rise(vow, "", follow="1", follow_pct="20"), headers=HX)
    assert r.status_code == 200
    # Each row is a whole sentence of its own (pre-flight ruling 119).
    assert "Sell when it rises to €60.00, 20% above your cost" in words(r.text)
    assert "Moves 5% in a day" in words(r.text)
    # And on the page itself, loaded again.
    page = words((await client.get(f"/stocks/{vow.id}")).text)
    assert "Moves 5% in a day" in page
    assert "Sell when it rises to €60.00, 20% above your cost" in page


async def test_a_followed_cost_that_waits_for_one_says_so_and_is_not_marked_wrong(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    account(db)
    alert_id = stored(
        db, vow, kind="pct_cost", threshold=D("60"), follow_pct=D("20"), target_known=False
    )
    r = await client.get(f"/alerts/form?alert_id={alert_id}&where=alerts", headers=HX)
    assert r.status_code == 200
    assert (
        '<p class="hint">Nothing is held of VOWX.DE, so there is no cost to follow.</p>'
        in unescape(r.text)
    )
    assert 'class="error"' not in r.text and "aria-invalid" not in r.text


@pytest.mark.parametrize("number", ["9" * 10, "9" * 25, "abc"])
async def test_an_id_longer_than_any_is_no_alert(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument, number: str
) -> None:
    stored(db, vow)
    edit = {"direction": "rises_to", "price": "80"}
    assert (await client.post(f"/alerts/{number}", data=edit)).status_code == 404
    assert (await client.post(f"/alerts/{number}/pause")).status_code == 404
    assert (await client.delete(f"/alerts/{number}")).status_code == 404
    assert [(a.threshold, a.status) for a in alerts(db)] == [(D("76"), "active")]


async def test_a_stock_that_is_gone_and_an_alert_that_is_gone_are_422_with_a_sentence(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow) | {"instrument_id": "999"}, headers=HX)
    assert r.status_code == 422 and "That stock is no longer there." in words(r.text)
    # What Plan 1 sent, a symbol and no stock, names no stock either.
    r = await client.post(
        "/alerts", data={"symbol": "VOWX.DE", "direction": "rises_to", "price": "76"}
    )
    assert r.status_code == 422 and "That stock is no longer there." in words(r.text)
    r = await client.post("/alerts/999", data={"direction": "rises_to", "price": "76"}, headers=HX)
    assert r.status_code == 422 and "That alert is no longer there." in words(r.text)
    assert alerts(db) == []


async def test_a_request_from_another_site_stores_nothing(
    client: AsyncClient, db: sessionmaker[Session], vow: Instrument
) -> None:
    r = await client.post("/alerts", data=rise(vow), headers={"Origin": "http://elsewhere.test"})
    assert r.status_code == 403 and alerts(db) == []
