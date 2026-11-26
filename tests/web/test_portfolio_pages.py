"""Portfolios, kept from the Holdings page: added, renamed, their way of working out
cost changed, and deleted.

Every symbol, name and price is made up.
"""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal as D
from html import unescape

import money_data
import pytest
from golden_dashboard import GoldenIds, store_golden_dashboard
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, DividendEntry, Instrument, Portfolio, Transaction
from stocker.providers.fake import FakeProvider
from stocker.services import alerts, user_settings
from stocker.services.dividends import add_manual

HX = {"HX-Request": "true"}
# What a change that was made is answered with: the page, read again, in its own place.
WHOLE_PAGE = "#holdings-page"

AddStock = Callable[..., Instrument]


def golden(db: sessionmaker[Session], fake: FakeProvider) -> GoldenIds:
    with db.begin() as session:
        user_settings.set_display_currency(session, "GBP")
        return store_golden_dashboard(session, fake, provider="fake")


def text_of(html: str) -> str:
    """What a page says, with its tags taken out and its spaces brought together."""
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html)))


def portfolios(db: sessionmaker[Session]) -> list[tuple[str, str, str]]:
    with db() as session:
        return [
            (row.name, row.cost_method, row.note)
            for row in session.scalars(select(Portfolio).order_by(Portfolio.id))
        ]


def trades(db: sessionmaker[Session]) -> list[int]:
    with db() as session:
        return list(session.scalars(select(Transaction.id).order_by(Transaction.id)))


def dividends(db: sessionmaker[Session]) -> list[int]:
    with db() as session:
        return list(session.scalars(select(DividendEntry.id).order_by(DividendEntry.id)))


def account(db: sessionmaker[Session], name: str = "Broker A") -> int:
    with db.begin() as session:
        return money_data.portfolio(session, name).id


def row_of(html: str, portfolio_id: int) -> str:
    """The part of a page that is one portfolio's own line."""
    opening = f'<li class="row portfolio-row" id="portfolio-{portfolio_id}">'
    assert opening in html
    return html.split(opening, 1)[1].split("</li>", 1)[0]


# --- adding --------------------------------------------------------------------------------


async def test_the_page_offers_to_add_a_portfolio_before_there_is_one(client: AsyncClient) -> None:
    r = await client.get("/holdings")
    assert r.status_code == 200 and "Add a portfolio to begin." in r.text
    assert 'hx-post="/portfolios"' in r.text and 'action="/portfolios"' in r.text
    said = text_of(r.text)
    assert "Add a portfolio" in said and "How cost is worked out" in said
    assert "First in, first out" in said and "Average cost" in said
    # First in, first out unless another is chosen.
    assert re.search(r'name="cost_method" value="fifo" checked', r.text)
    assert not re.search(r'name="cost_method" value="average" checked', r.text)


async def test_adding_a_portfolio_sticks_and_two_cannot_share_a_name(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    typed = {"name": "  Broker A ", "cost_method": "average", "note": "The one at the bank"}
    r = await client.post("/portfolios", data=typed, headers=HX)
    assert r.status_code == 200
    assert portfolios(db) == [("Broker A", "average", "The one at the bank")]
    # The page, read again: the new one can be chosen, and is listed as it was stored.
    assert r.headers["HX-Retarget"] == WHOLE_PAGE and r.headers["HX-Reswap"] == "outerHTML"
    assert r.headers["HX-Push-Url"] == "/holdings"
    assert '<a href="/holdings?portfolio=1">Broker A</a>' in r.text
    said = text_of(row_of(r.text, 1))
    assert "Broker A" in said and "Average cost" in said and "The one at the bank" in said
    assert "There are no trades yet." in r.text and "<html" not in r.text

    # The same name in other capitals: refused beside the field, and what was typed is kept.
    again = {"name": "broker a", "cost_method": "fifo", "note": "Another"}
    r = await client.post("/portfolios", data=again, headers=HX)
    assert r.status_code == 422
    assert "There is already a portfolio called Broker A." in r.text
    assert 'value="broker a"' in r.text and 'value="Another"' in r.text
    assert 'aria-invalid="true"' in r.text and "HX-Retarget" not in r.headers
    assert r.text.lstrip().startswith('<details id="portfolio-add" open>')
    assert len(portfolios(db)) == 1

    r = await client.post("/portfolios", data={"name": "   "}, headers=HX)
    assert r.status_code == 422 and "A portfolio needs a name." in r.text
    assert len(portfolios(db)) == 1


async def test_a_portfolio_is_added_first_in_first_out_unless_told(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post("/portfolios", data={"name": "Broker B"}, headers=HX)
    assert r.status_code == 200 and portfolios(db) == [("Broker B", "fifo", "")]

    r = await client.post("/portfolios", data={"name": "C", "cost_method": "lifo"}, headers=HX)
    assert r.status_code == 422 and "lifo is not a way of working out cost" in r.text
    assert len(portfolios(db)) == 1

    long = {"name": "Broker D", "note": "x" * 201}
    r = await client.post("/portfolios", data=long, headers=HX)
    assert r.status_code == 422 and "Keep the note to 200 characters or fewer." in r.text
    assert len(portfolios(db)) == 1


async def test_without_scripts_a_form_is_answered_with_the_page(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    r = await client.post("/portfolios", data={"name": "Broker A", "by": "currency"})
    assert r.status_code == 303 and r.headers["location"] == "/holdings?by=currency"
    assert portfolios(db) == [("Broker A", "fifo", "")]

    r = await client.post("/portfolios", data={"name": "Broker A", "portfolio": "1"})
    assert r.status_code == 422 and "<html" in r.text
    assert "There is already a portfolio called Broker A." in r.text
    assert '<a href="/holdings?portfolio=1" class="on" aria-current="true">Broker A</a>' in r.text
    assert '<details id="portfolio-add" open>' in r.text

    r = await client.post("/portfolios/1", data={"name": "Pension", "portfolio": "1"})
    assert r.status_code == 303 and r.headers["location"] == "/holdings?portfolio=1"
    r = await client.post("/portfolios/1/method", data={"cost_method": "average"})
    assert r.status_code == 200 and "<html" in r.text
    assert "changes the gains already shown for shares you sold in Pension" in r.text
    assert portfolios(db) == [("Pension", "fifo", "")]
    r = await client.post("/portfolios/1/method", data={"cost_method": "average", "confirmed": "1"})
    assert r.status_code == 303 and portfolios(db) == [("Pension", "average", "")]


# --- renaming ------------------------------------------------------------------------------


async def test_renaming_and_a_note_stick(client: AsyncClient, db: sessionmaker[Session]) -> None:
    p, other = account(db), account(db, "Broker B")
    shown = {"portfolio": str(p), "by": "currency"}
    typed = {"name": "Pension", "note": "Opened in 2019", **shown}
    r = await client.post(f"/portfolios/{p}", data=typed, headers=HX)
    assert r.status_code == 200
    assert portfolios(db) == [("Pension", "fifo", "Opened in 2019"), ("Broker B", "fifo", "")]
    # The page that was shown, read again: the same portfolio, under its new name.
    assert r.headers["HX-Retarget"] == WHOLE_PAGE
    assert r.headers["HX-Push-Url"] == f"/holdings?portfolio={p}&by=currency"
    link = f'<a href="/holdings?portfolio={p}&amp;by=currency" class="on" aria-current="true">'
    assert link + "Pension</a>" in r.text and "Broker A" not in r.text
    assert "Opened in 2019" in text_of(row_of(r.text, p))
    assert "Pension" in (await client.get("/holdings")).text

    # A name another portfolio has: refused in the line itself, with what was typed.
    taken = {"name": "broker b", "note": "Changed", **shown}
    r = await client.post(f"/portfolios/{p}", data=taken, headers=HX)
    assert r.status_code == 422 and "HX-Retarget" not in r.headers
    assert r.text.lstrip().startswith(f'<li class="row portfolio-row" id="portfolio-{p}">')
    assert "There is already a portfolio called Broker B." in r.text
    assert 'value="broker b"' in r.text and 'value="Changed"' in r.text
    assert portfolios(db)[0] == ("Pension", "fifo", "Opened in 2019")
    assert other == 2

    # Its own name in other capitals is its own to take, and a note can be taken away.
    r = await client.post(f"/portfolios/{p}", data={"name": "PENSION", "note": ""}, headers=HX)
    assert r.status_code == 200 and portfolios(db)[0] == ("PENSION", "fifo", "")


async def test_renaming_a_portfolio_that_was_deleted_says_so(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    p, other = account(db), account(db, "Broker B")
    assert (await client.delete(f"/portfolios/{p}", headers=HX)).status_code == 200

    r = await client.post(f"/portfolios/{p}", data={"name": "Pension"}, headers=HX)
    assert r.status_code == 422 and "That portfolio is no longer there." in r.text
    r = await client.post(
        f"/portfolios/{p}/method", data={"cost_method": "average", "confirmed": "1"}, headers=HX
    )
    assert r.status_code == 422 and "That portfolio is no longer there." in r.text
    assert portfolios(db) == [("Broker B", "fifo", "")]

    # Without scripts the page is shown, and no longer on the portfolio that is gone.
    r = await client.post(f"/portfolios/{p}", data={"name": "Pension", "portfolio": str(p)})
    assert r.status_code == 422 and "That portfolio is no longer there." in r.text
    assert 'aria-current="true">All portfolios</a>' in r.text
    assert f'<a href="/holdings?portfolio={other}">Broker B</a>' in r.text


# --- how cost is worked out ----------------------------------------------------------------


def method(db: sessionmaker[Session]) -> str:
    ((_name, cost_method, _note),) = portfolios(db)
    return cost_method


async def test_changing_the_method_asks_first_and_changes_nothing_until_confirmed(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    p = account(db)
    r = await client.post(f"/portfolios/{p}/method", data={"cost_method": "average"}, headers=HX)
    assert r.status_code == 200
    assert "changes the gains already shown for shares you sold" in r.text and method(db) == "fifo"
    # Asked in place, in so many words, with the one button that does it.
    assert "HX-Retarget" not in r.headers
    assert r.text.lstrip().startswith(f'<li class="row portfolio-row" id="portfolio-{p}">')
    assert (
        "Changing how cost is worked out changes the gains already shown for shares you "
        "sold in Broker A, and the cost of what you still hold. No trade is changed, and "
        "changing back gives the old figures again."
    ) in text_of(r.text)
    assert "Change it" in r.text
    assert '<input type="hidden" name="confirmed" value="1">' in r.text
    assert '<input type="hidden" name="cost_method" value="average">' in r.text

    r = await client.post(
        f"/portfolios/{p}/method", data={"cost_method": "average", "confirmed": "1"}, headers=HX
    )
    assert r.status_code == 200 and r.headers["HX-Retarget"] == WHOLE_PAGE
    assert method(db) == "average"
    assert "Average cost" in text_of(row_of(r.text, p))
    assert "changes the gains already shown" not in r.text

    # The method it already has: there is nothing to ask and nothing to change.
    r = await client.post(f"/portfolios/{p}/method", data={"cost_method": "average"}, headers=HX)
    assert r.status_code == 200 and "changes the gains already shown" not in r.text
    assert method(db) == "average"


async def test_the_sold_figure_follows_the_method(
    client: AsyncClient,
    db: sessionmaker[Session],
    fake_provider: FakeProvider,
    add_stock: AddStock,
) -> None:
    # The trades of golden case A5: ten at 10 and ten at 20, then five sold at 30 and
    # ten at 40 with fees of 10.
    share = add_stock("ZZZS", "Made-up Dollar Co", currency="USD")
    fake_provider.set_quote("ZZZS", D("40"), "USD")
    with db.begin() as session:
        user_settings.set_display_currency(session, "USD")
        p = money_data.portfolio(session)
        stock = session.get_one(Instrument, share.id)
        money_data.trade(session, p, stock, "buy", date(2024, 1, 10), 10, 10)
        money_data.trade(session, p, stock, "buy", date(2024, 2, 10), 10, 20)
        money_data.trade(session, p, stock, "sell", date(2024, 3, 10), 5, 30)
        money_data.trade(session, p, stock, "sell", date(2024, 4, 10), 10, 40, fees=D("10"))
        portfolio_id = p.id
    before = trades(db)
    assert "From shares you sold ▲ up US$340.00" in text_of((await client.get("/holdings")).text)

    change = {"cost_method": "average", "confirmed": "1"}
    r = await client.post(f"/portfolios/{portfolio_id}/method", data=change, headers=HX)
    # The answer is the page's figures, read back: the new figure is in it already.
    said = text_of(r.text)
    assert "From shares you sold ▲ up US$315.00" in said and "US$340.00" not in said
    assert "US$315.00" in (await client.get("/holdings")).text
    assert trades(db) == before

    # And back again, the figure is back.
    change["cost_method"] = "fifo"
    r = await client.post(f"/portfolios/{portfolio_id}/method", data=change, headers=HX)
    assert "From shares you sold ▲ up US$340.00" in text_of(r.text)


async def test_a_method_nobody_knows_is_refused(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    p = account(db)
    for typed in ({"cost_method": "lifo"}, {"cost_method": "lifo", "confirmed": "1"}, {}):
        r = await client.post(f"/portfolios/{p}/method", data=typed, headers=HX)
        assert r.status_code == 422 and "is not a way of working out cost" in r.text
        assert "Change it" not in r.text and method(db) == "fifo"


# --- deleting ------------------------------------------------------------------------------


async def test_deleting_a_portfolio_with_trades_is_refused_then_done_when_asked(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    p = ids.a
    with db.begin() as session:
        add_manual(
            session,
            portfolio_id=p,
            instrument_id=ids.zzze,
            ex_date=date(2025, 6, 2),
            currency="GBP",
            per_share=D(1),
            shares_held=D(20),
            received_total=D(20),
            now=datetime(2026, 1, 2, tzinfo=UTC),
        )
    all_trades, all_dividends = trades(db), dividends(db)
    assert len(all_trades) == 3 and len(all_dividends) == 1

    r = await client.delete(f"/portfolios/{p}", headers=HX)
    assert r.status_code == 422 and trades(db) == all_trades and dividends(db) == all_dividends
    # The service's own sentence, with its counts, and the button that deletes it all.
    assert (
        "Broker A is not deleted. Trades in it: 2. Dividend entries in it: 1. They "
        "would be deleted with it."
    ) in text_of(r.text)
    assert "Delete it and everything in it" in r.text
    assert f'hx-delete="/portfolios/{p}?with_trades=1' in r.text
    assert r.text.lstrip().startswith(f'<li class="row portfolio-row" id="portfolio-{p}">')
    assert len(portfolios(db)) == 2

    shown = f"&portfolio={p}&by=currency"
    r = await client.delete(f"/portfolios/{p}?with_trades=1{shown}", headers=HX)
    assert r.status_code == 200
    # The golden dashboard's other portfolio, which works cost out as an average.
    assert portfolios(db) == [("Broker B", "average", "")]
    # The other portfolio's trade is still there, and nothing of this one's is.
    assert len(trades(db)) == 1 and not dividends(db)
    with db() as session:
        assert {row.portfolio_id for row in session.scalars(select(Transaction))} == {ids.b}
    # The page that was on the deleted portfolio is now on all of them.
    assert r.headers["HX-Retarget"] == WHOLE_PAGE
    assert r.headers["HX-Push-Url"] == "/holdings?by=currency"
    assert 'aria-current="true">All portfolios</a>' in r.text
    assert "Broker A" not in r.text and "Made-up Dollar Co" in r.text
    assert "Broker A" not in (await client.get("/holdings")).text


async def test_deleting_a_portfolio_with_only_trades_or_only_dividends_is_refused(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    r = await client.delete(f"/portfolios/{ids.b}?with_trades=0", headers=HX)
    assert r.status_code == 422 and "Trades in it: 1. Dividend entries in it: 0." in r.text
    assert len(trades(db)) == 3 and len(portfolios(db)) == 2


async def test_an_empty_portfolio_is_deleted_once_the_browser_has_asked(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    empty = account(db, "Empty")
    page = (await client.get(f"/holdings?portfolio={ids.a}")).text
    line = row_of(page, empty)
    # The browser asks before the request is sent at all.
    assert f'hx-delete="/portfolios/{empty}?portfolio={ids.a}&amp;by=market"' in line
    assert 'hx-confirm="Delete Empty?"' in line
    assert "Delete it and everything in it" not in page

    r = await client.delete(f"/portfolios/{empty}?portfolio={ids.a}&by=market", headers=HX)
    assert r.status_code == 200 and len(portfolios(db)) == 2 and len(trades(db)) == 3
    # The portfolio that was shown is still the one shown.
    assert r.headers["HX-Push-Url"] == f"/holdings?portfolio={ids.a}"
    assert 'class="on" aria-current="true">Broker A</a>' in r.text and "Empty" not in r.text


async def test_deleting_twice_is_a_404_and_nothing_returns(
    client: AsyncClient, db: sessionmaker[Session], fake_provider: FakeProvider
) -> None:
    ids = golden(db, fake_provider)
    address = f"/portfolios/{ids.a}?with_trades=1"
    assert (await client.delete(address, headers=HX)).status_code == 200
    left = trades(db)
    r = await client.delete(address, headers=HX)
    assert r.status_code == 404
    assert portfolios(db) == [("Broker B", "average", "")] and trades(db) == left
    assert "Broker A" not in (await client.get("/holdings")).text
    assert (await client.delete("/portfolios/999", headers=HX)).status_code == 404


async def test_what_a_portfolio_is_called_is_escaped(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    typed = {"name": "<b>Mine</b>", "note": '"><script>x</script>'}
    r = await client.post("/portfolios", data=typed, headers=HX)
    assert r.status_code == 200 and "<b>Mine</b>" not in r.text and "<script>x" not in r.text
    assert "&lt;b&gt;Mine&lt;/b&gt;" in r.text
    r = await client.post("/portfolios/1/method", data={"cost_method": "average"}, headers=HX)
    assert "<b>Mine</b>" not in r.text and "sold in &lt;b&gt;Mine&lt;/b&gt;" in r.text


# --- the alerts that follow the cost -------------------------------------------------------


def following(db: sessionmaker[Session], instrument_id: int, portfolio_id: int | None) -> int:
    """An alert for 20% above the cost of what is held, its target not yet worked out."""
    with db.begin() as session:
        return alerts.create_alert(
            session,
            alerts.NewAlert(
                instrument_id=instrument_id,
                kind="pct_cost",
                direction="rises_to",
                threshold=D("1"),
                follow_pct=D("20"),
                portfolio_id=portfolio_id,
            ),
            datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        ).id


def target(db: sessionmaker[Session], alert_id: int) -> D | None:
    with db() as session:
        alert = session.get(Alert, alert_id)
        return None if alert is None else alert.threshold


def buys_and_a_sell(db: sessionmaker[Session], add_stock: AddStock) -> tuple[int, int, int]:
    """Two portfolios and a share. In the first, 10 at 10 and 10 at 20, then 10 sold;
    in the second, 10 at 40."""
    share = add_stock("ZZZF")
    a, b = account(db), account(db, "Broker B")
    with db.begin() as session:
        stock = session.get_one(Instrument, share.id)
        first, second = session.get_one(Portfolio, a), session.get_one(Portfolio, b)
        money_data.trade(session, first, stock, "buy", date(2026, 1, 12), 10, 10)
        money_data.trade(session, first, stock, "buy", date(2026, 2, 12), 10, 20)
        money_data.trade(session, first, stock, "sell", date(2026, 3, 2), 10, 30)
        money_data.trade(session, second, stock, "buy", date(2026, 3, 2), 10, 40)
    return share.id, a, b


async def test_changing_the_method_moves_the_target_of_an_alert_that_follows_the_cost(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    share, a, _b = buys_and_a_sell(db, add_stock)
    alert = following(db, share, a)
    change = {"cost_method": "average", "confirmed": "1"}
    # Asked first: nothing is changed, and the target stays as it was stored.
    r = await client.post(f"/portfolios/{a}/method", data={"cost_method": "average"}, headers=HX)
    assert r.status_code == 200 and target(db, alert) == D("1")
    r = await client.post(f"/portfolios/{a}/method", data=change, headers=HX)
    assert r.status_code == 200
    # Average: (100 + 200) / 20 = 15 each; x 1.20
    assert target(db, alert) == D("18")
    r = await client.post(f"/portfolios/{a}/method", data=change | {"cost_method": "fifo"})
    assert r.status_code == 303
    # First in, first out: the ten left cost 20 each; x 1.20
    assert target(db, alert) == D("24")


async def test_deleting_a_portfolio_deletes_its_alert_and_moves_the_one_for_all(
    client: AsyncClient, db: sessionmaker[Session], add_stock: AddStock
) -> None:
    share, _a, b = buys_and_a_sell(db, add_stock)
    of_b, of_all = following(db, share, b), following(db, share, None)
    r = await client.delete(f"/portfolios/{b}?with_trades=1", headers=HX)
    assert r.status_code == 200
    # Owner decision Q5: the alert on the portfolio went with it.
    assert target(db, of_b) is None
    # What is left is the ten in the first, at 20 each; x 1.20. With the second it
    # would be (200 + 400) / 20 = 30; x 1.20 = 36.
    assert target(db, of_all) == D("24")


async def test_a_portfolio_is_changed_and_deleted_when_the_targets_cannot_follow(
    client: AsyncClient,
    db: sessionmaker[Session],
    add_stock: AddStock,
    data: DataLayer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _share, a, b = buys_and_a_sell(db, add_stock)

    async def failing(instrument_id: int | None = None) -> int:
        raise RuntimeError("a secret that must not be logged")

    monkeypatch.setattr(data.follow_targets, "refresh", failing)
    change = {"cost_method": "average", "confirmed": "1"}
    r = await client.post(f"/portfolios/{a}/method", data=change, headers=HX)
    assert r.status_code == 200
    r = await client.delete(f"/portfolios/{b}?with_trades=1", headers=HX)
    assert r.status_code == 200
    assert [(name, method) for name, method, _note in portfolios(db)] == [("Broker A", "average")]
