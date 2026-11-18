"""What follows a trade, wherever it was typed: the command line and the pages share it.

Before a trade is checked, the splits of its instrument are fetched, since a sell of
shares that a split made is only covered once the split is stored. After a trade, a
split or a dividend entry has changed, the dividend estimates are brought into line
with the trades and splits stored now.

Each awaits a service, and reads the database on a worker thread. Neither words what
it did: the caller says it its own way.
"""

import asyncio

from stocker.datalayer import DataLayer
from stocker.domain.errors import ProviderError
from stocker.providers.router import InstrumentRef
from stocker.services.instruments import instrument_refs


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


def _ref(data: DataLayer, instrument_id: int) -> InstrumentRef | None:
    with data.session_factory() as session:
        return instrument_refs(session, [instrument_id]).get(instrument_id)
