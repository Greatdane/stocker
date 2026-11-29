"""Trying a provider's key, and the words for a provider's state and for what it
supplies: what ``stocker providers`` and the Data sources section of Settings share.

Trying a key sends real requests to the provider, through the provider itself, so
each waits its turn at the rate limiter as any other request of it does. Nothing here
reads or prints a key.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime

from stocker.datalayer import DataLayer
from stocker.domain.errors import AuthError, CapabilityNotSupported, ProviderError
from stocker.domain.types import Capability, SymbolInfo
from stocker.i18n import _, format_when
from stocker.providers.base import KeyCheck, ProbeOutcome, Provider
from stocker.providers.health import Health
from stocker.providers.registry import ProviderSpec

# The zone a time is said in when nobody says which: the command line's.
_ZONE = "UTC"


async def try_key(provider: Provider, spec: ProviderSpec) -> KeyCheck | None:
    """What trying the provider's key shows, or None if there is nothing to try it on.

    A provider that can check its own key does. One that names a ``probe_symbol`` is
    asked to describe it, once, which says something about ``describe`` and about the
    key itself and nothing about the rest.
    """
    check: Callable[[], Awaitable[KeyCheck]] | None = getattr(provider, "check", None)
    if check is not None:
        return await check()
    symbol: str | None = getattr(provider, "probe_symbol", None)
    describe: Callable[[str], Awaitable[SymbolInfo]] | None = getattr(provider, "describe", None)
    if symbol is None or describe is None:
        return None
    outcomes: dict[Capability, ProbeOutcome] = dict.fromkeys(spec.capabilities, "unchecked")
    try:
        await describe(symbol)
    except AuthError:
        return KeyCheck(key_refused=True, outcomes=dict.fromkeys(spec.capabilities, "refused"))
    except CapabilityNotSupported:
        outcomes["describe"] = "refused"
    except ProviderError:
        pass
    else:
        outcomes["describe"] = "confirmed"
    return KeyCheck(key_refused=False, outcomes=outcomes)


def with_outcome(check: KeyCheck, outcome: ProbeOutcome) -> list[Capability]:
    """The capabilities whose try ended in ``outcome``, in a fixed order."""
    return sorted(c for c, found in check.outcomes.items() if found == outcome)


def state_words(
    data: DataLayer,
    spec: ProviderSpec,
    enabled: bool,
    key: str | None,
    health: Health | None,
    now: datetime,
    *,
    able: frozenset[Capability] | None = None,
    zone: str = _ZONE,
) -> str:
    """How the provider stands, in a word or two: off, wanting a key, well or not.

    ``able`` is what its key was found able to do, None if it was never tried: a key
    found able to do nothing, as one the provider refused is, is said before any
    health is, since the provider is then asked for nothing. ``zone`` is the time
    zone a rest is said to last until.
    """
    if not enabled:
        return _("switched off")
    if spec.requires_api_key and key is None:
        return _("needs a key")
    if spec.requires_api_key and able is not None and not able:
        return _("can do nothing with this key")
    if health is None or health.state == "ok":
        return _("ok")
    if health.state == "failing":
        return _("failing")
    # The stored state outlives the block it records: only the time says if it still runs.
    if health.blocked_until is None:
        return _("resting after a refusal")
    if health.blocked_until <= now:
        return _("ok")
    return _("resting until {time}").format(
        time=format_when(health.blocked_until, data.settings.locale, zone)
    )


def capability_words(capability: Capability) -> str:
    """What a capability is, as a person would say it: one phrase each."""
    words: dict[Capability, str] = {
        "quote": _("prices now"),
        "describe": _("what a symbol is"),
        "search": _("search"),
        "history_daily": _("daily price history"),
        "history_intraday": _("price history within a day"),
        "splits": _("splits"),
        "dividends": _("dividends"),
        "fx_live": _("exchange rates now"),
        "fx_historical": _("past exchange rates"),
        "fundamentals": _("market value and price to earnings"),
    }
    return words[capability]
