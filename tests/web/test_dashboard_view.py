"""What the watchlists and the dashboard show beside a price: a small chart, and the
alert the price is nearest to.

Every symbol and price is made up.
"""

from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Literal

from stocker.db.models import Alert
from stocker.domain.exact import divide
from stocker.domain.types import Quote
from stocker.web.dashboard_view import NearAlert, nearest_alert, sparkline

NOW = datetime(2026, 1, 2, 15, 0, tzinfo=UTC)


def alert(
    alert_id: int,
    direction: Literal["rises_to", "falls_to"],
    threshold: str,
    status: Literal["active", "paused", "fired"] = "active",
) -> Alert:
    return Alert(
        id=alert_id,
        user_id=1,
        instrument_id=1,
        kind="price",
        direction=direction,
        threshold=D(threshold),
        original_threshold=D(threshold),
        status=status,
        created_at=NOW,
    )


def quote(price: str, currency: str = "EUR") -> Quote:
    return Quote(
        instrument_id=1,
        price=D(price),
        currency=currency,
        prev_close=None,
        as_of=NOW,
        market_state=None,
        source="fake",
    )


# --- the small chart -----------------------------------------------------------------------


def test_a_sparkline_runs_left_to_right_and_low_to_high() -> None:
    assert sparkline([D("10"), D("20"), D("15")]) == "0.0,34.0 55.0,2.0 110.0,18.0"
    assert sparkline([D("10")]) is None and sparkline([D("5"), D("5")]) == "0.0,18.0 110.0,18.0"


def test_a_sparkline_with_nothing_to_draw_is_none() -> None:
    assert sparkline([]) is None


def test_a_sparkline_fits_the_room_it_is_given_and_rounds_to_one_place() -> None:
    assert sparkline([D("1"), D("2"), D("4"), D("3")], width=100, height=20) == (
        "0.0,18.0 33.3,12.7 66.7,2.0 100.0,7.3"
    )
    # Prices of any size, and of many places: only their shape is drawn.
    assert sparkline([D("0.000001234"), D("0.000001236"), D("0.000001235")]) == (
        "0.0,34.0 55.0,2.0 110.0,18.0"
    )


# --- the nearest alert ---------------------------------------------------------------------


def test_the_nearest_alert_is_the_closest_active_one() -> None:
    alerts = [
        alert(1, "rises_to", "76"),
        alert(2, "falls_to", "65"),
        # Nearer than either, and not counted: it is not waiting for anything.
        alert(3, "rises_to", "70", "paused"),
        alert(4, "falls_to", "69", "fired"),
    ]
    price = quote("69.36")
    assert nearest_alert(alerts, price, False, 1, locale="en_GB") == NearAlert(
        label="Buy",
        target="€65.00",
        away="€4.36 away (6.29%)",
        fraction=divide(D("4.36"), D("69.36")),
    )
    held = nearest_alert(alerts, price, True, 1, locale="en_GB")
    assert held is not None and held.label == "Warn me"
    above = nearest_alert(alerts[:1], price, True, 1, locale="en_GB")
    assert above is not None
    assert (above.label, above.target, above.away) == ("Sell", "€76.00", "€6.64 away (9.57%)")


def test_there_is_no_nearest_alert_without_an_active_one_or_without_a_price() -> None:
    assert nearest_alert([], quote("69.36"), False, 1, locale="en_GB") is None
    paused = [alert(1, "rises_to", "70", "paused")]
    assert nearest_alert(paused, quote("69.36"), False, 1, locale="en_GB") is None
    assert nearest_alert([alert(1, "rises_to", "76")], None, False, 1, locale="en_GB") is None


def test_two_alerts_as_near_as_each_other_give_the_one_made_first() -> None:
    alerts = [alert(2, "falls_to", "68"), alert(1, "rises_to", "72")]
    near = nearest_alert(alerts, quote("70"), False, 1, locale="en_GB")
    assert near is not None and (near.label, near.target) == ("Watch", "€72.00")


def test_a_pence_share_has_its_target_and_its_distance_in_pence() -> None:
    near = nearest_alert(
        [alert(1, "rises_to", "0.80")], quote("0.742", "GBP"), True, 100, locale="en_GB"
    )
    assert near is not None
    assert (near.label, near.target, near.away) == ("Sell", "80p", "5.8p away (7.82%)")


def test_a_distance_smaller_than_a_cent_is_not_rounded_away() -> None:
    near = nearest_alert(
        [alert(1, "rises_to", "69.3604")], quote("69.36"), False, 1, locale="en_GB"
    )
    assert near is not None
    assert (near.target, near.away) == ("€69.3604", "€0.0004 away (0%)")
