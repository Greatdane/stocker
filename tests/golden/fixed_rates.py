"""Exchange rates for the golden cases: the ones a test wrote down, and no others."""

from datetime import date
from decimal import Decimal

from stocker.domain.gains import Rate

# The day every current rate here is from.
TODAY = date(2026, 11, 18)


class FixedRates:
    """Rates from two tables, and None for anything else. Counts what it was asked."""

    def __init__(
        self,
        historical: dict[tuple[str, str, date], str] | None = None,
        live: dict[tuple[str, str], str] | None = None,
        provisional: frozenset[date] = frozenset(),
    ) -> None:
        self._historical = dict(historical or {})
        self._live = dict(live or {})
        # The days whose rates are not final yet.
        self._provisional = provisional
        # Every (base, quote, day) asked for, in order; the day is None for a current rate.
        self.asked: list[tuple[str, str, date | None]] = []

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        self.asked.append((base, quote, on))
        rate = self._historical.get((base, quote, on))
        if rate is None:
            return None
        return Rate(Decimal(rate), on, provisional=on in self._provisional)

    def live(self, base: str, quote: str) -> Rate | None:
        self.asked.append((base, quote, None))
        rate = self._live.get((base, quote))
        return None if rate is None else Rate(Decimal(rate), TODAY)
