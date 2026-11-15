"""Exchange rates from the open endpoint of ExchangeRate-API: every rate from one base
currency in one request, updated once a day.

Its terms are part of this module's ``SPEC``. It requires a credit wherever its rates
are shown ("Rates By Exchange Rate API", linking to its site) and forbids passing its
data on, though it may be kept. So it is built and switched off: no default chain
names it, and a user who switches it on gets the credit with it. It asks for no more
than a request an hour, and blocks an address that asks too often for twenty minutes.
See https://www.exchangerate-api.com/docs/free.

It has no rates for a day in the past. The rates are daily, so none is marked live.
"""

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar

from stocker.clock import Clock
from stocker.domain.errors import ProviderUnavailable, RateLimited, SymbolNotSupported
from stocker.domain.types import FxRate
from stocker.providers.fx import latest_believable_day, refuse_unless_currencies, usable_rate
from stocker.providers.http import JsonClient
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import Credit, ProviderSpec

if TYPE_CHECKING:
    from stocker.providers.base import FxLiveProvider

URL = "https://open.er-api.com/v6/latest/{base}"

# How long it keeps refusing once it has begun to, by its own documentation. It sends
# no ``Retry-After``.
BLOCK = timedelta(minutes=20)

_SUCCESS = "success"
# The ``error-type`` of an answer about a currency the service does not carry.
_NO_SUCH_CURRENCY = "unsupported-code"


def _update_day(seconds: object) -> date | None:
    """The day in UTC of a moment given in seconds since 1970, or None if it is none."""
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC).date()
    except (OverflowError, OSError, ValueError):
        return None


class OpenErApiProvider:
    id: ClassVar[str] = "open_er_api"
    display_name: ClassVar[str] = "ExchangeRate-API"
    requires_api_key: ClassVar[bool] = False

    def __init__(self, client: JsonClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock

    async def get_rates(self, base: str, quotes: list[str]) -> list[FxRate]:
        """The latest rate from ``base`` to each of ``quotes`` it has one for, dated by
        the day in UTC of its last update. One request.

        Raises ``RateLimited`` with its twenty minutes when it refuses,
        ``SymbolNotSupported`` when it says it has not got ``base``, and
        ``ProviderUnavailable`` when its answer does not report success otherwise.
        """
        refuse_unless_currencies(base, *quotes)
        wanted = list(dict.fromkeys(quotes))
        if not wanted:
            return []
        try:
            body = await self._client.get(URL.format(base=base))
        except RateLimited as refused:
            # Only its own refusal: a request our limiter held back has no status.
            if refused.status is not None and refused.retry_after is None:
                refused.retry_after = BLOCK
            raise
        if isinstance(body, Mapping) and body.get("error-type") == _NO_SUCH_CURRENCY:
            # The service is answering, and has no rates for this currency.
            raise SymbolNotSupported(f"{self.id}: {base}")
        if not isinstance(body, Mapping) or body.get("result") != _SUCCESS:
            raise ProviderUnavailable(f"{self.id}: the answer does not report success")
        table = body.get("rates")
        day = _update_day(body.get("time_last_update_unix"))
        if body.get("base_code") != base or day is None or not isinstance(table, Mapping):
            raise ProviderUnavailable(f"{self.id}: the answer is not rates for {base} with a time")
        now = self._clock.now()
        if day > latest_believable_day(now):
            return []
        rates = []
        for quote in wanted:
            rate = usable_rate(table.get(quote))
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


SPEC = ProviderSpec(
    id=OpenErApiProvider.id,
    display_name=OpenErApiProvider.display_name,
    requires_api_key=OpenErApiProvider.requires_api_key,
    capabilities=frozenset({"fx_live"}),
    factory=lambda context: OpenErApiProvider(
        JsonClient(OpenErApiProvider.id, context.http, context.throttle), context.clock
    ),
    # A ceiling on bursts only. What the service asks for is far less, a request an
    # hour, which these limits cannot say: whoever asks for its rates has to hold on to
    # them for that long.
    limits=Limits(per_minute=2, burst=1),
    enabled_by_default=False,
    credit=Credit("Rates By Exchange Rate API", "https://www.exchangerate-api.com", "settings"),
    redistributable=False,
    terms_url="https://www.exchangerate-api.com/docs/free",
)

if TYPE_CHECKING:

    def _fulfils_the_contract(provider: OpenErApiProvider) -> FxLiveProvider:
        # Type-checked proof, never run.
        return provider
