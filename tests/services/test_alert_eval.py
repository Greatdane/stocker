from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Literal
from zoneinfo import ZoneInfo

import pytest

from stocker.db.models import AfterFire, AlertStatus
from stocker.domain.exact import from_fraction, maths
from stocker.domain.types import Quote
from stocker.services.alert_eval import (
    CLOSE_BAND,
    MAX_QUOTE_AGE,
    OPENING_WINDOW,
    AlertView,
    Fire,
    Rearm,
    SplitToday,
    back_across,
    close_to_measure_from,
    day_move,
    day_move_on,
    evaluate,
    target_met,
)
from stocker.services.calendars import Trading

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)
D = Decimal


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# New York on Wednesday 4 March 2026: the session began at 14:30 UTC.
OPENED = utc("2026-03-04 14:30")
SESSION = Trading("session", OPENED)


def quote(price: str | int, as_of: datetime = NOW, prev: str | int | None = None) -> Quote:
    return Quote(
        instrument_id=1,
        price=Decimal(price),
        currency="GBP",
        prev_close=None if prev is None else Decimal(prev),
        as_of=as_of,
        market_state=None,
        source="fake",
    )


def rises(
    threshold: str | int,
    *,
    typed: datetime | None = None,
    after_fire: AfterFire = "spend",
    status: AlertStatus = "active",
    armed: bool = True,
    last_fired_at: datetime | None = None,
    target_known: bool = True,
) -> AlertView:
    return AlertView(
        id=3,
        direction="rises_to",
        threshold=Decimal(threshold),
        status=status,
        after_fire=after_fire,
        armed=armed,
        last_fired_at=last_fired_at,
        target_typed_at=typed,
        target_known=target_known,
    )


def moves(
    threshold: str | int,
    *,
    after_fire: AfterFire = "spend",
    armed: bool = True,
    last_fired_at: datetime | None = None,
) -> AlertView:
    return AlertView(
        id=4,
        direction="moves",
        threshold=Decimal(threshold),
        status="active",
        kind="pct_day",
        after_fire=after_fire,
        armed=armed,
        last_fired_at=last_fired_at,
    )


def alert(
    direction: Literal["rises_to", "falls_to"] = "rises_to",
    threshold: str = "76.00",
    status: Literal["active", "paused", "fired"] = "active",
) -> AlertView:
    return AlertView(id=3, direction=direction, threshold=Decimal(threshold), status=status)


@pytest.mark.parametrize(
    "direction,threshold,price,fires",
    [
        ("rises_to", "76.00", "75.99", False),
        ("rises_to", "76.00", "76.00", True),
        ("rises_to", "76.00", "80", True),
        ("falls_to", "62.00", "62.01", False),
        ("falls_to", "62.00", "62.00", True),
        ("falls_to", "62.00", "50", True),
        ("rises_to", "0.75", "0.742", False),
        ("rises_to", "0.74", "0.742", True),
    ],
)
def test_threshold(
    direction: Literal["rises_to", "falls_to"], threshold: str, price: str, fires: bool
) -> None:
    assert target_met(direction, Decimal(threshold), Decimal(price)) is fires
    fire = evaluate(alert(direction, threshold), quote(price), NOW)
    assert (fire is not None) is fires


def test_unknown_direction_is_rejected() -> None:
    with pytest.raises(ValueError):
        target_met("sideways", Decimal("1"), Decimal("1"))


@pytest.mark.parametrize("status", ["paused", "fired"])
def test_only_active_alerts_fire(status: Literal["paused", "fired"]) -> None:
    assert evaluate(alert(status=status), quote("80"), NOW) is None


def test_stale_quote_does_not_fire() -> None:
    assert evaluate(alert(), quote("80", as_of=NOW - timedelta(minutes=61)), NOW) is None


def test_quote_at_the_age_limit_still_fires() -> None:
    assert timedelta(minutes=60) == MAX_QUOTE_AGE
    assert evaluate(alert(), quote("80", as_of=NOW - timedelta(minutes=60)), NOW) is not None


def test_fire_carries_the_quote_price() -> None:
    as_of = NOW - timedelta(minutes=2)
    assert evaluate(alert(), quote("76.40", as_of=as_of), NOW) == Fire(
        alert_id=3,
        direction="rises_to",
        threshold=Decimal("76.00"),
        price=Decimal("76.40"),
        cause="target_reached",
        source="fake",
        as_of=as_of,
    )


def test_a_price_made_outside_the_session_fires_nothing() -> None:
    assert evaluate(rises(400), quote(412), NOW, trading=Trading("outside", None)) is None


def test_unknown_hours_and_no_exchange_are_judged() -> None:
    unknown = evaluate(rises(400), quote(412), NOW, trading=Trading("unknown", None))
    none = evaluate(rises(400), quote(412), NOW, trading=None)
    assert isinstance(unknown, Fire) and unknown.cause == "target_reached"
    assert isinstance(none, Fire) and none.cause == "target_reached"


def test_the_level_to_arm_again_at() -> None:
    assert back_across("rises_to", D("400"), D("2"), D("392.00"))  # G5: 400 x 0.98
    assert not back_across("rises_to", D("400"), D("2"), D("392.01"))
    assert back_across("falls_to", D("300"), D("2"), D("306.00"))  # G6: 300 x 1.02
    assert not back_across("falls_to", D("300"), D("2"), D("305.99"))
    with pytest.raises(ValueError):
        back_across("moves", D("5"), D("2"), D("1"))


def test_keep_alerting_through_a_day() -> None:
    # G7. Each result is applied to the view as record_fire and rearm will apply it.
    view = rises(400, after_fire="keep", typed=utc("2026-03-03 20:00"))
    steps = [
        ("14:45", 401, "fire"),
        ("14:47", 395, None),  # 395 is above 392: not back across
        ("14:49", 405, None),  # met, but waiting to be armed
        ("14:51", "391.99", "rearm"),
        ("14:53", 402, None),  # armed, 8 minutes into the cooldown
        ("15:45", 402, "fire"),  # 60 minutes after the firing
    ]
    fires = []
    for clock, price, expected in steps:
        at = utc(f"2026-03-04 {clock}")
        result = evaluate(view, quote(price, as_of=at, prev=395), at, trading=SESSION)
        if expected is None:
            assert result is None, clock
        elif expected == "fire":
            assert isinstance(result, Fire), clock
            fires.append(result)
            view = replace(view, armed=False, last_fired_at=at)
        else:
            assert result == Rearm(alert_id=3, direction="rises_to", threshold=D("400")), clock
            view = replace(view, armed=True)
    assert [fire.cause for fire in fires] == ["target_reached", "target_reached"]
    assert [fire.price for fire in fires] == [D("401"), D("402")]


def test_the_cooldown_ends_at_its_minute() -> None:
    fired = NOW - timedelta(minutes=60)
    early = rises(400, after_fire="keep", last_fired_at=fired + timedelta(seconds=1))
    due = rises(400, after_fire="keep", last_fired_at=fired)
    assert evaluate(early, quote(412), NOW) is None  # 59 min 59 s
    assert isinstance(evaluate(due, quote(412), NOW), Fire)  # 60 min
    longer = replace(due, cooldown_minutes=61)
    assert evaluate(longer, quote(412), NOW) is None


def test_the_margin_to_arm_again_is_the_alerts_own() -> None:
    waiting = rises(400, after_fire="keep", armed=False, last_fired_at=NOW)
    assert evaluate(waiting, quote("392.01"), NOW) is None
    assert evaluate(replace(waiting, rearm_margin_pct=D("1.5")), quote("394"), NOW) == Rearm(
        alert_id=3, direction="rises_to", threshold=D("400")
    )
    falls = replace(waiting, direction="falls_to", threshold=D("300"))
    assert evaluate(falls, quote("305.99"), NOW) is None
    assert isinstance(evaluate(falls, quote("306.00"), NOW), Rearm)


def test_a_percent_from_cost_is_judged_as_its_stored_target() -> None:
    view = replace(rises(60), kind="pct_cost")
    assert evaluate(view, quote("59.99"), NOW) is None
    fire = evaluate(view, quote(60), NOW)
    assert isinstance(fire, Fire)
    assert (fire.kind, fire.cause, fire.moved) == ("pct_cost", "target_reached", None)
    waiting = replace(view, armed=False, after_fire="keep")
    assert isinstance(evaluate(waiting, quote("58.80"), NOW), Rearm)  # 60 x 0.98


def test_a_spent_alert_and_a_paused_one_fire_nothing() -> None:
    assert evaluate(rises(400, status="fired", armed=False), quote(412), NOW) is None
    assert evaluate(rises(400, status="paused"), quote(412), NOW) is None
    # Nor are they armed again.
    assert evaluate(rises(400, status="fired", armed=False), quote(300), NOW) is None
    assert evaluate(rises(400, status="paused", armed=False), quote(300), NOW) is None


def test_an_alert_whose_cost_is_not_known_fires_nothing() -> None:
    assert evaluate(rises(400, target_known=False), quote(412), NOW) is None
    assert evaluate(rises(400, target_known=False, armed=False), quote(300), NOW) is None


def test_opened_past_the_target() -> None:  # G24
    fire = evaluate(
        rises(400, typed=utc("2026-03-03 20:00")),
        quote(412, prev=395, as_of=utc("2026-03-04 14:31")),
        utc("2026-03-04 14:32"),
        trading=Trading("session", utc("2026-03-04 14:30")),
    )
    assert isinstance(fire, Fire)
    assert fire.cause == "opened_past" and fire.price == D("412")


def test_the_opening_window_ends_at_its_minute() -> None:
    assert timedelta(minutes=10) == OPENING_WINDOW
    view = rises(400, typed=utc("2026-03-03 20:00"))
    causes = []
    for clock in ("14:30:00", "14:40:00", "14:40:01"):
        at = utc(f"2026-03-04 {clock}")
        fire = evaluate(view, quote(412, prev=395, as_of=at), at, trading=SESSION)
        assert isinstance(fire, Fire)
        causes.append(fire.cause)
    assert causes == ["opened_past", "opened_past", "target_reached"]


def test_a_fall_can_open_past_its_target_too() -> None:
    view = replace(rises(300, typed=utc("2026-03-03 20:00")), direction="falls_to")
    at = utc("2026-03-04 14:31")
    fire = evaluate(view, quote(290, prev=305, as_of=at), at, trading=SESSION)
    assert isinstance(fire, Fire) and fire.cause == "opened_past"


@pytest.mark.parametrize(
    "case",
    [
        "15 minutes in",
        "previous close already past",
        "typed after the open",
        "typed at the open",
        "no previous close",
        "hours unknown",
        "no exchange",
        "a split today",
    ],
)
def test_otherwise_it_is_the_target_reached(case: str) -> None:  # G25
    typed = utc("2026-03-03 20:00")
    as_of = utc("2026-03-04 14:31")
    prev: int | None = 395
    trading: Trading | None = SESSION
    split: SplitToday | None = None
    if case == "15 minutes in":
        as_of = utc("2026-03-04 14:45")
    elif case == "previous close already past":
        prev = 401
    elif case == "typed after the open":
        typed = utc("2026-03-04 14:30:30")
    elif case == "typed at the open":
        typed = OPENED
    elif case == "no previous close":
        prev = None
    elif case == "hours unknown":
        trading = Trading("unknown", None)
    elif case == "no exchange":
        trading = None
    else:
        split = SplitToday(Fraction(1, 3))
    fire = evaluate(
        rises(400, typed=typed),
        quote(412, prev=prev, as_of=as_of),
        as_of + timedelta(minutes=1),
        trading=trading,
        split_today=split,
    )
    assert isinstance(fire, Fire)
    assert fire.cause == "target_reached" and fire.price == D("412")


def test_a_target_never_typed_is_never_opened_past() -> None:
    at = utc("2026-03-04 14:31")
    fire = evaluate(rises(400), quote(412, prev=395, as_of=at), at, trading=SESSION)
    assert isinstance(fire, Fire) and fire.cause == "target_reached"


def test_a_days_move() -> None:
    assert day_move(D("101.80"), D("100")) == D("1.8")  # G2: 1.80 / 100
    assert day_move(D("47.75"), D("50")) == D("-4.5")  # G3: -2.25 / 50
    assert day_move(D("10"), None) is None and day_move(D("10"), D("0")) is None
    assert day_move(D("10"), D("-1")) is None


def test_a_move_of_the_threshold_fires_up_or_down() -> None:  # G14
    as_of = NOW - timedelta(minutes=2)
    assert evaluate(moves(5), quote("94.90", prev=100, as_of=as_of), NOW) == Fire(
        alert_id=4,
        direction="moves",
        threshold=D("5"),
        price=D("94.90"),
        cause="moved_in_a_day",
        source="fake",
        as_of=as_of,
        kind="pct_day",
        moved=D("-5.1"),
    )
    down = evaluate(moves(5), quote("95.00", prev=100), NOW)
    assert isinstance(down, Fire) and down.moved == D("-5")
    assert evaluate(moves(5), quote("95.01", prev=100), NOW) is None
    assert evaluate(moves(5), quote("104.99", prev=100), NOW) is None
    up = evaluate(moves(5), quote("105.00", prev=100), NOW)
    assert isinstance(up, Fire) and up.moved == D("5")


def test_a_days_move_with_nothing_to_measure_from_fires_nothing() -> None:
    assert evaluate(moves(5), quote(106), NOW) is None
    assert evaluate(moves(5), quote(106, prev=0), NOW) is None
    assert evaluate(moves(5), quote(106), NOW, split_today=SplitToday(Fraction(1, 3))) is None


def test_a_days_move_is_judged_on_session_prices_only() -> None:
    assert evaluate(moves(5), quote(106, prev=100), NOW, trading=Trading("outside", None)) is None
    fire = evaluate(moves(5), quote(106, prev=100), NOW, trading=Trading("unknown", None))
    assert isinstance(fire, Fire)


def test_a_split_alone_never_fires_a_days_move() -> None:  # G11, G12, G13
    third = SplitToday(Fraction(1, 3))
    assert evaluate(moves(5), quote(104, prev=300), NOW, split_today=third) is None
    as_given = evaluate(moves(5), quote(106, prev=300), NOW, split_today=third)
    scaled = evaluate(moves(5), quote(106, prev=100), NOW, split_today=third)
    assert isinstance(as_given, Fire) and as_given.moved == D("6")
    assert isinstance(scaled, Fire) and scaled.moved == D("6")
    assert (as_given.cause, scaled.cause) == ("moved_in_a_day", "moved_in_a_day")
    # Without the split the old basis alone would have fired: 104 against 300.
    assert isinstance(evaluate(moves(5), quote(104, prev=300), NOW), Fire)


def test_the_close_a_days_move_is_measured_from_is_the_nearer_of_the_two_readings() -> None:
    third, half = SplitToday(Fraction(1, 3)), SplitToday(Fraction(1, 2))
    # No split today: the previous close as the source gives it, whatever it is.
    assert close_to_measure_from(D(104), D(300), None) == D(300)
    assert close_to_measure_from(D(104), None, None) is None
    assert close_to_measure_from(D(104), None, third) is None
    assert close_to_measure_from(D(104), D(0), third) == D(0)
    # G11, G12: the source's close is on the old basis, and is scaled by the day's splits.
    assert close_to_measure_from(D(104), D(300), third) == D(100)
    assert close_to_measure_from(D(106), D(300), third) == D(100)
    # G13: it is on the new basis already, and is left as it is.
    assert close_to_measure_from(D(106), D(100), third) == D(100)
    # T14-c5: two for one and the value unchanged is no move at all.
    assert close_to_measure_from(D(100), D(200), half) == D(100)
    assert day_move(D(100), close_to_measure_from(D(100), D(200), half)) == D(0)
    # It is what a "moves in a day" alert measures from.
    for price, prev in ((104, 300), (106, 300), (106, 100), (50, 300), (400, 100)):
        measured = close_to_measure_from(D(price), D(prev), third)
        assert day_move(D(price), measured) == day_move_on(D(price), D(prev), third)


@pytest.mark.parametrize(
    ("factor", "moved"),
    [
        (factor, moved)
        for factor in (Fraction(1, 2), Fraction(1, 3))
        for moved in ("2", "-40", "-50")
    ],
)
def test_on_a_split_day_the_stored_daily_close_says_which_reading_is_right(
    factor: Fraction, moved: str
) -> None:
    # G3 review M2: yesterday's close is stored as 100, as shares are counted today. The
    # source gives it as 100 already, or as it was before the split. A real fall of 40%
    # is a fall of 40% either way: the smaller reading alone would call it a rise.
    began = utc("2026-03-04 00:00")
    split = SplitToday(factor, close_before=D(100), began=began)
    with maths():
        price = D(100) + D(moved)
    for prev in (D(100), from_fraction(Fraction(100) / factor)):
        assert close_to_measure_from(price, prev, split, NOW) == D(100)
        assert day_move_on(price, prev, split, NOW) == D(moved)
        fire = evaluate(moves(1), quote(price, prev=prev), NOW, split_today=split)
        assert isinstance(fire, Fire) and fire.moved == D(moved)
        # A split alone is still no move.
        assert evaluate(moves(1), quote(100, prev=prev), NOW, split_today=split) is None


def test_without_a_stored_close_of_before_or_a_price_of_today_the_smaller_move_is_read() -> None:
    half = Fraction(1, 2)
    began = utc("2026-03-04 00:00")
    # No daily close is stored: a real fall of 40% from a close already scaled reads as
    # a rise of 20%. Said in docs/money.md.
    for unknown in (SplitToday(half), SplitToday(half, began=began)):
        assert close_to_measure_from(D(60), D(100), unknown, NOW) == D(50)
    # A price from before the day began is on the old basis itself, and so is its
    # previous close: 200 against 198 is 1% up, whatever is stored.
    known = SplitToday(half, close_before=D(100), began=began)
    yesterday = utc("2026-03-03 21:00")
    assert close_to_measure_from(D(200), D(198), known, yesterday) == D(198)
    assert close_to_measure_from(D(200), D(198), known) == D(198)
    # A stored close of nothing says nothing.
    nothing = SplitToday(half, close_before=D(0), began=began)
    assert close_to_measure_from(D(60), D(100), nothing, NOW) == D(50)
    # Exactly between the two readings, the close is left as the source gives it: eleven
    # for ten, 110 and 100 against a stored 105. (The smaller move would be from 100.)
    between = SplitToday(Fraction(10, 11), close_before=D(105), began=began)
    assert close_to_measure_from(D(101), D(110), between, NOW) == D(110)


def test_a_source_ahead_or_behind_in_both_places_is_misread_as_money_md_says() -> None:
    # The two cases docs/money.md names as left. Two for one, 200 before and 100 after,
    # and the price has not moved.
    began = utc("2026-03-04 00:00")
    half = Fraction(1, 2)
    # Ahead in both: the daily prices had the split worked in before its ex-date, so the
    # stored 100 was halved again to 50, and the previous close given is 100 already.
    ahead = SplitToday(half, close_before=D(50), began=began)
    assert close_to_measure_from(D(100), D(100), ahead, NOW) == D(50)
    assert day_move_on(D(100), D(100), ahead, NOW) == D(100)
    # Behind in both: the stored close is still 200, and so is the previous close given.
    behind = SplitToday(half, close_before=D(200), began=began)
    assert close_to_measure_from(D(100), D(200), behind, NOW) == D(200)
    assert day_move_on(D(100), D(200), behind, NOW) == D(-50)


def test_a_stored_close_far_from_both_readings_is_not_believed() -> None:
    # G3 re-check N1: two for one, the source's close is 100 already and the price 102.
    # The stored close is 74 for a share of today: far from 100 and from 50. Going by
    # the nearer alone would pick 50 and read a split as a rise of 104%.
    began = utc("2026-03-04 00:00")
    half = Fraction(1, 2)
    stale = SplitToday(half, close_before=D(74), began=began)
    assert close_to_measure_from(D(102), D(100), stale, NOW) == D(100)
    assert day_move_on(D(102), D(100), stale, NOW) == D(2)
    assert evaluate(moves(5), quote(102, prev=100), NOW, split_today=stale) is None
    # Far off the other way, with the source's close on the old basis: 200 and 100
    # against a stored 150. The smaller move is read, and a split alone is no move.
    high = SplitToday(half, close_before=D(150), began=began)
    assert close_to_measure_from(D(102), D(200), high, NOW) == D(100)
    assert evaluate(moves(5), quote(102, prev=200), NOW, split_today=high) is None

    # Within a tenth of the stored close, the reading is believed: at the edge and inside.
    assert D("0.10") == CLOSE_BAND
    for stored in ("91", "100", "110"):
        near = SplitToday(half, close_before=D(stored), began=began)
        assert close_to_measure_from(D(60), D(100), near, NOW) == D(100), stored
        assert close_to_measure_from(D(60), D(200), near, NOW) == D(100), stored
    # Just outside it, it is not: the fall of 40% reads as the smaller move again.
    for stored in ("90.9", "112"):
        far = SplitToday(half, close_before=D(stored), began=began)
        assert close_to_measure_from(D(60), D(100), far, NOW) == D(50), stored


def test_a_days_move_that_keeps_alerting_fires_once_a_day() -> None:
    fired = utc("2026-03-04 15:00")
    waiting = moves(5, after_fire="keep", armed=False, last_fired_at=fired)
    same_day = utc("2026-03-04 20:00")
    next_day = utc("2026-03-05 14:35")
    again = Rearm(alert_id=4, direction="moves", threshold=D("5"))
    assert evaluate(waiting, quote(110, prev=100, as_of=same_day), same_day) is None
    # Margin does not apply: a price back at the previous close arms nothing.
    assert evaluate(waiting, quote(100, prev=100, as_of=same_day), same_day) is None
    assert evaluate(waiting, quote(100, prev=100, as_of=next_day), next_day) == again
    # Armed and past the cooldown, the next day's move fires.
    armed = replace(waiting, armed=True)
    fire = evaluate(armed, quote(94, prev=100, as_of=next_day), next_day)
    assert isinstance(fire, Fire) and fire.moved == D("-6")


def test_the_day_is_the_exchanges_own() -> None:
    tokyo = ZoneInfo("Asia/Tokyo")
    fired = utc("2026-03-04 01:00")  # 10:00 on the 4th in Tokyo
    waiting = moves(5, after_fire="keep", armed=False, last_fired_at=fired)
    at = utc("2026-03-04 15:30")  # 00:30 on the 5th in Tokyo, still the 4th in UTC
    assert evaluate(waiting, quote(100, prev=100, as_of=at), at) is None
    assert isinstance(evaluate(waiting, quote(100, prev=100, as_of=at), at, zone=tokyo), Rearm)


def test_the_day_is_the_one_the_price_was_made_on_not_the_one_it_is_judged_on() -> None:
    # A coin's price stamped ten seconds before midnight and judged ten seconds after it
    # (ruling R-T3a): the source's previous close is still yesterday's, and so is the price.
    fired = utc("2026-03-04 15:00")
    waiting = moves(5, after_fire="keep", armed=False, last_fired_at=fired)
    stamped = utc("2026-03-04 23:59:50")
    judged = utc("2026-03-05 00:00:10")
    assert evaluate(waiting, quote(110, prev=100, as_of=stamped), judged) is None
    # The first price of the new day arms it.
    assert isinstance(evaluate(waiting, quote(110, prev=100, as_of=judged), judged), Rearm)


def test_a_move_told_after_midnight_counts_as_fired_on_the_day_of_its_price() -> None:
    # T8a-m2: a coin's price from ten seconds before midnight UTC, first judged ten seconds
    # after it. The firing is of the 4th, the day of its price, and counts from that price.
    stamped = utc("2026-03-04 23:59:50")
    judged = utc("2026-03-05 00:00:10")
    keeps = moves(5, after_fire="keep")
    late = evaluate(keeps, quote(94, prev=100, as_of=stamped), judged)
    assert isinstance(late, Fire) and late.counts_from == stamped
    # Judged on the day it was made, it counts from when it is recorded, as ever.
    for made, seen in ((stamped, utc("2026-03-04 23:59:55")), (judged, judged)):
        on_its_day = evaluate(keeps, quote(94, prev=100, as_of=made), seen)
        assert isinstance(on_its_day, Fire) and on_its_day.counts_from is None
    # An alert that firing spends waits for no day, and neither does one on a price.
    spent = evaluate(moves(5), quote(94, prev=100, as_of=stamped), judged)
    assert isinstance(spent, Fire) and spent.counts_from is None
    price = evaluate(rises(90, after_fire="keep"), quote(94, as_of=stamped), judged)
    assert isinstance(price, Fire) and price.counts_from is None

    # So the alert waits for a price of the 5th, and the first one arms it: no day is lost.
    waiting = replace(keeps, armed=False, last_fired_at=late.counts_from)
    assert evaluate(waiting, quote(94, prev=100, as_of=stamped), judged) is None
    first = utc("2026-03-05 00:00:30")
    assert isinstance(evaluate(waiting, quote(88, prev=94, as_of=first), first), Rearm)


def test_the_cooldown_counts_from_the_latest_notification_when_that_is_later() -> None:
    # G3 review M1: fired at the time of a price from 23:01, told at 00:00:59.
    fired, told = utc("2026-03-04 23:01"), utc("2026-03-05 00:00:59")
    armed = replace(moves(5, after_fire="keep", last_fired_at=fired), last_notified_at=told)
    inside, after = utc("2026-03-05 00:02"), utc("2026-03-05 01:01")
    assert evaluate(armed, quote(94, prev=100, as_of=inside), inside) is None
    assert isinstance(evaluate(armed, quote(94, prev=100, as_of=after), after), Fire)
    # With no notification known, or an older one, it counts from the firing.
    for known in (None, utc("2026-03-04 22:00")):
        by_firing = replace(armed, last_notified_at=known)
        assert isinstance(evaluate(by_firing, quote(94, prev=100, as_of=inside), inside), Fire)


def test_the_day_a_late_move_counts_on_is_the_exchanges_own() -> None:
    tokyo = ZoneInfo("Asia/Tokyo")
    stamped = utc("2026-03-04 14:59:50")  # 23:59:50 on the 4th in Tokyo
    judged = utc("2026-03-04 15:00:10")  # 00:00:10 on the 5th in Tokyo
    keeps = moves(5, after_fire="keep")
    in_utc = evaluate(keeps, quote(94, prev=100, as_of=stamped), judged)
    in_tokyo = evaluate(keeps, quote(94, prev=100, as_of=stamped), judged, zone=tokyo)
    assert isinstance(in_utc, Fire) and in_utc.counts_from is None
    assert isinstance(in_tokyo, Fire) and in_tokyo.counts_from == stamped


def test_a_days_move_never_fired_and_not_armed_is_armed_again() -> None:  # ruling 126(b)
    waiting = moves(5, after_fire="keep", armed=False)
    assert evaluate(waiting, quote(100, prev=100), NOW) == Rearm(
        alert_id=4, direction="moves", threshold=D("5")
    )


def test_a_stale_price_arms_nothing_and_fires_nothing() -> None:
    old = NOW - timedelta(minutes=61)
    assert evaluate(rises(400), quote(412, as_of=old), NOW) is None
    assert evaluate(rises(400, armed=False), quote(300, as_of=old), NOW) is None
    assert evaluate(moves(5), quote(110, prev=100, as_of=old), NOW) is None
    assert evaluate(moves(5, armed=False), quote(100, prev=100, as_of=old), NOW) is None


def test_a_price_outside_the_session_arms_nothing() -> None:
    outside = Trading("outside", None)
    assert evaluate(rises(400, armed=False), quote(300), NOW, trading=outside) is None
    assert evaluate(moves(5, armed=False), quote(100, prev=100), NOW, trading=outside) is None
