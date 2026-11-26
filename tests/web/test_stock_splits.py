"""The split history on a stock's page, and what correcting, ignoring and restoring a
split does to a holding and to an alert's target.

Every symbol, name, price and split is made up. The clock stands at a Monday afternoon.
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

from stocker.datalayer import DataLayer
from stocker.db.models import Alert, CorporateAction, Instrument, Transaction
from stocker.providers.fake import FakeProvider
from stocker.services import alerts, portfolios, user_settings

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


def part(html: str, name: str) -> str:
    """The section of a page with that id, tags and all."""
    start = html.index(f'<section id="{name}"')
    return html[start : html.index("</section>", start)]


@pytest.fixture
def share(db: sessionmaker[Session], add_stock: AddStock, fake_provider: FakeProvider) -> int:
    with db.begin() as session:
        user_settings.set_display_currency(session, "EUR")
    fake_provider.set_quote("ZZZS", D("50"), "EUR")
    stock: Instrument = add_stock("ZZZS", "Made-up Split Co", mic="XETR")
    return stock.id


def bought(
    db: sessionmaker[Session],
    instrument_id: int,
    quantity: str = "10",
    on: date = date(2025, 1, 10),
    broker: str = "Broker A",
) -> int:
    with db.begin() as session:
        portfolio = portfolios.find_portfolio(session, broker) or portfolios.create_portfolio(
            session, broker, now=NOW
        )
        session.add(
            Transaction(
                user_id=1,
                portfolio_id=portfolio.id,
                instrument_id=instrument_id,
                side="buy",
                trade_date=on,
                quantity=D(quantity),
                price=D("100"),
                fee_currency="EUR",
                paid_currency="EUR",
                created_at=NOW,
            )
        )
        return portfolio.id


def split(
    db: sessionmaker[Session],
    instrument_id: int,
    on: date,
    new: int,
    old: int = 1,
    *,
    source: str = "fake",
    status: str = "applied",
) -> None:
    with db.begin() as session:
        session.add(
            CorporateAction(
                instrument_id=instrument_id,
                type="split",
                ex_date=on,
                ratio_from=old,
                ratio_to=new,
                source=source,
                status=status,
                detected_at=NOW,
            )
        )


def alert_at(db: sessionmaker[Session], instrument_id: int, typed: str, now: str) -> None:
    """An alert typed on 1 May 2025 at ``typed``, whose target in use is ``now``."""
    with db.begin() as session:
        session.add(
            Alert(
                user_id=1,
                instrument_id=instrument_id,
                direction="rises_to",
                threshold=D(now),
                original_threshold=D(typed),
                status="active",
                created_at=datetime(2025, 5, 1, 12, 0, tzinfo=UTC),
            )
        )


def target(db: sessionmaker[Session]) -> D:
    with db() as session:
        return session.scalars(select(Alert)).one().threshold


def stored(db: sessionmaker[Session]) -> list[tuple[date, int | None, int | None, str, str]]:
    with db() as session:
        rows = session.scalars(select(CorporateAction).order_by(CorporateAction.ex_date))
        return [(r.ex_date, r.ratio_to, r.ratio_from, r.source, r.status) for r in rows]


async def held(data: DataLayer, instrument_id: int) -> D:
    summary = await data.holdings.summary("EUR", instrument_id=instrument_id)
    return sum((holding.quantity for holding in summary.holdings), D(0))


# --- the list ------------------------------------------------------------------------------


async def test_every_stored_split_is_listed_with_its_status(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    split(db, share, date(2023, 3, 1), 2)
    split(db, share, date(2024, 3, 1), 5, source="manual", status="manual")
    split(db, share, date(2025, 3, 3), 3, status="manual")
    split(db, share, date(2026, 3, 2), 1, 10, status="ignored")
    split(db, share, date(2022, 3, 1), 4, source="manual", status="ignored")
    page = (await client.get(f"/stocks/{share}")).text
    assert page.index("Your trades") < page.index("Split history")
    assert f'href="/trades/new?instrument={share}"' in part(page, "trades")
    section = part(page, "splits")
    text = words(section)
    # The newest first, each with what it is and how it stands.
    rows = [
        "2 Mar 2026 1 for 10 Ignored (from Fake)",
        "3 Mar 2025 3 for 1 Changed by you (from Fake)",
        "1 Mar 2024 5 for 1 Entered by you",
        "1 Mar 2023 2 for 1 Applied, from Fake",
        "1 Mar 2022 4 for 1 Ignored (entered by you)",
    ]
    places = [text.index(row) for row in rows]
    assert places == sorted(places)
    # One that applies can be corrected or ignored; an ignored one can be restored.
    for day in ("2023-03-01", "2024-03-01", "2025-03-03"):
        assert f'action="/stocks/{share}/splits/{day}/correct"' in section
        assert f'action="/stocks/{share}/splits/{day}/ignore"' in section
        assert f'action="/stocks/{share}/splits/{day}/restore"' not in section
    for day in ("2026-03-02", "2022-03-01"):
        assert f'action="/stocks/{share}/splits/{day}/restore"' in section
        assert f'action="/stocks/{share}/splits/{day}/ignore"' not in section
    assert f'action="/stocks/{share}/splits"' in section and "Add a split" in text
    # Each form asks for the section alone when scripts are on.
    assert 'hx-target="#splits"' in section and 'hx-swap="outerHTML"' in section


async def test_a_stock_with_no_split_says_so(client: AsyncClient, share: int) -> None:
    text = words(part((await client.get(f"/stocks/{share}")).text, "splits"))
    assert "No split of this is stored." in text and "Add a split" in text


async def test_a_split_that_has_not_begun_is_not_said_to_be_applied(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    split(db, share, date(2026, 7, 1), 2)
    text = words(part((await client.get(f"/stocks/{share}")).text, "splits"))
    assert "1 Jul 2026 2 for 1 Not applied yet: its day has not come (from Fake)" in text
    assert "Applied, from Fake" not in text


async def test_a_coin_has_no_split_or_dividend_section(
    client: AsyncClient, add_stock: AddStock, fake_provider: FakeProvider
) -> None:
    fake_provider.set_quote("ZZZC-USD", D("100"), "USD")
    coin = add_stock("ZZZC-USD", "Made-up Coin", currency="USD", kind="crypto")
    page = await client.get(f"/stocks/{coin.id}")
    assert page.status_code == 200
    assert "Your trades" in page.text
    assert "Split history" not in page.text and 'id="splits"' not in page.text
    assert "Dividends received" not in page.text and 'id="dividends"' not in page.text
    # And none can be made for it.
    add = {"ex_date": "2025-06-02", "new": "2", "old": "1"}
    assert (await client.post(f"/stocks/{coin.id}/splits", data=add)).status_code == 404
    assert (await client.post(f"/stocks/{coin.id}/splits/2025-06-02/ignore")).status_code == 404
    assert (await client.post(f"/stocks/{coin.id}/dividends", data={})).status_code == 404
    assert (await client.post("/stocks/999/splits", data=add)).status_code == 404


# --- ignore, restore, correct --------------------------------------------------------------


async def test_ignoring_a_split_changes_the_holding_and_the_alert_and_says_so(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    # 10 bought before a 2-for-1, and an alert at 100 typed before it.
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    alert_at(db, share, typed="100", now="50")
    assert await held(data, share) == D("20")

    r = await client.post(f"/stocks/{share}/splits/2025-06-02/ignore", headers=HX)
    assert r.status_code == 200
    assert "1 alert target was moved." in r.text and "You now hold 10." in r.text
    assert target(db) == D("100")
    assert await held(data, share) == D("10")
    # The section alone, read back after the write, and nothing round it.
    assert r.text.lstrip().startswith('<section id="splits"') and "<html" not in r.text
    assert "2 Jun 2025 2 for 1 Ignored (from Fake)" in words(part(r.text, "splits"))
    # What else on the page counted shares comes with it, each to its own place.
    for name in ("position", "trades", "dividends"):
        assert f'<section id="{name}"' in r.text
        assert 'hx-swap-oob="true"' in part(r.text, name)[: part(r.text, name).index(">")]
    assert "hx-swap-oob" not in part(r.text, "splits")[: part(r.text, "splits").index(">")]
    assert "10 shares, €500.00" in words(part(r.text, "position"))
    assert "after splits" not in words(part(r.text, "trades"))
    assert f'href="/trades/new?instrument={share}"' in part(r.text, "trades")


async def test_a_split_action_brings_the_dividend_estimates_of_every_portfolio_into_line(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    share: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    asked: list[tuple[int, int | None]] = []
    real = data.dividends.refresh

    async def recording(ref: Any, portfolio_id: int | None = None) -> Any:
        asked.append((ref.instrument_id, portfolio_id))
        return await real(ref, portfolio_id)

    monkeypatch.setattr(data.dividends, "refresh", recording)
    assert (await client.post(f"/stocks/{share}/splits/2025-06-02/ignore")).status_code == 303
    assert asked == [(share, None)]
    # A refusal changed nothing, so nothing follows it.
    assert (await client.post(f"/stocks/{share}/splits/2025-06-02/ignore")).status_code == 422
    assert asked == [(share, None)]


async def test_restoring_beside_a_twin_asks_first_and_changes_nothing(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    split(db, share, date(2026, 3, 2), 2)
    split(db, share, date(2026, 3, 3), 2, status="ignored")
    r = await client.post(f"/stocks/{share}/splits/2026-03-03/restore", headers=HX)
    assert r.status_code == 422 and "They are two splits, apply both" in r.text
    assert await held(data, share) == D("20")
    text = words(r.text)
    assert "A 2-for-1 split of ZZZS already applies on 2 Mar 2026, within 7 days" in text
    # The sentence is the page's own: no command is named on a page.
    assert "--two-splits" not in r.text and "stocker split" not in r.text
    # Only the section, and the button sends the same request again, saying so.
    assert r.text.lstrip().startswith('<section id="splits"')
    assert 'id="position"' not in r.text
    asking = r.text[r.text.index('name="two_splits"') - 400 :]
    assert f'action="/stocks/{share}/splits/2026-03-03/restore"' in asking
    assert 'name="two_splits" value="1"' in r.text

    r = await client.post(
        f"/stocks/{share}/splits/2026-03-03/restore", data={"two_splits": "1"}, headers=HX
    )
    assert r.status_code == 200 and await held(data, share) == D("40")
    assert "You now hold 40." in r.text
    assert "They are two splits, apply both" not in r.text


async def test_correcting_a_ratio_rescales(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 3)
    alert_at(db, share, typed="300", now="100")
    r = await client.post(
        f"/stocks/{share}/splits/2025-06-02/correct", data={"new": "4", "old": "1"}, headers=HX
    )
    assert r.status_code == 200
    assert target(db) == D("75") and await held(data, share) == D("40")
    assert "1 alert target was moved." in r.text and "You now hold 40." in r.text
    assert "2 Jun 2025 4 for 1 Changed by you (from Fake)" in words(part(r.text, "splits"))
    assert stored(db) == [(date(2025, 6, 2), 4, 1, "fake", "manual")]


async def test_correcting_into_a_twin_asks_first_and_keeps_what_was_typed(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    split(db, share, date(2026, 3, 2), 2)
    split(db, share, date(2026, 3, 4), 3)
    typed = {"new": "2", "old": "1"}
    r = await client.post(f"/stocks/{share}/splits/2026-03-04/correct", data=typed, headers=HX)
    assert r.status_code == 422 and "They are two splits, apply both" in r.text
    assert await held(data, share) == D("60")
    asking = r.text[r.text.index("They are two splits") - 600 : r.text.index("They are two splits")]
    assert f'action="/stocks/{share}/splits/2026-03-04/correct"' in asking
    assert 'name="new" value="2"' in asking and 'name="old" value="1"' in asking
    assert 'name="two_splits" value="1"' in asking
    r = await client.post(
        f"/stocks/{share}/splits/2026-03-04/correct", data={**typed, "two_splits": "1"}, headers=HX
    )
    assert r.status_code == 200 and await held(data, share) == D("40")


async def test_a_ratio_that_is_no_ratio_is_refused_with_a_sentence(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    split(db, share, date(2025, 6, 2), 3)
    before = stored(db)
    url = f"/stocks/{share}/splits/2025-06-02/correct"
    for typed, sentence in (
        (
            {"new": "three", "old": "1"},
            "Write each side of a split as a whole number, like 3 and 1.",
        ),
        ({"new": "", "old": ""}, "Write each side of a split as a whole number, like 3 and 1."),
        ({"new": "1.5", "old": "1"}, "Write each side of a split as a whole number, like 3 and 1."),
        ({"new": "2", "old": "2"}, "2 for 2 is no split: the two numbers have to differ."),
        ({"new": "0", "old": "1"}, "Each side of a split is a whole number from 1 to 10,000"),
    ):
        r = await client.post(url, data=typed, headers=HX)
        assert r.status_code == 422, typed
        assert sentence in words(r.text), typed
        assert 'role="alert"' in r.text
    assert stored(db) == before


async def test_adding_a_split_in_the_future_or_on_a_taken_date_is_refused(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    before = stored(db)
    url = f"/stocks/{share}/splits"

    r = await client.post(url, data={"ex_date": "2026-07-01", "new": "3", "old": "1"}, headers=HX)
    assert r.status_code == 422
    assert "The date of a split cannot be in the future: it has not happened." in words(r.text)
    # What was typed is still in the form, which is open.
    assert 'value="2026-07-01"' in r.text and "<details open" in r.text

    r = await client.post(url, data={"ex_date": "2025-06-02", "new": "3", "old": "1"}, headers=HX)
    assert r.status_code == 422
    assert "A split of ZZZS is already stored on 2 Jun 2025." in words(r.text)
    assert "stocker split" not in r.text

    # Its twin, a day later: the sentence alone, and no way to say they are two.
    r = await client.post(url, data={"ex_date": "2025-06-03", "new": "2", "old": "1"}, headers=HX)
    assert r.status_code == 422
    assert "A 2-for-1 split of ZZZS is already stored on 2 Jun 2025, within 7 days" in words(r.text)
    assert "apply both" not in r.text and "stocker split" not in r.text

    r = await client.post(url, data={"ex_date": "nonsense", "new": "2", "old": "1"}, headers=HX)
    assert r.status_code == 422
    assert "Enter a date as year-month-day, like 2026-06-10." in words(r.text)
    assert stored(db) == before and await held(data, share) == D("20")


async def test_a_split_added_by_hand_is_stored_and_shown_as_entered(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    r = await client.post(
        f"/stocks/{share}/splits",
        data={"ex_date": "2025-06-02", "new": "3", "old": "1"},
        headers=HX,
    )
    assert r.status_code == 200
    assert stored(db) == [(date(2025, 6, 2), 3, 1, "manual", "manual")]
    assert "2 Jun 2025 3 for 1 Entered by you" in words(part(r.text, "splits"))
    assert "You now hold 30." in r.text and "alert target" not in r.text
    assert "<details open" not in part(r.text, "splits")
    assert "now 30 at €33.3333, after splits" in words(part(r.text, "trades"))


async def test_a_split_action_on_a_split_that_is_gone_says_so(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    split(db, share, date(2025, 6, 2), 2)
    for action in ("ignore", "restore", "correct"):
        r = await client.post(
            f"/stocks/{share}/splits/2020-01-01/{action}",
            data={"new": "3", "old": "1"},
            headers=HX,
        )
        assert r.status_code == 422, action
        assert "No split of ZZZS is stored on 1 Jan 2020." in words(r.text)
        # The command line's way out is not a page's.
        assert "stocker split" not in r.text
    # One that is there, asked for what it already is.
    r = await client.post(f"/stocks/{share}/splits/2025-06-02/restore", headers=HX)
    assert r.status_code == 422
    assert "is not ignored, so there is nothing to restore." in words(r.text)
    assert stored(db) == [(date(2025, 6, 2), 2, 1, "fake", "applied")]


async def test_without_scripts_an_action_goes_back_to_the_page_and_a_refusal_is_the_page(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    r = await client.post(f"/stocks/{share}/splits/2025-06-02/ignore")
    assert r.status_code == 303 and r.headers["location"] == f"/stocks/{share}#splits"
    r = await client.post(f"/stocks/{share}/splits/2025-06-02/ignore")
    assert r.status_code == 422
    assert "<html" in r.text and "Your position" in r.text
    assert "The split of ZZZS on 2 Jun 2025 is already ignored." in words(part(r.text, "splits"))


async def test_the_split_actions_of_a_page_keep_the_portfolio_it_shows(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    bought(db, share)
    other = bought(db, share, "5", broker="Broker B")
    split(db, share, date(2025, 6, 2), 2)
    page = (await client.get(f"/stocks/{share}?portfolio={other}")).text
    assert f'name="portfolio" value="{other}"' in part(page, "splits")
    r = await client.post(
        f"/stocks/{share}/splits/2025-06-02/ignore", data={"portfolio": str(other)}, headers=HX
    )
    # All that is held is said, and the position is the one the page showed.
    assert "You now hold 15." in r.text
    assert "5 shares, €250.00" in words(part(r.text, "position"))
    r = await client.post(
        f"/stocks/{share}/splits/2025-06-02/restore", data={"portfolio": str(other)}
    )
    assert r.headers["location"] == f"/stocks/{share}?portfolio={other}#splits"


# --- what the review of the first round found ----------------------------------------------


async def test_a_split_action_sends_the_alerts_with_their_new_targets(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    alert_at(db, share, typed="100", now="50")
    page = (await client.get(f"/stocks/{share}")).text
    assert "when it rises to €50.00" in words(part(page, "stock-alerts"))

    r = await client.post(f"/stocks/{share}/splits/2025-06-02/ignore", headers=HX)
    assert r.status_code == 200 and "1 alert target was moved." in r.text
    alerts = part(r.text, "stock-alerts")
    assert 'hx-swap-oob="true"' in alerts[: alerts.index(">")]
    # The target as it now is, measured from the price the page showed, for what is held.
    assert "Sell when it rises to €100.00 €50.00 away (100%) Active" in words(alerts)
    assert "€50.00 Active" not in words(alerts).replace("€50.00 away", "")
    # The chart is not sent again: it is told that its lines have moved, and asks.
    assert r.headers["HX-Trigger"] == "alerts-changed"
    assert "once the page is loaded again" not in words(r.text)
    # On the page itself the alerts are in their place, and not sent anywhere.
    assert "hx-swap-oob" not in page


async def test_only_a_one_says_they_are_two_splits(
    client: AsyncClient, db: sessionmaker[Session], data: DataLayer, share: int
) -> None:
    bought(db, share)
    split(db, share, date(2026, 3, 2), 2)
    split(db, share, date(2026, 3, 3), 2, status="ignored")
    split(db, share, date(2026, 3, 5), 3)
    before = stored(db)
    for said in ("0", "false", "no", ""):
        r = await client.post(
            f"/stocks/{share}/splits/2026-03-03/restore", data={"two_splits": said}, headers=HX
        )
        assert r.status_code == 422 and "They are two splits, apply both" in r.text, said
        r = await client.post(
            f"/stocks/{share}/splits/2026-03-05/correct",
            data={"new": "2", "old": "1", "two_splits": said},
            headers=HX,
        )
        assert r.status_code == 422 and "They are two splits, apply both" in r.text, said
    assert stored(db) == before and await held(data, share) == D("60")


async def test_a_split_of_one_stock_cannot_be_changed_through_anothers_address(
    client: AsyncClient,
    db: sessionmaker[Session],
    data: DataLayer,
    share: int,
    add_stock: AddStock,
) -> None:
    bought(db, share)
    split(db, share, date(2025, 6, 2), 2)
    split(db, share, date(2025, 7, 1), 3, status="ignored")
    alert_at(db, share, typed="100", now="50")
    other: Instrument = add_stock("ZZZB", "Made-up Other Co", mic="XETR")
    before = stored(db)
    for day, action in (
        ("2025-06-02", "correct"),
        ("2025-06-02", "ignore"),
        ("2025-07-01", "restore"),
    ):
        for headers in (HX, {}):
            r = await client.post(
                f"/stocks/{other.id}/splits/{day}/{action}",
                data={"new": "5", "old": "1", "two_splits": "1"},
                headers=headers,
            )
            assert r.status_code == 422, (day, action)
            assert "No split of ZZZB is stored on" in words(r.text)
    assert stored(db) == before
    assert target(db) == D("50") and await held(data, share) == D("20")


async def test_the_portfolio_switch_brings_the_split_forms_the_portfolio_along(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    bought(db, share)
    other = bought(db, share, "5", broker="Broker B")
    split(db, share, date(2025, 6, 2), 2)
    switched = (await client.get(f"/stocks/{share}/position?portfolio={other}", headers=HX)).text
    assert switched.lstrip().startswith('<section id="position"')
    splits = part(switched, "splits")
    assert 'hx-swap-oob="true"' in splits[: splits.index(">")]
    hidden = f'name="portfolio" value="{other}"'
    # Every form of the section: correct, ignore and add.
    assert splits.count(hidden) == 3 and 'name="portfolio" value=""' not in splits
    assert "2 Jun 2025 2 for 1 Applied, from Fake" in words(splits)
    back = (await client.get(f"/stocks/{share}/position", headers=HX)).text
    assert part(back, "splits").count('name="portfolio" value=""') == 3


async def test_a_split_typed_on_the_page_moves_a_target_that_follows_the_cost(
    client: AsyncClient, db: sessionmaker[Session], share: int
) -> None:
    bought(db, share)
    with db.begin() as session:
        alert = alerts.create_alert(
            session,
            alerts.NewAlert(
                instrument_id=share,
                kind="pct_cost",
                direction="rises_to",
                threshold=D("120"),
                follow_pct=D("20"),
            ),
            datetime(2025, 5, 1, 12, 0, tzinfo=UTC),
        ).id
    add = {"ex_date": "2025-06-02", "new": "2", "old": "1"}
    r = await client.post(f"/stocks/{share}/splits", data=add, headers=HX)
    assert r.status_code == 200
    with db() as session:
        now = session.get_one(Alert, alert)
        # 10 at 100 are 20 shares: 1000 / 20 = 50; x 1.20. Not 120 / 2 by the split's
        # own rule, which is for a typed target and happens to agree here.
        assert (now.threshold, now.original_threshold) == (D("60"), D("60"))
        assert now.split_adjusted_through is None
