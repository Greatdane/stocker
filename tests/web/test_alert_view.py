"""How near an alert is, said one way for every page: its label, its target, how far
the price is from it, the order of a list, and the track.

Every symbol and price is made up.
"""

from datetime import UTC, date, datetime
from decimal import Decimal as D
from fractions import Fraction
from zoneinfo import ZoneInfo

import pytest

from stocker.db.models import AfterFire, Alert, AlertDirection, AlertKind, AlertStatus
from stocker.domain.exact import divide
from stocker.domain.types import Quote
from stocker.services.alert_eval import SplitToday, back_across, rearm_level
from stocker.web.alert_view import (
    Progress,
    label,
    order,
    progress,
    quote_day,
    status_text,
    target_text,
    track,
)

NOW = datetime(2026, 3, 4, 14, 45, tzinfo=UTC)
FIRED = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)


def an_alert(
    kind: AlertKind,
    direction: AlertDirection,
    threshold: str,
    *,
    alert_id: int = 1,
    status: AlertStatus = "active",
    follow_pct: str | None = None,
    target_known: bool = True,
    armed: bool = True,
    after_fire: AfterFire = "spend",
    last_fired_at: datetime | None = None,
) -> Alert:
    return Alert(
        id=alert_id,
        user_id=1,
        instrument_id=1,
        kind=kind,
        direction=direction,
        threshold=D(threshold),
        original_threshold=D(threshold),
        status=status,
        created_at=NOW,
        follow_pct=None if follow_pct is None else D(follow_pct),
        target_known=target_known,
        armed=armed,
        after_fire=after_fire,
        rearm_margin_pct=D(2),
        last_fired_at=last_fired_at,
    )


def rises(threshold: str, alert_id: int = 1, status: AlertStatus = "active") -> Alert:
    return an_alert("price", "rises_to", threshold, alert_id=alert_id, status=status)


def falls(threshold: str, alert_id: int = 1, status: AlertStatus = "active") -> Alert:
    return an_alert("price", "falls_to", threshold, alert_id=alert_id, status=status)


def moves(threshold: str, alert_id: int = 1) -> Alert:
    return an_alert("pct_day", "moves", threshold, alert_id=alert_id)


def follows(
    threshold: str,
    pct: str,
    direction: AlertDirection = "rises_to",
    *,
    known: bool = True,
    alert_id: int = 1,
) -> Alert:
    return an_alert(
        "pct_cost", direction, threshold, follow_pct=pct, target_known=known, alert_id=alert_id
    )


def quote(price: str, currency: str = "EUR", prev: str | None = None) -> Quote:
    return Quote(
        instrument_id=1,
        price=D(price),
        currency=currency,
        prev_close=None if prev is None else D(prev),
        as_of=NOW,
        market_state=None,
        source="fake",
    )


def near(alert: Alert, price: Quote | None, currency: str = "EUR", scale: int = 1) -> Progress:
    return progress(alert, price, currency, scale, locale="en_GB", split_today=None, quote_day=None)


# --- what an alert is for, and its target --------------------------------------------------


def test_the_label_is_told_from_the_direction_and_whether_the_stock_is_held() -> None:
    assert [
        label("price", direction, held)
        for direction, held in (
            ("rises_to", True),
            ("rises_to", False),
            ("falls_to", True),
            ("falls_to", False),
        )
    ] == ["Sell", "Watch", "Warn me", "Buy"]
    # A target that follows the cost is for what a typed one is for.
    assert label("pct_cost", "rises_to", True) == "Sell"
    assert label("pct_cost", "falls_to", True) == "Warn me"
    assert label("pct_day", "moves", True) == label("pct_day", "moves", False) == "Moves"


def test_a_price_target_is_written_as_a_price() -> None:
    assert target_text(rises("76"), "EUR", 1, locale="en_GB") == "€76.00"
    # G29: a target a split made is not rounded to cents.
    assert target_text(rises("13.333333"), "USD", 1, locale="en_GB") == "US$13.3333"


def test_a_days_move_is_a_percentage_in_a_day() -> None:
    assert target_text(moves("5"), "EUR", 1, locale="en_GB") == "5% in a day"
    assert target_text(moves("2.5"), "EUR", 1, locale="en_GB") == "2.5% in a day"


def test_a_followed_target_says_what_it_follows() -> None:
    assert target_text(follows("72", "20"), "EUR", 1, locale="en_GB") == (
        "€72.00, 20% above your cost"
    )
    assert target_text(follows("54", "10", "falls_to"), "EUR", 1, locale="en_GB") == (
        "€54.00, 10% below your cost"
    )


def test_a_followed_target_with_no_cost_names_no_price() -> None:
    # The stored target is the one from when there was a cost: it is not shown as now's.
    waiting = follows("72", "20", known=False)
    assert target_text(waiting, "EUR", 1, locale="en_GB") == "20% above your cost"
    waiting = follows("54", "10", "falls_to", known=False)
    assert target_text(waiting, "EUR", 1, locale="en_GB") == "10% below your cost"


# --- how near ------------------------------------------------------------------------------


def test_a_price_target() -> None:
    # G1: 76 - 69.36 = 6.64, and 6.64 / 69.36 = 0.09573.
    p = near(rises("76"), quote("69.36"))
    assert (p.text, p.amount, p.percent) == ("€6.64 away (9.57%)", "€6.64", "9.57%")
    assert p.to_go == divide(D("6.64"), D("69.36")) and not p.reached


def test_a_target_below_the_price_is_as_far_as_one_above() -> None:
    p = near(falls("60"), quote("69.36"))
    assert (p.text, p.to_go) == ("€9.36 away (13.49%)", divide(D("9.36"), D("69.36")))


@pytest.mark.parametrize(
    ("alert", "price"),
    [(rises("76"), "76"), (rises("76"), "80"), (falls("60"), "60"), (falls("60"), "59.99")],
)
def test_a_target_the_price_is_at_or_past_is_reached(alert: Alert, price: str) -> None:
    assert near(alert, quote(price)) == Progress(reached=True, text="Target reached", to_go=D(0))


def test_a_followed_target_is_measured_as_a_typed_one_is() -> None:
    p = near(follows("72", "20"), quote("69.36"))
    assert (p.text, p.to_go) == ("€2.64 away (3.81%)", divide(D("2.64"), D("69.36")))


def test_a_days_move_is_a_share_of_its_threshold() -> None:
    # G2: 1.80 / 100 = 1.8%, 1.8 / 5 = 0.36 of the way, 0.64 to go.
    p = near(moves("5"), quote("101.80", prev="100"))
    assert (p.text, p.to_go, p.reached) == ("moved 1.8% of 5% today", D("0.64"), False)
    assert (p.amount, p.percent) == (None, None)
    # G3: -2.25 / 50 = -4.5%, 4.5 / 5 = 0.9, 0.1 to go. A fall counts as a rise does.
    p = near(moves("5"), quote("47.75", prev="50"))
    assert (p.text, p.to_go, p.reached) == ("moved 4.5% of 5% today", D("0.1"), False)


def test_a_days_move_at_or_past_its_threshold_is_reached() -> None:
    # G14: -5.1%, and exactly -5% too.
    p = near(moves("5"), quote("94.90", prev="100"))
    assert (p.text, p.to_go, p.reached) == ("moved 5.1% of 5% today", D(0), True)
    p = near(moves("5"), quote("95.00", prev="100"))
    assert (p.text, p.to_go, p.reached) == ("moved 5% of 5% today", D(0), True)
    assert near(moves("5"), quote("94.99", prev="100")).reached
    assert not near(moves("5"), quote("95.01", prev="100")).reached


def test_on_a_splits_day_the_move_is_the_smaller_of_its_two_readings() -> None:
    third = SplitToday(Fraction(1, 3))

    def on_the_day(price: str, prev: str) -> Progress:
        return progress(
            moves("5"),
            quote(price, prev=prev),
            "EUR",
            1,
            locale="en_GB",
            split_today=third,
            quote_day=None,
        )

    # G11: as given (104 - 300) / 300 = -65.33%; scaled 300 / 3 = 100: 4%. 1 - 4/5 = 0.2.
    p = on_the_day("104", "300")
    assert (p.text, p.reached, p.to_go) == ("moved 4% of 5% today", False, D("0.2"))
    # G12: as given -64.67%; scaled 6%.
    p = on_the_day("106", "300")
    assert (p.text, p.reached, p.to_go) == ("moved 6% of 5% today", True, D(0))
    # G13: the source's previous close is already 100: 6% as given, 218% scaled.
    p = on_the_day("106", "100")
    assert (p.text, p.reached, p.to_go) == ("moved 6% of 5% today", True, D(0))
    assert on_the_day("104", "0").text == "No previous close to measure from"
    # Not told of the split, the move is the one as given, as on any day.
    assert near(moves("5"), quote("104", prev="300")).text == "moved 65.33% of 5% today"
    # A price target is not touched by it.
    assert progress(
        rises("76"), quote("69.36"), "EUR", 1, locale="en_GB", split_today=third, quote_day=None
    ) == near(rises("76"), quote("69.36"))


def test_a_move_measured_from_another_days_price_names_that_day() -> None:
    friday = date(2026, 2, 27)

    def on(alert: Alert, price: Quote) -> Progress:
        return progress(alert, price, "EUR", 1, locale="en_GB", split_today=None, quote_day=friday)

    # A weekend, a holiday, before the open: the move is the last session's, not today's.
    p = on(moves("5"), quote("101.80", prev="100"))
    assert (p.text, p.reached, p.to_go) == ("moved 1.8% of 5% on 27 Feb 2026", False, D("0.64"))
    p = on(moves("5"), quote("94.90", prev="100"))
    assert (p.text, p.reached, p.to_go) == ("moved 5.1% of 5% on 27 Feb 2026", True, D(0))
    assert on(moves("5"), quote("101.80")).text == "No previous close to measure from"
    # A distance from a price is the same whatever day the price is from.
    assert on(rises("76"), quote("69.36")) == near(rises("76"), quote("69.36"))


def test_the_day_of_a_price_is_named_only_when_it_is_not_today() -> None:
    new_york = ZoneInfo("America/New_York")
    friday_close = datetime(2026, 2, 27, 21, 0, tzinfo=UTC)
    assert quote_day(friday_close, new_york, NOW) == date(2026, 2, 27)
    assert quote_day(datetime(2026, 3, 4, 14, 31, tzinfo=UTC), new_york, NOW) is None
    # The day is the exchange's: 01:00 UTC on the 5th is still the 4th in New York,
    # and already the 5th for a coin, whose day is UTC's.
    late = datetime(2026, 3, 5, 1, 0, tzinfo=UTC)
    made = datetime(2026, 3, 4, 20, 0, tzinfo=UTC)
    assert quote_day(made, new_york, late) is None
    assert quote_day(made, UTC, late) == date(2026, 3, 4)


def test_a_pence_share() -> None:
    # G20: 0.80 - 0.742 = 0.058, and 0.058 / 0.742 = 0.07817.
    assert target_text(falls("0.80"), "GBP", 100, locale="en_GB") == "80p"
    p = near(rises("0.80"), quote("0.742", "GBP"), "GBP", 100)
    assert (p.text, p.amount, p.percent) == ("5.8p away (7.82%)", "5.8p", "7.82%")


def test_a_distance_is_not_rounded_to_cents() -> None:
    p = near(rises("69.3604"), quote("69.36"))
    assert p.text == "€0.0004 away (0%)" and p.to_go == divide(D("0.0004"), D("69.36"))


@pytest.mark.parametrize(
    ("alert", "price", "text"),
    [
        (rises("76"), None, "No price just now"),
        (rises("76"), quote("69.36", "USD"), "No price just now"),
        (moves("5"), None, "No price just now"),
        (moves("5"), quote("101.80"), "No previous close to measure from"),
        (moves("5"), quote("101.80", prev="0"), "No previous close to measure from"),
        (moves("5"), quote("101.80", prev="-1"), "No previous close to measure from"),
        (
            follows("72", "20", known=False),
            quote("69.36"),
            "No cost to follow just now: nothing is held, or its cost cannot be worked out",
        ),
        # Its old target, far below the price, is not "reached".
        (
            follows("60", "20", known=False),
            quote("69.36"),
            "No cost to follow just now: nothing is held, or its cost cannot be worked out",
        ),
        (
            follows("72", "20", known=False),
            None,
            "No cost to follow just now: nothing is held, or its cost cannot be worked out",
        ),
    ],
    ids=[
        "no quote",
        "another currency",
        "moves, no quote",
        "moves, no previous close",
        "moves, previous close 0",
        "moves, previous close below 0",
        "cost not known",
        "cost not known, old target passed",
        "cost not known, no quote",
    ],
)
def test_what_is_said_when_nothing_can_be_measured(
    alert: Alert, price: Quote | None, text: str
) -> None:
    assert near(alert, price) == Progress(reached=False, text=text, to_go=None)


def test_a_price_of_nothing_has_a_distance_and_no_part_of_the_price() -> None:
    p = near(rises("5"), quote("0"))
    assert (p.text, p.amount, p.percent, p.to_go) == ("€5.00 away", "€5.00", None, None)


# --- the order of a list -------------------------------------------------------------------


def test_the_order_of_a_list() -> None:
    # G4: 0 < 0.0957 < 0.10 < 0.64 < none. Made furthest first, so the order is not the ids'.
    rows = [
        ("no price", near(rises("76", 1), None), 1),
        ("G2", near(moves("5", 2), quote("101.80", prev="100")), 2),
        ("G3", near(moves("5", 3), quote("47.75", prev="50")), 3),
        ("G1", near(rises("76", 4), quote("69.36")), 4),
        ("reached", near(rises("60", 5), quote("69.36")), 5),
    ]
    assert [name for name, _p, _id in sorted(rows, key=lambda row: order(row[1], row[2]))] == [
        "reached",
        "G1",
        "G3",
        "G2",
        "no price",
    ]


def test_two_as_near_as_each_other_go_by_which_was_made_first() -> None:
    same = near(rises("76"), quote("69.36"))
    assert order(same, 3) < order(same, 7)
    reached = near(rises("60"), quote("69.36"))
    assert sorted([order(reached, 9), order(same, 3), order(reached, 2)]) == [
        (0, D(0), 2),
        (0, D(0), 9),
        (0, divide(D("6.64"), D("69.36")), 3),
    ]
    nothing = near(rises("76"), None)
    assert sorted([order(nothing, 8), order(nothing, 4)]) == [(1, D(0), 4), (1, D(0), 8)]


# --- its status ----------------------------------------------------------------------------


def said(alert: Alert, currency: str = "USD", scale: int = 1) -> str:
    return status_text(alert, "UTC", currency, scale, locale="en_GB")


def test_an_alert_that_waits_for_a_price_is_active_paused_or_fired() -> None:
    assert said(rises("400")) == "Active"
    assert said(rises("400", status="paused")) == "Paused"
    fired = an_alert("price", "rises_to", "400", status="fired", last_fired_at=FIRED)
    assert said(fired) == "Fired 4 Mar 2026, 14:40 UTC"
    assert said(an_alert("price", "rises_to", "400", status="fired")) == "Fired"
    # In the reader's own time zone, which is named.
    assert status_text(fired, "Europe/Berlin", "USD", 1, locale="en_GB") == (
        "Fired 4 Mar 2026, 15:40 CET"
    )


def waiting(kind: AlertKind, direction: AlertDirection, threshold: str, **more: object) -> Alert:
    alert = an_alert(
        kind, direction, threshold, armed=False, after_fire="keep", last_fired_at=FIRED
    )
    for name, value in more.items():
        setattr(alert, name, value)
    return alert


def test_a_waiting_alert_says_what_it_waits_for() -> None:
    # G5: 400 x (1 - 0.02) = 392.
    assert said(waiting("price", "rises_to", "400")) == (
        "Fired 4 Mar 2026, 14:40 UTC; waits for the price to go back past US$392.00"
    )
    # G6: 300 x (1 + 0.02) = 306.
    assert said(waiting("price", "falls_to", "300")) == (
        "Fired 4 Mar 2026, 14:40 UTC; waits for the price to go back past US$306.00"
    )
    assert said(waiting("pct_day", "moves", "5")) == (
        "Fired 4 Mar 2026, 14:40 UTC; waits for the next day"
    )
    # In pence for a share quoted in pence: 0.80 x 0.98 = 0.784.
    assert said(waiting("price", "rises_to", "0.80"), "GBP", 100) == (
        "Fired 4 Mar 2026, 14:40 UTC; waits for the price to go back past 78.4p"
    )


def test_the_level_said_is_the_one_that_arms_the_alert_again() -> None:
    for direction, level in (("rises_to", "392"), ("falls_to", "306")):
        threshold = D("400") if direction == "rises_to" else D("300")
        assert rearm_level(direction, threshold, D(2)) == D(level)
        assert back_across(direction, threshold, D(2), D(level))
    assert not back_across("rises_to", D("400"), D(2), D("392.01"))
    assert not back_across("falls_to", D("300"), D(2), D("305.99"))


def test_a_waiting_alert_that_is_paused_or_has_no_cost_names_no_level() -> None:
    assert said(waiting("price", "rises_to", "400", status="paused")) == "Paused"
    # Its target is not known, so neither is the level the price has to go back past.
    lost = waiting("pct_cost", "rises_to", "400", follow_pct=D(20), target_known=False)
    # Not "Fired" alone, which is what a spent alert says.
    assert said(lost) == "Fired 4 Mar 2026, 14:40 UTC; waits for a cost to follow"
    known = waiting("pct_cost", "rises_to", "400", follow_pct=D(20))
    assert said(known) == (
        "Fired 4 Mar 2026, 14:40 UTC; waits for the price to go back past US$392.00"
    )


def test_a_waiting_alert_with_no_firing_on_record_still_says_it_waits() -> None:
    assert said(waiting("price", "rises_to", "400", last_fired_at=None)) == (
        "Waits for the price to go back past US$392.00"
    )
    assert said(waiting("pct_day", "moves", "5", last_fired_at=None)) == "Waits for the next day"
    lost = waiting(
        "pct_cost", "rises_to", "400", follow_pct=D(20), target_known=False, last_fired_at=None
    )
    assert said(lost) == "Waits for a cost to follow"


# --- the track -----------------------------------------------------------------------------


def test_the_track() -> None:
    # G23: the span is 76 - 50 = 26; 10 / 26 = 0.3846, and 19.36 / 26 = 0.7446.
    t = track(
        [falls("60", 1), rises("76", 2)], quote("69.36"), D("50"), True, "EUR", 1, locale="en_GB"
    )
    assert t is not None
    assert [(m.kind, m.at) for m in t.marks] == [
        ("cost", "0"),
        ("target", "38.5"),
        ("price", "74.5"),
        ("target", "100"),
    ]
    assert [m.label for m in t.marks] == [
        "Cost €50.00",
        "Warn me €60.00",
        "Price €69.36",
        "Sell €76.00",
    ]
    assert t.sentence == "€6.64 to go before your sell reminder (9.57%)"


def a_track(
    alerts: list[Alert],
    price: Quote | None = None,
    cost: str | None = None,
    held: bool = False,
    currency: str = "EUR",
    scale: int = 1,
) -> object:
    return track(
        alerts,
        price,
        None if cost is None else D(cost),
        held,
        currency,
        scale,
        locale="en_GB",
    )


def test_the_sentence_is_about_the_nearest_target_still_to_reach() -> None:
    def sentence(alerts: list[Alert], held: bool) -> str | None:
        t = track(alerts, quote("69.36"), None, held, "EUR", 1, locale="en_GB")
        assert t is not None
        return t.sentence

    both = [rises("80", 1), falls("65", 2)]
    # 4.36 / 69.36 = 6.29% is nearer than 10.64 / 69.36 = 15.34%.
    assert sentence(both, True) == "€4.36 to go before your warning (6.29%)"
    assert sentence(both, False) == "€4.36 to go before your buy reminder (6.29%)"
    assert sentence([rises("76")], False) == "€6.64 to go before your watch alert (9.57%)"
    assert sentence([rises("76")], True) == "€6.64 to go before your sell reminder (9.57%)"
    # A target already reached is on the track and not in the sentence.
    assert sentence([rises("69", 1), rises("76", 2)], True) == (
        "€6.64 to go before your sell reminder (9.57%)"
    )


def test_the_sentence_is_only_about_an_alert_that_can_fire() -> None:
    # As "Alerts closest to firing", a watchlist's row and a pinned card (ruling
    # R-T14): a paused alert, and one that has fired and waits to be armed again,
    # are marked on the track and not counted down to.
    paused = rises("72", 1, "paused")
    waits = rises("70", 2)
    waits.armed = False
    alerts = [paused, waits, rises("76", 3)]
    t = track(alerts, quote("69.36"), None, True, "EUR", 1, locale="en_GB")
    assert t is not None
    assert [m.label for m in t.marks if m.kind == "target"] == [
        "Sell €70.00",
        "Sell €72.00",
        "Sell €76.00",
    ]
    assert t.sentence == "€6.64 to go before your sell reminder (9.57%)"
    # With none that can fire there are marks and no sentence.
    t = track([paused, waits], quote("69.36"), None, True, "EUR", 1, locale="en_GB")
    assert t is not None and len(t.marks) == 3 and t.sentence is None


def test_the_track_has_the_targets_that_are_active_or_paused_and_known() -> None:
    alerts = [
        rises("76", 1),
        rises("90", 2, "paused"),
        # Not on it: fired, a day's move, and a followed target with no cost.
        rises("120", 3, "fired"),
        moves("5", 4),
        follows("150", "20", known=False, alert_id=5),
        follows("72", "20", alert_id=6),
    ]
    t = track(alerts, quote("69.36"), None, True, "EUR", 1, locale="en_GB")
    assert t is not None
    assert [(m.kind, m.label) for m in t.marks] == [
        ("price", "Price €69.36"),
        ("target", "Sell €72.00"),
        ("target", "Sell €76.00"),
        ("target", "Sell €90.00"),
    ]
    assert (t.marks[0].at, t.marks[-1].at) == ("0", "100")
    assert t.sentence == "€2.64 to go before your sell reminder (3.81%)"


def test_a_track_of_a_pence_share_is_in_pence() -> None:
    t = track([rises("0.80")], quote("0.742", "GBP"), D("0.70"), True, "GBP", 100, locale="en_GB")
    assert t is not None
    # 0.042 / 0.10 = 42.
    assert [(m.kind, m.at, m.label) for m in t.marks] == [
        ("cost", "0", "Cost 70p"),
        ("price", "42", "Price 74.2p"),
        ("target", "100", "Sell 80p"),
    ]
    assert t.sentence == "5.8p to go before your sell reminder (7.82%)"


def test_a_track_needs_a_price_and_a_target_and_somewhere_to_go() -> None:
    assert a_track([rises("76")], None, "50") is None
    assert a_track([rises("76")], quote("69.36", "USD"), "50") is None
    assert a_track([], quote("69.36"), "50") is None
    assert a_track([moves("5")], quote("69.36", prev="68"), "50") is None
    assert a_track([rises("76", status="fired")], quote("69.36"), "50") is None
    assert a_track([follows("76", "20", known=False)], quote("69.36"), "50") is None
    # Every value is the same: there is nowhere along the track to put them.
    assert a_track([rises("76")], quote("76"), "76") is None
    assert a_track([rises("76")], quote("76")) is None
    assert a_track([rises("76")], quote("69.36"), "50") is not None


def test_a_reached_target_has_no_sentence() -> None:
    t = track([rises("60")], quote("69.36"), D("50"), True, "EUR", 1, locale="en_GB")
    assert t is not None and t.sentence is None
    assert [(m.kind, m.at) for m in t.marks] == [
        ("cost", "0"),
        ("target", "51.7"),
        ("price", "100"),
    ]


def test_marks_at_the_same_place_keep_cost_then_targets_then_price() -> None:
    t = track(
        [rises("60", 1), falls("60", 2)], quote("60"), D("50"), True, "EUR", 1, locale="en_GB"
    )
    assert t is not None
    assert [(m.kind, m.at) for m in t.marks] == [
        ("cost", "0"),
        ("target", "100"),
        ("target", "100"),
        ("price", "100"),
    ]
