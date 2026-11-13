"""Deciding whether a price alert fires on a quote.

Pure functions: no database and no clock. The caller pairs each alert with
the quote for its own instrument and passes the current time in.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from stocker.domain.types import Quote

# A quote older than this is too old to act on.
MAX_QUOTE_AGE = timedelta(minutes=60)


@dataclass(frozen=True)
class AlertView:
    """The part of a stored alert that evaluation needs."""

    id: int
    direction: Literal["rises_to", "falls_to"]
    # In the major unit of the instrument's currency, as quote prices are.
    threshold: Decimal
    status: Literal["active", "paused", "fired"]


@dataclass(frozen=True)
class Fire:
    """An alert that has just been triggered, and the quote that triggered it."""

    alert_id: int
    # The direction and threshold the quote was judged against.
    direction: Literal["rises_to", "falls_to"]
    threshold: Decimal
    price: Decimal
    cause: Literal["target_reached"]
    # The ``id`` of the provider the quote came from.
    source: str
    as_of: datetime


def target_met(direction: str, threshold: Decimal, price: Decimal) -> bool:
    """Whether ``price`` has reached ``threshold`` in the alert's direction."""
    if direction == "rises_to":
        return price >= threshold
    if direction == "falls_to":
        return price <= threshold
    raise ValueError(f"unknown alert direction: {direction!r}")


def evaluate(alert: AlertView, quote: Quote, now: datetime) -> Fire | None:
    """Return the ``Fire`` for ``alert`` if ``quote`` triggers it, else None."""
    if alert.status != "active":
        return None
    if now - quote.as_of > MAX_QUOTE_AGE:
        return None
    if not target_met(alert.direction, alert.threshold, quote.price):
        return None
    return Fire(
        alert_id=alert.id,
        direction=alert.direction,
        threshold=alert.threshold,
        price=quote.price,
        cause="target_reached",
        source=quote.source,
        as_of=quote.as_of,
    )
