import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Alert, Instrument, NotificationLog, User
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import DeliveryError
from stocker.providers.fake import FakeNotifier
from stocker.providers.registry import Credit
from stocker.secrets import seal
from stocker.services.alert_dispatch import (
    AlreadyFired,
    StaleEvaluation,
    deliver,
    load_notifiers,
    record_fire,
)
from stocker.services.alert_eval import Fire

CREATED = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
QUOTED = datetime(2026, 3, 4, 11, 58, tzinfo=UTC)
NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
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


async def test_a_credit_is_sent_to_every_notifier(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Nobody", credit=CREDIT)
    phone, desk = FakeNotifier(channel="phone"), FakeNotifier(channel="desk")
    await deliver(session, entry, [phone, desk])
    for notifier in (phone, desk):
        (sent,) = notifier.sent
        assert sent[1].endswith("Prices by Nobody (https://example.invalid)")
    rows = session.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
    assert [row.channel for row in rows] == ["in_app", "phone", "desk"]
    assert all("Prices by Nobody (https://example.invalid)" in row.body for row in rows)


def test_times_are_shown_in_the_given_time_zone(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, LOCALE, "Europe/Berlin", source_name="Yahoo")
    assert "at 4 Mar 2026, 12:58 CET." in entry.body


def test_message_follows_the_locale(session: Session, alert: Alert) -> None:
    entry = record_fire(session, fire_for(alert), NOW, "de_DE", source_name="Yahoo")
    assert entry.title == "Volkswagen AG reached 76,40\xa0€"


def test_alert_that_keeps_alerting_is_spent_too(session: Session, instrument: Instrument) -> None:
    alert = add_alert(session, instrument, after_fire="keep")
    record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    session.expire_all()
    assert alert.status == "fired"
    assert alert.last_fired_at == NOW
    assert alert.after_fire == "keep"  # the choice is kept for when re-arming exists
    with pytest.raises(AlreadyFired):
        record_fire(session, fire_for(alert), NOW, LOCALE, source_name="Yahoo")
    assert len(session.scalars(select(NotificationLog)).all()) == 1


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


async def test_deliver_sends_to_every_notifier_and_logs_each(
    session: Session, entry: NotificationLog
) -> None:
    phone = FakeNotifier(channel="phone")
    email = FakeNotifier(channel="email")
    await deliver(session, entry, [phone, email])

    assert phone.sent == [(entry.title, entry.body, None)]
    assert email.sent == [(entry.title, entry.body, None)]
    rows = session.scalars(select(NotificationLog).order_by(NotificationLog.id)).all()
    assert [row.channel for row in rows] == ["in_app", "phone", "email"]
    for row in rows[1:]:
        assert row.delivered is True and row.error is None
        assert (row.alert_id, row.sent_at) == (entry.alert_id, entry.sent_at)
        assert (row.title, row.body) == (entry.title, entry.body)
        assert (row.price, row.cause) == (entry.price, entry.cause)


async def test_deliver_commits(
    session: Session, session_factory: sessionmaker[Session], entry: NotificationLog
) -> None:
    await deliver(session, entry, [FakeNotifier(channel="phone")])
    with session_factory() as other:
        assert len(other.scalars(select(NotificationLog)).all()) == 2


async def test_failed_channel_is_logged_and_others_still_send(
    session: Session, entry: NotificationLog, caplog: pytest.LogCaptureFixture
) -> None:
    bad = FakeNotifier(
        channel="phone",
        address=SECRET_ADDRESS,
        fail_with=DeliveryError(f"refused by {SECRET_ADDRESS}"),
    )
    good = FakeNotifier(channel="email")
    with caplog.at_level(logging.DEBUG):
        await deliver(session, entry, [bad, good])
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].delivered is False
    assert rows["phone"].error is not None
    assert "secret-topic" not in rows["phone"].error
    assert rows["phone"].error.startswith("DeliveryError: refused by")
    assert rows["email"].delivered is True and len(good.sent) == 1
    assert "secret-topic" not in caplog.text
    assert "phone" in caplog.text  # the failure itself is reported


async def test_address_without_its_scheme_is_redacted_too(
    session: Session, entry: NotificationLog, caplog: pytest.LogCaptureFixture
) -> None:
    bad = FakeNotifier(
        channel="phone",
        address=SECRET_ADDRESS,
        fail_with=DeliveryError("could not reach ntfy.sh/secret-topic"),
    )
    await deliver(session, entry, [bad])
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].error is not None and "secret-topic" not in rows["phone"].error
    assert "secret-topic" not in caplog.text


async def test_deliver_never_raises_whatever_the_notifier_does(
    session: Session, entry: NotificationLog, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        channel = "phone"
        address: str | None = SECRET_ADDRESS

        async def send(self, title: str, body: str, *, url: str | None = None) -> None:
            raise RuntimeError(f"bug while talking to {SECRET_ADDRESS}")

    good = FakeNotifier(channel="email")
    await deliver(session, entry, [Broken(), good])
    rows = {r.channel: r for r in session.scalars(select(NotificationLog)).all()}
    assert rows["phone"].delivered is False
    assert rows["phone"].error is not None
    assert rows["phone"].error.startswith("RuntimeError: bug while talking to")
    assert "secret-topic" not in rows["phone"].error
    assert "secret-topic" not in caplog.text
    assert len(good.sent) == 1


async def test_log_row_that_cannot_be_saved_does_not_stop_the_other_notifiers(
    session: Session,
    entry: NotificationLog,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    phone = FakeNotifier(channel="phone", address=SECRET_ADDRESS)
    email = FakeNotifier(channel="email")
    real_commit = session.commit
    commits = 0

    def commit_failing_once() -> None:
        nonlocal commits
        commits += 1
        if commits == 1:
            raise OperationalError("INSERT", {"address": SECRET_ADDRESS}, Exception("locked"))
        real_commit()

    monkeypatch.setattr(session, "commit", commit_failing_once)

    await deliver(session, entry, [phone, email])  # does not raise

    assert len(phone.sent) == 1 and len(email.sent) == 1
    channels = session.scalars(select(NotificationLog.channel).order_by(NotificationLog.id)).all()
    assert channels == ["in_app", "email"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "phone" in warnings[0].getMessage()
    assert "secret-topic" not in caplog.text


def add_notifier_row(
    session: Session,
    name: str,
    address_sealed: str,
    kind: Literal["apprise", "webhook"] = "apprise",
    enabled: bool = True,
) -> None:
    session.add(
        NotifierRow(user_id=1, kind=kind, name=name, address_sealed=address_sealed, enabled=enabled)
    )
    session.commit()


def test_load_notifiers_unseals_enabled_apprise_rows(
    session: Session, user: User, settings: Settings
) -> None:
    keyed = settings.model_copy(update={"secret_key": "a long passphrase"})
    add_notifier_row(session, "phone", seal("ntfy://ntfy.example/one", keyed))
    add_notifier_row(session, "off", seal("ntfy://ntfy.example/two", keyed), enabled=False)
    add_notifier_row(session, "hook", seal("https://hooks.example/x", keyed), kind="webhook")
    add_notifier_row(session, "email", seal("mailto://someone.example", keyed))

    notifiers = load_notifiers(session, keyed)

    assert [(n.channel, n.address) for n in notifiers] == [
        ("phone", "ntfy://ntfy.example/one"),
        ("email", "mailto://someone.example"),
    ]


def test_load_notifiers_skips_a_row_it_cannot_unseal(
    session: Session, user: User, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    keyed = settings.model_copy(update={"secret_key": "a long passphrase"})
    lost = seal("ntfy://ntfy.example/quiet-topic", keyed)
    add_notifier_row(session, "phone", lost)
    add_notifier_row(session, "email", seal("mailto://someone.example", settings))

    with caplog.at_level(logging.DEBUG):
        notifiers = load_notifiers(session, settings)  # no key any more

    assert [n.channel for n in notifiers] == ["email"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "phone" in warnings[0].getMessage()
    assert lost not in caplog.text
    assert lost.removeprefix("fernet:") not in caplog.text
    assert "someone.example" not in caplog.text
