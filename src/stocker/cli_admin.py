"""The commands that show and change settings: providers, instruments and exchanges.

Each ``run_<command>`` takes the data layer, the parsed arguments and where to print,
and returns the exit code, as the commands in ``stocker.cli_data`` do.

An API key is read from standard input only. It is never printed, by any command:
all that is ever shown of one is ``masked_key``'s ellipsis and last four characters.

A change made here is read by a running ``stocker serve`` when it next starts.
"""

import argparse
import getpass
import sys
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from decimal import Decimal
from typing import TextIO

from sqlalchemy.orm import Session, sessionmaker

from stocker.cli_data import FAILED, OK, USAGE, fail, problem
from stocker.clock import Clock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.domain.errors import ProviderError
from stocker.domain.types import Capability, SymbolInfo
from stocker.i18n import _, format_number, format_when
from stocker.providers.health import Health
from stocker.providers.registry import ProviderSpec, UnknownProvider
from stocker.services.instruments import (
    find_instrument,
    link_symbol,
    repair_identities,
    unknown_exchange,
)
from stocker.services.provider_config import (
    api_key,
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
)

# The zone the times in ``stocker providers`` are shown in.
_ZONE = "UTC"
_LIST = ", "


def make_data_layer(
    settings: Settings, clock: Clock, session_factory: sessionmaker[Session]
) -> DataLayer:
    """The data layer every command runs on. The one place it is built for the command
    line, so that a test can put a stand-in for the network behind it."""
    return build_data_layer(settings, clock, session_factory)


def _spec(data: DataLayer, provider_id: str) -> ProviderSpec | None:
    """The provider's spec, or None after saying that there is no such provider."""
    try:
        return data.registry.get(provider_id)
    except UnknownProvider:
        fail(
            _(
                "There is no provider {id}. Run `stocker providers` to see the ones there are."
            ).format(id=provider_id)
        )
        return None


def _names(capabilities: Iterable[Capability]) -> str:
    """Capabilities as they are typed on the command line, in a fixed order."""
    return _LIST.join(sorted(capabilities))


# --- providers ---------------------------------------------------------------------------


async def run_providers(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    now = data.clock.now()
    with data.session_factory() as session:
        health = read_health(session)
        for spec in data.registry.all():
            enabled = is_enabled(session, data.registry, spec.id)
            key = api_key(session, data.settings, spec.id) if spec.requires_api_key else None
            if not spec.requires_api_key:
                shown_key = _("not needed")
            elif key is None:
                shown_key = _("none")
            else:
                shown_key = masked_key(key)
            able = probed(session, spec.id)
            print(
                _("{id}  {name}  {state}  key {key}  {capabilities}").format(
                    id=spec.id,
                    name=spec.display_name,
                    state=_state(data, spec, enabled, key, health.get(spec.id), now),
                    key=shown_key,
                    capabilities=_names(spec.capabilities if able is None else able),
                ),
                file=out,
            )
            # Only while the source is in use: a credit for one that is switched off, or
            # has no key, would be for data nobody is shown.
            if spec.credit is not None and data.router.provider(spec.id) is not None:
                print(
                    _("  {credit} ({url})").format(credit=spec.credit.text, url=spec.credit.url),
                    file=out,
                )
    return OK


def _state(
    data: DataLayer,
    spec: ProviderSpec,
    enabled: bool,
    key: str | None,
    health: Health | None,
    now: datetime,
) -> str:
    if not enabled:
        return _("switched off")
    if spec.requires_api_key and key is None:
        return _("needs a key")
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
        time=format_when(health.blocked_until, data.settings.locale, _ZONE)
    )


def _read_key(name: str) -> str:
    """The key from standard input: typed unseen at a terminal, else the first line."""
    if sys.stdin.isatty():
        return getpass.getpass(_("API key for {name}: ").format(name=name))
    return sys.stdin.readline()


async def run_providers_key(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    spec = _spec(data, args.id)
    if spec is None:
        return FAILED
    name = spec.display_name
    if not spec.requires_api_key:
        fail(_("{name} needs no key.").format(name=name))
        return FAILED
    if args.clear:
        with data.session_factory.begin() as session:
            clear_api_key(session, spec.id, data.clock.now())
        print(_("Forgot the key for {name}.").format(name=name), file=out)
        return OK

    key = _read_key(name).strip()
    if not key:
        fail(_("No key was given. Give it on standard input: type it when asked, or pipe it in."))
        return FAILED
    with data.session_factory.begin() as session:
        set_api_key(session, data.settings, spec.id, key, data.clock.now())
    await data.reload()

    provider = data.router.provider(spec.id)
    if provider is None:
        print(
            _(
                "Saved the key for {name}. {name} is switched off: "
                "run `stocker providers enable {id}` to use it."
            ).format(name=name, id=spec.id),
            file=out,
        )
        return OK
    probe: Callable[[], Awaitable[frozenset[Capability]]] | None = getattr(provider, "probe", None)
    if probe is None:
        able = spec.capabilities
    else:
        try:
            able = await probe()
        except ProviderError as error:
            fail(_("The key for {name} is saved, but could not be tried.").format(name=name))
            fail(problem(name, error))
            return FAILED
        with data.session_factory.begin() as session:
            set_probed(session, spec.id, able, data.clock.now())
        if not able:
            fail(
                _(
                    "The key for {name} is saved, but {name} refused it. "
                    "Check the key, then save it again."
                ).format(name=name)
            )
            return FAILED
    print(
        _("Saved the key for {name}. It can do: {capabilities}.").format(
            name=name, capabilities=_names(able)
        ),
        file=out,
    )
    return OK


async def run_providers_switch(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """``providers enable`` and ``providers disable``."""
    spec = _spec(data, args.id)
    if spec is None:
        return FAILED
    with data.session_factory.begin() as session:
        set_enabled(session, data.registry, spec.id, args.enabled, data.clock.now())
    if args.enabled:
        print(_("{name} is switched on.").format(name=spec.display_name), file=out)
    else:
        print(_("{name} is switched off.").format(name=spec.display_name), file=out)
    return OK


async def run_providers_chain(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    capability: Capability = args.capability
    mic = None if args.exchange is None else args.exchange.upper()
    if mic is not None and data.exchanges.get(mic) is None:
        fail(unknown_exchange(mic))
        return FAILED
    if args.reset and args.ids:
        fail(_("Name the providers of a chain, or put it back with --reset, not both."))
        return USAGE

    if args.ids:
        specs = [_spec(data, provider_id) for provider_id in args.ids]
        if None in specs:
            return FAILED
        if len(set(args.ids)) != len(args.ids):
            fail(_("A chain cannot name a provider twice."))
            return FAILED
        for spec in specs:
            if spec is not None and capability not in spec.capabilities:
                fail(
                    _("{name} cannot do {capability}, so it cannot be in that chain.").format(
                        name=spec.display_name, capability=capability
                    )
                )
                return FAILED
    with data.session_factory.begin() as session:
        if args.reset:
            clear_chain(session, capability, mic=mic, kind=args.kind)
        elif args.ids:
            save_chain(session, data.registry, capability, args.ids, mic=mic, kind=args.kind)
        chain = load_chains(session, data.registry).chain(capability, mic=mic, kind=args.kind)

    parts = {"capability": capability, "chain": _LIST.join(chain) if chain else _("nobody")}
    if mic is not None:
        line = _("{capability} on {exchange}: {chain}").format(exchange=mic, **parts)
    elif args.kind is not None:
        line = _("{capability} for {kind}: {chain}").format(kind=args.kind, **parts)
    else:
        line = _("{capability}: {chain}").format(**parts)
    print(line, file=out)
    return OK


async def run_providers_limits(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale
    spec = _spec(data, args.id)
    if spec is None:
        return FAILED
    with data.session_factory.begin() as session:
        if args.per_minute is not None or args.burst is not None:
            # An option left out keeps the number in force, not the provider's own.
            now = limits_for(session, data.registry, spec.id)
            set_limits(
                session,
                data.registry,
                spec.id,
                per_minute=args.per_minute or now.per_minute,
                burst=args.burst or now.burst,
                now=data.clock.now(),
            )
        limits = limits_for(session, data.registry, spec.id)
    print(
        _("{name}: {per_minute} requests a minute, bursts of {burst}").format(
            name=spec.display_name,
            per_minute=format_number(Decimal(limits.per_minute), locale, 0),
            burst=format_number(Decimal(limits.burst), locale, 0),
        ),
        file=out,
    )
    return OK


async def run_providers_test(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    spec = _spec(data, args.id)
    if spec is None:
        return FAILED
    name = spec.display_name
    provider = data.router.provider(spec.id)
    if provider is None:
        fail(_("{name} is not in use: it is switched off, or has no key.").format(name=name))
        return FAILED

    probe: Callable[[], Awaitable[frozenset[Capability]]] | None = getattr(provider, "probe", None)
    if probe is not None:
        try:
            able = await probe()
        except ProviderError as error:
            fail(problem(name, error))
            return FAILED
        for capability in sorted(spec.capabilities):
            if capability in able:
                print(_("{capability}: works").format(capability=capability), file=out)
            else:
                print(_("{capability}: not for this key").format(capability=capability), file=out)
        return OK if able else FAILED

    if "describe" not in spec.capabilities:
        fail(_("{name} cannot be tried this way: it describes no symbols.").format(name=name))
        return FAILED
    if args.symbol is None:
        fail(
            _(
                "{name} is tried on a symbol as it writes them: "
                "run `stocker providers test {id} SYMBOL`."
            ).format(name=name, id=spec.id)
        )
        return USAGE
    try:
        info = await data.router.describe(args.symbol, spec.id)
    except ProviderError as error:
        fail(problem(args.symbol, error))
        return FAILED
    print(
        _("describe: works ({symbol} is {name})").format(symbol=info.symbol, name=info.name),
        file=out,
    )
    return OK


# --- instruments -------------------------------------------------------------------------


async def run_instruments_repair(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    locale = data.settings.locale

    async def describe(provider_id: str, symbol: str) -> SymbolInfo:
        return await data.router.describe(symbol, provider_id)

    result = await repair_identities(
        data.session_factory, describe, data.exchanges, everything=args.all
    )
    print(
        _("Repaired {repaired}, could not repair {failed}.").format(
            repaired=format_number(Decimal(result.repaired), locale, 0),
            failed=format_number(Decimal(result.failed), locale, 0),
        ),
        file=out,
    )
    return FAILED if result.failed else OK


async def run_instruments_link(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    spec = _spec(data, args.provider)
    if spec is None:
        return FAILED
    with data.session_factory() as session:
        stored = find_instrument(session, args.instrument)
        if stored is None:
            fail(
                _(
                    "{id} is not stored, so there is nothing to link. "
                    "An instrument is stored when an alert is made for it."
                ).format(id=args.instrument)
            )
            return FAILED
        kind, currency = stored.kind, stored.quote_currency
    try:
        info = await data.router.describe(args.symbol, spec.id)
    except ProviderError as error:
        fail(problem(args.symbol, error))
        return FAILED
    if info.kind != kind:
        fail(
            _(
                "{symbol} is not linked: {name} says it is a different kind of thing "
                "({theirs}) than {id} ({ours})."
            ).format(
                symbol=args.symbol,
                name=spec.display_name,
                theirs=info.kind,
                id=args.instrument,
                ours=kind,
            )
        )
        return FAILED
    if info.currency != currency:
        # A listing in another currency is another instrument: a target price in one
        # means nothing in the other.
        fail(
            _(
                "{symbol} is not linked: {name} prices it in {theirs}, "
                "and {id} is priced in {ours}."
            ).format(
                symbol=args.symbol,
                name=spec.display_name,
                theirs=info.currency,
                id=args.instrument,
                ours=currency,
            )
        )
        return FAILED
    with data.session_factory.begin() as session:
        stored = find_instrument(session, args.instrument)
        try:
            if stored is None:
                raise ValueError
            link_symbol(session, stored, spec.id, info.symbol, info.exchange_code)
        except ValueError:
            fail(
                _("{symbol} is not linked: another stored instrument already has it.").format(
                    symbol=args.symbol
                )
            )
            return FAILED
    print(
        _("{id} is now {symbol} at {name}.").format(
            id=args.instrument, symbol=info.symbol, name=spec.display_name
        ),
        file=out,
    )
    return OK


# --- exchanges ---------------------------------------------------------------------------


async def run_exchanges(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    for exchange in data.exchanges.all():
        parts = {
            "mic": exchange.mic,
            "name": exchange.name,
            "timezone": exchange.timezone,
            "currency": exchange.currency,
        }
        if exchange.calendar is None:
            line = _("{mic}  {name}  {timezone}  {currency}  opening hours unknown")
        else:
            line = _("{mic}  {name}  {timezone}  {currency}  opening hours known")
        print(line.format(**parts), file=out)
    return OK
