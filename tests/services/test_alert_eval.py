from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal

import pytest

from stocker.domain.types import Quote
from stocker.services.alert_eval import MAX_QUOTE_AGE, AlertView, Fire, evaluate, target_met

NOW = datetime(2026, 3, 4, 12, 0, tzinfo=UTC)


def quote(price: str, as_of: datetime = NOW) -> Quote:
    return Quote(
        instrument_id=1,
        price=Decimal(price),
        currency="GBP",
        prev_close=None,
        as_of=as_of,
        market_state=None,
        source="fake",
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
