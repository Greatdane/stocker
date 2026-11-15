"""Exchange rates from the Currency API that fawazahmed0 publishes: one file a day for
each base currency, served from a content delivery network.

A file holds the rate from its base to every currency the project has, under codes in
small letters, and names the day it is for. There is a file for each calendar day
since the project began publishing in this form, and none for a day before that or
for a day still to come: then the address is not found, which is "no rate", not an
outage.

The project asks every user to fall back to its second host when the first fails
(https://github.com/fawazahmed0/exchange-api), so a request that fails is made once
more there. A refusal is the exception: it is not answered with another request.

The data is CC0-1.0 and needs no key and no credit. The rates are daily, so none of
them is marked live.
"""

from collections.abc import Mapping
from datetime import date
from typing import TYPE_CHECKING, Any, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import (
    ProviderError,
    ProviderUnavailable,
    RateLimited,
    SymbolNotSupported,
)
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

# ``{day}`` is ``latest`` or a day as YYYY-MM-DD; ``{base}`` is in small letters.
FIRST_HOST = (
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{day}/v1/currencies/{base}.json"
)
SECOND_HOST = "https://{day}.currency-api.pages.dev/v1/currencies/{base}.json"

_LATEST = "latest"


class Fawazahmed0Provider:
    id: ClassVar[str] = "fawazahmed0"
    display_name: ClassVar[str] = "Currency API (fawazahmed0)"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, client: JsonClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        """The latest rate from ``base`` to each of ``quotes`` the file has one for,
        dated as the file is. One request, or two when the first host fails.

        Raises ``SymbolNotSupported`` if there is no file for ``base``.
        """
        refuse_unless_currencies(base, *quotes)
        wanted = list(dict.fromkeys(quotes))
        if not wanted:
            return []
        return await self._rates(base, wanted, None)

    async def get_historical(self, base: str, quote: str, on: date) -> FxRate:
        """The rate from ``base`` to ``quote`` in the file for the day ``on``, dated as
        the file is.

        Raises ``SymbolNotSupported`` if there is no file for that day or it has no
        such rate. The project publishes a file for every day, so no earlier day is
        looked at.
        """
        refuse_unless_currencies(base, quote)
        rates = await self._rates(base, [quote], on)
        if not rates:
            raise SymbolNotSupported(f"{self.id}: {base} to {quote} on {on.isoformat()}")
        return rates[0]

    async def _rates(self, base: str, quotes: list[str], on: date | None) -> list[FxRate]:
        """The rates the file for ``on`` has, or the latest file when ``on`` is None."""
        day, table = await self._file(base, on)
        now = self._clock.now()
        if day > latest_believable_day(now, on):
            return []
        rates = []
        for quote in quotes:
            rate = usable_rate(table.get(quote.lower()))
            if rate is not None:
                rates.append(
                    FxRate(
                        base=base,
                        quote=quote,
                        rate=rate,
                        rate_date=day,
                        live=False,
                        source=self.id,
                        fetched_at=now,
                    )
                )
        return rates

    async def _file(self, base: str, on: date | None) -> tuple[date, Mapping[str, Any]]:
        """The day a file is for and its rates from ``base``, by the code of each
        currency in small letters. Asked of the first host, and of the second if that
        fails in any way but a refusal; what the second says stands.
        """
        where = {"day": _LATEST if on is None else on.isoformat(), "base": base.lower()}
        try:
            return await self._read(FIRST_HOST.format(**where), where["base"])
        except RateLimited:
            # Also when it is our own limiter holding the request back.
            raise
        except ProviderError:
            return await self._read(SECOND_HOST.format(**where), where["base"])

    async def _read(self, url: str, key: str) -> tuple[date, Mapping[str, Any]]:
        """One file. Raises ``ProviderUnavailable`` if it is not laid out as one."""
        body = await self._client.get(url)
        if isinstance(body, Mapping):
            day, table = day_in(body.get("date")), body.get(key)
            if day is not None and isinstance(table, Mapping):
                return day, table
        raise ProviderUnavailable(f"{self.id}: the file is not a table of rates with its day")


SPEC = ProviderSpec(
    id=Fawazahmed0Provider.id,
    display_name=Fawazahmed0Provider.display_name,
    requires_api_key=Fawazahmed0Provider.requires_api_key,
    capabilities=frozenset({"fx_live", "fx_historical"}),
    factory=lambda context: Fawazahmed0Provider(
        JsonClient(Fawazahmed0Provider.id, context.http, context.throttle), context.clock
    ),
    # The project states no limit. These are kept low on purpose: the files change
    # once a day.
    limits=Limits(per_minute=30, burst=5),
    terms_url="https://github.com/fawazahmed0/exchange-api",
)

if TYPE_CHECKING:

    def _fulfils_the_contracts(
        provider: Fawazahmed0Provider,
    ) -> tuple[FxLiveProvider, FxHistoricalProvider]:
        # Type-checked proof, never run.
        return provider, provider
