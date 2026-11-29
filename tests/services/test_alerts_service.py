"""The one writer of alerts: what it stores, what an edit moves, and what it refuses.

Every symbol, price and split is made up.
"""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import money_data
import pytest
from sqlalchemy.orm import Session
from stored_data import MAIN

from stocker.db.models import Alert, Instrument, NotificationLog
from stocker.domain.exact import MAX_PLACES
from stocker.domain.types import Split
from stocker.services.alert_dispatch import IN_APP_CHANNEL
from stocker.services.alerts import (
    MAX_NOTE_LENGTH,
    AlertError,
    Followed,
    NewAlert,
    create_alert,
    delete_alerts,
    edit_alert,
    follow_cost,
    restore_firing,
    restore_target,
    set_status,
)
from stocker.services.splits import rescale_alerts

D = Decimal
XNYS_ZONE = ZoneInfo("America/New_York")


def utc(written: str) -> datetime:
    return datetime.strptime(written, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)


TYPED = utc("2026-03-03 10:00")
EDITED = utc("2026-03-05 10:00")


def three_for_one(ex_date: date) -> Split:
    return Split(ex_date=ex_date, ratio_from=1, ratio_to=3, source=MAIN)


def as_new(alert: Alert) -> NewAlert:
    """The alert as the form that edits it would send it back, nothing changed."""
    return NewAlert(
        instrument_id=alert.instrument_id,
        kind=alert.kind,
        direction=alert.direction,
        threshold=alert.threshold,
        follow_pct=alert.follow_pct,
        portfolio_id=alert.portfolio_id,
        after_fire=alert.after_fire,
        rearm_margin_pct=alert.rearm_margin_pct,
        cooldown_minutes=alert.cooldown_minutes,
        note=alert.note,
    )


@pytest.fixture
def share(session: Session) -> Instrument:
    return money_data.instrument(session, mic="XNYS")


def rises_to(share: Instrument, threshold: str = "300") -> NewAlert:
    return NewAlert(
        instrument_id=share.id, kind="price", direction="rises_to", threshold=D(threshold)
    )


def split_after_typing(session: Session, share: Instrument) -> Alert:
    """G8: typed 300 on 3 March, 3-for-1 on 4 March, rescaled."""
    alert = create_alert(session, rises_to(share), TYPED)
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 4)) == 1
    return alert


# --- making one ---------------------------------------------------------------------------


def test_a_new_alert_keeps_what_was_typed_and_when(session: Session, share: Instrument) -> None:
    new = replace(rises_to(share, "76.5"), after_fire="keep", note="  half  ")
    alert = create_alert(session, new, TYPED)
    session.expire_all()
    assert alert.id is not None
    assert (alert.threshold, alert.original_threshold) == (D("76.5"), D("76.5"))
    assert alert.target_typed_at == alert.created_at == TYPED
    assert alert.armed and alert.target_known
    assert (alert.status, alert.last_fired_at, alert.split_adjusted_through) == (
        "active",
        None,
        None,
    )
    assert (alert.kind, alert.direction, alert.after_fire) == ("price", "rises_to", "keep")
    assert (alert.rearm_margin_pct, alert.cooldown_minutes, alert.note) == (D(2), 60, "half")


def test_each_kind_can_be_made(session: Session, share: Instrument) -> None:
    portfolio = money_data.portfolio(session)
    day = NewAlert(instrument_id=share.id, kind="pct_day", direction="moves", threshold=D(5))
    cost = NewAlert(
        instrument_id=share.id,
        kind="pct_cost",
        direction="falls_to",
        threshold=D(54),
        follow_pct=D(10),
        portfolio_id=portfolio.id,
    )
    made = [create_alert(session, new, TYPED) for new in (day, cost)]
    session.expire_all()
    assert [(alert.kind, alert.threshold, alert.follow_pct) for alert in made] == [
        ("pct_day", D(5), None),
        ("pct_cost", D(54), D(10)),
    ]
    assert made[1].portfolio_id == portfolio.id


def test_an_alert_on_no_instrument_is_a_lookup_error(session: Session) -> None:
    new = NewAlert(instrument_id=999, kind="price", direction="rises_to", threshold=D(1))
    with pytest.raises(LookupError):
        create_alert(session, new, TYPED)


# --- editing one --------------------------------------------------------------------------


def test_g8_a_split_after_the_typed_day_scales_and_a_corrected_one_scales_again(
    session: Session, share: Instrument
) -> None:
    alert = split_after_typing(session, share)
    assert (alert.threshold, alert.original_threshold) == (D("100"), D("300"))
    corrected = Split(ex_date=date(2026, 3, 4), ratio_from=1, ratio_to=4, source=MAIN)
    assert rescale_alerts(session, share.id, [corrected], XNYS_ZONE, date(2026, 3, 4)) == 1
    assert (alert.threshold, alert.original_threshold) == (D("75"), D("300"))


def test_editing_the_note_leaves_a_scaled_target_alone(session: Session, share: Instrument) -> None:
    alert = split_after_typing(session, share)
    edited = replace(
        as_new(alert), note="half", after_fire="keep", rearm_margin_pct=D(5), cooldown_minutes=30
    )
    edit_alert(session, alert.id, edited, EDITED)
    session.flush()
    session.expire_all()
    assert (alert.threshold, alert.original_threshold) == (D("100"), D("300"))
    assert alert.target_typed_at == TYPED
    assert alert.split_adjusted_through == date(2026, 3, 4)
    assert (alert.note, alert.after_fire, alert.rearm_margin_pct, alert.cooldown_minutes) == (
        "half",
        "keep",
        D(5),
        30,
    )
    # And the split still counts for it.
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 5)) == 0
    assert alert.threshold == D("100")


def test_editing_the_target_sets_what_was_typed_and_its_day_together(
    session: Session, share: Instrument
) -> None:
    alert = split_after_typing(session, share)
    edit_alert(session, alert.id, replace(as_new(alert), threshold=D("120")), EDITED)
    assert alert.split_adjusted_through is None and alert.target_typed_at == EDITED
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 5)) == 0
    session.flush()
    session.expire_all()
    # Not 40 = 120 / 3: the split came before the day 120 was typed.
    assert (alert.threshold, alert.original_threshold) == (D("120"), D("120"))
    assert alert.split_adjusted_through is None
    assert alert.created_at == TYPED


def test_an_edit_that_does_not_change_the_target_leaves_a_waiting_alert_waiting(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert.armed, alert.target_known, alert.last_fired_at = False, False, EDITED
    edit_alert(session, alert.id, replace(as_new(alert), note="still"), EDITED)
    assert (alert.armed, alert.target_known, alert.last_fired_at) == (False, False, EDITED)


def test_an_edited_target_arms_an_alert_that_was_waiting(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert.armed, alert.target_known, alert.last_fired_at = False, False, TYPED
    edit_alert(session, alert.id, replace(as_new(alert), threshold=D("320")), EDITED)
    assert alert.armed and alert.target_known
    assert (alert.threshold, alert.original_threshold) == (D("320"), D("320"))
    # An edit never says it has not fired, nor switches it on or off.
    assert (alert.last_fired_at, alert.status) == (TYPED, "active")


def test_switching_direction_is_a_change_of_target(session: Session, share: Instrument) -> None:
    alert = split_after_typing(session, share)
    alert.armed = False
    edit_alert(session, alert.id, replace(as_new(alert), direction="falls_to"), EDITED)
    # The 100 the form showed is what was typed now.
    assert (alert.direction, alert.threshold, alert.original_threshold) == (
        "falls_to",
        D("100"),
        D("100"),
    )
    assert (alert.target_typed_at, alert.split_adjusted_through, alert.armed) == (
        EDITED,
        None,
        True,
    )


def test_another_kind_or_another_percent_from_cost_is_a_change_of_target(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, rises_to(share, "5"), TYPED)
    edit_alert(session, alert.id, replace(as_new(alert), kind="pct_day", direction="moves"), EDITED)
    assert (alert.kind, alert.direction, alert.target_typed_at) == ("pct_day", "moves", EDITED)

    portfolio = money_data.portfolio(session)
    follow = NewAlert(
        instrument_id=share.id,
        kind="pct_cost",
        direction="rises_to",
        threshold=D(60),
        follow_pct=D(20),
    )
    following = create_alert(session, follow, TYPED)
    following.armed = False
    edit_alert(session, following.id, replace(follow, follow_pct=D(25)), EDITED)
    assert (following.follow_pct, following.armed, following.target_typed_at) == (
        D(25),
        True,
        EDITED,
    )
    following.armed = False
    later = utc("2026-03-06 10:00")
    scoped = replace(follow, follow_pct=D(25), portfolio_id=portfolio.id)
    edit_alert(session, following.id, scoped, later)
    assert (following.portfolio_id, following.armed, following.target_typed_at) == (
        portfolio.id,
        True,
        later,
    )


def test_an_edit_that_is_refused_changes_nothing(session: Session, share: Instrument) -> None:
    alert = create_alert(session, rises_to(share), TYPED)
    with pytest.raises(AlertError):
        edit_alert(session, alert.id, replace(as_new(alert), threshold=D(0), note="new"), EDITED)
    assert (alert.threshold, alert.note, alert.target_typed_at) == (D("300"), "", TYPED)


def test_an_alert_is_never_moved_to_another_stock(session: Session, share: Instrument) -> None:
    alert = create_alert(session, rises_to(share), TYPED)
    other = money_data.instrument(session, ticker="ZZZP")
    with pytest.raises(ValueError, match="another instrument"):
        edit_alert(session, alert.id, replace(as_new(alert), instrument_id=other.id), EDITED)
    assert alert.instrument_id == share.id


def test_editing_an_alert_that_is_gone_is_a_lookup_error(
    session: Session, share: Instrument
) -> None:
    with pytest.raises(LookupError):
        edit_alert(session, 999, rises_to(share), EDITED)


# --- a split ------------------------------------------------------------------------------


def test_a_split_moves_no_percentage(session: Session, share: Instrument) -> None:
    day = create_alert(
        session,
        NewAlert(instrument_id=share.id, kind="pct_day", direction="moves", threshold=D(5)),
        TYPED,
    )
    cost = create_alert(
        session,
        NewAlert(
            instrument_id=share.id,
            kind="pct_cost",
            direction="rises_to",
            threshold=D(60),
            follow_pct=D(20),
        ),
        TYPED,
    )
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 5)) == 0
    for alert, threshold in ((day, D(5)), (cost, D(60))):
        assert (alert.threshold, alert.original_threshold) == (threshold, threshold)
        assert alert.split_adjusted_through is None
    assert cost.follow_pct == D(20)


def test_g29_forty_after_a_three_for_one_is_kept_to_six_places(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, rises_to(share, "40"), TYPED)
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 4)) == 1
    assert (alert.threshold, alert.original_threshold) == (D("13.333333"), D("40"))


def test_the_typed_day_is_the_day_at_the_exchange(session: Session, share: Instrument) -> None:
    alert = create_alert(session, rises_to(share), utc("2026-03-02 15:00"))
    # 02:00 UTC on 4 March is still 3 March in New York: typed before the split began.
    edit_alert(
        session, alert.id, replace(as_new(alert), threshold=D("120")), utc("2026-03-04 02:00")
    )
    split = three_for_one(date(2026, 3, 4))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 4)) == 1
    assert (alert.threshold, alert.original_threshold) == (D("40"), D("120"))


# --- pausing, resuming and switching back on ----------------------------------------------


def test_pausing_and_resuming(session: Session, share: Instrument) -> None:
    alert = create_alert(session, rises_to(share), TYPED)
    assert set_status(session, alert.id, "pause") is alert
    assert alert.status == "paused"
    set_status(session, alert.id, "resume")
    assert (alert.status, alert.armed) == ("active", True)


def test_resuming_one_that_keeps_alerting_leaves_it_waiting(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert.armed = False
    set_status(session, alert.id, "pause")
    set_status(session, alert.id, "resume")
    # A pause is no way round the move back that it waits for.
    assert (alert.status, alert.armed) == ("active", False)


def test_resuming_one_changed_to_fire_once_while_it_waited_leaves_it_waiting(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert.armed, alert.last_fired_at = False, TYPED
    edit_alert(session, alert.id, replace(as_new(alert), after_fire="spend"), EDITED)
    assert (alert.after_fire, alert.armed) == ("spend", False)
    set_status(session, alert.id, "pause")
    set_status(session, alert.id, "resume")
    # Armed, it would fire again at once at the target it has just fired at.
    assert (alert.status, alert.armed) == ("active", False)


@pytest.mark.parametrize("after_fire", ["spend", "keep"])
def test_switching_a_fired_alert_back_on_arms_it(
    session: Session, share: Instrument, after_fire: str
) -> None:
    alert = create_alert(session, rises_to(share), TYPED)
    alert.after_fire = "keep" if after_fire == "keep" else "spend"
    alert.status, alert.armed, alert.last_fired_at = "fired", False, EDITED
    set_status(session, alert.id, "switch_on")
    assert (alert.status, alert.armed) == ("active", True)
    assert alert.last_fired_at == EDITED


def test_an_action_from_the_wrong_state_changes_nothing(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert.armed = False
    set_status(session, alert.id, "resume")
    set_status(session, alert.id, "switch_on")
    assert (alert.status, alert.armed) == ("active", False)

    alert.status = "paused"
    set_status(session, alert.id, "switch_on")
    set_status(session, alert.id, "pause")
    assert (alert.status, alert.armed) == ("paused", False)

    alert.status = "fired"
    set_status(session, alert.id, "pause")
    set_status(session, alert.id, "resume")
    assert (alert.status, alert.armed) == ("fired", False)


def test_an_action_on_an_alert_that_is_gone_is_a_lookup_error(session: Session) -> None:
    with pytest.raises(LookupError):
        set_status(session, 999, "pause")


def test_an_action_that_is_none_of_the_three_is_refused(
    session: Session, share: Instrument
) -> None:
    alert = create_alert(session, rises_to(share), TYPED)
    with pytest.raises(ValueError, match="rearm"):
        set_status(session, alert.id, "rearm")  # type: ignore[arg-type]
    assert alert.status == "active"


# --- deleting -----------------------------------------------------------------------------


def test_deleting_alerts_leaves_their_log(session: Session, share: Instrument) -> None:
    alerts = [create_alert(session, rises_to(share, target), TYPED) for target in ("1", "2", "3")]
    ids = [alert.id for alert in alerts]
    session.add(
        NotificationLog(
            alert_id=ids[0],
            instrument_id=share.id,
            sent_at=EDITED,
            cause="target_reached",
            price=D("1.5"),
            channel=IN_APP_CHANNEL,
            title="ZZZT rose to US$1.50",
            body="It was waiting for US$1.00.",
            delivered=True,
        )
    )
    session.flush()

    assert delete_alerts(session, [ids[0], ids[1], 999]) == 2
    session.expire_all()
    assert [alert.id for alert in session.query(Alert)] == [ids[2]]
    (entry,) = session.query(NotificationLog)
    assert (entry.alert_id, entry.instrument_id) == (None, share.id)
    assert entry.title == "ZZZT rose to US$1.50"
    assert delete_alerts(session, []) == 0


# --- what is refused ----------------------------------------------------------------------


def _refused(share: Instrument, index: Instrument, portfolio_id: int) -> dict[str, NewAlert]:
    price = rises_to(share)
    day = NewAlert(instrument_id=share.id, kind="pct_day", direction="moves", threshold=D(5))
    cost = NewAlert(
        instrument_id=share.id,
        kind="pct_cost",
        direction="rises_to",
        threshold=D(60),
        follow_pct=D(20),
    )
    return {
        "threshold=0": replace(price, threshold=D(0)),
        "threshold=-1": replace(price, threshold=D(-1)),
        "19 places": replace(price, threshold=D(1).scaleb(-(MAX_PLACES + 1))),
        "threshold NaN": replace(price, threshold=D("NaN")),
        "threshold without end": replace(price, threshold=D("Infinity")),
        "pct_day 1001": replace(day, threshold=D(1001)),
        "pct_day 1000.01": replace(day, threshold=D("1000.01")),
        "margin 51": replace(price, rearm_margin_pct=D(51)),
        "margin -1": replace(price, rearm_margin_pct=D(-1)),
        "margin NaN": replace(price, rearm_margin_pct=D("NaN")),
        "cooldown 10081": replace(price, cooldown_minutes=10081),
        "cooldown -1": replace(price, cooldown_minutes=-1),
        "note of 201": replace(price, note="n" * (MAX_NOTE_LENGTH + 1)),
        "pct_cost on an index": replace(cost, instrument_id=index.id),
        "pct_cost with no percent": replace(cost, follow_pct=None),
        "pct_cost of 0 percent": replace(cost, follow_pct=D(0)),
        "pct_cost of NaN percent": replace(cost, follow_pct=D("NaN")),
        "a followed rise of 1000.01": replace(cost, follow_pct=D("1000.01")),
        "a followed fall of 100": replace(cost, direction="falls_to", follow_pct=D(100)),
        "a percent on a price": replace(price, follow_pct=D(20)),
        "pct_cost that moves": replace(cost, direction="moves"),
        "a price that moves": replace(price, direction="moves"),
        "pct_day that rises": replace(day, direction="rises_to"),
        "a price in a portfolio": replace(price, portfolio_id=portfolio_id),
        "a portfolio that is gone": replace(cost, portfolio_id=999),
    }


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ("threshold=0", "threshold"),
        ("threshold=-1", "threshold"),
        ("19 places", "threshold"),
        ("threshold NaN", "threshold"),
        ("threshold without end", "threshold"),
        ("pct_day 1001", "threshold"),
        ("pct_day 1000.01", "threshold"),
        ("margin 51", "rearm_margin_pct"),
        ("margin -1", "rearm_margin_pct"),
        ("margin NaN", "rearm_margin_pct"),
        ("cooldown 10081", "cooldown_minutes"),
        ("cooldown -1", "cooldown_minutes"),
        ("note of 201", "note"),
        ("pct_cost on an index", "follow"),
        ("pct_cost with no percent", "follow"),
        ("pct_cost of 0 percent", "follow"),
        ("pct_cost of NaN percent", "follow"),
        ("a followed rise of 1000.01", "follow_pct"),
        ("a followed fall of 100", "follow_pct"),
        ("a percent on a price", "follow"),
        ("pct_cost that moves", "direction"),
        ("a price that moves", "direction"),
        ("pct_day that rises", "direction"),
        ("a price in a portfolio", "portfolio_id"),
        ("a portfolio that is gone", "portfolio_id"),
    ],
)
def test_what_is_refused(session: Session, share: Instrument, change: str, field: str) -> None:
    index = money_data.instrument(session, kind="index", ticker="ZZZX")
    portfolio = money_data.portfolio(session)
    new = _refused(share, index, portfolio.id)[change]
    with pytest.raises(AlertError) as refused:
        create_alert(session, new, TYPED)
    assert refused.value.field == field
    assert refused.value.message.endswith(".") and str(refused.value) == refused.value.message
    assert session.query(Alert).count() == 0

    # And as an edit of an alert that is there.
    kept = replace(new, instrument_id=share.id) if change != "pct_cost on an index" else new
    alert = create_alert(session, replace(rises_to(share), instrument_id=kept.instrument_id), TYPED)
    with pytest.raises(AlertError) as refused:
        edit_alert(session, alert.id, kept, EDITED)
    assert refused.value.field == field
    assert (alert.kind, alert.threshold, alert.note) == ("price", D("300"), "")


def test_what_is_at_the_edge_is_taken(session: Session, share: Instrument) -> None:
    price = rises_to(share)
    day = NewAlert(instrument_id=share.id, kind="pct_day", direction="moves", threshold=D(1000))
    edges = [
        replace(price, threshold=D(1).scaleb(-MAX_PLACES)),
        # A price can be above 1000; only a day's percent cannot.
        replace(price, threshold=D(1001)),
        day,
        replace(price, rearm_margin_pct=D(0), cooldown_minutes=0),
        replace(price, rearm_margin_pct=D(50), cooldown_minutes=10080),
        replace(price, note="n" * MAX_NOTE_LENGTH),
        # The spaces round a note are not part of it.
        replace(price, note=" " + "n" * MAX_NOTE_LENGTH + " "),
        # Ruling 108: a followed rise of a thousand percent, a fall of less than all.
        NewAlert(share.id, "pct_cost", "rises_to", D(660), follow_pct=D(1000)),
        NewAlert(share.id, "pct_cost", "falls_to", D("0.006"), follow_pct=D("99.99")),
    ]
    for new in edges:
        create_alert(session, new, TYPED)
    assert session.query(Alert).count() == len(edges)


# --- the target of an alert that follows a cost --------------------------------------------


def follows(session: Session, share: Instrument, target: str = "60") -> tuple[Alert, Followed]:
    alert = create_alert(
        session,
        NewAlert(
            instrument_id=share.id,
            kind="pct_cost",
            direction="rises_to",
            threshold=D(target),
            follow_pct=D(20),
        ),
        TYPED,
    )
    return alert, Followed(alert.id, "rises_to", D("20.0"), None)


def test_a_followed_target_that_moved_is_written_and_arms_nothing(
    session: Session, share: Instrument
) -> None:
    # Ruling R-F1: a split moves a followed target as much as a trade does, and an
    # alert that has fired and waits must not fire again for that alone.
    alert, worked = follows(session, share)
    alert.armed = False
    alert.status = "fired"
    # The same target is no change, whatever the zeros at its end.
    assert follow_cost(session, worked, D("60.00")) is False
    assert alert.armed is False
    assert follow_cost(session, worked, D("72")) is True
    assert (alert.threshold, alert.original_threshold) == (D("72"), D("72"))
    assert (alert.armed, alert.target_known, alert.status) == (False, True, "fired")
    # The day it was typed is the day the alert was asked for, still.
    assert (alert.target_typed_at, alert.created_at) == (TYPED, TYPED)
    assert alert.split_adjusted_through is None and alert.last_fired_at is None


def test_no_cost_to_follow_leaves_the_last_target_and_says_it_is_not_known(
    session: Session, share: Instrument
) -> None:
    alert, worked = follows(session, share)
    alert.armed = False
    assert follow_cost(session, worked, None) is True
    assert (alert.threshold, alert.original_threshold) == (D("60"), D("60"))
    assert (alert.target_known, alert.armed) == (False, False)
    assert follow_cost(session, worked, None) is False
    # Known again, at the same price: a row changed, and nothing is armed by it. An
    # alert that fired and waits for the price to move back still waits.
    assert follow_cost(session, worked, D("60")) is True
    assert (alert.target_known, alert.armed) == (True, False)
    # Not known, and then known at another price: a new target, and it still waits.
    assert follow_cost(session, worked, None) is True
    assert follow_cost(session, worked, D("72")) is True
    assert (alert.threshold, alert.target_known, alert.armed) == (D("72"), True, False)


def test_a_followed_target_that_moved_leaves_an_armed_alert_armed(
    session: Session, share: Instrument
) -> None:
    alert, worked = follows(session, share)
    assert alert.armed is True
    assert follow_cost(session, worked, D("72")) is True
    assert (alert.threshold, alert.armed) == (D("72"), True)


def test_a_followed_target_is_written_only_to_the_alert_it_was_worked_out_for(
    session: Session, share: Instrument
) -> None:
    alert, worked = follows(session, share)
    portfolio = money_data.portfolio(session)
    for other in (
        replace(worked, direction="falls_to"),
        replace(worked, follow_pct=D("25")),
        replace(worked, portfolio_id=portfolio.id),
        replace(worked, alert_id=alert.id + 1),
    ):
        assert follow_cost(session, other, D("72")) is False
        assert follow_cost(session, other, None) is False
    assert (alert.threshold, alert.target_known) == (D("60"), True)
    # Made a typed price meanwhile: it is not the refresh's any more.
    edit_alert(session, alert.id, rises_to(share, "99"), EDITED)
    assert follow_cost(session, worked, D("72")) is False
    assert (alert.kind, alert.threshold, alert.target_typed_at) == ("price", D("99"), EDITED)


def test_a_followed_target_that_is_no_price_is_refused(session: Session, share: Instrument) -> None:
    alert, worked = follows(session, share)
    for wrong in (D("0"), D("-1"), D("NaN"), D("Infinity"), D(1).scaleb(-MAX_PLACES - 1)):
        with pytest.raises(ValueError):
            follow_cost(session, worked, wrong)
    assert alert.threshold == D("60")


# --- an alert brought in from a file (rulings 136, 176) ----------------------------------

FIRED = utc("2026-03-04 09:30")


def test_restoring_the_firing_keeps_a_waiting_alert_waiting(
    session: Session, share: Instrument
) -> None:
    made = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    alert = restore_firing(session, made.id, armed=False, last_fired_at=FIRED)
    assert (alert.armed, alert.last_fired_at, alert.status) == (False, FIRED, "active")
    # Paused and switched back on, it still waits: only the price arms it again.
    set_status(session, made.id, "pause")
    set_status(session, made.id, "resume")
    assert (alert.armed, alert.status) == (False, "active")


def test_restoring_the_firing_never_arms(session: Session, share: Instrument) -> None:
    made = create_alert(session, replace(rises_to(share), after_fire="keep"), TYPED)
    made.armed = False
    alert = restore_firing(session, made.id, armed=True, last_fired_at=None)
    assert (alert.armed, alert.last_fired_at) == (False, None)
    assert session.query(NotificationLog).count() == 0


def test_restoring_the_firing_of_no_alert_or_at_no_moment_is_refused(
    session: Session, share: Instrument
) -> None:
    with pytest.raises(LookupError):
        restore_firing(session, 99, armed=False, last_fired_at=None)
    made = create_alert(session, rises_to(share), TYPED)
    with pytest.raises(ValueError, match="offset"):
        restore_firing(session, made.id, armed=False, last_fired_at=FIRED.replace(tzinfo=None))


def test_a_restored_target_can_have_its_split_taken_out_again(
    session: Session, share: Instrument
) -> None:
    # In the stocker the file came from: 300 typed on 3 March, a 3-for-1 on 5 March.
    made = create_alert(session, rises_to(share, "100"), EDITED)
    made.armed = False
    alert = restore_target(session, made.id, original_threshold=D("300"), target_typed_at=TYPED)
    assert (alert.original_threshold, alert.target_typed_at) == (D("300"), TYPED)
    # Neither the target in use nor the arming is written.
    assert (alert.threshold, alert.armed, alert.split_adjusted_through) == (D("100"), False, None)
    split = three_for_one(date(2026, 3, 5))
    assert rescale_alerts(session, share.id, [split], XNYS_ZONE, date(2026, 3, 6)) == 0
    assert (alert.threshold, alert.split_adjusted_through) == (D("100"), date(2026, 3, 5))
    # The split is ignored after all: the target is what was typed again.
    assert rescale_alerts(session, share.id, [], XNYS_ZONE, date(2026, 3, 6)) == 1
    assert (alert.threshold, alert.split_adjusted_through) == (D("300"), None)
    assert alert.armed is False


@pytest.mark.parametrize("typed", ["0", "-1", "NaN", "Infinity", "0." + "0" * 18 + "1"])
def test_a_restored_target_that_cannot_be_one_is_refused(
    session: Session, share: Instrument, typed: str
) -> None:
    made = create_alert(session, rises_to(share), TYPED)
    with pytest.raises(AlertError) as refused:
        restore_target(session, made.id, original_threshold=D(typed), target_typed_at=TYPED)
    assert refused.value.field == "original_threshold"
    assert made.original_threshold == made.threshold


def test_only_a_typed_price_has_another_target_than_the_one_in_use(
    session: Session, share: Instrument
) -> None:
    moves = create_alert(session, NewAlert(share.id, "pct_day", "moves", D("5")), TYPED)
    with pytest.raises(AlertError) as refused:
        restore_target(session, moves.id, original_threshold=D("6"), target_typed_at=TYPED)
    assert refused.value.field == "original_threshold"
    alert = restore_target(session, moves.id, original_threshold=D("5"), target_typed_at=EDITED)
    assert alert.target_typed_at == EDITED
    with pytest.raises(LookupError):
        restore_target(session, 99, original_threshold=D("5"), target_typed_at=TYPED)
    with pytest.raises(ValueError, match="offset"):
        restore_target(
            session, moves.id, original_threshold=D("5"), target_typed_at=TYPED.replace(tzinfo=None)
        )
