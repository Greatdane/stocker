import asyncio
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import Instrument, NotificationLog, NotifierKind
from stocker.db.models import Notifier as NotifierRow
from stocker.db.session import ensure_local_user
from stocker.domain.errors import DeliveryError
from stocker.providers.base import Notifier
from stocker.providers.fake import FakeNotifier
from stocker.providers.notify.apprise_notifier import AppriseNotifier
from stocker.providers.notify.webhook_notifier import WebhookNotifier
from stocker.secrets import seal
from stocker.services import outbox
from stocker.services.alert_dispatch import IN_APP_CHANNEL, Channel, enqueue
from stocker.services.outbox import (
    MAX_ATTEMPTS,
    RETRY_AFTER,
    Due,
    Resolve,
    Sent,
    SwitchedOff,
    build_notifier,
    claim_due,
    deliver_due_once,
    saved_notifiers,
)

WEBHOOK_ADDRESS = "https://ha.example/api/webhook/s3cr3t-token"
PUBLIC_URL = "https://stocker.example"
PAYLOAD: dict[str, Any] = {"event": "alert", "price": "76.40", "link": "/stocks/1"}


def at(time: str) -> datetime:
    """A moment of Wednesday 4 March 2026, UTC: "14:40" or "14:40:30"."""
    return datetime.fromisoformat(f"2026-03-04T{time}").replace(tzinfo=UTC)


FIRED = at("14:40")


class SetClock:
    def __init__(self, now: datetime = FIRED) -> None:
        self.moment = now

    def now(self) -> datetime:
        return self.moment


@pytest.fixture
def sf(session_factory: sessionmaker[Session]) -> sessionmaker[Session]:
    with session_factory.begin() as session:
        ensure_local_user(session)
        session.add(
            Instrument(
                kind="share",
                mic="XETR",
                ticker="VOW3",
                name="Volkswagen AG",
                quote_currency="EUR",
                quote_unit_scale=1,
                created_at=FIRED,
            )
        )
    return session_factory


@pytest.fixture
def clock() -> SetClock:
    return SetClock()


def fired(sf: sessionmaker[Session], *channels: Channel, instrument_id: int | None = 1) -> None:
    """A firing as ``record_fire`` leaves it: the in-app row, and a row for each channel."""
    with sf.begin() as session:
        entry = NotificationLog(
            instrument_id=instrument_id,
            sent_at=FIRED,
            cause="target_reached",
            channel=IN_APP_CHANNEL,
            title="Volkswagen AG reached €76.40",
            body="VOW3 rose to €76.40, at or above your target of €76.00.",
            delivered=True,
        )
        session.add(entry)
        enqueue(session, entry, channels, PAYLOAD)


def push(name: str = "phone") -> Channel:
    return Channel(None, name, "apprise")


def by_name(*notifiers: Notifier) -> Resolve:
    """The notifier a row's channel names, or none."""
    named = {notifier.channel: notifier for notifier in notifiers}
    return lambda due: named.get(due.channel)


def rows(sf: sessionmaker[Session], channel: str = "phone") -> list[NotificationLog]:
    with sf() as session:
        return list(
            session.scalars(
                select(NotificationLog)
                .where(NotificationLog.channel == channel)
                .order_by(NotificationLog.id)
            )
        )


def row(sf: sessionmaker[Session], channel: str = "phone") -> NotificationLog:
    (only,) = rows(sf, channel)
    return only


def save_notifier(
    sf: sessionmaker[Session], settings: Settings, kind: NotifierKind, name: str, address: str
) -> Channel:
    with sf.begin() as session:
        saved = NotifierRow(user_id=1, kind=kind, name=name, address_sealed=seal(address, settings))
        session.add(saved)
        session.flush()
        return Channel(saved.id, name, kind)


class Failing:
    """A notifier that never delivers, and remembers when it was asked to."""

    address: str | None = None

    def __init__(self, clock: SetClock, channel: str = "phone") -> None:
        self.channel = channel
        self._clock = clock
        self.tries: list[str] = []

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        self.tries.append(self._clock.now().strftime("%H:%M"))
        raise DeliveryError("The phone is off.")


class Hanging:
    """A notifier that never answers."""

    address: str | None = None

    def __init__(self, channel: str) -> None:
        self.channel = channel

    async def send(
        self,
        title: str,
        body: str,
        *,
        url: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> None:
        await asyncio.Event().wait()


def test_the_schedule_is_the_one_the_design_gives() -> None:
    # G27: 1 + 5 + 30 + 120 + 360 = 516 minutes, six tries.
    assert [int(wait.total_seconds()) // 60 for wait in RETRY_AFTER] == [1, 5, 30, 120, 360]
    assert sum(RETRY_AFTER, timedelta()) == timedelta(minutes=516)
    assert len(RETRY_AFTER) + 1 == MAX_ATTEMPTS == 6


async def test_what_is_due_is_sent_and_marked(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    phone = FakeNotifier("phone")
    sent = await deliver_due_once(sf, settings, clock, resolve=by_name(phone))
    assert sent == Sent(delivered=1, failed=0, given_up=0)
    assert [(title, body) for title, body, _url in phone.sent] == [
        (
            "Volkswagen AG reached €76.40",
            "VOW3 rose to €76.40, at or above your target of €76.00.",
        )
    ]
    stored = row(sf)
    assert stored.delivered and stored.attempts == 1
    assert stored.next_attempt_at is None and stored.error is None
    # And it is not sent again.
    clock.moment = at("23:59")
    assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(0, 0, 0)
    assert len(phone.sent) == 1


async def test_nothing_due_sends_nothing(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    phone = FakeNotifier("phone")
    clock.moment = at("14:39:59")
    assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(0, 0, 0)
    assert phone.sent == [] and row(sf).attempts == 0


async def test_the_in_app_row_is_never_sent(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf)
    asked: list[Due] = []
    in_app = FakeNotifier(IN_APP_CHANNEL)

    def resolve(due: Due) -> Notifier | None:
        asked.append(due)
        return in_app

    assert await deliver_due_once(sf, settings, clock, resolve=resolve) == Sent(0, 0, 0)
    assert claim_due(sf, at("23:59"), None) == []
    assert asked == [] and in_app.sent == []
    stored = row(sf, IN_APP_CHANNEL)
    assert stored.delivered and stored.attempts == 0 and stored.next_attempt_at is None


async def test_a_failure_is_tried_again_on_this_schedule(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    # G27.
    fired(sf, push())
    phone = Failing(clock)
    times = ["14:40", "14:41", "14:46", "15:16", "17:16", "23:16"]
    results: list[Sent] = []
    for time in times:
        clock.moment = at(time) - timedelta(minutes=1)
        assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(0, 0, 0)
        clock.moment = at(time)
        results.append(await deliver_due_once(sf, settings, clock, resolve=by_name(phone)))
    assert phone.tries == ["14:40", "14:41", "14:46", "15:16", "17:16", "23:16"]
    assert results == [Sent(0, 1, 0)] * 5 + [Sent(0, 0, 1)]
    stored = row(sf)
    assert stored.attempts == 6 and stored.next_attempt_at is None and not stored.delivered
    assert stored.error == "DeliveryError: The phone is off."
    assert at("23:16") - at("14:40") == timedelta(minutes=516)
    # Given up: never again.
    clock.moment = at("23:59:59")
    assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(0, 0, 0)
    assert len(phone.tries) == 6


async def test_a_second_try_that_arrives_ends_it(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    await deliver_due_once(sf, settings, clock, resolve=by_name(Failing(clock)))
    failed = row(sf)
    assert failed.attempts == 1 and failed.error is not None
    assert failed.next_attempt_at == at("14:41")
    phone = FakeNotifier("phone")
    clock.moment = at("14:41")
    assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(1, 0, 0)
    stored = row(sf)
    assert stored.attempts == 2 and stored.delivered
    assert stored.error is None and stored.next_attempt_at is None
    assert len(phone.sent) == 1


async def test_a_claimed_row_that_was_never_sent_is_tried_again(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    # Review Focus 2.
    fired(sf, push())
    (claimed,) = claim_due(sf, at("14:40"), None)  # and then the app stops
    assert claimed.attempt == 1
    phone = FakeNotifier("phone")
    clock.moment = at("14:40:30")
    assert (await deliver_due_once(sf, settings, clock, resolve=by_name(phone))).delivered == 0
    assert phone.sent == []
    clock.moment = at("14:41")
    assert (await deliver_due_once(sf, settings, clock, resolve=by_name(phone))).delivered == 1
    assert len(phone.sent) == 1
    assert len(rows(sf, IN_APP_CHANNEL)) == 1 and len(rows(sf)) == 1
    assert row(sf).attempts == 2 and row(sf).delivered


async def test_two_runs_at_once_send_a_row_once(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    phone = FakeNotifier("phone")
    first, second = await asyncio.gather(
        deliver_due_once(sf, settings, clock, resolve=by_name(phone)),
        deliver_due_once(sf, settings, clock, resolve=by_name(phone)),
    )
    assert len(phone.sent) == 1
    assert first.delivered + second.delivered == 1
    assert row(sf).attempts == 1


async def test_a_slow_notifier_times_out_and_holds_nobody_up(
    sf: sessionmaker[Session], clock: SetClock, settings: Settings
) -> None:
    quick_to_give_up = settings.model_copy(update={"notify_timeout_seconds": 1})
    fired(sf, push("slow"), push("phone"))
    phone = FakeNotifier("phone")
    sent = await asyncio.wait_for(
        deliver_due_once(sf, quick_to_give_up, clock, resolve=by_name(Hanging("slow"), phone)),
        timeout=10,
    )
    assert sent == Sent(delivered=1, failed=1, given_up=0)
    assert len(phone.sent) == 1 and row(sf, "phone").delivered
    slow = row(sf, "slow")
    assert not slow.delivered and slow.error == "TimeoutError"
    assert slow.next_attempt_at == at("14:41")


async def test_a_removed_notifier_is_given_up_on(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    channel = save_notifier(sf, settings, "apprise", "phone", "ntfy://ntfy.example/quiet-topic")
    fired(sf, channel)
    with sf.begin() as session:
        session.execute(delete(NotifierRow))
    async with httpx.AsyncClient() as http:
        sent = await deliver_due_once(
            sf, settings, clock, resolve=saved_notifiers(sf, settings, http)
        )
    assert sent == Sent(delivered=0, failed=0, given_up=1)
    stored = row(sf)
    assert not stored.delivered and stored.next_attempt_at is None
    assert stored.error == "The place this was to be sent to is gone."


async def test_a_switched_off_notifier_is_given_up_on(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    channel = save_notifier(sf, settings, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, channel)
    with sf.begin() as session:
        session.execute(update(NotifierRow).values(enabled=False))
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        resolve = saved_notifiers(sf, settings, http)
        sent = await deliver_due_once(sf, settings, clock, resolve=resolve)
        assert sent == Sent(delivered=0, failed=0, given_up=1)
        stored = row(sf, "house")
        assert not stored.delivered and stored.next_attempt_at is None and stored.attempts == 1
        assert stored.error == "The place this was to be sent to is switched off."
        # Switched on again, it is not sent after all: it was given up.
        with sf.begin() as session:
            session.execute(update(NotifierRow).values(enabled=True))
        clock.moment = at("23:59")
        assert await deliver_due_once(sf, settings, clock, resolve=resolve) == Sent(0, 0, 0)
    assert seen == []


def test_the_resolver_says_a_switched_off_notifier_is_switched_off(
    sf: sessionmaker[Session], settings: Settings
) -> None:
    channel = save_notifier(sf, settings, "apprise", "phone", "ntfy://ntfy.example/quiet-topic")
    fired(sf, channel)
    with sf.begin() as session:
        session.execute(update(NotifierRow).values(enabled=False))
    (due,) = claim_due(sf, FIRED, None)
    with pytest.raises(SwitchedOff) as raised:
        saved_notifiers(sf, settings, httpx.AsyncClient())(due)
    assert "ntfy" not in str(raised.value)


async def test_an_address_that_cannot_be_unsealed_is_a_failed_try(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sealed_with = settings.model_copy(update={"secret_key": "the key it was sealed with"})
    channel = save_notifier(sf, sealed_with, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, channel)
    # The app is started with no key.
    async with httpx.AsyncClient() as http:
        sent = await deliver_due_once(
            sf, settings, clock, resolve=saved_notifiers(sf, settings, http)
        )
    assert sent == Sent(delivered=0, failed=1, given_up=0)
    stored = row(sf, "house")
    assert not stored.delivered and stored.attempts == 1
    assert stored.next_attempt_at == at("14:41")
    assert stored.error == "SecretError"
    assert "house" in caplog.text and "SecretError" in caplog.text
    assert "s3cr3t" not in caplog.text and "ha.example" not in caplog.text


async def test_a_wrong_key_put_right_lets_what_waited_be_sent(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    right = settings.model_copy(update={"secret_key": "the key it was sealed with"})
    wrong = settings.model_copy(update={"secret_key": "another key"})
    channel = save_notifier(sf, right, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, channel)
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        for time in ("14:40", "14:41"):
            clock.moment = at(time)
            sent = await deliver_due_once(
                sf, wrong, clock, resolve=saved_notifiers(sf, wrong, http)
            )
            assert sent == Sent(delivered=0, failed=1, given_up=0)
        assert seen == [] and row(sf, "house").next_attempt_at == at("14:46")
        # Restarted with the right key: sent at its next time.
        clock.moment = at("14:46")
        sent = await deliver_due_once(sf, right, clock, resolve=saved_notifiers(sf, right, http))
    assert sent == Sent(delivered=1, failed=0, given_up=0)
    assert [str(request.url) for request in seen] == [WEBHOOK_ADDRESS]
    stored = row(sf, "house")
    assert stored.delivered and stored.attempts == 3
    assert stored.error is None and stored.next_attempt_at is None


async def test_an_address_that_can_never_be_unsealed_is_given_up_after_the_last_try(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    sealed_with = settings.model_copy(update={"secret_key": "the key it was sealed with"})
    fired(sf, save_notifier(sf, sealed_with, "apprise", "phone", "ntfy://ntfy.example/topic"))
    results: list[Sent] = []
    async with httpx.AsyncClient() as http:
        resolve = saved_notifiers(sf, settings, http)
        for time in ["14:40", "14:41", "14:46", "15:16", "17:16", "23:16"]:
            clock.moment = at(time)
            results.append(await deliver_due_once(sf, settings, clock, resolve=resolve))
    assert results == [Sent(0, 1, 0)] * 5 + [Sent(0, 0, 1)]
    stored = row(sf)
    assert stored.attempts == 6 and stored.next_attempt_at is None and not stored.delivered
    assert stored.error == "SecretError"


async def test_the_saved_notifiers_are_built_from_their_rows(
    sf: sessionmaker[Session], settings: Settings
) -> None:
    sealing = settings.model_copy(update={"secret_key": "a passphrase"})
    phone = save_notifier(sf, sealing, "apprise", "phone", "ntfy://ntfy.example/quiet-topic")
    house = save_notifier(sf, sealing, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, phone, house, push("nowhere"))
    async with httpx.AsyncClient() as http:
        resolve = saved_notifiers(sf, sealing, http)
        first, second, third = claim_due(sf, FIRED, None)
        built = await asyncio.to_thread(lambda: [resolve(first), resolve(second), resolve(third)])
    assert isinstance(built[0], AppriseNotifier)
    assert (built[0].channel, built[0].address) == ("phone", "ntfy://ntfy.example/quiet-topic")
    assert isinstance(built[1], WebhookNotifier)
    assert (built[1].channel, built[1].address) == ("house", WEBHOOK_ADDRESS)
    # A row that names no saved notifier has nowhere to go.
    assert built[2] is None


def test_a_notifier_is_built_for_its_kind() -> None:
    http = httpx.AsyncClient()
    assert isinstance(build_notifier("apprise", "phone", "ntfy://x/y", http), AppriseNotifier)
    hook = build_notifier("webhook", "house", WEBHOOK_ADDRESS, http)
    assert isinstance(hook, WebhookNotifier) and hook.channel == "house"


async def test_a_webhook_is_sent_its_payload(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    channel = save_notifier(sf, settings, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, channel, push())
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    phone = FakeNotifier("phone")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        saved = saved_notifiers(sf, settings, http)
        sent = await deliver_due_once(
            sf,
            settings,
            clock,
            resolve=lambda due: phone if due.channel == "phone" else saved(due),
        )
    assert sent == Sent(2, 0, 0)
    assert [str(request.url) for request in seen] == [WEBHOOK_ADDRESS]
    assert httpx.Response(200, content=seen[0].content).json() == PAYLOAD
    # A push is sent the words and no payload.
    assert phone.payloads == [None]
    assert row(sf, "house").delivered


async def test_a_webhooks_address_never_reaches_the_log(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock, caplog: pytest.LogCaptureFixture
) -> None:
    # Review Focus 5.
    caplog.set_level(logging.DEBUG)
    channel = save_notifier(sf, settings, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, channel)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(500, text=str(request.url)))
    ) as http:
        sent = await deliver_due_once(
            sf, settings, clock, resolve=saved_notifiers(sf, settings, http)
        )
    assert sent == Sent(0, 1, 0)
    stored = row(sf, "house")
    assert stored.error == "DeliveryError: The webhook answered 500."
    assert "s3cr3t" not in stored.error and "ha.example" not in stored.error
    assert "s3cr3t" not in caplog.text and "ha.example" not in caplog.text
    assert "house" in caplog.text and "DeliveryError" in caplog.text


async def test_an_error_that_names_the_address_is_stored_without_it(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    fired(sf, push())
    phone = FakeNotifier(
        "phone",
        address=WEBHOOK_ADDRESS,
        fail_with=DeliveryError(f"could not post to {WEBHOOK_ADDRESS}"),
    )
    await deliver_due_once(sf, settings, clock, resolve=by_name(phone))
    error = row(sf).error
    assert error is not None and error.startswith("DeliveryError: could not post to ")
    assert "s3cr3t" not in error and "ha.example" not in error
    assert "s3cr3t" not in caplog.text and "ha.example" not in caplog.text


async def test_a_push_carries_a_link_when_the_address_is_known(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    phone = FakeNotifier("phone")
    known = settings.model_copy(update={"public_url": PUBLIC_URL})
    await deliver_due_once(sf, known, clock, resolve=by_name(phone))
    assert phone.sent[0][2] == "https://stocker.example/stocks/1"


async def test_a_push_carries_no_link_when_the_address_is_not_known(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    fired(sf, push())
    phone = FakeNotifier("phone")
    await deliver_due_once(sf, settings, clock, resolve=by_name(phone))
    assert phone.sent[0][2] is None


def test_what_is_claimed_says_what_to_send(sf: sessionmaker[Session], settings: Settings) -> None:
    house = save_notifier(sf, settings, "webhook", "house", WEBHOOK_ADDRESS)
    fired(sf, push(), house)
    fired(sf, push("tablet"), instrument_id=None)
    phone, hook, tablet = claim_due(sf, FIRED, PUBLIC_URL)
    assert (phone.channel, phone.notifier_id, phone.payload) == ("phone", None, None)
    assert phone.title == "Volkswagen AG reached €76.40"
    assert phone.body == "VOW3 rose to €76.40, at or above your target of €76.00."
    assert phone.link == "https://stocker.example/stocks/1" and phone.attempt == 1
    assert (hook.channel, hook.notifier_id, hook.payload) == ("house", house.notifier_id, PAYLOAD)
    # A notice about no stock has no page to link to.
    assert tablet.link is None
    assert phone.id < hook.id < tablet.id
    # Claimed, so not due again until a minute has passed.
    assert claim_due(sf, FIRED + timedelta(seconds=59), PUBLIC_URL) == []
    (again, *_rest) = claim_due(sf, FIRED + timedelta(seconds=60), None)
    assert again.attempt == 2 and again.link == "/stocks/1"


async def test_a_row_deleted_while_it_is_sent_changes_nothing(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock
) -> None:
    # Ruling 114.
    fired(sf, push(), push("tablet"))

    class Deleting(FakeNotifier):
        async def send(
            self,
            title: str,
            body: str,
            *,
            url: str | None = None,
            payload: Mapping[str, Any] | None = None,
        ) -> None:
            def remove() -> None:
                with sf.begin() as session:
                    session.execute(
                        delete(NotificationLog).where(NotificationLog.channel == "phone")
                    )

            await asyncio.to_thread(remove)
            await super().send(title, body, url=url, payload=payload)

    tablet = FakeNotifier("tablet")
    sent = await deliver_due_once(sf, settings, clock, resolve=by_name(Deleting("phone"), tablet))
    assert sent.delivered == 2
    assert rows(sf) == [] and row(sf, "tablet").delivered


async def test_a_resolver_that_fails_costs_a_try_and_raises_nothing(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock, caplog: pytest.LogCaptureFixture
) -> None:
    fired(sf, push(), push("tablet"))
    tablet = FakeNotifier("tablet")

    def resolve(due: Due) -> Notifier | None:
        if due.channel == "phone":
            raise RuntimeError(f"no luck with {WEBHOOK_ADDRESS}")
        return tablet

    assert await deliver_due_once(sf, settings, clock, resolve=resolve) == Sent(1, 1, 0)
    stored = row(sf)
    assert stored.error == "RuntimeError" and stored.next_attempt_at == at("14:41")
    assert "s3cr3t" not in caplog.text


async def test_a_database_that_cannot_be_read_raises_nothing(
    sf: sessionmaker[Session], settings: Settings, clock: SetClock, caplog: pytest.LogCaptureFixture
) -> None:
    fired(sf, push())
    with sf.begin() as session:
        session.execute(text("ALTER TABLE notification_log RENAME TO elsewhere"))
    phone = FakeNotifier("phone")
    assert await deliver_due_once(sf, settings, clock, resolve=by_name(phone)) == Sent(0, 0, 0)
    assert phone.sent == []
    assert "OperationalError" in caplog.text and "notification_log" not in caplog.text


async def test_a_result_that_cannot_be_stored_raises_nothing(
    sf: sessionmaker[Session],
    settings: Settings,
    clock: SetClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fired(sf, push())

    def fail(*_args: object) -> None:
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(outbox, "_record", fail)
    phone = FakeNotifier("phone")
    sent = await deliver_due_once(sf, settings, clock, resolve=by_name(phone))
    # It was sent; that it could not be written down means it is sent again in a minute.
    assert sent == Sent(1, 0, 0) and len(phone.sent) == 1
    assert row(sf).next_attempt_at == at("14:41")
    assert "RuntimeError" in caplog.text and "disk" not in caplog.text
