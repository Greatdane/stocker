"""What the user chose for each provider: chains, keys, switches, limits, and stored health.

Every key here is made up.
"""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from stocker.config import Settings
from stocker.db.models import ProviderHealth, ProviderSetting, Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.types import Capability
from stocker.providers.fake import FakeProvider
from stocker.providers.health import Health, HealthState
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import ProviderSpec, Registry, UnknownProvider, load_registry
from stocker.services import provider_config
from stocker.services.provider_config import (
    CHAINS_KEY,
    DEFAULT_CHAINS,
    Chains,
    api_key,
    api_key_variable,
    clear_api_key,
    clear_chain,
    is_enabled,
    limits_for,
    load_chains,
    masked_key,
    probed,
    read_health,
    save_chain,
    set_api_key,
    set_enabled,
    set_limits,
    set_probed,
    write_health,
)

NOW = datetime(2026, 3, 2, 9, 30, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
# Made up, and plainly so: nothing a provider would issue.
KEY = "madeupmadeup5678"
OTHER_KEY = "upmadeupmade4321"
ENV_KEY = "envkey0000000001"
PASSPHRASE = "passphrase"


def spec(
    provider_id: str,
    capabilities: set[Capability],
    *,
    requires_api_key: bool = False,
    enabled_by_default: bool = True,
    limits: Limits | None = None,
) -> ProviderSpec:
    return ProviderSpec(
        id=provider_id,
        display_name=provider_id.title(),
        requires_api_key=requires_api_key,
        capabilities=frozenset(capabilities),
        factory=lambda _context: FakeProvider(),
        limits=limits or Limits(per_minute=60, burst=5),
        enabled_by_default=enabled_by_default,
    )


@pytest.fixture
def registry() -> Registry:
    """Four made-up providers. None has an id a real provider could be registered under,
    and nothing here depends on what a real provider declares."""
    return Registry(
        [
            spec("made_up_main", {"quote", "describe"}, limits=Limits(per_minute=30, burst=10)),
            spec("made_up_keyed", {"quote", "describe", "search"}, requires_api_key=True),
            spec("made_up_fx", {"fx_live", "fx_historical"}),
            spec("made_up_optional", {"quote", "fx_live"}, enabled_by_default=False),
        ]
    )


@pytest.fixture
def sealing() -> Settings:
    return Settings(secret_key=PASSPHRASE)


@pytest.fixture(autouse=True)
def no_keys_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for provider_id in ("made_up_keyed", "made_up_optional", "made_up_main"):
        monkeypatch.delenv(api_key_variable(provider_id), raising=False)
    provider_config.forget_warnings()
    yield
    provider_config.forget_warnings()


def stored_chains(session: Session) -> Any:
    session.flush()
    row = session.get(Setting, (LOCAL_USER_ID, CHAINS_KEY))
    return None if row is None else row.value


def store_chains(session: Session, value: Any) -> None:
    ensure_local_user(session)
    session.add(Setting(user_id=LOCAL_USER_ID, key=CHAINS_KEY, value=value))
    session.flush()


# Chains


def test_default_chains(session: Session) -> None:
    # Only Yahoo is registered: a default chain keeps the providers still to be built.
    registry = load_registry()
    chains = load_chains(session, registry)
    assert chains.chain("quote", mic="XTKS") == ("yfinance",)
    assert chains.chain("fx_historical") == ("frankfurter", "fawazahmed0", "yfinance")


def test_the_default_chains_are_the_plans(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    yahoo_only = (
        "quote",
        "describe",
        "search",
        "history_daily",
        "history_intraday",
        "splits",
        "dividends",
        "fundamentals",
    )
    planned = {
        **{capability: ("yfinance",) for capability in yahoo_only},
        "fx_live": ("yfinance", "frankfurter", "fawazahmed0"),
        "fx_historical": ("frankfurter", "fawazahmed0", "yfinance"),
    }
    assert planned == DEFAULT_CHAINS
    assert DEFAULT_CHAINS.keys() == set(get_args(Capability))
    # Sources that need a credit or a key are never used unless the user adds them.
    used = {provider for chain in DEFAULT_CHAINS.values() for provider in chain}
    assert not used & {"finnhub", "coingecko", "open_er_api"}

    with caplog.at_level(logging.WARNING):
        chains = load_chains(session, load_registry())
    assert chains.default == DEFAULT_CHAINS
    assert chains.per_exchange == {} and chains.per_kind == {}
    # The defaults naming providers that are not built yet is nothing to warn about.
    assert caplog.records == []


def test_exchange_chain_outranks_kind_chain_outranks_default(
    session: Session, registry: Registry
) -> None:
    save_chain(session, registry, "quote", ["made_up_keyed", "made_up_main"], mic="XNYS")
    save_chain(session, registry, "quote", ["made_up_optional"], kind="crypto")
    save_chain(session, registry, "fx_live", ["made_up_fx"])
    chains = load_chains(session, registry)

    assert chains.chain("quote", mic="XNYS", kind="crypto") == ("made_up_keyed", "made_up_main")
    assert chains.chain("quote", mic="XNYS") == ("made_up_keyed", "made_up_main")
    assert chains.chain("quote", mic="XTKS", kind="crypto") == ("made_up_optional",)
    assert chains.chain("quote", kind="crypto") == ("made_up_optional",)
    assert chains.chain("quote", mic="XTKS", kind="share") == ("yfinance",)
    assert chains.chain("quote") == ("yfinance",)
    # A chain saved for one capability says nothing about another.
    assert chains.chain("describe", mic="XNYS", kind="crypto") == ("yfinance",)
    assert chains.chain("fx_live", mic="XNYS") == ("made_up_fx",)
    # The defaults that were not replaced are still there.
    assert chains.chain("fx_historical") == DEFAULT_CHAINS["fx_historical"]


def test_chains_are_stored_in_the_settings_table_in_the_documented_shape(
    session: Session, registry: Registry
) -> None:
    save_chain(session, registry, "quote", ["made_up_keyed", "made_up_main"], mic="XNYS")
    save_chain(session, registry, "quote", ["made_up_optional"], kind="crypto")
    save_chain(session, registry, "fx_live", ["made_up_fx"])
    assert stored_chains(session) == {
        "default": {"fx_live": ["made_up_fx"]},
        "per_exchange": {"XNYS": {"quote": ["made_up_keyed", "made_up_main"]}},
        "per_kind": {"crypto": {"quote": ["made_up_optional"]}},
    }


def test_saving_a_chain_again_replaces_it_and_keeps_the_others(
    session: Session, registry: Registry
) -> None:
    save_chain(session, registry, "quote", ["made_up_keyed"], mic="XNYS")
    save_chain(session, registry, "describe", ["made_up_keyed"], mic="XNYS")
    save_chain(session, registry, "quote", ["made_up_main", "made_up_keyed"], mic="XNYS")
    assert stored_chains(session)["per_exchange"] == {
        "XNYS": {"quote": ["made_up_main", "made_up_keyed"], "describe": ["made_up_keyed"]}
    }


def test_a_saved_chain_survives_a_commit_and_a_new_session(
    session_factory: sessionmaker[Session], registry: Registry
) -> None:
    with session_factory() as first:
        save_chain(first, registry, "quote", ["made_up_keyed"])
        first.commit()
    with session_factory() as second:
        save_chain(second, registry, "quote", ["made_up_keyed", "made_up_main"], kind="etf")
        second.commit()
    with session_factory() as third:
        chains = load_chains(third, registry)
    assert chains.chain("quote") == ("made_up_keyed",)
    assert chains.chain("quote", kind="etf") == ("made_up_keyed", "made_up_main")


@pytest.mark.parametrize(
    ("capability", "provider_ids", "where", "complaint"),
    [
        ("quote", ["made_up_main", "nowhere"], {}, "nowhere"),
        ("search", ["made_up_main"], {}, "search"),
        ("quote", [], {}, "at least one"),
        ("quote", ["made_up_main", "made_up_keyed", "made_up_main"], {}, "twice"),
        ("teleport", ["made_up_main"], {}, "teleport"),
        ("quote", ["made_up_main"], {"kind": "bond"}, "bond"),
        ("quote", ["made_up_main"], {"mic": ""}, "exchange"),
        ("quote", ["made_up_main"], {"mic": "XNYS", "kind": "share"}, "both"),
    ],
)
def test_saving_a_chain_refuses_unknown_incapable_and_empty(
    session: Session,
    registry: Registry,
    capability: Any,
    provider_ids: list[str],
    where: dict[str, Any],
    complaint: str,
) -> None:
    with pytest.raises(ValueError, match=complaint):
        save_chain(session, registry, capability, provider_ids, **where)
    assert stored_chains(session) is None


def test_a_chain_naming_a_removed_provider_loses_it_with_one_warning(
    session: Session, registry: Registry, caplog: pytest.LogCaptureFixture
) -> None:
    store_chains(
        session,
        {
            "default": {"quote": ["gone", "made_up_keyed"], "describe": ["gone"]},
            "per_exchange": {
                "XNYS": {"quote": ["gone"]},
                "XLON": {"quote": ["made_up_main", "left"]},
            },
            "per_kind": {"crypto": {"quote": ["gone", "made_up_optional"]}},
        },
    )
    with caplog.at_level(logging.WARNING):
        chains = load_chains(session, registry)

    assert chains.chain("quote") == ("made_up_keyed",)
    # A saved chain with nobody left in it is no chain: the next one down is used.
    assert chains.chain("describe") == DEFAULT_CHAINS["describe"]
    assert chains.chain("quote", mic="XNYS") == ("made_up_keyed",)
    assert "XNYS" not in chains.per_exchange
    assert chains.chain("quote", mic="XLON") == ("made_up_main",)
    assert chains.chain("quote", kind="crypto") == ("made_up_optional",)

    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    assert "gone" in warning.getMessage() and "left" in warning.getMessage()
    # Loading changes nothing in the database.
    assert stored_chains(session)["default"]["quote"] == ["gone", "made_up_keyed"]


@pytest.mark.parametrize(
    "junk",
    [
        "not a table",
        [],
        {"default": "made_up_main"},
        {"default": {"quote": "made_up_main"}},
        {"default": {"quote": [1, None, {"a": []}]}},
        {"default": {"teleport": ["made_up_main"]}},
        {"per_kind": {"bond": {"quote": ["made_up_main"]}}},
        {"per_exchange": {"XNYS": ["made_up_main"]}},
        {"something_else": 1},
    ],
)
def test_a_stored_value_of_the_wrong_shape_is_read_as_the_defaults(
    session: Session, registry: Registry, junk: Any
) -> None:
    store_chains(session, junk)
    chains = load_chains(session, registry)
    assert chains == Chains(default=DEFAULT_CHAINS, per_exchange={}, per_kind={})


def test_loading_never_changes_the_defaults(session: Session, registry: Registry) -> None:
    before = dict(DEFAULT_CHAINS)
    save_chain(session, registry, "quote", ["made_up_keyed"])
    chains = load_chains(session, registry)
    assert chains.default["quote"] == ("made_up_keyed",)
    assert before == DEFAULT_CHAINS


# API keys


def test_key_is_sealed_masked_and_never_logged(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    settings = Settings(secret_key=PASSPHRASE)
    with caplog.at_level(logging.DEBUG):
        set_api_key(session, settings, "made_up_keyed", KEY, NOW)
        row = session.get(ProviderSetting, "made_up_keyed")
        assert row is not None and row.api_key_sealed is not None
        assert row.api_key_sealed.startswith("fernet:") and KEY not in row.api_key_sealed
        assert row.updated_at == NOW
        assert api_key(session, settings, "made_up_keyed") == KEY
        assert masked_key(KEY) == "…5678" and masked_key("short") == "…"
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    ("key", "shown"),
    [("", "…"), ("1234567", "…"), ("12345678", "…5678"), ("x" * 40 + "tail", "…tail")],
)
def test_a_masked_key_shows_four_characters_of_eight_or_more(key: str, shown: str) -> None:
    assert masked_key(key) == shown


def test_saved_key_outranks_the_environment(
    session: Session, sealing: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STOCKER_MADE_UP_KEYED_API_KEY", ENV_KEY)
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    assert api_key(session, sealing, "made_up_keyed") == KEY
    # Taking the saved key away brings the environment's back.
    clear_api_key(session, "made_up_keyed", LATER)
    assert api_key(session, sealing, "made_up_keyed") == ENV_KEY


def test_environment_key_is_the_fallback(
    session: Session, sealing: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert api_key(session, sealing, "made_up_keyed") is None
    monkeypatch.setenv("STOCKER_MADE_UP_KEYED_API_KEY", ENV_KEY)
    assert api_key(session, sealing, "made_up_keyed") == ENV_KEY
    # Another provider's variable is not this provider's key.
    assert api_key(session, sealing, "made_up_optional") is None
    # Nothing was written by looking.
    session.flush()
    assert session.get(ProviderSetting, "made_up_keyed") is None


def test_the_variable_is_named_after_the_provider() -> None:
    assert api_key_variable("made_up_keyed") == "STOCKER_MADE_UP_KEYED_API_KEY"
    assert api_key_variable("open_er_api") == "STOCKER_OPEN_ER_API_API_KEY"


@pytest.mark.parametrize("empty", ["", "   ", "\n"])
def test_an_empty_variable_is_no_key(
    session: Session, sealing: Settings, monkeypatch: pytest.MonkeyPatch, empty: str
) -> None:
    monkeypatch.setenv("STOCKER_MADE_UP_KEYED_API_KEY", empty)
    assert api_key(session, sealing, "made_up_keyed") is None


def test_a_key_from_the_environment_loses_the_space_around_it(
    session: Session, sealing: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STOCKER_MADE_UP_KEYED_API_KEY", f" {ENV_KEY}\n")
    assert api_key(session, sealing, "made_up_keyed") == ENV_KEY


def test_a_key_sealed_with_another_passphrase_is_no_key(
    session: Session, sealing: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    row = session.get(ProviderSetting, "made_up_keyed")
    assert row is not None and row.api_key_sealed is not None
    sealed = row.api_key_sealed

    other = Settings(secret_key="another passphrase")
    with caplog.at_level(logging.DEBUG):
        assert api_key(session, other, "made_up_keyed") is None
        # Asked again and again, as every start and every page will.
        assert api_key(session, other, "made_up_keyed") is None
        assert api_key(session, other, "made_up_keyed") is None

    (warning,) = caplog.records
    assert warning.levelno == logging.WARNING
    message = warning.getMessage()
    assert "made_up_keyed" in message and "STOCKER_SECRET_KEY" in message
    assert KEY not in caplog.text
    assert sealed not in caplog.text
    assert sealed.removeprefix("fernet:") not in caplog.text
    assert warning.exc_info is None
    # The key is still there for the day the passphrase is put right.
    assert api_key(session, sealing, "made_up_keyed") == KEY


def test_a_sealed_key_without_any_passphrase_is_no_key(
    session: Session, sealing: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    with caplog.at_level(logging.WARNING):
        assert api_key(session, Settings(secret_key=None), "made_up_keyed") is None
    assert len(caplog.records) == 1
    assert KEY not in caplog.text


def test_a_stored_value_stocker_did_not_seal_is_no_key_and_is_not_logged(
    session: Session, sealing: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session.add(ProviderSetting(provider="made_up_keyed", api_key_sealed=KEY, updated_at=NOW))
    session.flush()
    with caplog.at_level(logging.DEBUG):
        assert api_key(session, sealing, "made_up_keyed") is None
    assert len(caplog.records) == 1
    assert KEY not in caplog.text


def test_an_unreadable_saved_key_does_not_let_the_environment_take_over(
    session: Session, sealing: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The user saved a key to outrank the variable; one that cannot be read must not
    # quietly hand the provider the key they replaced.
    monkeypatch.setenv("STOCKER_MADE_UP_KEYED_API_KEY", ENV_KEY)
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    assert api_key(session, Settings(secret_key="another passphrase"), "made_up_keyed") is None


def test_each_provider_with_an_unreadable_key_is_warned_about_once(
    session: Session, sealing: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    set_api_key(session, sealing, "made_up_optional", OTHER_KEY, NOW)
    other = Settings(secret_key="another passphrase")
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            api_key(session, other, "made_up_keyed")
            api_key(session, other, "made_up_optional")
    assert len(caplog.records) == 2

    # Saving a key again is a new start: if that one cannot be read either, say so.
    caplog.clear()
    set_api_key(session, sealing, "made_up_keyed", OTHER_KEY, LATER)
    with caplog.at_level(logging.WARNING):
        api_key(session, other, "made_up_keyed")
        api_key(session, other, "made_up_optional")
    assert len(caplog.records) == 1


def test_without_a_passphrase_the_key_is_stored_as_it_is(session: Session) -> None:
    # The same rule as for notification addresses: the README says so.
    plain = Settings(secret_key=None)
    set_api_key(session, plain, "made_up_keyed", KEY, NOW)
    row = session.get(ProviderSetting, "made_up_keyed")
    assert row is not None and row.api_key_sealed == f"plain:{KEY}"
    assert api_key(session, plain, "made_up_keyed") == KEY


def test_a_new_key_replaces_the_old_one(session: Session, sealing: Settings) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    set_api_key(session, sealing, "made_up_keyed", OTHER_KEY, LATER)
    assert api_key(session, sealing, "made_up_keyed") == OTHER_KEY
    row = session.get(ProviderSetting, "made_up_keyed")
    assert row is not None and row.updated_at == LATER


def test_a_key_loses_the_line_end_it_was_typed_with(session: Session, sealing: Settings) -> None:
    set_api_key(session, sealing, "made_up_keyed", f"  {KEY}\n", NOW)
    assert api_key(session, sealing, "made_up_keyed") == KEY


@pytest.mark.parametrize("empty", ["", "  ", "\n"])
def test_an_empty_key_is_refused(session: Session, sealing: Settings, empty: str) -> None:
    with pytest.raises(ValueError, match="empty"):
        set_api_key(session, sealing, "made_up_keyed", empty, NOW)
    session.flush()
    assert session.get(ProviderSetting, "made_up_keyed") is None


def test_clearing_a_key_leaves_the_other_settings(
    session: Session, sealing: Settings, registry: Registry
) -> None:
    set_enabled(session, registry, "made_up_keyed", False, NOW)
    set_limits(session, registry, "made_up_keyed", per_minute=20, burst=None, now=NOW)
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    clear_api_key(session, "made_up_keyed", LATER)

    assert api_key(session, sealing, "made_up_keyed") is None
    assert is_enabled(session, registry, "made_up_keyed") is False
    assert limits_for(session, registry, "made_up_keyed") == Limits(per_minute=20, burst=5)
    row = session.get(ProviderSetting, "made_up_keyed")
    assert row is not None and row.api_key_sealed is None and row.updated_at == LATER


def test_clearing_a_key_that_was_never_saved_does_nothing(session: Session) -> None:
    clear_api_key(session, "made_up_keyed", NOW)
    session.flush()
    assert session.get(ProviderSetting, "made_up_keyed") is None


def test_what_one_key_could_do_is_forgotten_with_the_key(
    session: Session, sealing: Settings
) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    set_probed(session, "made_up_keyed", frozenset({"quote"}), NOW)
    set_api_key(session, sealing, "made_up_keyed", OTHER_KEY, LATER)
    assert probed(session, "made_up_keyed") is None

    set_probed(session, "made_up_keyed", frozenset({"quote"}), LATER)
    clear_api_key(session, "made_up_keyed", LATER)
    assert probed(session, "made_up_keyed") is None


def test_saving_the_same_key_again_keeps_what_it_was_found_able_to_do(
    session: Session, sealing: Settings
) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    set_probed(session, "made_up_keyed", frozenset({"quote"}), NOW)
    set_api_key(session, sealing, "made_up_keyed", KEY, LATER)
    assert probed(session, "made_up_keyed") == frozenset({"quote"})


def test_a_key_is_readable_after_a_commit_in_a_new_session(
    session_factory: sessionmaker[Session], sealing: Settings
) -> None:
    with session_factory() as first:
        set_api_key(first, sealing, "made_up_keyed", KEY, NOW)
        first.commit()
    with session_factory() as second:
        assert api_key(second, sealing, "made_up_keyed") == KEY
        stored = second.execute(text("SELECT api_key_sealed FROM provider_settings")).scalar_one()
    assert KEY not in stored


# Switched on or off


def test_enabled_follows_the_spec_until_the_user_says_otherwise(
    session: Session, registry: Registry
) -> None:
    assert is_enabled(session, registry, "made_up_main") is True
    assert is_enabled(session, registry, "made_up_optional") is False

    set_enabled(session, registry, "made_up_main", False, NOW)
    set_enabled(session, registry, "made_up_optional", True, NOW)
    assert is_enabled(session, registry, "made_up_main") is False
    assert is_enabled(session, registry, "made_up_optional") is True

    set_enabled(session, registry, "made_up_main", True, LATER)
    assert is_enabled(session, registry, "made_up_main") is True
    row = session.get(ProviderSetting, "made_up_main")
    assert row is not None and row.updated_at == LATER


def test_a_row_saved_for_another_reason_does_not_switch_a_provider(
    session: Session, sealing: Settings, registry: Registry
) -> None:
    set_api_key(session, sealing, "made_up_optional", KEY, NOW)
    set_limits(session, registry, "made_up_main", per_minute=20, burst=None, now=NOW)
    assert is_enabled(session, registry, "made_up_optional") is False
    assert is_enabled(session, registry, "made_up_main") is True


def test_settings_of_a_provider_stocker_does_not_have_are_refused(
    session: Session, registry: Registry
) -> None:
    with pytest.raises(UnknownProvider):
        set_enabled(session, registry, "nowhere", True, NOW)
    with pytest.raises(UnknownProvider):
        is_enabled(session, registry, "nowhere")
    with pytest.raises(UnknownProvider):
        set_limits(session, registry, "nowhere", per_minute=1, burst=1, now=NOW)
    with pytest.raises(UnknownProvider):
        limits_for(session, registry, "nowhere")
    session.flush()
    assert session.get(ProviderSetting, "nowhere") is None


# Limits


def test_limits_follow_the_spec_until_overridden(session: Session, registry: Registry) -> None:
    assert limits_for(session, registry, "made_up_main") == Limits(per_minute=30, burst=10)

    set_limits(session, registry, "made_up_main", per_minute=20, burst=None, now=NOW)
    assert limits_for(session, registry, "made_up_main") == Limits(20, 10)

    set_limits(session, registry, "made_up_main", per_minute=None, burst=3, now=NOW)
    assert limits_for(session, registry, "made_up_main") == Limits(30, 3)

    set_limits(session, registry, "made_up_main", per_minute=12, burst=2, now=NOW)
    assert limits_for(session, registry, "made_up_main") == Limits(12, 2)

    set_limits(session, registry, "made_up_main", per_minute=None, burst=None, now=LATER)
    assert limits_for(session, registry, "made_up_main") == Limits(per_minute=30, burst=10)
    row = session.get(ProviderSetting, "made_up_main")
    assert row is not None and row.updated_at == LATER


def test_the_wait_a_provider_allows_is_its_own(session: Session) -> None:
    patient = Limits(per_minute=30, burst=10, max_wait_seconds=2.5)
    registry = Registry([spec("patient", {"quote"}, limits=patient)])
    set_limits(session, registry, "patient", per_minute=20, burst=None, now=NOW)
    assert limits_for(session, registry, "patient") == Limits(20, 10, max_wait_seconds=2.5)


@pytest.mark.parametrize(
    "limits",
    [
        {"per_minute": 0, "burst": None},
        {"per_minute": -5, "burst": None},
        {"per_minute": None, "burst": 0},
        {"per_minute": True, "burst": None},
        {"per_minute": 2.5, "burst": None},
        {"per_minute": "20", "burst": None},
    ],
)
def test_limits_that_make_no_sense_are_refused(
    session: Session, registry: Registry, limits: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        set_limits(session, registry, "made_up_main", now=NOW, **limits)
    assert limits_for(session, registry, "made_up_main") == Limits(per_minute=30, burst=10)


@pytest.mark.parametrize(
    "options",
    [
        {"limits": "fast"},
        {"limits": {"per_minute": "20", "burst": 0}},
        {"limits": {"per_minute": True, "burst": -1}},
        {"limits": {"per_minute": 2.5}},
        {},
    ],
)
def test_stored_limits_that_cannot_be_used_are_the_specs(
    session: Session, registry: Registry, options: dict[str, Any]
) -> None:
    session.add(ProviderSetting(provider="made_up_main", options=options, updated_at=NOW))
    session.flush()
    assert limits_for(session, registry, "made_up_main") == Limits(per_minute=30, burst=10)


def test_limits_survive_a_commit_and_a_new_session(
    session_factory: sessionmaker[Session], registry: Registry
) -> None:
    with session_factory() as first:
        set_limits(first, registry, "made_up_main", per_minute=20, burst=None, now=NOW)
        first.commit()
    with session_factory() as second:
        # Changing one number in a new session keeps the other.
        set_limits(second, registry, "made_up_main", per_minute=20, burst=4, now=LATER)
        second.commit()
    with session_factory() as third:
        assert limits_for(third, registry, "made_up_main") == Limits(20, 4)


# What a key was found able to do


def test_probed_capabilities_round_trip(session: Session) -> None:
    assert probed(session, "made_up_keyed") is None
    set_probed(session, "made_up_keyed", frozenset({"quote", "search"}), NOW)
    assert probed(session, "made_up_keyed") == frozenset({"quote", "search"})
    row = session.get(ProviderSetting, "made_up_keyed")
    assert row is not None and row.capabilities == ["quote", "search"]

    # Able to do nothing is an answer too, and not the same as never asked.
    set_probed(session, "made_up_keyed", frozenset(), LATER)
    assert probed(session, "made_up_keyed") == frozenset()


def test_a_stored_capability_that_no_longer_exists_is_left_out(session: Session) -> None:
    session.add(
        ProviderSetting(
            provider="made_up_keyed", capabilities=["quote", "teleport"], updated_at=NOW
        )
    )
    session.flush()
    assert probed(session, "made_up_keyed") == frozenset({"quote"})


def test_a_row_without_a_probe_has_not_been_probed(session: Session, sealing: Settings) -> None:
    set_api_key(session, sealing, "made_up_keyed", KEY, NOW)
    assert probed(session, "made_up_keyed") is None


# Health, stored


def test_health_round_trips_through_the_table(session: Session) -> None:
    failing = Health(
        state="failing",
        consecutive_failures=4,
        last_success_at=NOW - timedelta(hours=2),
        last_failure_at=NOW,
        last_error="ProviderUnavailable",
        blocked_until=None,
    )
    backing_off = Health(
        state="backing_off",
        consecutive_failures=0,
        last_success_at=None,
        last_failure_at=NOW,
        last_error="RateLimited",
        blocked_until=LATER,
    )
    assert read_health(session) == {}
    write_health(session, "made_up_main", failing)
    write_health(session, "made_up_keyed", backing_off)
    session.flush()
    session.expire_all()
    assert read_health(session) == {"made_up_main": failing, "made_up_keyed": backing_off}

    recovered = Health("ok", 0, LATER, NOW, "ProviderUnavailable", None)
    write_health(session, "made_up_main", recovered)
    session.flush()
    session.expire_all()
    assert read_health(session) == {"made_up_main": recovered, "made_up_keyed": backing_off}


def test_health_can_be_written_twice_before_anything_is_flushed(session: Session) -> None:
    first = Health("backing_off", 0, None, NOW, "RateLimited", LATER)
    second = Health("ok", 0, LATER, NOW, "RateLimited", None)
    write_health(session, "made_up_main", first)
    write_health(session, "made_up_main", second)
    assert read_health(session) == {"made_up_main": second}


def test_every_health_state_is_stored_as_its_own_word(session: Session) -> None:
    """The column has no CHECK: this is what holds the stored words to the vocabulary."""
    states: tuple[HealthState, ...] = get_args(HealthState)
    assert set(states) == {"ok", "failing", "backing_off"}
    for state in states:
        write_health(session, f"made_up_{state}", Health(state, 0, None, None, None, None))
    session.flush()
    stored = dict(session.execute(text("SELECT provider, state FROM provider_health")).all())  # type: ignore[arg-type]
    assert stored == {f"made_up_{state}": state for state in states}
    assert {health.state for health in read_health(session).values()} == set(states)


def test_a_stored_state_outside_the_vocabulary_is_left_out_with_a_warning(
    session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    session.add(ProviderHealth(provider="made_up_main", state="ok", consecutive_failures=0))
    session.add(ProviderHealth(provider="made_up_keyed", state="resting", consecutive_failures=0))
    session.flush()
    with caplog.at_level(logging.WARNING):
        health = read_health(session)
    assert health.keys() == {"made_up_main"}
    (warning,) = caplog.records
    assert "made_up_keyed" in warning.getMessage() and "resting" in warning.getMessage()


def test_clearing_a_chain_brings_back_the_default_and_leaves_the_others(
    session: Session, registry: Registry
) -> None:
    ids = [spec.id for spec in registry.all()]
    save_chain(session, registry, "quote", ids[:1])
    save_chain(session, registry, "describe", ids[:1])
    save_chain(session, registry, "quote", ids[:1], mic="XLON")
    save_chain(session, registry, "quote", ids[:1], kind="crypto")
    before = load_chains(session, registry)

    clear_chain(session, "quote")
    chains = load_chains(session, registry)
    assert chains.default["quote"] == DEFAULT_CHAINS["quote"]
    assert chains.default["describe"] == before.default["describe"]
    assert chains.per_exchange == before.per_exchange and chains.per_kind == before.per_kind

    clear_chain(session, "quote", mic="XLON")
    clear_chain(session, "quote", kind="crypto")
    chains = load_chains(session, registry)
    assert chains.per_exchange == {} and chains.per_kind == {}
    # Nothing saved, nothing to clear.
    clear_chain(session, "splits")
    clear_chain(session, "splits", mic="XTKS")
    assert load_chains(session, registry) == chains
    with pytest.raises(ValueError):
        clear_chain(session, "quote", mic="XLON", kind="crypto")
