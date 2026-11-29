"""Trying a key, and the words for a source's state and for what it supplies: what the
command line and the Settings page share."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import ClassVar, get_args

import pytest
from sqlalchemy.orm import Session, sessionmaker

from stocker import key_check
from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.domain.errors import (
    AuthError,
    CapabilityNotSupported,
    ProviderError,
    ProviderUnavailable,
)
from stocker.domain.types import Capability, SymbolInfo
from stocker.providers.base import KeyCheck
from stocker.providers.health import Health
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderSpec

NOW = datetime(2026, 3, 4, 14, 40, tzinfo=UTC)
INFO = SymbolInfo(
    symbol="ZZZT",
    name="Made-up",
    kind="share",
    currency="USD",
    unit_scale=1,
    exchange_code=None,
    base_asset=None,
)


@pytest.fixture
async def data_layer(
    settings: Settings, session_factory: sessionmaker[Session]
) -> AsyncIterator[DataLayer]:
    layer = build_data_layer(settings, SystemClock(), session_factory)
    yield layer
    await layer.aclose()


class _Bare:
    id: ClassVar[str] = "madeup"
    display_name: ClassVar[str] = "Made-up source"
    requires_api_key: ClassVar[bool] = True


class _Checks(_Bare):
    """One that can say what its key showed."""

    def __init__(self, found: KeyCheck) -> None:
        self.found = found
        self.asked = 0

    async def check(self) -> KeyCheck:
        self.asked += 1
        return self.found


class _Describes(_Bare):
    """One that names a symbol to be tried on, and describes it or fails."""

    probe_symbol: ClassVar[str] = "ZZZT"

    def __init__(self, error: ProviderError | None = None) -> None:
        self.error = error
        self.asked: list[str] = []

    async def describe(self, symbol: str) -> SymbolInfo:
        self.asked.append(symbol)
        if self.error is not None:
            raise self.error
        return INFO


def spec(*capabilities: Capability, needs_key: bool = True) -> ProviderSpec:
    return ProviderSpec(
        id="madeup",
        display_name="Made-up source",
        requires_api_key=needs_key,
        capabilities=frozenset(capabilities),
        factory=lambda _context: _Bare(),
        limits=Limits(per_minute=10, burst=2),
    )


async def test_a_provider_that_checks_its_own_key_is_asked_to() -> None:
    found = KeyCheck(key_refused=False, outcomes={"quote": "confirmed", "search": "refused"})
    provider = _Checks(found)
    assert await key_check.try_key(provider, spec("quote", "search")) is found
    assert provider.asked == 1


async def test_a_provider_with_a_symbol_to_try_is_asked_to_describe_it_once() -> None:
    provider = _Describes()
    check = await key_check.try_key(provider, spec("describe", "quote"))
    assert provider.asked == ["ZZZT"]
    assert check == KeyCheck(
        key_refused=False, outcomes={"describe": "confirmed", "quote": "unchecked"}
    )


async def test_a_refused_key_refuses_everything() -> None:
    check = await key_check.try_key(_Describes(AuthError("no")), spec("describe", "quote"))
    assert check == KeyCheck(key_refused=True, outcomes={"describe": "refused", "quote": "refused"})


async def test_a_plan_that_does_not_describe_refuses_only_that() -> None:
    check = await key_check.try_key(
        _Describes(CapabilityNotSupported("not on this plan")), spec("describe", "quote")
    )
    assert check == KeyCheck(
        key_refused=False, outcomes={"describe": "refused", "quote": "unchecked"}
    )


async def test_an_outage_says_nothing_about_the_key() -> None:
    check = await key_check.try_key(
        _Describes(ProviderUnavailable("down")), spec("describe", "quote")
    )
    assert check == KeyCheck(
        key_refused=False, outcomes={"describe": "unchecked", "quote": "unchecked"}
    )


async def test_a_provider_with_nothing_to_try_its_key_on_is_not_tried() -> None:
    assert await key_check.try_key(_Bare(), spec("quote")) is None


def test_with_outcome_lists_the_capabilities_that_ended_that_way_in_a_fixed_order() -> None:
    check = KeyCheck(
        key_refused=False,
        outcomes={"splits": "confirmed", "quote": "confirmed", "search": "refused"},
    )
    assert key_check.with_outcome(check, "confirmed") == ["quote", "splits"]
    assert key_check.with_outcome(check, "refused") == ["search"]
    assert key_check.with_outcome(check, "unchecked") == []


def test_every_capability_has_its_own_words() -> None:
    words = [key_check.capability_words(capability) for capability in get_args(Capability)]
    assert all(words)
    assert len(set(words)) == len(words)
    # Words, not the name it is typed by on the command line.
    assert not any("_" in said for said in words)
    assert key_check.capability_words("fx_live") == "exchange rates now"


def health(state: str, until: datetime | None = None) -> Health:
    return Health(
        state=state,  # type: ignore[arg-type]
        consecutive_failures=0,
        last_success_at=None,
        last_failure_at=None,
        last_error=None,
        blocked_until=until,
    )


@pytest.mark.parametrize(
    ("enabled", "key", "found", "said"),
    [
        (False, "k", None, "switched off"),
        (True, None, None, "needs a key"),
        (True, "k", None, "ok"),
        (True, "k", health("ok"), "ok"),
        (True, "k", health("failing"), "failing"),
        (True, "k", health("backing_off"), "resting after a refusal"),
        (True, "k", health("backing_off", NOW - timedelta(minutes=1)), "ok"),
    ],
)
def test_the_state_of_a_source_in_words(
    data_layer: DataLayer, enabled: bool, key: str | None, found: Health | None, said: str
) -> None:
    assert key_check.state_words(data_layer, spec("quote"), enabled, key, found, NOW) == said


def test_a_source_resting_says_until_when_in_the_zone_asked_for(data_layer: DataLayer) -> None:
    resting = health("backing_off", NOW + timedelta(minutes=20))
    said = key_check.state_words(data_layer, spec("quote"), True, "k", resting, NOW)
    assert said.startswith("resting until ")
    assert "15:00" in said and "UTC" in said
    in_tokyo = key_check.state_words(
        data_layer, spec("quote"), True, "k", resting, NOW, zone="Asia/Tokyo"
    )
    assert "00:00" in in_tokyo


def test_a_source_that_needs_no_key_is_never_said_to_need_one(data_layer: DataLayer) -> None:
    free = spec("quote", needs_key=False)
    assert key_check.state_words(data_layer, free, True, None, None, NOW) == "ok"


def test_a_key_found_able_to_do_nothing_says_so_whatever_the_health(data_layer: DataLayer) -> None:
    nothing: frozenset[Capability] = frozenset()
    keyed = spec("quote")
    said = "can do nothing with this key"
    assert key_check.state_words(data_layer, keyed, True, "k", None, NOW, able=nothing) == said
    failing = health("failing")
    assert key_check.state_words(data_layer, keyed, True, "k", failing, NOW, able=nothing) == said
    # Off, or with no key, is said first; a key never tried, or able to do something, is not this.
    assert key_check.state_words(data_layer, keyed, False, "k", None, NOW, able=nothing) == (
        "switched off"
    )
    assert key_check.state_words(data_layer, keyed, True, None, None, NOW, able=nothing) == (
        "needs a key"
    )
    assert key_check.state_words(data_layer, keyed, True, "k", None, NOW, able=None) == "ok"
    some: frozenset[Capability] = frozenset({"quote"})
    assert key_check.state_words(data_layer, keyed, True, "k", None, NOW, able=some) == "ok"
    free = spec("quote", needs_key=False)
    assert key_check.state_words(data_layer, free, True, None, None, NOW, able=nothing) == "ok"
