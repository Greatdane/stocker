"""The notification log: every row of every channel, what came of each, and deleting them."""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import time_machine
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, Instrument, NotificationLog, Notifier
from stocker.db.session import ensure_local_user
from stocker.secrets import SecretError, seal
from stocker.services import outbox, user_settings
from stocker.web import notifications_view
from stocker.web.notifications_view import Entry

# Wednesday 4 March 2026, ten minutes into New York's session (the golden table).
FIRED = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
HTMX = {"HX-Request": "true"}
LOG = "/notifications/log"
SECRET_ADDRESS = "https://hooks.example.com/in/s3cr3t-t0ken"

AddRow = Callable[..., int]


def _instrument(session: Session, *, currency: str = "USD", scale: int = 1) -> int:
    instrument = Instrument(
        kind="share",
        ticker="ZZZU",
        name="Made-up Inc",
        quote_currency=currency,
        quote_unit_scale=scale,
        created_at=FIRED,
    )
    session.add(instrument)
    session.flush()
    return instrument.id


def _alert(session: Session, instrument_id: int) -> int:
    alert = Alert(
        user_id=1,
        instrument_id=instrument_id,
        direction="rises_to",
        threshold=Decimal("400"),
        original_threshold=Decimal("400"),
        status="fired",
        created_at=FIRED,
        last_fired_at=FIRED,
    )
    session.add(alert)
    session.flush()
    return alert.id


def _log(session: Session, **values: Any) -> int:
    """One row of the log. As it comes: one written into the app, about no stock."""
    row: dict[str, Any] = {
        "sent_at": FIRED,
        "cause": "target_reached",
        "price": Decimal("412"),
        "target": Decimal("400"),
        "channel": "in_app",
        "title": "Made-up Inc reached US$412.00",
        "body": "ZZZU rose to US$412.00, past your US$400.00 target.",
        "delivered": True,
        "attempts": 0,
    }
    row.update(values)
    entry = NotificationLog(**row)
    session.add(entry)
    session.flush()
    return entry.id


@pytest.fixture
def stock(db: sessionmaker[Session]) -> int:
    with db.begin() as session:
        return _instrument(session)


@pytest.fixture
def alert(db: sessionmaker[Session], stock: int) -> int:
    with db.begin() as session:
        return _alert(session, stock)


@pytest.fixture
def add_row(db: sessionmaker[Session]) -> AddRow:
    def add(**values: Any) -> int:
        with db.begin() as session:
            return _log(session, **values)

    return add


def _waiting(channel: str, **values: Any) -> dict[str, Any]:
    """A row for a channel that nothing was sent to yet."""
    return {
        "channel": channel,
        "delivered": False,
        "attempts": 0,
        "next_attempt_at": FIRED,
        **values,
    }


def _rows(page: str) -> list[str]:
    """Each row of the log's table, as it is written."""
    return re.findall(r'<tr id="log-row-\d+">.*?</tr>', page, flags=re.DOTALL)


def _count(db: sessionmaker[Session], model: type) -> int:
    with db() as session:
        return session.scalar(select(func.count()).select_from(model)) or 0


async def test_each_place_a_firing_went_has_its_row(
    client: AsyncClient, add_row: AddRow, stock: int, alert: int
) -> None:
    about = {"instrument_id": stock, "alert_id": alert}
    add_row(**about)
    add_row(**about, channel="Phone", attempts=1)
    add_row(**about, **_waiting("Hook", payload={"event": "alert", "link": "/stocks/1"}))

    r = await client.get(LOG)
    assert r.status_code == 200
    page = r.text
    assert "<h1>Notification log</h1>" in page
    assert "Deleting an entry here never deletes an alert." in page
    for column in ("Time", "What happened", "Price at the time", "Sent to", "What came of it"):
        assert f'<th scope="col">{column}</th>' in page

    rows = _rows(page)
    assert len(rows) == 3
    # One firing, one time: three places it went, the newest row first.
    assert page.count("> 4 Mar 2026, 14:40 UTC</th>") == 3
    hook, phone, in_app = rows
    assert "In the app" in in_app and "Shown" in in_app
    assert "Phone" in phone and "Delivered" in phone
    assert "Hook" in hook and "Waiting to be sent" in hook
    assert 'class="outcome failed"' not in page
    for row in rows:
        assert "Target reached" in row
        assert "US$412.00" in row
        assert f'<a href="/stocks/{stock}">Made-up Inc reached US$412.00</a>' in row
    # What a webhook is sent is nobody's reading.
    assert "event" not in page and "payload" not in page


async def test_a_failure_says_when_it_is_tried_again_and_why(
    client: AsyncClient, app: FastAPI, db: sessionmaker[Session], add_row: AddRow
) -> None:
    with db.begin() as session:
        notifier = Notifier(
            user_id=1,
            kind="webhook",
            name="Hook",
            address_sealed=seal(SECRET_ADDRESS, app.state.settings),
        )
        session.add(notifier)
        session.flush()
        notifier_id = notifier.id
    add_row(
        **_waiting(
            "Hook",
            notifier_id=notifier_id,
            attempts=1,
            next_attempt_at=FIRED + timedelta(minutes=1),
            error="DeliveryError: The webhook answered 503.",
            payload={"event": "alert"},
        )
    )

    # Read on the day of the new try, its time of day is enough.
    with time_machine.travel(FIRED + timedelta(seconds=30), tick=False):
        page = (await client.get(LOG)).text
    (row,) = _rows(page)
    assert "Failed, trying again at 14:41: The webhook answered 503." in row
    # Why is said in words: the class of the error is nobody's reading.
    assert "DeliveryError" not in page
    assert 'class="outcome failed"' in row
    # Where it goes is a secret: no part of it is on the page.
    for part in (SECRET_ADDRESS, "hooks.example.com", "s3cr3t"):
        assert part not in page


async def test_a_row_being_sent_again_is_not_said_to_have_failed_before_it_has(
    client: AsyncClient, add_row: AddRow
) -> None:
    # Claimed for its first try, and no answer yet.
    add_row(**_waiting("Phone", attempts=1, next_attempt_at=FIRED + timedelta(minutes=1)))
    (row,) = _rows((await client.get(LOG)).text)
    assert "Waiting to be sent" in row and "Failed" not in row


async def test_a_row_given_up_on_says_how_many_tries(client: AsyncClient, add_row: AddRow) -> None:
    gone = "The place this was to be sent to is gone."
    add_row(channel="Old phone", delivered=False, attempts=1, error=gone)
    add_row(channel="Phone", delivered=False, attempts=6, error="DeliveryError")
    add_row(channel="Mail", delivered=False, attempts=6)

    mail, phone, old = _rows((await client.get(LOG)).text)
    assert "Not delivered after 6 tries: It could not be sent." in phone
    assert "DeliveryError" not in phone
    assert f"Not delivered after 1 try: {gone}" in old
    # Nothing was written down of why: no colon with nothing after it.
    assert "Not delivered after 6 tries." in mail
    for row in (mail, phone, old):
        assert 'class="outcome failed"' in row


async def test_deleting_an_entry_leaves_its_alert(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow, stock: int, alert: int
) -> None:
    kept = add_row(instrument_id=stock, alert_id=alert)
    deleted = add_row(instrument_id=stock, alert_id=alert, channel="Phone", attempts=1)

    r = await client.delete(f"{LOG}/{deleted}", headers=HTMX)
    assert r.status_code == 200
    # The answer is the list, read again.
    assert "<html" not in r.text
    assert [f'<tr id="log-row-{kept}">' in row for row in _rows(r.text)] == [True]
    assert "The entry was deleted." in r.text

    with db() as session:
        assert session.get(NotificationLog, deleted) is None
        assert session.get(NotificationLog, kept) is not None
        still = session.get_one(Alert, alert)
        assert (still.status, still.last_fired_at) == ("fired", FIRED)

    # Sent twice, it brings nothing back; nor does what is no id, however long.
    assert (await client.delete(f"{LOG}/{deleted}")).status_code == 404
    assert (await client.delete(f"{LOG}/{'9' * 30}")).status_code == 404
    assert (await client.delete(f"{LOG}/abc")).status_code == 404
    assert _count(db, NotificationLog) == 1


async def test_deleting_the_ticked_entries_leaves_the_others(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow, alert: int
) -> None:
    first, second, third = (add_row(alert_id=alert) for _ in range(3))

    page = (await client.get(LOG)).text
    assert f'name="ids" value="{first}" form="log-bulk"' in page

    r = await client.post(
        f"{LOG}/delete", data={"ids": [str(first), str(third), "9" * 30, "x"]}, headers=HTMX
    )
    assert r.status_code == 200
    assert "2 entries were deleted." in r.text
    assert [f'id="log-row-{second}"' in row for row in _rows(r.text)] == [True]
    assert _count(db, Alert) == 1

    # The same again: they are gone already, and that is said.
    r = await client.post(f"{LOG}/delete", data={"ids": [str(first)]}, headers=HTMX)
    assert r.status_code == 200 and "Those entries were deleted already." in r.text

    r = await client.post(f"{LOG}/delete", data={"ids": [str(second)]}, headers=HTMX)
    assert "1 entry was deleted." in r.text
    assert "Nothing has been sent yet." in r.text


async def test_deleting_with_nothing_ticked_is_refused_beside_the_button(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    add_row()
    for headers in (HTMX, {}):
        r = await client.post(f"{LOG}/delete", headers=headers)
        assert r.status_code == 422
        assert '<p class="error" role="alert">Select at least one entry.</p>' in r.text
        assert ("<html" in r.text) is (not headers)
    # all=1 is the one way to say "every entry": no other value does.
    assert (await client.post(f"{LOG}/delete", data={"all": "0"})).status_code == 422
    assert _count(db, NotificationLog) == 1


async def test_deleting_everything_leaves_every_alert_and_empties_the_bell(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow, stock: int, alert: int
) -> None:
    with db.begin() as session:
        second = _alert(session, stock)
    for one in (alert, second):
        add_row(instrument_id=stock, alert_id=one)
        add_row(instrument_id=stock, alert_id=one, **_waiting("Phone"))
    assert 'data-unread="2"' in (await client.get("/notifications/bell")).text

    r = await client.post(f"{LOG}/delete", data={"all": "1"})
    assert r.status_code == 303 and r.headers["location"] == LOG

    assert _count(db, NotificationLog) == 0
    assert _count(db, Alert) == 2
    bell = (await client.get("/notifications/bell")).text
    assert 'data-unread="0"' in bell and "Nothing yet." in bell
    page = (await client.get(LOG)).text
    assert _rows(page) == [] and "Nothing has been sent yet." in page
    # With nothing to delete, nothing offers to.
    assert 'id="log-bulk"' not in page

    # To HTMX the answer is the list, and what was done.
    add_row()
    r = await client.post(f"{LOG}/delete", data={"all": "1"}, headers=HTMX)
    assert r.status_code == 200 and "Every entry was deleted." in r.text


async def test_a_pence_price_is_in_pence_in_the_log(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    with db.begin() as session:
        pence = _instrument(session, currency="GBP", scale=100)
    add_row(instrument_id=pence, price=Decimal("0.742"), target=Decimal("0.80"))
    (row,) = _rows((await client.get(LOG)).text)
    assert '<span class="num">74.2p</span>' in row
    assert "0.742" not in row and "£" not in row


async def test_a_price_is_never_rounded_to_the_currencys_decimals(
    client: AsyncClient, add_row: AddRow, stock: int
) -> None:
    # G29: 40 ÷ 3 to six places.
    add_row(instrument_id=stock, price=Decimal("13.333333"))
    (row,) = _rows((await client.get(LOG)).text)
    assert '<span class="num">US$13.3333</span>' in row


async def test_every_cause_is_said_in_words_and_a_notice_with_no_price_has_none(
    client: AsyncClient, add_row: AddRow, stock: int
) -> None:
    add_row(instrument_id=stock, cause="target_reached")
    add_row(instrument_id=stock, cause="opened_past")
    add_row(instrument_id=stock, cause="moved_in_a_day", target=None)
    add_row(
        instrument_id=stock,
        cause="split_applied",
        price=None,
        target=None,
        title="Made-up Inc split 3 for 1",
        body="Your 10 shares are now 30.",
    )
    split, moved, opened, reached = _rows((await client.get(LOG)).text)
    assert "Target reached" in reached
    assert "Opened past the target" in opened
    assert "Moved in a day" in moved
    assert "Split applied" in split
    assert f'<a href="/stocks/{stock}">Made-up Inc split 3 for 1</a>' in split
    assert 'class="num"' not in split and "None" not in split


async def test_an_entry_about_no_stored_stock_has_no_link_and_no_price(
    client: AsyncClient, add_row: AddRow
) -> None:
    # Its stock is gone: what the price was in is not known, so it is not written as
    # though it were. The words of the message still say it.
    add_row(title="<b>Gone</b> plc reached €1.00")
    (row,) = _rows((await client.get(LOG)).text)
    assert "<a " not in row and 'class="num"' not in row
    assert "&lt;b&gt;Gone&lt;/b&gt; plc reached €1.00" in row


async def test_the_log_shows_the_newest_two_hundred_and_says_so(
    client: AsyncClient, db: sessionmaker[Session]
) -> None:
    with db.begin() as session:
        for n in range(201):
            _log(session, sent_at=FIRED + timedelta(minutes=n), title=f"Entry number {n:03d}.")
    page = (await client.get(LOG)).text
    assert len(_rows(page)) == 200
    assert "Entry number 200." in page and "Entry number 000." not in page
    assert "The newest 200 of 201 entries are shown." in page


async def test_the_alerts_page_leads_to_the_log_and_the_log_back(client: AsyncClient) -> None:
    assert f'href="{LOG}"' in (await client.get("/alerts")).text
    page = (await client.get(LOG)).text
    assert '<a class="act" href="/alerts">Alerts</a>' in page
    assert 'aria-current="page"' in page.split('href="/alerts"')[1].split(">")[0]


async def test_a_delete_from_another_site_is_refused(
    app: FastAPI, client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    entry = add_row()
    elsewhere = {"Origin": "http://elsewhere.example"}
    assert (await client.delete(f"{LOG}/{entry}", headers=elsewhere)).status_code == 403
    r = await client.post(f"{LOG}/delete", data={"all": "1"}, headers=elsewhere)
    assert r.status_code == 403
    assert _count(db, NotificationLog) == 1


# ---- the reader behind the bell, the log and the API ----


def test_recent_keeps_the_symbol_of_a_deleted_alert(session: Session) -> None:
    ensure_local_user(session)
    instrument_id = _instrument(session)
    alert_id = _alert(session, instrument_id)
    entry_id = _log(session, instrument_id=instrument_id, alert_id=alert_id)
    session.commit()

    (before,) = notifications_view.recent(session, limit=10)
    assert before == Entry(
        id=entry_id,
        sent_at=FIRED,
        cause="target_reached",
        title="Made-up Inc reached US$412.00",
        body="ZZZU rose to US$412.00, past your US$400.00 target.",
        price=Decimal("412"),
        target=Decimal("400"),
        currency="USD",
        symbol="ZZZU",
        instrument_id=instrument_id,
        alert_id=alert_id,
        read=False,
    )

    session.delete(session.get_one(Alert, alert_id))
    session.commit()
    session.expire_all()

    (after,) = notifications_view.recent(session, limit=10)
    assert after.alert_id is None
    assert (after.symbol, after.currency, after.instrument_id) == ("ZZZU", "USD", instrument_id)


def test_recent_is_what_was_written_into_the_app_newest_first(session: Session) -> None:
    first = _log(session, sent_at=FIRED)
    _log(session, sent_at=FIRED, channel="Phone")
    second = _log(session, sent_at=FIRED)
    third = _log(session, sent_at=FIRED + timedelta(hours=1), read_at=FIRED + timedelta(hours=2))
    split = _log(
        session,
        sent_at=FIRED - timedelta(hours=1),
        cause="split_applied",
        price=None,
        target=None,
    )
    session.commit()

    entries = notifications_view.recent(session, limit=10)
    # Of two at one moment, the one written later is first.
    assert [entry.id for entry in entries] == [third, second, first, split]
    assert [entry.read for entry in entries] == [True, False, False, False]
    assert (entries[3].price, entries[3].target, entries[3].symbol) == (None, None, None)

    assert [entry.id for entry in notifications_view.recent(session, limit=2)] == [third, second]
    # Later than ``since``, never at it.
    assert [entry.id for entry in notifications_view.recent(session, since=FIRED, limit=10)] == [
        third
    ]


def test_log_rows_are_every_channels_newest_first(session: Session) -> None:
    instrument_id = _instrument(session)
    in_app = _log(session, instrument_id=instrument_id)
    phone = _log(session, instrument_id=instrument_id, channel="Phone", attempts=1)
    session.commit()

    rows = notifications_view.log_rows(session, locale="en_GB", now=FIRED, zone="UTC")
    assert [row.id for row in rows] == [phone, in_app]
    assert rows[1] == notifications_view.LogRow(
        id=in_app,
        when="4 Mar 2026, 14:40 UTC",
        cause="Target reached",
        price="US$412.00",
        channel="In the app",
        outcome="Shown",
        url=f"/stocks/{instrument_id}",
        title="Made-up Inc reached US$412.00",
        failed=False,
    )
    assert (rows[0].channel, rows[0].outcome) == ("Phone", "Delivered")
    assert [
        row.id
        for row in notifications_view.log_rows(
            session, limit=1, locale="en_GB", now=FIRED, zone="UTC"
        )
    ] == [phone]
    assert notifications_view.log_size(session) == 2


def test_a_new_try_on_another_day_names_its_day(session: Session) -> None:
    # The last of the new tries comes six hours after the one before it.
    late = datetime(2026, 3, 4, 23, 30, tzinfo=UTC)
    _log(
        session,
        channel="Hook",
        delivered=False,
        attempts=5,
        next_attempt_at=late + timedelta(hours=6),
        error="DeliveryError: The webhook answered 503.",
    )
    session.commit()

    def outcome(now: datetime, zone: str = "UTC") -> str:
        (row,) = notifications_view.log_rows(session, locale="en_GB", now=now, zone=zone)
        return row.outcome

    # Tomorrow's is written as the row's own time is: the day, the time and the zone.
    assert outcome(late) == (
        "Failed, trying again at 5 Mar 2026, 05:30 UTC: The webhook answered 503."
    )
    # Once that day has come, the time of day says it.
    assert outcome(late + timedelta(hours=1)) == (
        "Failed, trying again at 05:30: The webhook answered 503."
    )
    # A try that is long overdue (stocker was off) is not taken for one of today.
    assert "at 5 Mar 2026, 05:30 UTC:" in outcome(late + timedelta(days=3))
    # The day is the zone's that was chosen, whatever zone the moment is given in.
    in_tokyo = (late + timedelta(hours=1)).astimezone(ZoneInfo("Asia/Tokyo"))
    assert "trying again at 05:30:" in outcome(in_tokyo)
    # In Tokyo 23:30 UTC is already 5 March, 08:30 (H6), and the try is that day's, at 14:30.
    assert outcome(late, "Asia/Tokyo") == "Failed, trying again at 14:30: The webhook answered 503."
    # In New York it is still 4 March (18:30), and the try is half past midnight on the 5th.
    assert "trying again at 5 Mar 2026, 00:30 Eastern Standard Time:" in outcome(
        late, "America/New_York"
    )
    # Read the evening before in Berlin (4 March, 22:59), the try is tomorrow's there.
    early = datetime(2026, 3, 4, 21, 59, tzinfo=UTC)
    assert "trying again at 5 Mar 2026, 06:30 CET:" in outcome(early, "Europe/Berlin")


async def test_deleting_every_entry_says_what_else_is_emptied(
    client: AsyncClient, add_row: AddRow
) -> None:
    add_row()
    page = (await client.get(LOG)).text
    assert (
        "Delete every entry in the log? No alert is deleted. The bell and the “Fired "
        "recently” list of the dashboard are emptied too."
    ) in page


async def test_a_delete_has_the_bell_ask_again(client: AsyncClient, add_row: AddRow) -> None:
    # A deleted entry is gone from the bell too, so its count is asked for again.
    one, _other = add_row(), add_row()
    r = await client.delete(f"{LOG}/{one}", headers=HTMX)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "bell-refresh"
    r = await client.post(f"{LOG}/delete", data={"all": "1"}, headers=HTMX)
    assert r.status_code == 200 and r.headers["HX-Trigger"] == "bell-refresh"
    assert 'data-unread="0"' in (await client.get("/notifications/bell")).text
    # A delete that is refused changes nothing, and says nothing of the bell.
    r = await client.post(f"{LOG}/delete", headers=HTMX)
    assert r.status_code == 422 and "HX-Trigger" not in r.headers


# --- the time zone of Settings ---------------------------------------------------------------


def _choose_zone(db: sessionmaker[Session], zone: str) -> None:
    with db.begin() as session:
        user_settings.set_time_zone(session, zone)


@pytest.mark.parametrize(
    ("zone", "written"),
    [
        # H6: Berlin is an hour ahead in winter, Tokyo nine, and New York five behind
        # until its summer time starts on 8 March.
        ("Europe/Berlin", "4 Mar 2026, 15:40 CET"),
        ("Asia/Tokyo", "4 Mar 2026, 23:40 +0900"),
        ("America/New_York", "4 Mar 2026, 09:40 Eastern Standard Time"),
    ],
)
async def test_the_log_shows_times_in_the_zone_chosen(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow, zone: str, written: str
) -> None:
    add_row()
    _choose_zone(db, zone)
    for headers in ({}, HTMX):
        page = (await client.get(LOG, headers=headers)).text
        (row,) = _rows(page)
        assert f"> {written}</th>" in row
        assert f'aria-label="Select the entry of {written}, sent to In the app"' in row
        assert "14:40" not in page and "UTC" not in row


async def test_a_time_late_in_the_day_falls_on_the_next_day_in_tokyo(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    add_row(sent_at=datetime(2026, 3, 4, 23, 30, tzinfo=UTC))
    _choose_zone(db, "Asia/Tokyo")
    (row,) = _rows((await client.get(LOG)).text)
    assert "> 5 Mar 2026, 08:30 +0900</th>" in row
    assert "4 Mar" not in row


async def test_with_no_zone_chosen_the_time_is_named_utc(
    client: AsyncClient, add_row: AddRow
) -> None:
    add_row()
    (row,) = _rows((await client.get(LOG)).text)
    assert "> 4 Mar 2026, 14:40 UTC</th>" in row


async def test_a_new_try_is_said_in_the_zone_chosen(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    add_row(
        **_waiting(
            "Hook",
            attempts=1,
            next_attempt_at=FIRED + timedelta(minutes=1),
            error="ConnectError: All connection attempts failed",
        )
    )
    _choose_zone(db, "Europe/Berlin")
    with time_machine.travel(FIRED + timedelta(seconds=30), tick=False):
        (row,) = _rows((await client.get(LOG)).text)
    assert "Failed, trying again at 15:41: It could not be reached." in row
    assert "ConnectError" not in row


async def test_a_delete_answers_with_the_log_still_in_the_zone_chosen(
    client: AsyncClient, db: sessionmaker[Session], add_row: AddRow
) -> None:
    add_row()
    gone = add_row(channel="Phone")
    _choose_zone(db, "Europe/Berlin")
    r = await client.delete(f"{LOG}/{gone}", headers=HTMX)
    assert r.status_code == 200
    (row,) = _rows(r.text)
    assert "> 4 Mar 2026, 15:40 CET</th>" in row


# --- an error, in words ----------------------------------------------------------------------

GONE = "The place this was to be sent to is gone."
OFF = "The place this was to be sent to is switched off."
IN_TIME = "It did not answer in time."
NOT_REACHED = "It could not be reached."
NOT_SENT = "It could not be sent."
APPRISE_DID_NOT = "Apprise could not deliver the message."
KEY_SENTENCE = "Its saved address could not be read. Check STOCKER_SECRET_KEY."


def test_an_error_is_shown_in_words_never_as_a_class() -> None:
    error_in_words = notifications_view.error_in_words
    assert error_in_words("TimeoutError") == IN_TIME
    assert "Error" not in (error_in_words("ConnectError: All connection attempts failed") or "")


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (None, None),
        # A send that ran out of time: ``asyncio.wait_for`` says nothing.
        ("TimeoutError", IN_TIME),
        ("TimeoutError: timed out", IN_TIME),
        ("ReadTimeout", IN_TIME),
        ("ConnectTimeout: took too long", IN_TIME),
        ("httpx.ReadTimeout", IN_TIME),
        # A connection that was not made.
        ("ConnectError", NOT_REACHED),
        ("ConnectError: All connection attempts failed", NOT_REACHED),
        ("ConnectionError: refused", NOT_REACHED),
        ("ConnectionRefusedError: [Errno 61] Connection refused", NOT_REACHED),
        # The channel could not be looked up: only the class was kept.
        ("SecretError", KEY_SENTENCE),
        ("SecretError: the key is wrong", KEY_SENTENCE),
        ("OperationalError", NOT_SENT),
        ("RuntimeError", NOT_SENT),
        # What a notifier says of itself is said, without its class.
        ("DeliveryError", NOT_SENT),
        ("DeliveryError: ", NOT_SENT),
        ("DeliveryError: The webhook answered 503.", "The webhook answered 503."),
        (
            "DeliveryError: The address is not one a webhook can be sent to.",
            "The address is not one a webhook can be sent to.",
        ),
        (
            "DeliveryError: Apprise could not deliver the message.",
            "Apprise could not deliver the message.",
        ),
        ("ValueError: a: b", "a: b"),
        # A notifier that names the class of what stopped it, in brackets at its end.
        ("DeliveryError: The webhook could not be reached (ConnectError).", NOT_REACHED),
        ("DeliveryError: The webhook could not be reached (ConnectTimeout).", IN_TIME),
        ("DeliveryError: The webhook could not be reached (ReadTimeout).", IN_TIME),
        (
            "DeliveryError: The webhook could not be reached (RemoteProtocolError).",
            "The webhook could not be reached.",
        ),
        # Apprise's own sentence names a class with no brackets: a class that says what
        # happened is read; of any other, the sentence that the message did not go.
        ("DeliveryError: Apprise failed with ConnectionError.", NOT_REACHED),
        ("DeliveryError: Apprise failed with ConnectError.", NOT_REACHED),
        ("DeliveryError: Apprise failed with ReadTimeout.", IN_TIME),
        ("DeliveryError: Apprise failed with TimeoutError.", IN_TIME),
        ("DeliveryError: Apprise failed with requests.exceptions.ConnectTimeout.", IN_TIME),
        ("DeliveryError: Apprise failed with RuntimeError.", APPRISE_DID_NOT),
        ("DeliveryError: Apprise failed with KeyError.", APPRISE_DID_NOT),
        ("DeliveryError: Apprise failed with gaierror.", APPRISE_DID_NOT),
        # Only that sentence is read so: one that merely ends in a word is as it is.
        ("DeliveryError: Apprise could not deliver the message.", APPRISE_DID_NOT),
        ("DeliveryError: Apprise failed with two words.", "Apprise failed with two words."),
        # A whole sentence is shown as it is.
        (GONE, GONE),
        (OFF, OFF),
        ("Der Ort ist weg.", "Der Ort ist weg."),
    ],
)
def test_every_form_an_error_is_stored_in_has_its_sentence(
    stored: str | None, shown: str | None
) -> None:
    assert notifications_view.error_in_words(stored) == shown


def test_the_stored_error_is_not_changed_by_being_shown(session: Session) -> None:
    kept = "ConnectError: All connection attempts failed"
    row_id = _log(session, channel="Hook", delivered=False, attempts=6, error=kept)
    session.commit()
    (row,) = notifications_view.log_rows(session, locale="en_GB", now=FIRED, zone="UTC")
    assert row.outcome == "Not delivered after 6 tries: It could not be reached."
    assert session.get_one(NotificationLog, row_id).error == kept


async def test_what_the_outbox_stores_is_shown_in_words(
    client: AsyncClient, app: FastAPI, db: sessionmaker[Session], add_row: AddRow
) -> None:
    """Each way a send fails, through the outbox itself, then as the log says it."""

    class Slow:
        name = "Slow"
        address = None

        async def send(self, *args: Any, **kwargs: Any) -> None:
            raise TimeoutError

    class Refusing:
        name = "Refusing"
        address = None

        async def send(self, *args: Any, **kwargs: Any) -> None:
            raise ConnectionRefusedError(61, "Connection refused")

    def resolve(due: outbox.Due) -> Any:
        if due.channel == "Slow":
            return Slow()
        if due.channel == "Refusing":
            return Refusing()
        if due.channel == "Sealed":
            raise SecretError("cannot be unsealed")
        if due.channel == "Off":
            raise outbox.SwitchedOff("off")
        return None

    for channel in ("Slow", "Refusing", "Sealed", "Off", "Gone"):
        add_row(**_waiting(channel))
    with time_machine.travel(FIRED, tick=False):
        await outbox.deliver_due_once(db, app.state.settings, app.state.clock, resolve=resolve)
        page = (await client.get(LOG)).text
    said = {
        channel: row
        for row in _rows(page)
        for channel in ("Slow", "Refusing", "Sealed", "Off", "Gone")
        if f"<div>{channel}</div>" in row
    }
    assert f"Failed, trying again at 14:41: {IN_TIME}" in said["Slow"]
    assert f"Failed, trying again at 14:41: {NOT_REACHED}" in said["Refusing"]
    assert f"Failed, trying again at 14:41: {KEY_SENTENCE}" in said["Sealed"]
    assert f"Not delivered after 1 try: {OFF}" in said["Off"]
    assert f"Not delivered after 1 try: {GONE}" in said["Gone"]
    for name in ("TimeoutError", "ConnectionRefusedError", "SecretError", "SwitchedOff", "Errno"):
        assert name not in page


@pytest.mark.parametrize(
    "name",
    ["ConnectionError", "ReadTimeout", "RuntimeError", "SSLError", "gaierror", "a.b.Odd_Name9"],
)
def test_apprises_sentence_is_never_shown_with_its_class_and_never_dropped(name: str) -> None:
    shown = notifications_view.error_in_words(f"DeliveryError: Apprise failed with {name}.")
    # Something is always said, a whole sentence, and the class is no part of it.
    assert shown and shown.endswith(".") and len(shown.split()) >= 4
    assert name not in shown and "DeliveryError" not in shown and "failed with" not in shown


async def test_a_failed_apprise_send_reads_in_words_in_the_log(
    client: AsyncClient, add_row: AddRow
) -> None:
    add_row(
        channel="Phone",
        delivered=False,
        attempts=6,
        error="DeliveryError: Apprise failed with RuntimeError.",
    )
    add_row(
        channel="Mail",
        delivered=False,
        attempts=6,
        error="DeliveryError: Apprise failed with ConnectionError.",
    )
    mail, phone = _rows((await client.get(LOG)).text)
    assert f"Not delivered after 6 tries: {APPRISE_DID_NOT}" in phone
    assert f"Not delivered after 6 tries: {NOT_REACHED}" in mail
    for row in (mail, phone):
        assert "Error" not in row
