"""What follows a trade, wherever it was typed: the command line and the pages share it.

Before a trade is checked, the splits of its instrument are fetched, since a sell of
shares that a split made is only covered once the split is stored. After a trade, a
split or a dividend entry has changed, the dividend estimates are brought into line
with the trades and splits stored now, and so is the target of each alert that
follows what the shares held cost.

After many trades brought in at once, from a file, the same follows once for each
instrument and not once for each trade (``after_import``), and the exchange rates
the gains of those instruments ask for are fetched, so that the holdings page finds
them stored. Their splits are not fetched there: whoever judged the trades fetched
them first, since a sell is judged by them.

Each awaits a service, and reads the database on a worker thread. None words what
it did: the caller says it its own way.
"""

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date

from stocker.datalayer import DataLayer
from stocker.db.models import Instrument
from stocker.domain import gains
from stocker.domain.errors import ProviderError
from stocker.providers.router import InstrumentRef
from stocker.services import user_settings
from stocker.services.instruments import instrument_refs
from stocker.services.trades import as_trade, trades_of

logger = logging.getLogger(__name__)

# How many past exchange rates are asked for at a time after an import.
RATES_AT_ONCE = 4


@dataclass(frozen=True)
class Followed:
    """What was done after an import. Each counts what went through, not what changed."""

    # The instruments whose dividend estimates were brought into line.
    dividends: int
    # The instruments whose followed targets were worked out again.
    targets: int
    # The past exchange rates that were asked for and had.
    rates: int


async def splits_synced(data: DataLayer, instrument_id: int) -> bool:
    """Fetch and apply the instrument's splits. False if they could not be fetched.

    The trade goes on either way, checked against the splits already stored.
    """
    ref = await asyncio.to_thread(_ref, data, instrument_id)
    if ref is None:
        return False
    try:
        synced = await data.splits.sync(ref)
    except ProviderError:
        return False
    return synced.result.splits_error is None


async def dividends_follow(data: DataLayer, portfolio_id: int | None, instrument_id: int) -> int:
    """Bring the dividend estimates for the instrument into line with its trades and splits.

    Those of the portfolio named, or of every portfolio when none is.

    Answers how many estimates now have an amount to check: nothing need be said of
    it unless there is one.
    """
    ref = await asyncio.to_thread(_ref, data, instrument_id)
    if ref is None:
        return 0
    refreshed = await data.dividends.refresh(ref, portfolio_id)
    return refreshed.flagged


async def alerts_follow(data: DataLayer, instrument_id: int) -> int:
    """Work out again the target of each alert that follows the cost of the instrument.

    Of every portfolio's and of all together: a trade in one moves the cost of all.
    Answers how many alerts changed. After a change that is of no one instrument, of
    how a portfolio works out cost or the deletion of one, ask ``all_alerts_follow``.

    Never raises: what it follows is stored already, and its caller has that to
    say. A refresh that failed is logged, and the next one, at the next check of
    the alerts, puts the targets right.
    """
    return await _followed(data, instrument_id)


async def all_alerts_follow(data: DataLayer) -> int:
    """``alerts_follow`` for every instrument: after a portfolio's way of working out
    cost has changed, or a portfolio is deleted."""
    return await _followed(data, None)


async def after_import(
    data: DataLayer, instrument_ids: Collection[int], *, rates: bool = True
) -> Followed:
    """What follows trades brought in at once, done once for each of their instruments.

    ``instrument_ids`` are the instruments trades were stored for. For each, one after
    another: its dividend estimates are brought into line, in every portfolio, and
    then the targets of the alerts that follow its cost are worked out again. Then,
    with ``rates``, every past exchange rate the gains of those instruments ask for in
    the display currency is asked for once, at most ``RATES_AT_ONCE`` at a time: the
    ones the holdings page asks for, which it then finds stored.

    No split is fetched: that was done before the trades were judged. No alert is
    written but the targets that follow a cost, and none is armed.

    Never raises: the trades are stored already, and nobody may be waiting. What fails
    is logged, by the class of its error, and left out of the count. The next check of
    the alerts puts a target right, and the page that needs a rate asks for it again.

    It may be stopped half done, as closing the data layer stops it when it was begun
    in the background: each step stores what it did by itself, and what was not done
    is done the same way later. A command, which ends when it has spoken, waits for it.
    """
    ids = sorted(set(instrument_ids))
    dividends = targets = 0
    for instrument_id in ids:
        try:
            await dividends_follow(data, None, instrument_id)
        except Exception as error:
            # Only the class: a database error's text repeats the row it could not write.
            logger.warning(
                "The dividends of an instrument could not be brought into line after "
                "an import (%s)",
                type(error).__name__,
            )
        else:
            dividends += 1
        if await _refreshed(data, instrument_id) is not None:
            targets += 1
    fetched = await _rates_fetched(data, ids) if rates else 0
    return Followed(dividends=dividends, targets=targets, rates=fetched)


async def _rates_fetched(data: DataLayer, instrument_ids: Collection[int]) -> int:
    """Ask for each past rate the gains of the instruments need. How many were had."""
    try:
        needed = await asyncio.to_thread(_rates_needed, data, instrument_ids)
    except Exception as error:
        logger.warning(
            "The exchange rates an import needs could not be worked out (%s)",
            type(error).__name__,
        )
        return 0
    gate = asyncio.Semaphore(RATES_AT_ONCE)

    async def fetched(base: str, quote: str, on: date) -> bool:
        async with gate:
            try:
                await data.fx.historical(base, quote, on)
            except Exception as error:
                logger.warning(
                    "An exchange rate an import needs could not be fetched (%s)",
                    type(error).__name__,
                )
                return False
            return True

    return sum(await asyncio.gather(*(fetched(*rate) for rate in needed)))


def _rates_needed(data: DataLayer, instrument_ids: Collection[int]) -> list[tuple[str, str, date]]:
    """Each (base, quote, day) the holdings page would ask for, for the trades of the
    instruments: every one once. The rate of now is left to the page."""
    needed: set[tuple[str, str, date]] = set()
    with data.session_factory() as session:
        display = user_settings.display_currency(session)
        for instrument_id in instrument_ids:
            instrument = session.get(Instrument, instrument_id)
            if instrument is None:
                continue
            # Of every portfolio at once: a rate is of a trade, whoever's it is.
            trades = [as_trade(row) for row in trades_of(session, None, instrument_id)]
            needed |= {
                (base, quote, on)
                for base, quote, on in gains.rates_needed(
                    trades, instrument.quote_currency, display, held=True
                )
                if on is not None
            }
    return sorted(needed)


async def _followed(data: DataLayer, instrument_id: int | None) -> int:
    return await _refreshed(data, instrument_id) or 0


async def _refreshed(data: DataLayer, instrument_id: int | None) -> int | None:
    """How many alerts' targets changed, None if they could not be worked out again."""
    try:
        return await data.follow_targets.refresh(instrument_id)
    except Exception as error:
        # Only the class: a database error's text repeats the row it could not write.
        logger.warning(
            "The targets of the alerts that follow a cost could not be worked out again (%s)",
            type(error).__name__,
        )
        return None


def _ref(data: DataLayer, instrument_id: int) -> InstrumentRef | None:
    with data.session_factory() as session:
        return instrument_refs(session, [instrument_id]).get(instrument_id)
