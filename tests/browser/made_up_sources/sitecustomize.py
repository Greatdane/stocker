"""Two made-up sources in place of the real ones, in a stocker started with this folder
on its ``PYTHONPATH``, and in no other: Python loads a ``sitecustomize`` it finds on
its path before anything else runs.

One of the two needs a key, which the made-up source of ``STOCKER_PROVIDER=fake`` does
not. Neither opens a connection: the one that needs a key answers every try of it as a
source that cannot be reached would. No module of a real source is loaded, so nothing
here depends on a client honouring a proxy.
"""

from stocker.domain.errors import ProviderUnavailable
from stocker.domain.types import SymbolInfo
from stocker.providers import registry
from stocker.providers.base import KeyCheck
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderContext, ProviderSpec, Registry

_LIMITS = Limits(per_minute=60_000, burst=10_000)


class _MadeUp:
    """A source nobody can reach, which says so whatever it is asked."""

    async def describe(self, symbol: str) -> SymbolInfo:
        raise ProviderUnavailable("the made-up source is never there")


class KeyedSource(_MadeUp):
    id = "madeup_keyed"
    display_name = "Made-up keyed source"
    requires_api_key = True

    def __init__(self, context: ProviderContext) -> None:
        # It was built with a key, or it would not have been built at all.
        assert context.api_key

    async def check(self) -> KeyCheck:
        raise ProviderUnavailable("the made-up source is never there")


class OpenSource(_MadeUp):
    id = "madeup_open"
    display_name = "Made-up open source"
    requires_api_key = False

    def __init__(self, context: ProviderContext) -> None:
        pass


SPECS = tuple(
    ProviderSpec(
        id=source.id,
        display_name=source.display_name,
        requires_api_key=source.requires_api_key,
        capabilities=frozenset({"describe"}),
        factory=source,
        limits=_LIMITS,
    )
    for source in (KeyedSource, OpenSource)
)


def _made_up_registry(modules: object = None) -> Registry:
    """What ``load_registry`` answers here, whichever modules it is asked for."""
    return Registry(SPECS)


# Before ``stocker.datalayer`` is loaded, which takes the function from here by name.
registry.load_registry = _made_up_registry
