"""What the user chose for each data provider, and what is remembered about it.

Chains (which providers are asked for what, in which order), API keys, whether a
provider is switched on, how often it may be asked, what its key was found able to
do, and its health. Everything here is synchronous: the caller supplies the
``Session`` and commits.

An API key is a secret. It is stored sealed, never logged, never put in an error,
and shown only as ``masked_key`` writes it.
"""

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import ProviderHealth, ProviderSetting, Setting
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.types import Capability, InstrumentKind
from stocker.providers.health import Health, HealthState
from stocker.providers.ratelimit import Limits
from stocker.providers.registry import Registry, UnknownProvider
from stocker.secrets import SecretError, seal, unseal

logger = logging.getLogger(__name__)

# The key of the ``settings`` row that holds the chains the user saved.
CHAINS_KEY = "provider_chains"

# Who is asked for what, and in which order, until the user says otherwise. A source
# that needs a key or a credit is in no chain here: the user adds it.
DEFAULT_CHAINS: dict[Capability, tuple[str, ...]] = {
    "quote": ("yfinance",),
    "describe": ("yfinance",),
    "search": ("yfinance",),
    "history_daily": ("yfinance",),
    "history_intraday": ("yfinance",),
    "splits": ("yfinance",),
    "dividends": ("yfinance",),
    "fx_live": ("yfinance", "frankfurter", "fawazahmed0"),
    "fx_historical": ("frankfurter", "fawazahmed0", "yfinance"),
    "fundamentals": ("yfinance",),
}

_CAPABILITIES: frozenset[str] = frozenset(get_args(Capability))
_KINDS: frozenset[str] = frozenset(get_args(InstrumentKind))
_HEALTH_STATES: frozenset[str] = frozenset(get_args(HealthState))

# The three parts of the stored chains.
_DEFAULT = "default"
_PER_EXCHANGE = "per_exchange"
_PER_KIND = "per_kind"

# Under this key in ``provider_settings.options``: {"per_minute": 20, "burst": 5}, each optional.
_LIMITS = "limits"
_PER_MINUTE = "per_minute"
_BURST = "burst"

_MASK = "…"
_MASK_SHOWS = 4
# A shorter key is not shown at all: four characters would be half of it or more.
_MASK_FROM_LENGTH = 8

# Providers already warned about a saved key that cannot be read, so the log says it once.
_unreadable_key_reported: set[str] = set()

# Where a provider's key comes from: saved in the database, given in the environment,
# or saved in a form that cannot be read.
KeyOrigin = Literal["saved", "environment", "unreadable"]

_ChainsByCapability = Mapping[Capability, tuple[str, ...]]


# Chains


@dataclass(frozen=True)
class Chains:
    """For each capability, the provider ids to ask, in order."""

    default: Mapping[Capability, tuple[str, ...]]
    # By MIC.
    per_exchange: Mapping[str, Mapping[Capability, tuple[str, ...]]]
    per_kind: Mapping[InstrumentKind, Mapping[Capability, tuple[str, ...]]]

    def chain(
        self,
        capability: Capability,
        *,
        mic: str | None = None,
        kind: InstrumentKind | None = None,
    ) -> tuple[str, ...]:
        """The chain saved for the exchange, else the one for the kind, else the default."""
        narrower: list[_ChainsByCapability | None] = [
            None if mic is None else self.per_exchange.get(mic),
            None if kind is None else self.per_kind.get(kind),
        ]
        for chains in narrower:
            if chains is not None and capability in chains:
                return chains[capability]
        return self.default.get(capability, ())


def load_chains(session: Session, registry: Registry) -> Chains:
    """The chains the user saved, laid over ``DEFAULT_CHAINS``.

    A saved chain loses any provider the registry does not know, with one warning for
    all of them; a saved chain left empty by that is no chain. The defaults are
    returned as written, whether or not their providers are registered.
    """
    saved = _saved_chains(session)
    known = {spec.id for spec in registry.all()}
    dropped: set[str] = set()

    def usable(stored: object) -> dict[Capability, tuple[str, ...]]:
        chains: dict[Capability, tuple[str, ...]] = {}
        if not isinstance(stored, dict):
            return chains
        for capability, ids in stored.items():
            if capability not in _CAPABILITIES or not isinstance(ids, list):
                continue
            names = [provider_id for provider_id in ids if isinstance(provider_id, str)]
            dropped.update(provider_id for provider_id in names if provider_id not in known)
            kept = tuple(provider_id for provider_id in names if provider_id in known)
            if kept:
                chains[cast(Capability, capability)] = kept
        return chains

    def usable_by(
        part: str, allowed: frozenset[str] | None
    ) -> dict[str, dict[Capability, tuple[str, ...]]]:
        stored = saved.get(part)
        if not isinstance(stored, dict):
            return {}
        by_name = {
            name: usable(chains)
            for name, chains in stored.items()
            if isinstance(name, str) and (allowed is None or name in allowed)
        }
        return {name: chains for name, chains in by_name.items() if chains}

    chains = Chains(
        default={**DEFAULT_CHAINS, **usable(saved.get(_DEFAULT))},
        per_exchange=usable_by(_PER_EXCHANGE, None),
        per_kind=cast(
            dict[InstrumentKind, dict[Capability, tuple[str, ...]]], usable_by(_PER_KIND, _KINDS)
        ),
    )
    if dropped:
        logger.warning(
            "The saved provider chains name providers Stocker does not have; they are left out: %s",
            ", ".join(sorted(dropped)),
        )
    return chains


def save_chain(
    session: Session,
    registry: Registry,
    capability: Capability,
    provider_ids: Sequence[str],
    *,
    mic: str | None = None,
    kind: InstrumentKind | None = None,
) -> None:
    """Save the chain for ``capability``: for one exchange, for one kind, or as the default.

    Raises ``ValueError`` if the chain is empty, names a provider twice, names one the
    registry does not know or one that lacks the capability, or is for both an
    exchange and a kind.
    """
    if capability not in _CAPABILITIES:
        raise ValueError(f"{capability!r} is not a capability")
    if mic is not None and kind is not None:
        raise ValueError("a chain is for an exchange or for a kind, not for both")
    if mic is not None and not mic:
        raise ValueError("the exchange a chain is for must be named")
    if kind is not None and kind not in _KINDS:
        raise ValueError(f"{kind!r} is not a kind of instrument")
    chain = list(provider_ids)
    if not chain:
        raise ValueError("a chain needs at least one provider")
    if len(set(chain)) != len(chain):
        raise ValueError("a chain cannot name a provider twice")
    for provider_id in chain:
        try:
            spec = registry.get(provider_id)
        except UnknownProvider:
            raise ValueError(f"there is no provider {provider_id!r}") from None
        if capability not in spec.capabilities:
            raise ValueError(f"the provider {provider_id!r} cannot do {capability!r}")

    saved = _saved_chains(session)

    def with_chain(stored: object) -> dict[str, Any]:
        return {**(stored if isinstance(stored, dict) else {}), capability: chain}

    if mic is not None:
        saved[_PER_EXCHANGE] = _with_entry(saved.get(_PER_EXCHANGE), mic, with_chain)
    elif kind is not None:
        saved[_PER_KIND] = _with_entry(saved.get(_PER_KIND), kind, with_chain)
    else:
        saved[_DEFAULT] = with_chain(saved.get(_DEFAULT))

    ensure_local_user(session)
    row = session.get(Setting, (LOCAL_USER_ID, CHAINS_KEY))
    if row is None:
        session.add(Setting(user_id=LOCAL_USER_ID, key=CHAINS_KEY, value=saved))
    else:
        # A new value, not a changed one: a change inside stored JSON goes unnoticed.
        row.value = saved
    session.flush()


def clear_chain(
    session: Session,
    capability: Capability,
    *,
    mic: str | None = None,
    kind: InstrumentKind | None = None,
) -> None:
    """Forget the chain saved for ``capability``: for one exchange, for one kind, or the
    default one, which is then ``DEFAULT_CHAINS``' again. The other saved chains stay.

    Nothing happens if no such chain is saved. Raises ``ValueError`` if the chain is
    for both an exchange and a kind.
    """
    if mic is not None and kind is not None:
        raise ValueError("a chain is for an exchange or for a kind, not for both")
    row = session.get(Setting, (LOCAL_USER_ID, CHAINS_KEY))
    saved = _saved_chains(session)
    if row is None or not saved:
        return

    def without(stored: object) -> dict[str, Any]:
        chains = stored if isinstance(stored, dict) else {}
        return {name: chain for name, chain in chains.items() if name != capability}

    if mic is None and kind is None:
        saved[_DEFAULT] = without(saved.get(_DEFAULT))
    else:
        part, name = (_PER_EXCHANGE, mic) if mic is not None else (_PER_KIND, kind)
        entries = dict(saved[part]) if isinstance(saved.get(part), dict) else {}
        if name in entries:
            entries[name] = without(entries[name])
            if not entries[name]:
                del entries[name]
        saved[part] = entries
    # A new value, not a changed one: a change inside stored JSON goes unnoticed.
    row.value = saved
    session.flush()


def _saved_chains(session: Session) -> dict[str, Any]:
    """A copy of the stored chains that the caller may change; empty if none are usable."""
    row = session.get(Setting, (LOCAL_USER_ID, CHAINS_KEY))
    if row is None or not isinstance(row.value, dict):
        return {}
    return dict(row.value)


def _with_entry(
    stored: object, name: str, change: Callable[[object], dict[str, Any]]
) -> dict[str, Any]:
    entries = dict(stored) if isinstance(stored, dict) else {}
    entries[name] = change(entries.get(name))
    return entries


# API keys


def api_key_variable(provider_id: str) -> str:
    """The environment variable a provider's key may be given in."""
    return f"STOCKER_{provider_id.upper()}_API_KEY"


def set_api_key(
    session: Session, settings: Settings, provider_id: str, key: str, now: datetime
) -> None:
    """Save ``key`` for the provider, sealed. Space around it is not part of the key.

    A different key than before forgets what the old one was found able to do.
    Raises ``ValueError`` for an empty key (the message never contains a key).
    """
    key = key.strip()
    if not key:
        raise ValueError("an API key cannot be empty")
    row = _setting_row(session, provider_id, now)
    if _saved_key(row, settings) != key:
        row.capabilities = None
    row.api_key_sealed = seal(key, settings)
    # Should this one prove unreadable too, that is news.
    _unreadable_key_reported.discard(provider_id)


def clear_api_key(session: Session, provider_id: str, now: datetime) -> None:
    """Forget the provider's saved key, and what that key was found able to do."""
    row = session.get(ProviderSetting, provider_id)
    if row is None:
        return
    row.api_key_sealed = None
    row.capabilities = None
    row.updated_at = now
    _unreadable_key_reported.discard(provider_id)


def api_key(session: Session, settings: Settings, provider_id: str) -> str | None:
    """The provider's API key, or None if it has none. This is the one place that decides.

    In this order:

    1. The key saved in the database. What the user saved outranks the environment.
    2. The environment variable ``api_key_variable(provider_id)``, unless it is empty.

    A saved key that cannot be unsealed, because ``STOCKER_SECRET_KEY`` is missing or
    is not the one it was saved with, means no key at all. The environment variable
    does not step in for it: the user saved a key in order to replace that one. The
    log says so once for each provider, without the stored value.
    """
    row = session.get(ProviderSetting, provider_id)
    if row is not None and row.api_key_sealed is not None:
        try:
            saved = unseal(row.api_key_sealed, settings)
        except SecretError as error:
            _report_unreadable_key(provider_id, error)
            return None
        if saved:
            return saved
    return os.environ.get(api_key_variable(provider_id), "").strip() or None


def key_origin(session: Session, settings: Settings, provider_id: str) -> KeyOrigin | None:
    """Where the provider's key comes from, or None if it has none: as ``api_key``
    decides, without the key.

    ``unreadable`` is a saved key that cannot be unsealed. It is no key at all, and the
    environment does not step in for it, but it is there to be replaced or forgotten.
    """
    row = session.get(ProviderSetting, provider_id)
    if row is not None and row.api_key_sealed is not None:
        try:
            saved = unseal(row.api_key_sealed, settings)
        except SecretError:
            return "unreadable"
        if saved:
            return "saved"
    if os.environ.get(api_key_variable(provider_id), "").strip():
        return "environment"
    return None


def masked_key(key: str) -> str:
    """All that may be shown of a key: an ellipsis and its last four characters."""
    if len(key) < _MASK_FROM_LENGTH:
        return _MASK
    return _MASK + key[-_MASK_SHOWS:]


def forget_warnings() -> None:
    """Let the next unreadable key of each provider be reported again."""
    _unreadable_key_reported.clear()


def _saved_key(row: ProviderSetting, settings: Settings) -> str | None:
    if row.api_key_sealed is None:
        return None
    try:
        return unseal(row.api_key_sealed, settings)
    except SecretError:
        return None


def _report_unreadable_key(provider_id: str, error: SecretError) -> None:
    if provider_id in _unreadable_key_reported:
        return
    _unreadable_key_reported.add(provider_id)
    # A SecretError's message is one of three fixed sentences and never holds the value.
    logger.warning(
        "The saved API key for %s cannot be read, so %s is used without a key. %s "
        "Set STOCKER_SECRET_KEY to the passphrase the key was saved with, or save the key again.",
        provider_id,
        provider_id,
        error,
    )


# Switched on or off


def set_enabled(
    session: Session, registry: Registry, provider_id: str, enabled: bool, now: datetime
) -> None:
    """Switch a provider on or off. Raises ``UnknownProvider`` if there is none with that id."""
    registry.get(provider_id)
    _setting_row(session, provider_id, now).enabled = enabled


def is_enabled(session: Session, registry: Registry, provider_id: str) -> bool:
    """Whether the provider is switched on: the user's choice, else the provider's default."""
    spec = registry.get(provider_id)
    row = session.get(ProviderSetting, provider_id)
    if row is None or row.enabled is None:
        return spec.enabled_by_default
    return row.enabled


# Limits


def set_limits(
    session: Session,
    registry: Registry,
    provider_id: str,
    *,
    per_minute: int | None,
    burst: int | None,
    now: datetime,
) -> None:
    """Save how often the provider may be asked. None means the provider's own number.

    Raises ``UnknownProvider`` if there is no such provider, and ``ValueError`` for a
    number that is not a whole number of at least 1.
    """
    spec = registry.get(provider_id)
    chosen = {_PER_MINUTE: per_minute, _BURST: burst}
    for name, value in chosen.items():
        if value is not None and _limit(value) is None:
            raise ValueError(f"{name} must be a whole number of at least 1, not {value!r}")
    # Checked together as well, by the rules the limiter itself has.
    _limits(spec.limits, chosen)
    row = _setting_row(session, provider_id, now)
    options = {name: value for name, value in row.options.items() if name != _LIMITS}
    saved = {name: value for name, value in chosen.items() if value is not None}
    if saved:
        options[_LIMITS] = saved
    # A new value, not a changed one: a change inside stored JSON goes unnoticed.
    row.options = options


def limits_for(session: Session, registry: Registry, provider_id: str) -> Limits:
    """The limits to hold the provider to: the user's numbers over the provider's own.

    A stored number that cannot be used counts as not saved.
    """
    spec = registry.get(provider_id)
    row = session.get(ProviderSetting, provider_id)
    saved = None if row is None else row.options.get(_LIMITS)
    return _limits(spec.limits, saved if isinstance(saved, dict) else {})


def _limits(own: Limits, chosen: Mapping[str, object]) -> Limits:
    return Limits(
        per_minute=_limit(chosen.get(_PER_MINUTE)) or own.per_minute,
        burst=_limit(chosen.get(_BURST)) or own.burst,
        max_wait_seconds=own.max_wait_seconds,
    )


def _limit(value: object) -> int | None:
    """``value`` if it can be a limit, else None. True is not a number here."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


# What a key was found able to do


def set_probed(
    session: Session, provider_id: str, capabilities: frozenset[Capability], now: datetime
) -> None:
    """Save what the provider was found able to do with the key it has."""
    _setting_row(session, provider_id, now).capabilities = sorted(capabilities)


def probed(session: Session, provider_id: str) -> frozenset[Capability] | None:
    """What the provider was found able to do, or None if it has not been probed."""
    row = session.get(ProviderSetting, provider_id)
    if row is None or row.capabilities is None:
        return None
    return frozenset(
        cast(Capability, capability)
        for capability in row.capabilities
        if capability in _CAPABILITIES
    )


def _setting_row(session: Session, provider_id: str, now: datetime) -> ProviderSetting:
    """The provider's row, made if it has none, and marked as changed at ``now``."""
    row = session.get(ProviderSetting, provider_id)
    if row is None:
        row = ProviderSetting(provider=provider_id, options={}, updated_at=now)
        session.add(row)
        # So that the next look for it in this session finds it.
        session.flush()
    row.updated_at = now
    return row


# Health


def write_health(session: Session, provider_id: str, health: Health) -> None:
    """Store the provider's health, over what was stored before."""
    row = session.get(ProviderHealth, provider_id)
    if row is None:
        row = ProviderHealth(provider=provider_id)
        session.add(row)
    row.state = health.state
    row.consecutive_failures = health.consecutive_failures
    row.last_success_at = health.last_success_at
    row.last_failure_at = health.last_failure_at
    row.last_error = health.last_error
    row.blocked_until = health.blocked_until
    session.flush()


def read_health(session: Session) -> dict[str, Health]:
    """The stored health of every provider, by id.

    A row whose state is not one of ``HealthState`` is left out, with a warning.
    """
    stored: dict[str, Health] = {}
    for row in session.scalars(select(ProviderHealth).order_by(ProviderHealth.provider)):
        if row.state not in _HEALTH_STATES:
            logger.warning(
                "The stored health of %s is %r, which is not a state Stocker knows; it is ignored",
                row.provider,
                row.state,
            )
            continue
        stored[row.provider] = Health(
            state=cast(HealthState, row.state),
            consecutive_failures=row.consecutive_failures,
            last_success_at=row.last_success_at,
            last_failure_at=row.last_failure_at,
            last_error=row.last_error,
            blocked_until=row.blocked_until,
        )
    return stored
