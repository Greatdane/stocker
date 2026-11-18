"""Every exchange rate a set of figures needs, fetched once, before any figure is worked out.

The maths asks for rates as it goes and cannot wait for one. So the rates it will ask
for are worked out first (``gains.rates_needed``), fetched here, and then read from
the book, which is the ``gains.Rates`` the maths takes.

A pair is asked for as it is needed: nothing is inverted and no other pair is tried.
A rate that could not be had is not in the book, and the book says why: no source
carries it, or it could not be asked for just now. Only the second is worth asking
again, and neither is ever kept: a new book asks afresh.

The book stores nothing. What the exchange-rate service keeps is its own business: a
rate for a day that is not final yet is not stored by it either, and reads here as
provisional.
"""

import asyncio
from collections.abc import Iterable
from datetime import date
from typing import Literal

from stocker.domain.errors import CapabilityNotSupported, ProviderError, SymbolNotSupported
from stocker.domain.gains import Rate
from stocker.services.fx import FutureDay, FxService

# Why a rate is not in the book. "none": no source had it when asked. "later": it
# could not be asked for just now.
Missing = Literal["none", "later"]

# (base, quote, day): the day is None for the current rate.
_Key = tuple[str, str, date | None]


class RateBook:
    """The rates that were loaded, read as the maths reads them. It is a ``gains.Rates``."""

    def __init__(self, fx: FxService) -> None:
        self._fx = fx
        self._rates: dict[_Key, Rate] = {}
        self._missing: dict[_Key, Missing] = {}

    async def load(self, needed: Iterable[tuple[str, str, date | None]]) -> None:
        """Ask for each of ``needed`` that was not asked for before, each once.

        Never raises for a rate that cannot be had: it is left out, and ``why_missing``
        says why.
        """
        new = [
            key
            for key in dict.fromkeys(needed)
            if key not in self._rates and key not in self._missing
        ]
        for key, answer in zip(new, await asyncio.gather(*map(self._ask, new)), strict=True):
            if isinstance(answer, Rate):
                self._rates[key] = answer
            else:
                self._missing[key] = answer

    def historical(self, base: str, quote: str, on: date) -> Rate | None:
        return self._rates.get((base, quote, on))

    def live(self, base: str, quote: str) -> Rate | None:
        return self._rates.get((base, quote, None))

    def why_missing(self, base: str, quote: str, on: date | None) -> Missing:
        """Why the book has no rate for the pair on ``on`` (None: the current one).

        A rate that was never loaded reads as "later": nobody was asked, so nobody
        said there is none.
        """
        return self._missing.get((base, quote, on), "later")

    async def _ask(self, key: _Key) -> Rate | Missing:
        base, quote, on = key
        try:
            if on is None:
                current = await self._fx.live(base, quote)
                return Rate(current.rate, current.rate_date, live=current.live)
            past = await self._fx.historical(base, quote, on)
            return Rate(past.rate, past.rate_date, provisional=not self._fx.is_final(on))
        except (SymbolNotSupported, CapabilityNotSupported, FutureDay):
            # Every source answered and none has it, none can do this at all, or the
            # day has not begun anywhere.
            return "none"
        except ProviderError:
            # Down, refusing for now, or refusing the key: no proof that there is no rate.
            return "later"
