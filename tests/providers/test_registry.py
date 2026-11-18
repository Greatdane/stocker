"""The provider registry: what each provider declares, and how the list of them is built."""

import dataclasses
import importlib
import sys
import types
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

import httpx
import pytest

from stocker.config import Settings
from stocker.domain.exchanges import load_exchange_table
from stocker.domain.types import Capability
from stocker.providers.base import METHOD_FOR
from stocker.providers.fake import FakeProvider, fake_spec
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import (
    PROVIDER_MODULES,
    Credit,
    ProviderContext,
    ProviderSpec,
    Registry,
    UnknownProvider,
    fake_registry,
    load_registry,
)

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)


class FixedClock:
    def now(self) -> datetime:
        return NOW


async def no_wait() -> None:
    return None


@pytest.fixture
async def context(tmp_path: Path) -> AsyncIterator[ProviderContext]:
    async with httpx.AsyncClient() as http:
        yield ProviderContext(
            settings=Settings(data_dir=tmp_path),
            clock=FixedClock(),
            throttle=no_wait,
            http=http,
            api_key=None,
            exchanges=load_exchange_table(),
        )


def test_a_context_never_prints_its_key_or_the_passphrase(tmp_path: Path) -> None:
    # Made up. A context ends up in tracebacks and test reports; a secret must not.
    key = "madeupmadeup5678"
    passphrase = "a made-up passphrase"
    context = ProviderContext(
        settings=Settings(data_dir=tmp_path, secret_key=passphrase),
        clock=FixedClock(),
        throttle=no_wait,
        http=None,  # type: ignore[arg-type]
        api_key=key,
        exchanges=load_exchange_table(),
    )
    for printed in (repr(context), str(context), f"{context}", f"{context!r}"):
        assert key not in printed
        assert passphrase not in printed
        assert "ProviderContext" in printed
    # Still there for the provider that is built from it.
    assert context.api_key == key
    assert context.settings.secret_key == passphrase


def spec(provider_id: str, **changes: object) -> ProviderSpec:
    made = ProviderSpec(
        id=provider_id,
        display_name=provider_id.title(),
        requires_api_key=False,
        capabilities=frozenset({"quote"}),
        factory=lambda _context: FakeProvider(),
        limits=Limits(per_minute=60, burst=5),
    )
    return dataclasses.replace(made, **changes)  # type: ignore[arg-type]


def test_registry_loads_yahoo_from_its_module() -> None:
    spec = load_registry().get("yfinance")
    assert (spec.display_name, spec.requires_api_key, spec.storage, spec.credit) == (
        "Yahoo",
        False,
        "permanent",
        None,
    )


def test_yahoo_declares_what_it_can_do_and_how_often_it_may_be_asked() -> None:
    spec = load_registry().get("yfinance")
    assert spec.capabilities == frozenset(
        {
            "quote",
            "describe",
            "search",
            "history_daily",
            "history_intraday",
            "splits",
            "dividends",
            "fx_live",
            "fx_historical",
            "fundamentals",
        }
    )
    assert spec.limits == Limits(per_minute=30, burst=10)
    assert spec.enabled_by_default is True
    assert spec.redistributable is True
    assert spec.quote_cache_seconds is None
    assert spec.terms_url == "https://legal.yahoo.com/us/en/yahoo/terms/otos/index.html"
    assert dict(spec.pseudo_formats) == {
        "INDEX": "^{ticker}",
        "FX": "{ticker}=X",
        "CRYPTO": "{ticker}",
        "FUND": "{ticker}",
    }


def test_the_module_list_is_the_registry() -> None:
    assert "stocker.providers.market.yfinance_provider" in PROVIDER_MODULES
    assert len(set(PROVIDER_MODULES)) == len(PROVIDER_MODULES)
    # One spec for each module, in the order of the list.
    in_module_order = [importlib.import_module(name).SPEC.id for name in PROVIDER_MODULES]
    assert [spec.id for spec in load_registry().all()] == in_module_order
    assert "yfinance" in in_module_order


def test_unknown_and_duplicate_providers_are_refused() -> None:
    registry = Registry([spec("one"), spec("two")])
    with pytest.raises(UnknownProvider):
        registry.get("three")
    # Code that asks a mapping for a key it lacks already expects this.
    assert issubclass(UnknownProvider, KeyError)
    with pytest.raises(ValueError, match="one"):
        Registry([spec("one"), spec("two"), spec("one")])


def test_providers_are_listed_in_the_order_they_were_registered() -> None:
    registry = Registry([spec("zeta"), spec("alpha"), spec("mid")])
    assert [s.id for s in registry.all()] == ["zeta", "alpha", "mid"]
    assert registry.get("alpha").display_name == "Alpha"


def test_the_list_a_registry_hands_out_is_a_copy() -> None:
    registry = Registry([spec("one")])
    registry.all().clear()
    assert [s.id for s in registry.all()] == ["one"]


async def test_every_declared_capability_has_its_method(context: ProviderContext) -> None:
    specs = load_registry().all()
    assert specs
    for spec in specs:
        provider = spec.factory(context)
        assert provider.id == spec.id
        assert provider.display_name == spec.display_name
        assert provider.requires_api_key == spec.requires_api_key
        assert spec.capabilities
        for capability in spec.capabilities:
            assert callable(getattr(provider, METHOD_FOR[capability], None)), (spec.id, capability)


def test_a_spec_cannot_be_changed_after_it_is_made() -> None:
    formats = {"INDEX": "^{ticker}"}
    made = spec("one", pseudo_formats=formats, capabilities={"quote", "describe"})
    formats["FX"] = "{ticker}=X"
    assert dict(made.pseudo_formats) == {"INDEX": "^{ticker}"}
    assert isinstance(made.capabilities, frozenset)
    with pytest.raises(TypeError):
        made.pseudo_formats["FX"] = "x"  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        made.id = "two"  # type: ignore[misc]


@pytest.mark.parametrize("bad_id", ["", "Yahoo", "two words", "dash-ed", "1st", "ünï"])
def test_a_provider_id_is_lower_case_letters_digits_and_underscores(bad_id: str) -> None:
    # The id is part of an environment variable's name and of a canonical id.
    with pytest.raises(ValueError, match="provider id"):
        spec(bad_id)


@pytest.mark.parametrize("good_id", ["yfinance", "open_er_api", "fawazahmed0"])
def test_ids_of_the_planned_providers_are_accepted(good_id: str) -> None:
    assert spec(good_id).id == good_id


def test_a_spec_refuses_a_capability_that_does_not_exist() -> None:
    with pytest.raises(ValueError, match="teleport"):
        spec("one", capabilities=frozenset({"quote", "teleport"}))


def test_a_credit_says_what_to_show_and_where() -> None:
    credit = Credit(text="Prices by Made-up Data", url="https://example.com", where="beside_prices")
    assert spec("one", credit=credit).credit == credit


def test_a_module_without_a_spec_is_named_in_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "made_up_provider_without_spec", types.ModuleType("m"))
    with pytest.raises(TypeError, match="made_up_provider_without_spec"):
        load_registry(["made_up_provider_without_spec"])


def test_a_module_whose_spec_is_something_else_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("m")
    module.SPEC = {"id": "nope"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "made_up_provider_wrong_spec", module)
    with pytest.raises(TypeError, match="made_up_provider_wrong_spec"):
        load_registry(["made_up_provider_wrong_spec"])


def test_modules_are_registered_in_the_order_given(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("made_up_b", "made_up_a"):
        module = types.ModuleType(name)
        module.SPEC = spec(name)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, name, module)
    registry = load_registry(
        ["made_up_b", "stocker.providers.market.yfinance_provider", "made_up_a"]
    )
    assert [s.id for s in registry.all()] == ["made_up_b", "yfinance", "made_up_a"]


def test_the_fake_registry_holds_the_one_fake_with_every_capability(
    context: ProviderContext,
) -> None:
    fake = FakeProvider()
    registry = fake_registry(fake)
    (only,) = registry.all()
    assert only == registry.get("fake")
    assert (only.id, only.display_name, only.requires_api_key) == ("fake", "Fake", False)
    assert only.capabilities == frozenset(get_args(Capability))
    # The very provider the test holds, so what the test tells it is what is served.
    assert only.factory(context) is fake
    for capability in only.capabilities:
        assert callable(getattr(fake, METHOD_FOR[capability]))


def test_the_fake_writes_every_pseudo_venue_symbol_as_it_is() -> None:
    assert dict(fake_spec(FakeProvider()).pseudo_formats) == {
        "CRYPTO": "{ticker}",
        "FX": "{ticker}",
        "INDEX": "{ticker}",
        "FUND": "{ticker}",
    }
