import dataclasses
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, NotificationLog, User
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import DeliveryError
from stocker.providers.base import Notifier
from stocker.providers.fake import FakeNotifier
from stocker.providers.registry import Credit
from stocker.services import alert_dispatch
from stocker.services.alert_dispatch import (
    AlreadyFired,
    Channel,
    StaleEvaluation,
    enqueue,
    rearm,
    record_fire,
    saved_channels,
    stock_link,
)
from stocker.services.alert_eval import Cause, Fire, Rearm
from stocker.services.outbox import Sent, deliver_due_once

CREATED = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
QUOTED = datetime(2026, 3, 4, 11, 58, tzinfo=UTC)
NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 3, 4, 13, 30, tzinfo=UTC)
LOCALE = "en_GB"
SECRET_ADDRESS = "ntfy://ntfy.sh/secret-topic"


@pytest.fixture
def user(session: Session) -> User:
    user = ensure_local_user(session)
    session.commit()
    return user


@pytest.fixture
def instrument(session: Session, user: User) -> Instrument:
    instrument = Instrument(
        kind="share",
        mic="XETR",
        ticker="VOW3",
        name="Volkswagen AG",
        quote_currency="EUR",
        quote_unit_scale=1,
        created_at=CREATED,
    )
    session.add(instrument)
    session.commit()
    return instrument


def add_alert(
    session: Session,
    instrument: Instrument,
    direction: Literal["rises_to", "falls_to"] = "rises_to",
    threshold: str = "76.00",
    note: str = "",
    after_fire: Literal["spend", "keep"] = "spend",
) -> Alert:
    alert = Alert(
        user_id=1,
        instrument_id=instrument.id,
        direction=direction,
        threshold=Decimal(threshold),
        original_threshold=Decimal(threshold),
        after_fire=after_fire,
        note=note,
        created_at=CREATED,
    )
    session.add(alert)
    session.commit()
    return alert


@pytest.fixture
def alert(session: Session, instrument: Instrument) -> Alert:
    return add_alert(session, instrument)


def fire_for(alert: Alert, price: str = "76.40") -> Fire:
    return Fire(
        alert_id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        price=Decimal(price),
        cause="target_reached",
        source="fake",
        as_of=QUOTED,
    )


@pytest.fixture
def entry(session: Session, alert: Alert) -> NotificationLog:
    return record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")


def test_record_fire_marks_alert_and_writes_in_app_entry(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")

    session.expire_all()
    assert alert.status == "fired"
    assert alert.last_fired_at == NOW
    rows = session.scalars(select(NotificationLog)).all()
    assert [row.id for row in rows] == [entry.id]
    assert entry.alert_id == alert.id
    assert entry.channel == "in_app"
    assert entry.delivered is True
    assert entry.error is None
    assert entry.read_at is None
    assert entry.sent_at == NOW
    assert entry.cause == "target_reached"
    assert entry.price == Decimal("76.40")
    assert entry.title == "Volkswagen AG reached €76.40"
    assert "at or above your target of €76.00" in entry.body
    assert entry.body == (
        "VOW3 rose to €76.40, at or above your target of €76.00. "
        "Price from Yahoo at 4 Mar 2026, 11:58 UTC."
    )


def test_record_fire_commits_its_own_transaction(
    session: Session, session_factory: sessionmaker[Session], alert: Alert
) -> None:
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    with session_factory() as other:
        assert other.get_one(Alert, alert.id).status == "fired"
        assert len(other.scalars(select(NotificationLog)).all()) == 1


def test_falls_to_body(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument, direction="falls_to", threshold="62.00")
    entry = record_fire(session, fire_for(alert, "61.50"), NOW, LOCALE, source_name="Yahoo")
    assert entry.title == "Volkswagen AG reached €61.50"
    assert entry.body == (
        "VOW3 fell to €61.50, at or below your target of €62.00. "
        "Price from Yahoo at 4 Mar 2026, 11:58 UTC."
    )


def test_note_is_appended_as_a_second_line(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument, note="Sell half")
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    first, second = entry.body.split("\n")
    assert first.endswith("Price from Yahoo at 4 Mar 2026, 11:58 UTC.")
    assert second == "Sell half"


CREDIT = Credit("Prices by Nobody", "https://example.invalid", "beside_prices")


def test_a_credit_is_its_own_sentence_after_the_price(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Nobody", credit=CREDIT)
    assert entry.body == (
        "VOW3 rose to €76.40, at or above your target of €76.00. "
        "Price from Nobody at 4 Mar 2026, 11:58 UTC. "
        "Prices by Nobody (https://example.invalid)"
    )
    session.expire_all()
    assert alert.status == "fired"


def test_a_credit_comes_before_the_note(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument, note="Sell half")
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Nobody", credit=CREDIT)
    first, second = entry.body.split("\n")
    assert first.endswith("11:58 UTC. Prices by Nobody (https://example.invalid)")
    assert second == "Sell half"


class At:
    """A clock that says it is ``moment``."""

    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def places(*notifiers: Notifier) -> list[Channel]:
    """A place to send to for each of ``notifiers``, none of them a saved one."""
    return [Channel(None, notifier.channel, "apprise") for notifier in notifiers]


async def send_due(
    session_factory: sessionmaker[Session], settings: Settings, *notifiers: Notifier
) -> Sent:
    """Send what is waiting at ``NOW`` through ``notifiers``, each by its channel's name."""
    named = {notifier.channel: notifier for notifier in notifiers}
    return await deliver_due_once(
        session_factory, settings, At(NOW), resolve=lambda due: named.get(due.channel)
    )


async def test_a_credit_is_sent_to_every_notifier(
    session: Session, session_factory: sessionmaker[Session], settings: Settings, alert: Alert
) -> None:
    phone, desk = FakeNotifier(channel="phone"), FakeNotifier(channel="desk")
    record_fire(
        session,
        fire_for(alert),
        NOW,
        LOCALE,
        source_name="Nobody",
        credit=CREDIT,
        channels=places(phone, desk),
    )
    await send_due(session_factory, settings, phone, desk)
    for notifier in (phone, desk):
        (sent,) = notifier.sent
        assert sent[1].endswith("Prices by Nobody (https://example.invalid)")
    session.expire_all()
    rows = session.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
    assert [row.channel for row in rows] == ["in_app", "phone", "desk"]
    assert all("Prices by Nobody (https://example.invalid)" in row.body for row in rows)


def test_times_are_shown_in_the_given_time_zone(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, "Europe/Berlin", source_name="Yahoo")
    assert "at 4 Mar 2026, 12:58 CET." in entry.body


def test_message_follows_the_locale(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, "de_DE", source_name="Yahoo")
    assert entry.title == "Volkswagen AG reached 76,40\xa0€"


def test_an_alert_that_keeps_alerting_stays_active_and_waits(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument, after_fire="keep")
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.status == "active"
    assert alert.armed is False
    assert alert.last_fired_at == NOW
    assert alert.after_fire == "keep"


def test_an_alert_that_is_spent_stays_armed(session: Session, alert: Alert) -> None:
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert (alert.status, alert.armed) == ("fired", True)


def test_an_alert_that_waits_cannot_be_fired_again(
    session: Session, instrument: Instrument
) -> None:
    alert = add_alert(session, instrument, after_fire="keep")
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    with pytest.raises(AlreadyFired):
        record_fire(session, fire_for(alert, "77.00"), LATER, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.last_fired_at == NOW
    assert len(session.scalars(select(NotificationLog)).all()) == 1


def waiting(session: Session, instrument: Instrument) -> Alert:
    """An alert that keeps alerting, has fired, and waits for the price to move back."""
    alert = add_alert(session, instrument, after_fire="keep")
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.armed is False
    return alert


def rearm_for(alert: Alert) -> Rearm:
    return Rearm(alert_id=alert.id, direction=alert.direction, threshold=alert.threshold)


def test_arming_again(
    session: Session, session_factory: sessionmaker[Session], instrument: Instrument
) -> None:
    alert = waiting(session, instrument)
    again = rearm_for(alert)
    session.commit()

    assert rearm(session, again) is True

    with session_factory() as other:
        stored = other.get_one(Alert, alert.id)
        assert (stored.status, stored.armed, stored.last_fired_at) == ("active", True, NOW)
    # Armed, it fires again, and a second time it is not armed twice.
    assert rearm(session, again) is False
    record_fire(session, fire_for(alert, "77.00"), LATER, LOCALE, source_name="Yahoo")
    assert len(session.scalars(select(NotificationLog)).all()) == 2


def test_a_paused_alert_is_not_armed_again(session: Session, instrument: Instrument) -> None:
    alert = waiting(session, instrument)
    again = rearm_for(alert)
    alert.status = "paused"
    session.commit()
    assert rearm(session, again) is False
    session.expire_all()
    assert (alert.status, alert.armed) == ("paused", False)


@pytest.mark.parametrize("direction,threshold", [("falls_to", "76.00"), ("rises_to", "80.00")])
def test_an_edited_alert_is_not_armed_again(
    session: Session,
    instrument: Instrument,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
) -> None:
    alert = waiting(session, instrument)
    again = rearm_for(alert)
    alert.direction = direction
    alert.threshold = Decimal(threshold)
    session.commit()
    assert rearm(session, again) is False
    session.expire_all()
    assert alert.armed is False


def test_a_deleted_alert_is_not_armed_again(session: Session, instrument: Instrument) -> None:
    alert = waiting(session, instrument)
    again = rearm_for(alert)
    session.delete(alert)
    session.commit()
    assert rearm(session, again) is False


def test_an_alert_of_another_kind_now_is_not_fired(session: Session, alert: Alert) -> None:
    fire = fire_for(alert)
    alert.kind = "pct_cost"
    alert.follow_pct = Decimal(20)
    session.commit()
    with pytest.raises(StaleEvaluation):
        record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.status == "active"
    assert session.scalars(select(NotificationLog)).all() == []


def test_the_entry_in_the_app_says_which_stock_and_which_target(
    session: Session, alert: Alert
) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    assert entry.instrument_id == alert.instrument_id
    assert entry.target == Decimal("76.00")
    assert (entry.notifier_id, entry.attempts, entry.next_attempt_at) == (None, 0, None)
    assert entry.payload is None


# The messages. All symbols and prices are made up.

OPENED = datetime(2026, 3, 4, 14, 31, tzinfo=UTC)
FIRED = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)


def add_made_up(
    session: Session,
    ticker: str,
    name: str,
    currency: str = "USD",
    unit_scale: int = 1,
    mic: str = "XNYS",
) -> Instrument:
    instrument = Instrument(
        kind="share",
        mic=mic,
        ticker=ticker,
        name=name,
        quote_currency=currency,
        quote_unit_scale=unit_scale,
        created_at=CREATED,
    )
    session.add(instrument)
    session.commit()
    return instrument


@pytest.fixture
def dollar(session: Session, user: User) -> Instrument:
    return add_made_up(session, "ZZZU", "Made-up Dollar Co")


@pytest.fixture
def dollar_alert(session: Session, dollar: Instrument) -> Alert:
    return add_alert(session, dollar, threshold="400", note="sell half")


def fired(
    alert: Alert,
    price: str,
    cause: Cause = "target_reached",
    moved: Decimal | None = None,
    as_of: datetime = OPENED,
    unchecked_splits: bool = False,
) -> Fire:
    return Fire(
        alert_id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        price=Decimal(price),
        cause=cause,
        source="fake",
        as_of=as_of,
        kind=alert.kind,
        moved=moved,
        unchecked_splits=unchecked_splits,
    )


def test_the_message_of_an_open_past_the_target(session: Session, dollar_alert: Alert) -> None:
    # G24
    fire = fired(dollar_alert, "412", "opened_past")
    entry = record_fire(session, fire, FIRED, LOCALE, source_name="Fake")
    assert entry.cause == "opened_past"
    assert entry.title == "Made-up Dollar Co opened at US$412.00"
    assert entry.body == (
        "ZZZU opened at US$412.00, past your US$400.00 target. "
        "Price from Fake at 4 Mar 2026, 14:31 UTC.\nsell half"
    )


def test_an_open_past_a_target_from_above_reads_the_same(
    session: Session, dollar: Instrument
) -> None:
    alert = add_alert(session, dollar, direction="falls_to", threshold="400")
    entry = record_fire(
        session, fired(alert, "388.5", "opened_past"), FIRED, LOCALE, source_name="Fake"
    )
    assert entry.title == "Made-up Dollar Co opened at US$388.50"
    assert entry.body.startswith("ZZZU opened at US$388.50, past your US$400.00 target. ")


def test_the_message_of_a_target_reached_later_in_the_day(
    session: Session, dollar_alert: Alert
) -> None:
    # G25
    entry = record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Dollar Co reached US$412.00"
    assert entry.body.startswith(
        "ZZZU rose to US$412.00, at or above your target of US$400.00. Price from Fake at "
    )


def test_a_target_is_never_rounded_to_the_currencys_decimals(
    session: Session, dollar: Instrument
) -> None:
    # G29
    alert = add_alert(session, dollar, direction="falls_to", threshold="13.333333")
    entry = record_fire(session, fired(alert, "13.3301"), FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Dollar Co reached US$13.3301"
    assert "ZZZU fell to US$13.3301, at or below your target of US$13.3333." in entry.body


def add_followed(
    session: Session,
    instrument: Instrument,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
    percent: str,
) -> Alert:
    alert = Alert(
        user_id=1,
        instrument_id=instrument.id,
        kind="pct_cost",
        direction=direction,
        threshold=Decimal(threshold),
        original_threshold=Decimal(threshold),
        follow_pct=Decimal(percent),
        created_at=CREATED,
    )
    session.add(alert)
    session.commit()
    return alert


def test_the_message_of_a_followed_cost(session: Session, user: User) -> None:
    # G16
    euro = add_made_up(session, "ZZZE", "Made-up Euro Co", "EUR", mic="XETR")
    alert = add_followed(session, euro, "rises_to", "72", "20")
    entry = record_fire(session, fired(alert, "72.50"), FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Euro Co reached €72.50"
    assert entry.body == (
        "ZZZE rose to €72.50, at or above €72.00, which is 20% above your cost. "
        "Price from Fake at 4 Mar 2026, 14:31 UTC."
    )
    assert entry.target == Decimal(72)


def test_the_message_of_a_followed_cost_from_above(session: Session, user: User) -> None:
    euro = add_made_up(session, "ZZZE", "Made-up Euro Co", "EUR", mic="XETR")
    alert = add_followed(session, euro, "falls_to", "54", "10")
    entry = record_fire(session, fired(alert, "53.90"), FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Euro Co reached €53.90"
    assert "ZZZE fell to €53.90, at or below €54.00, which is 10% below your cost." in entry.body


def add_day_move(session: Session, instrument: Instrument, percent: str = "5") -> Alert:
    alert = Alert(
        user_id=1,
        instrument_id=instrument.id,
        kind="pct_day",
        direction="moves",
        threshold=Decimal(percent),
        original_threshold=Decimal(percent),
        created_at=CREATED,
    )
    session.add(alert)
    session.commit()
    return alert


@pytest.fixture
def day_move(session: Session, user: User) -> Alert:
    return add_day_move(session, add_made_up(session, "ZZZD", "Made-up Day Co"))


def test_a_firing_counts_from_the_moment_its_fire_says(session: Session, user: User) -> None:
    # T8a-m2: a move told just after midnight is fired on the day of its price.
    stamped = datetime(2026, 3, 4, 23, 59, 50, tzinfo=UTC)
    recorded = datetime(2026, 3, 5, 0, 0, 10, tzinfo=UTC)
    alert = add_day_move(session, add_made_up(session, "ZZZD", "Made-up Day Co"))
    alert.after_fire = "keep"
    session.commit()
    fire = dataclasses.replace(
        fired(alert, "94.90", "moved_in_a_day", DOWN, as_of=stamped), counts_from=stamped
    )
    entry = record_fire(session, fire, recorded, LOCALE, source_name="Fake")
    session.refresh(alert)
    assert (alert.armed, alert.last_fired_at) == (False, stamped)
    # The notification is of the moment it was written.
    assert entry.sent_at == recorded


def test_a_firing_that_says_nothing_counts_from_now(session: Session, day_move: Alert) -> None:
    record_fire(
        session, fired(day_move, "94.90", "moved_in_a_day", DOWN), FIRED, LOCALE, source_name="Fake"
    )
    session.refresh(day_move)
    assert day_move.last_fired_at == FIRED


# As ``alert_eval`` hands a move over: equal to -5.1, and written with many zeros.
DOWN = Decimal("-5.100000000000000000000000000000")
UP = Decimal("6.000000000000000000000000000000")


def test_the_message_of_a_days_move(session: Session, day_move: Alert) -> None:
    # G14
    fire = fired(day_move, "94.90", "moved_in_a_day", DOWN)
    entry = record_fire(session, fire, FIRED, LOCALE, source_name="Fake")
    assert entry.cause == "moved_in_a_day"
    assert entry.title == "Made-up Day Co moved 5.1% today"
    assert entry.body == (
        "ZZZD is down 5.1% today, at US$94.90. Your alert is for a move of 5% in a day. "
        "Price from Fake at 4 Mar 2026, 14:31 UTC."
    )


def test_the_message_of_a_days_move_up(session: Session, day_move: Alert) -> None:
    # G12
    fire = fired(day_move, "106", "moved_in_a_day", UP)
    entry = record_fire(session, fire, FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Day Co moved 6% today"
    assert "ZZZD is up 6% today, at US$106.00. Your alert is for a move of 5% in a day." in (
        entry.body
    )


def test_a_days_move_is_stored_with_no_target(
    session: Session, day_move: Alert, user: User
) -> None:
    # Ruling 95: its number is a percentage, and a target is read as a price.
    add_notifier_row(session, "Hook", "sealed", kind="webhook")
    fire = fired(day_move, "94.90", "moved_in_a_day", DOWN)
    entry = record_fire(session, fire, FIRED, LOCALE, source_name="Fake")
    hook = session.scalars(select(NotificationLog).where(NotificationLog.channel == "Hook")).one()
    assert entry.target is None and hook.target is None
    assert entry.price == Decimal("94.90")
    assert hook.payload is not None
    assert hook.payload["target"] is None
    assert hook.payload["price"] == "94.90"
    assert hook.payload["cause"] == "moved_in_a_day"
    assert hook.payload["alert"] == {
        "id": day_move.id,
        "kind": "pct_day",
        "direction": "moves",
        "percent": "5",
    }
    assert "000" not in str(hook.payload)


def test_a_followed_cost_is_sent_with_its_percentage(session: Session, user: User) -> None:
    euro = add_made_up(session, "ZZZE", "Made-up Euro Co", "EUR", mic="XETR")
    alert = add_followed(session, euro, "rises_to", "72", "20")
    add_notifier_row(session, "Hook", "sealed", kind="webhook")
    record_fire(session, fired(alert, "72.50"), FIRED, LOCALE, source_name="Fake")
    hook = session.scalars(select(NotificationLog).where(NotificationLog.channel == "Hook")).one()
    assert hook.payload is not None
    assert hook.payload["alert"] == {
        "id": alert.id,
        "kind": "pct_cost",
        "direction": "rises_to",
        "percent": "20",
    }
    assert (hook.payload["target"], hook.payload["price"]) == ("72", "72.50")


def test_a_pence_share_fires_in_pence(session: Session, user: User) -> None:
    # G18, G20: stored in pounds, written in pence.
    pence = add_made_up(session, "ZZZP", "Made-up Pence plc", "GBP", 100, mic="XLON")
    alert = add_alert(session, pence, direction="falls_to", threshold="0.70")
    add_notifier_row(session, "Hook", "sealed", kind="webhook")
    entry = record_fire(session, fired(alert, "0.69"), FIRED, LOCALE, source_name="Fake")
    assert entry.title == "Made-up Pence plc reached 69p"
    assert "ZZZP fell to 69p, at or below your target of 70p." in entry.body
    assert "£" not in entry.title + entry.body
    # Ruling 117: what a script is sent is in the major unit, as stored.
    hook = session.scalars(select(NotificationLog).where(NotificationLog.channel == "Hook")).one()
    assert hook.payload is not None
    assert (hook.payload["target"], hook.payload["price"]) == ("0.70", "0.69")
    assert hook.payload["stock"]["currency"] == "GBP"


def test_a_pence_share_between_two_pence_keeps_its_digits(session: Session, user: User) -> None:
    pence = add_made_up(session, "ZZZP", "Made-up Pence plc", "GBP", 100, mic="XLON")
    alert = add_alert(session, pence, threshold="0.80")
    entry = record_fire(session, fired(alert, "0.8042"), FIRED, LOCALE, source_name="Fake")
    assert "ZZZP rose to 80.42p, at or above your target of 80p." in entry.body


def test_a_fire_the_guard_gave_up_on_says_so(session: Session, dollar_alert: Alert) -> None:
    fire = fired(dollar_alert, "412", unchecked_splits=True)
    entry = record_fire(session, fire, FIRED, LOCALE, source_name="Fake", credit=CREDIT)
    assert entry.body == (
        "ZZZU rose to US$412.00, at or above your target of US$400.00. "
        "Price from Fake at 4 Mar 2026, 14:31 UTC. "
        "Its splits could not be checked first, so a split may be behind this. "
        "Prices by Nobody (https://example.invalid)\nsell half"
    )


def test_a_fire_whose_splits_were_checked_does_not_say_so(
    session: Session, dollar_alert: Alert
) -> None:
    entry = record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    assert "splits" not in entry.body


def test_a_message_carries_no_cost_and_no_other_currency(
    session: Session, dollar_alert: Alert
) -> None:
    # Owner decision 4.
    entry = record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    assert "cost" not in entry.body and "£" not in entry.body and "≈" not in entry.body


# What is to be sent.


def test_one_row_waits_for_each_saved_place(
    session: Session, session_factory: sessionmaker[Session], dollar_alert: Alert
) -> None:
    phone = add_notifier_row(session, "Phone", "sealed")
    off = add_notifier_row(session, "Old phone", "sealed")
    off.enabled = False
    hook = add_notifier_row(session, "Hook", "sealed", kind="webhook")
    session.commit()

    entry = record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")

    with session_factory() as other:
        rows = other.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
        assert [row.channel for row in rows] == ["in_app", "Phone", "Hook"]
        in_app, *waiting_rows = rows
        assert (in_app.delivered, in_app.next_attempt_at, in_app.notifier_id) == (True, None, None)
        assert [row.notifier_id for row in waiting_rows] == [phone.id, hook.id]
        for row in waiting_rows:
            assert (row.delivered, row.attempts, row.next_attempt_at) == (False, 0, FIRED)
            assert (row.error, row.read_at) == (None, None)
            assert (row.alert_id, row.instrument_id) == (entry.alert_id, entry.instrument_id)
            assert (row.sent_at, row.cause) == (FIRED, "target_reached")
            assert (row.price, row.target) == (Decimal(412), Decimal(400))
            assert (row.title, row.body) == (entry.title, entry.body)
        # Only a webhook is sent more than the words.
        assert waiting_rows[0].payload is None
        assert waiting_rows[1].payload is not None


def test_the_saved_places_are_the_enabled_ones_in_order(session: Session, user: User) -> None:
    phone = add_notifier_row(session, "Phone", "sealed")
    off = add_notifier_row(session, "Old phone", "sealed")
    off.enabled = False
    hook = add_notifier_row(session, "Hook", "sealed", kind="webhook")
    session.commit()
    assert saved_channels(session) == [
        Channel(phone.id, "Phone", "apprise"),
        Channel(hook.id, "Hook", "webhook"),
    ]


def test_with_no_place_saved_only_the_app_is_written(session: Session, dollar_alert: Alert) -> None:
    record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    rows = session.scalars(select(NotificationLog)).all()
    assert [row.channel for row in rows] == ["in_app"]


def test_places_handed_over_are_used_and_not_the_saved_ones(
    session: Session, dollar_alert: Alert
) -> None:
    add_notifier_row(session, "Phone", "sealed")
    record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake", channels=())
    assert [row.channel for row in session.scalars(select(NotificationLog))] == ["in_app"]


def test_enqueue_says_how_many_rows_it_wrote(session: Session, dollar_alert: Alert) -> None:
    entry = record_fire(
        session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake", channels=()
    )
    count = enqueue(session, entry, [Channel(None, "Elsewhere", "apprise")], {"event": "alert"})
    session.commit()
    assert count == 1
    row = session.scalars(select(NotificationLog).where(NotificationLog.channel != "in_app")).one()
    assert (row.channel, row.notifier_id, row.payload) == ("Elsewhere", None, None)
    assert (row.delivered, row.next_attempt_at) == (False, FIRED)


def test_a_fire_and_its_rows_are_one_transaction(
    session: Session,
    session_factory: sessionmaker[Session],
    dollar_alert: Alert,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_notifier_row(session, "Phone", "sealed")

    def fails(*args: object, **kwargs: object) -> int:
        raise RuntimeError("no room")

    monkeypatch.setattr(alert_dispatch, "enqueue", fails)
    with pytest.raises(RuntimeError):
        record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")

    with session_factory() as other:
        stored = other.get_one(Alert, dollar_alert.id)
        assert (stored.status, stored.armed, stored.last_fired_at) == ("active", True, None)
        assert other.scalars(select(NotificationLog)).all() == []
    # And the session is left usable: the alert fires the next time.
    monkeypatch.undo()
    record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    assert len(session.scalars(select(NotificationLog)).all()) == 2


def test_what_a_webhook_is_sent(session: Session, dollar: Instrument, dollar_alert: Alert) -> None:
    add_notifier_row(session, "Hook", "sealed", kind="webhook")
    entry = record_fire(session, fired(dollar_alert, "412"), FIRED, LOCALE, source_name="Fake")
    hook = session.scalars(select(NotificationLog).where(NotificationLog.channel == "Hook")).one()
    assert hook.payload == {
        "event": "alert",
        "cause": "target_reached",
        "stock": {"symbol": "ZZZU", "name": "Made-up Dollar Co", "currency": "USD"},
        "alert": {
            "id": dollar_alert.id,
            "kind": "price",
            "direction": "rises_to",
            "percent": None,
        },
        "target": "400",
        "price": "412",
        "time": "2026-03-04T14:40:00+00:00",
        "note": "sell half",
        "link": f"/stocks/{dollar.id}",
        "title": entry.title,
        "body": entry.body,
    }


def test_a_webhooks_link_is_whole_when_the_address_is_known(
    session: Session, dollar: Instrument, dollar_alert: Alert
) -> None:
    add_notifier_row(session, "Hook", "sealed", kind="webhook")
    record_fire(
        session,
        fired(dollar_alert, "412"),
        FIRED,
        LOCALE,
        source_name="Fake",
        public_url="https://stocker.example",
    )
    hook = session.scalars(select(NotificationLog).where(NotificationLog.channel == "Hook")).one()
    assert hook.payload is not None
    assert hook.payload["link"] == f"https://stocker.example/stocks/{dollar.id}"


def test_a_link_is_whole_when_the_address_is_known() -> None:
    assert stock_link(3, "https://stocker.example") == "https://stocker.example/stocks/3"
    assert stock_link(3, None) == "/stocks/3"
    assert stock_link(None, None) is None
    assert stock_link(None, "https://stocker.example") is None


def test_source_name_is_required(session: Session, alert: Alert) -> None:
    with pytest.raises(TypeError):
        record_fire(session, fire_for(alert), NOW, LOCALE)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "direction,threshold", [("rises_to", "70.00"), ("falls_to", "76.00"), ("falls_to", "80.00")]
)
def test_alert_edited_after_it_was_evaluated_is_not_fired(
    session: Session,
    session_factory: sessionmaker[Session],
    alert: Alert,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
) -> None:
    fire = fire_for(alert)
    with session_factory() as other:
        edited = other.get_one(Alert, alert.id)
        edited.direction = direction
        edited.threshold = Decimal(threshold)
        other.commit()

    with pytest.raises(StaleEvaluation):
        record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")

    session.expire_all()
    assert alert.status == "active"
    assert alert.last_fired_at is None
    assert session.scalars(select(NotificationLog)).all() == []


def test_same_target_written_with_other_digits_is_not_an_edit(
    session: Session, alert: Alert
) -> None:
    fire = Fire(
        alert_id=alert.id,
        direction="rises_to",
        threshold=Decimal("76"),
        price=Decimal("76.40"),
        cause="target_reached",
        source="fake",
        as_of=QUOTED,
    )
    record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.status == "fired"


def test_record_fire_twice_raises_already_fired(session: Session, alert: Alert) -> None:
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    with pytest.raises(AlreadyFired):
        record_fire(session, fire_for(alert, "77.00"), NOW, LOCALE, source_name="Yahoo")
    assert len(session.scalars(select(NotificationLog)).all()) == 1
    session.expire_all()
    assert alert.status == "fired"


@pytest.mark.parametrize("status", ["paused", "fired"])
def test_record_fire_on_an_alert_that_is_not_active_changes_nothing(
    session: Session, alert: Alert, status: Literal["paused", "fired"]
) -> None:
    alert.status = status
    session.commit()
    with pytest.raises(AlreadyFired):
        record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.status == status
    assert alert.last_fired_at is None
    assert session.scalars(select(NotificationLog)).all() == []


def test_record_fire_on_a_followed_alert_whose_cost_is_not_known_changes_nothing(
    session: Session, session_factory: sessionmaker[Session], alert: Alert
) -> None:
    # Everything was sold between the judging and the writing: the target the price
    # met is no longer one the alert has.
    alert.kind = "pct_cost"
    alert.follow_pct = Decimal(20)
    session.commit()
    fire = dataclasses.replace(fire_for(alert), kind="pct_cost")
    with session_factory() as other:
        other.get_one(Alert, alert.id).target_known = False
        other.commit()
    with pytest.raises(AlreadyFired):
        record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert (alert.status, alert.armed, alert.last_fired_at) == ("active", True, None)
    assert session.scalars(select(NotificationLog)).all() == []


def test_record_fire_sees_a_change_made_by_another_session(
    session: Session, session_factory: sessionmaker[Session], alert: Alert
) -> None:
    assert alert.status == "active"  # loaded here, and now stale
    with session_factory() as other:
        other.get_one(Alert, alert.id).status = "paused"
        other.commit()
    with pytest.raises(AlreadyFired):
        record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")


def test_record_fire_on_a_deleted_alert_raises_already_fired(
    session: Session, alert: Alert
) -> None:
    fire = fire_for(alert)
    session.delete(alert)
    session.commit()
    with pytest.raises(AlreadyFired):
        record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")


def test_record_fire_refuses_a_session_with_unsaved_changes(session: Session, alert: Alert) -> None:
    fire = fire_for(alert)
    alert.note = "edited but not committed"
    with pytest.raises(OperationalError, match="within a transaction"):
        record_fire(session, fire, NOW, LOCALE, source_name="Yahoo")
    assert session.scalars(select(NotificationLog)).all() == []


async def test_a_firing_is_sent_to_every_place_and_each_row_says_so(
    session: Session, session_factory: sessionmaker[Session], settings: Settings, alert: Alert
) -> None:
    phone = FakeNotifier(channel="phone")
    email = FakeNotifier(channel="email")
    entry = record_fire(
        session, fire_for(alert), NOW, LOCALE, source_name="Yahoo", channels=places(phone, email)
    )
    # Nothing is sent by firing: it waits.
    assert phone.sent == [] and email.sent == []

    sent = await send_due(session_factory, settings, phone, email)

    assert sent == Sent(delivered=2, failed=0, given_up=0)
    assert phone.sent == [(entry.title, entry.body, None)]
    assert email.sent == [(entry.title, entry.body, None)]
    with session_factory() as other:
        rows = other.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
        assert [row.channel for row in rows] == ["in_app", "phone", "email"]
        for row in rows[1:]:
            assert row.delivered is True and row.error is None
            assert (row.attempts, row.next_attempt_at) == (1, None)
            assert (row.alert_id, row.sent_at) == (entry.alert_id, entry.sent_at)
            assert (row.title, row.body) == (entry.title, entry.body)
            assert (row.price, row.cause) == (entry.price, entry.cause)


async def test_failed_channel_is_logged_and_others_still_send(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
    alert: Alert,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = FakeNotifier(
        channel="phone",
        address=SECRET_ADDRESS,
        fail_with=DeliveryError(f"refused by {SECRET_ADDRESS}"),
    )
    good = FakeNotifier(channel="email")
    record_fire(
        session, fire_for(alert), NOW, LOCALE, source_name="Yahoo", channels=places(bad, good)
    )
    with caplog.at_level(logging.DEBUG):
        sent = await send_due(session_factory, settings, bad, good)
    assert sent == Sent(delivered=1, failed=1, given_up=0)
    session.expire_all()
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].delivered is False
    assert rows["phone"].error is not None
    assert "secret-topic" not in rows["phone"].error
    assert rows["phone"].error.startswith("DeliveryError: refused by")
    assert rows["email"].delivered is True and len(good.sent) == 1
    assert "secret-topic" not in caplog.text
    assert "phone" in caplog.text  # the failure itself is reported


async def test_address_without_its_scheme_is_redacted_too(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
    alert: Alert,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bad = FakeNotifier(
        channel="phone",
        address=SECRET_ADDRESS,
        fail_with=DeliveryError("could not reach ntfy.sh/secret-topic"),
    )
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo", channels=places(bad))
    with caplog.at_level(logging.DEBUG):
        await send_due(session_factory, settings, bad)
    session.expire_all()
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].error is not None and "secret-topic" not in rows["phone"].error
    assert "secret-topic" not in caplog.text


async def test_sending_never_raises_whatever_the_notifier_does(
    session: Session,
    session_factory: sessionmaker[Session],
    settings: Settings,
    alert: Alert,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken:
        channel = "phone"
        address: str | None = SECRET_ADDRESS

        async def send(
            self,
            title: str,
            body: str,
            *,
            url: str | None = None,
            payload: Mapping[str, Any] | None = None,
        ) -> None:
            raise RuntimeError(f"bug while talking to {SECRET_ADDRESS}")

    broken = Broken()
    good = FakeNotifier(channel="email")
    record_fire(
        session, fire_for(alert), NOW, LOCALE, source_name="Yahoo", channels=places(broken, good)
    )
    with caplog.at_level(logging.DEBUG):
        await send_due(session_factory, settings, broken, good)  # does not raise
    session.expire_all()
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].delivered is False
    assert rows["phone"].error is not None
    assert rows["phone"].error.startswith("RuntimeError: bug while talking to")
    assert "secret-topic" not in rows["phone"].error
    assert "secret-topic" not in caplog.text
    assert len(good.sent) == 1


def add_notifier_row(
    session: Session,
    name: str,
    address_sealed: str,
    kind: Literal["apprise", "webhook"] = "apprise",
    enabled: bool = True,
) -> NotifierRow:
    row = NotifierRow(
        user_id=1, kind=kind, name=name, address_sealed=address_sealed, enabled=enabled
    )
    session.add(row)
    session.commit()
    return row
