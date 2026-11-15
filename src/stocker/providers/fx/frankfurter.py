"""Exchange rates from Frankfurter: reference rates of central banks, blended by it.

One request answers for one base currency and any number of quotes, today or on a day
in the past. Each row of the answer names the day its rate is for. For a day on which
no source of its published, that is an earlier day, and it is the day handed on: a
rate is never dated by the day that was asked for. Frankfurter needs no key and asks
for no credit. See https://frankfurter.dev/.

These are daily reference rates, not prices that move through the day, so none of
them is marked live.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import ProviderUnavailable, SymbolNotSupported
from stocker.domain.types import FxRate
from stocker.providers.fx import (
    day_in,
    latest_believable_day,
    refuse_unless_currencies,
    usable_rate,
)
from stocker.providers.http import JsonClient
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import FxHistoricalProvider, FxLiveProvider

URL = "https://api.frankfurter.dev/v2/rates"

_CLIENT_ERRORS = range(400, 500)
_CODE = re.compile(r"[A-Z]{3}", re.ASCII)


class _Declined(Exception):
    """Frankfurter answered that it cannot do what was asked, and said why."""

    def __init__(self, reason: str) -> None:
        super().__init__()
        # Its own words. Looked at for the currency they name, and never passed on.
        self.reason = reason


class FrankfurterProvider:
    id: ClassVar[str] = "frankfurter"
    display_name: ClassVar[str] = "Frankfurter"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, client: JsonClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        """Frankfurter's latest rate from ``base`` to each of ``quotes`` it has one for,
        each with the day it is for. One request, as a rule.

        Frankfurter refuses a whole request for one currency it does not have, and
        names it. Then the others are asked for again without it, so that one such
        currency does not cost every other rate. Raises ``SymbolNotSupported`` if it
        has not got ``base``, or declines for a reason that names none of ``quotes``.
        """
        refuse_unless_currencies(base, *quotes)
        wanted = list(dict.fromkeys(quotes))
        while wanted:
            try:
                return await self._rates(base, wanted, None)
            except _Declined as declined:
                named = set(_CODE.findall(declined.reason))
                remaining = [quote for quote in wanted if quote not in named]
                if base in named or len(remaining) == len(wanted):
                    raise SymbolNotSupported(f"{self.id}: {base}") from None
                wanted = remaining
        return []

    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        """Frankfurter's rate from ``base`` to ``quote`` for the day ``on``, or for the
        nearest earlier day it has one for, dated as that day.

        Raises ``SymbolNotSupported`` if it has none, or has not got one of the two.
        """
        refuse_unless_currencies(base, quote)
        try:
            rates = await self._rates(base, [quote], on)
        except _Declined:
            rates = []
        if not rates:
            raise SymbolNotSupported(f"{self.id}: {base} to {quote} on {on.isoformat()}")
        return rates[0]

    async def _rates(self, base: str, quotes: Sequence[str], on: date | None) -> list[FxRate]:
        """The rates in one answer: for the latest day, or for ``on`` when it is given.

        Raises ``_Declined`` when Frankfurter says the request is one it cannot answer,
        and ``ProviderUnavailable`` when what it sent is not a list of rates.
        """
        params = {"base": base, "quotes": ",".join(quotes)}
        if on is not None:
            params["date"] = on.isoformat()
        try:
            rows = await self._client.get(URL, params)
        except ProviderUnavailable as error:
            reason = _reason_given(error)
            if reason is None:
                raise
            raise _Declined(reason) from None
        if not isinstance(rows, list):
            raise ProviderUnavailable(f"{self.id}: the answer is not a list of rates")
        now = self._clock.now()
        latest = latest_believable_day(now, on)
        rates: dict[str, FxRate] = {}
        for row in rows:
            if not isinstance(row, Mapping) or row.get("base") != base:
                continue
            quote = row.get("quote")
            rate = usable_rate(row.get("rate"))
            day = day_in(row.get("date"))
            if not isinstance(quote, str) or quote not in quotes or quote in rates:
                continue
            if rate is None or day is None or day > latest:
                continue
            rates[quote] = FxRate(
                base=base,
                quote=quote,
                rate=rate,
                rate_date=day,
                live=False,
                source=self.id,
                fetched_at=now,
            )
        return list(rates.values())


def _reason_given(error: ProviderUnavailable) -> str | None:
    """Why Frankfurter declined a request, if ``error`` is it saying so: a client
    error whose body is ``{"status": ..., "message": ...}``."""
    body: Any = error.body
    if error.status not in _CLIENT_ERRORS or not isinstance(body, Mapping):
        return None
    reason = body.get("message")
    return reason if isinstance(reason, str) and "status" in body else None


SPEC = ProviderSpec(
    id=FrankfurterProvider.id,
    display_name=FrankfurterProvider.display_name,
    requires_api_key=FrankfurterProvider.requires_api_key,
    capabilities=frozenset({"fx_live", "fx_historical"}),
    factory=lambda context: FrankfurterProvider(
        JsonClient(FrankfurterProvider.id, context.http, context.throttle), context.clock
    ),
    # Frankfurter names no number: it has no quotas, and limits requests "to prevent
    # abuse". These are kept low on purpose.
    limits=Limits(per_minute=30, burst=5),
    terms_url="https://frankfurter.dev/",
)

if TYPE_CHECKING:

    def _fulfils_the_contracts(
        provider: FrankfurterProvider,
    ) -> tuple[FxLiveProvider, FxHistoricalProvider]:
        # Type-checked proof, never run.
        return provider, provider
