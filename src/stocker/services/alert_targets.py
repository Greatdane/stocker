"""The target of an alert that follows what the shares held cost.

Such an alert ("pct_cost") is for a price a percent above or below the cost of one
share: of the shares in one portfolio, or of those in all of them together. Its
target is stored, as every alert's is, so that the check reads one column whatever
the kind. It is never trusted for long: it is worked out again from what is held
whenever that may have changed, after a trade, a split, a change of how a portfolio
works out cost or the deletion of a portfolio, and at the start of every check.

The cost is the one the pages show: the total cost of what is held over the shares
held, as shares are counted today, in the instrument's own currency. So a split
needs no working into the target, and no exchange rate of today is asked for. Nor
is a price: working a target out asks no source for one.

With nothing held where the alert looks, or with a cost that cannot be worked out,
there is no target: the alert is marked as not knowing its target, and waits.
"""

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from stocker.db.models import Alert, AlertDirection, Instrument
from stocker.domain.exact import divide, maths
from stocker.services.alerts import Followed, follow_cost
from stocker.services.holdings import HoldingsService, cost_and_shares
from stocker.services.portfolios import PortfolioError
from stocker.services.splits import ALERT_PLACES

logger = logging.getLogger(__name__)


def follow_target(
    cost: Decimal, shares: Decimal, direction: AlertDirection, follow_pct: Decimal
) -> Decimal:
    """The price ``follow_pct`` percent from what one of ``shares`` cost.

    ``cost`` is what all of them cost: above it for "rises_to", below it for
    "falls_to". Rounded once, to ``ALERT_PLACES``, and written without zeros at its
    end. A fall of all of the cost or more gives nothing or less: the caller has no
    target then.

    Raises ``ValueError`` for another direction, and ``ZeroDivisionError`` for no shares.
    """
    with maths():
        if direction == "rises_to":
            parts = 100 + follow_pct
        elif direction == "falls_to":
            parts = 100 - follow_pct
        else:
            raise ValueError(f"no target follows a cost for the direction {direction!r}")
        # One division, the last thing done: 1000 x 120 / (20 x 100) is 60 exactly.
        rounded = divide(cost * parts, shares * 100).quantize(ALERT_PLACES)
        plain = rounded.normalize()
        exponent = plain.as_tuple().exponent
        # 3E+2 is written 300.
        whole = isinstance(exponent, int) and exponent > 0
        return plain.quantize(Decimal(1)) if whole else plain


@dataclass(frozen=True)
class _Following:
    """One stored alert that follows a cost, as it was when the refresh began."""

    instrument_id: int
    worked: Followed


class FollowTargets:
    """Works out the targets of the alerts that follow a cost, and stores them."""

    def __init__(self, session_factory: sessionmaker[Session], holdings: HoldingsService) -> None:
        self._session_factory = session_factory
        self._holdings = holdings
        # One refresh at a time, from its reading to its writing: of two at once,
        # the one that read the older cost could write last. Every caller of a
        # layer is on the layer's one event loop.
        self._one_at_a_time = asyncio.Lock()

    async def target_for(
        self,
        instrument_id: int,
        portfolio_id: int | None,
        direction: AlertDirection,
        follow_pct: Decimal,
    ) -> Decimal | None:
        """The target ``follow_pct`` percent from the cost of what is held now.

        Of the instrument in the portfolio, or in all of them when none is named.
        None when nothing of it is held there, when its cost cannot be worked out,
        and when the target would be nothing or less. Never raises for a cost that
        could not be asked for: that is logged by its class, and the answer is None.
        """
        try:
            totals = await self._totals(instrument_id, portfolio_id)
        except Exception as error:
            _log(instrument_id, error)
            return None
        return _target(totals, direction, follow_pct)

    async def refresh(self, instrument_id: int | None = None) -> int:
        """Work out again the target of every alert that follows a cost, or of those
        on one instrument, and answer how many rows changed.

        Whatever status an alert has. Every cost is asked for first, each once; then
        all the rows are written together, under the write lock, each only if it is
        still the alert its target was worked out for (``alerts.follow_cost``). An
        alert whose cost could not be asked for is marked as not knowing its target,
        logged by the class of what went wrong, and the rest go on.

        One refresh at a time: another one asked for meanwhile waits until this one
        has written, and so reads what is held after it. Raises only for a database
        that could not be read or written.
        """
        async with self._one_at_a_time:
            return await self._refresh(instrument_id)

    async def _refresh(self, instrument_id: int | None) -> int:
        following = await asyncio.to_thread(self._following, instrument_id)
        if not following:
            return 0
        costs: dict[tuple[int, int | None], tuple[Decimal, Decimal] | None] = {}
        for one in following:
            scope = (one.instrument_id, one.worked.portfolio_id)
            if scope in costs:
                continue
            try:
                costs[scope] = await self._totals(*scope)
            except Exception as error:
                _log(one.instrument_id, error)
                costs[scope] = None
        targets = [
            (
                one.worked,
                _target(
                    costs[one.instrument_id, one.worked.portfolio_id],
                    one.worked.direction,
                    one.worked.follow_pct,
                ),
            )
            for one in following
        ]
        return await asyncio.to_thread(self._write, targets)

    async def _totals(
        self, instrument_id: int, portfolio_id: int | None
    ) -> tuple[Decimal, Decimal] | None:
        """What is held of the instrument in that scope cost, and how many shares it is.

        None as ``cost_and_shares`` says, and for an instrument or a portfolio that is
        not there.
        """
        currency = await asyncio.to_thread(self._currency, instrument_id)
        if currency is None:
            return None
        try:
            # In the instrument's own currency: the cost needs no rate of today. And
            # without a price: the cost needs none, and this runs at every alert check.
            summary = await self._holdings.summary(
                currency, portfolio_id, instrument_id=instrument_id, priced=False
            )
        except PortfolioError:
            return None
        return cost_and_shares(summary.holdings)

    def _currency(self, instrument_id: int) -> str | None:
        with self._session_factory() as session:
            instrument = session.get(Instrument, instrument_id)
            return None if instrument is None else instrument.quote_currency

    def _following(self, instrument_id: int | None) -> list[_Following]:
        query = select(Alert).where(Alert.kind == "pct_cost").order_by(Alert.id)
        if instrument_id is not None:
            query = query.where(Alert.instrument_id == instrument_id)
        with self._session_factory() as session:
            return [
                _Following(
                    alert.instrument_id,
                    Followed(alert.id, alert.direction, alert.follow_pct, alert.portfolio_id),
                )
                for alert in session.scalars(query)
                # The table lets no alert of this kind be without one.
                if alert.follow_pct is not None
            ]

    def _write(self, targets: list[tuple[Followed, Decimal | None]]) -> int:
        """For a worker thread: the one write of a refresh. How many rows changed."""
        with self._session_factory() as session:
            # From the start, so that each alert is read as it is when it is written.
            session.execute(text("BEGIN IMMEDIATE"))
            changed = sum(follow_cost(session, worked, target) for worked, target in targets)
            session.commit()
            return changed


def _target(
    totals: tuple[Decimal, Decimal] | None, direction: AlertDirection, follow_pct: Decimal
) -> Decimal | None:
    """The target from a cost and its shares. None for no cost, and for a target of
    nothing or less, which no price falls to."""
    if totals is None:
        return None
    target = follow_target(*totals, direction, follow_pct)
    return target if target > 0 else None


def _log(instrument_id: int, error: Exception) -> None:
    # Only the class: an error's text may repeat what it could not read or write.
    logger.warning(
        "The cost an alert on instrument %d follows could not be worked out (%s)",
        instrument_id,
        type(error).__name__,
    )
