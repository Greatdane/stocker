"""The commands that show and change settings: providers, instruments and exchanges.

Each ``run_<command>`` takes the data layer, the parsed arguments and where to print,
and returns the exit code, as the commands in ``stocker.cli_data`` do.

An API key is read from standard input only. It is never printed, by any command:
all that is ever shown of one is ``masked_key``'s ellipsis and last four characters.

A change made here is read by a running ``stocker serve`` when it next starts.

``stocker password hash`` is here too. It takes no data layer and stores nothing: it
reads a password from standard input and prints the hash ``STOCKER_PASSWORD_HASH``
takes. The password is never printed, and never taken from the command line.

``stocker backup`` writes a backup of the database to a file, beside a running
``stocker serve`` or without one. What it prints never holds a secret.

``stocker restore`` puts a backup in the place of the database. It takes no data
layer either: the database must not be opened, or brought up to date, before it is
replaced.

``stocker import`` brings a JSON export into a stocker with nothing in it, whole or
not at all, beside a running ``stocker serve`` or without one. What it prints never
holds anything the file says.
"""

import argparse
import asyncio
import getpass
import sys
import unicodedata
from collections.abc import Iterable
from decimal import Decimal
from itertools import islice
from pathlib import Path
from typing import TextIO

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from stocker import after_trade, key_check
from stocker.cli_data import FAILED, OK, USAGE, fail
from stocker.clock import Clock, SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer, build_data_layer
from stocker.domain.errors import ProviderError
from stocker.domain.types import Capability, SymbolInfo
from stocker.i18n import _, format_number, format_when, ngettext
from stocker.providers.registry import ProviderSpec, UnknownProvider
from stocker.services import access, backup, import_write
from stocker.services.calendars import ExchangeStatus
from stocker.services.import_plan import ImportRefused, plan_from_file
from stocker.services.import_write import Imported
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
from stocker.stock_lookup import problem
from stocker.web.uploads import MAX_JSON_BYTES

_LIST = ", "


def make_data_layer(
    settings: Settings, clock: Clock, session_factory: sessionmaker[Session]
) -> DataLayer:
    """The data layer every command runs on. The one place it is built for the command
    line, so that a test can put a stand-in for the network behind it."""
    return build_data_layer(settings, clock, session_factory)


def _spec(data: DataLayer, provider_id: str, *, echo: bool = True) -> ProviderSpec | None:
    """The provider's spec, or None after saying that there is no such provider.

    ``echo=False`` where what was typed for the id may be a key instead: it is then
    not repeated, and the ids there are are listed.
    """
    try:
        return data.registry.get(provider_id)
    except UnknownProvider:
        pass
    if echo:
        fail(
            _(
                "There is no provider {id}. Run `stocker providers` to see the ones there are."
            ).format(id=provider_id)
        )
    else:
        fail(
            _("There is no such provider. The providers are: {ids}.").format(
                ids=_LIST.join(spec.id for spec in data.registry.all())
            )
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
                    state=key_check.state_words(
                        data, spec, enabled, key, health.get(spec.id), now, able=able
                    ),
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


def _read_key(name: str) -> str:
    """The key from standard input: typed unseen at a terminal, else the first line."""
    if sys.stdin.isatty():
        return getpass.getpass(_("API key for {name}: ").format(name=name))
    return sys.stdin.readline()


async def run_providers_key(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    spec = _spec(data, args.id, echo=False)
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
    check = await key_check.try_key(provider, spec)
    if check is None:
        print(
            _("Saved the key for {name}. It was not tried: there is nothing to try it on.").format(
                name=name
            ),
            file=out,
        )
        return OK
    confirmed, unchecked = (
        key_check.with_outcome(check, "confirmed"),
        key_check.with_outcome(check, "unchecked"),
    )
    refused = key_check.with_outcome(check, "refused")
    if hasattr(provider, "check") and (check.key_refused or confirmed or refused):
        # What could not be checked is not held against the key: only a refusal is.
        # A try that learnt nothing at all stores nothing, as the page's Save does:
        # what an earlier one found of this key, a refusal included, stands.
        with data.session_factory.begin() as session:
            set_probed(session, spec.id, frozenset(confirmed + unchecked), data.clock.now())
    if check.key_refused:
        fail(
            _(
                "The key for {name} is saved, but {name} refused it. "
                "Check the key, then save it again."
            ).format(name=name)
        )
        return FAILED
    if confirmed:
        print(
            _("Saved the key for {name}. It can do: {capabilities}.").format(
                name=name, capabilities=_names(confirmed)
            ),
            file=out,
        )
    elif refused:
        print(_("Saved the key for {name}.").format(name=name), file=out)
    else:
        print(
            _(
                "Saved the key for {name}. Nothing could be checked just now: "
                "run `stocker providers test {id}` later."
            ).format(name=name, id=spec.id),
            file=out,
        )
        return OK
    if refused:
        print(
            _("Not allowed with this key: {capabilities}.").format(capabilities=_names(refused)),
            file=out,
        )
    if unchecked:
        print(
            _("Could not be checked just now: {capabilities}.").format(
                capabilities=_names(unchecked)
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

    if hasattr(provider, "check"):
        check = await key_check.try_key(provider, spec)
        assert check is not None
        if check.key_refused:
            fail(_("{name} refused the key.").format(name=name))
            return FAILED
        for capability in sorted(check.outcomes):
            outcome = check.outcomes[capability]
            if outcome == "confirmed":
                line = _("{capability}: works")
            elif outcome == "refused":
                line = _("{capability}: not allowed with this key")
            else:
                line = _("{capability}: could not be checked just now")
            print(line.format(capability=capability), file=out)
        # A try that confirmed nothing has shown nothing to be working.
        return OK if key_check.with_outcome(check, "confirmed") else FAILED

    if "describe" not in spec.capabilities:
        fail(_("{name} cannot be tried this way: it describes no symbols.").format(name=name))
        return FAILED
    symbol: str | None = args.symbol or getattr(provider, "probe_symbol", None)
    if symbol is None:
        fail(
            _(
                "{name} is tried on a symbol as it writes them: "
                "run `stocker providers test {id} SYMBOL`."
            ).format(name=name, id=spec.id)
        )
        return USAGE
    try:
        info = await data.router.describe(symbol, spec.id)
    except ProviderError as error:
        fail(problem(symbol, error))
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
    exchanges = data.exchanges.all()
    now = data.clock.now()
    # Reading the calendars takes a few seconds, the first time each is asked for.
    statuses = await asyncio.to_thread(
        lambda: [data.calendars.status(exchange.mic, now) for exchange in exchanges]
    )
    for exchange, status in zip(exchanges, statuses, strict=True):
        print(
            _("{mic}  {name}  {timezone}  {currency}  {state}").format(
                mic=exchange.mic,
                name=exchange.name,
                timezone=exchange.timezone,
                currency=exchange.currency,
                state=_exchange_state(status, data.settings.locale, exchange.timezone),
            ),
            file=out,
        )
    return OK


def _exchange_state(status: ExchangeStatus, locale: str, zone: str) -> str:
    """What an exchange is doing, and until when, in the exchange's own time."""
    if status.unknown == "no_calendar":
        return _("opening hours unknown (stocker has no calendar for this exchange)")
    if status.unknown == "calendar_failed":
        return _("opening hours unknown (the calendar of this exchange could not be read)")
    if status.state == "unknown":
        return _("opening hours unknown (the calendar of this exchange ends before now)")
    if status.next_change is None:
        return {
            "open": _("open"),
            "break": _("on its lunch break"),
            "closed": _("closed"),
            "holiday": _("closed for a holiday"),
        }[status.state]
    time = format_when(status.next_change, locale, zone)
    if status.state == "open" and status.closes_early:
        return _("open until {time}, earlier than usual").format(time=time)
    return {
        "open": _("open until {time}"),
        "break": _("on its lunch break until {time}"),
        "closed": _("closed until {time}"),
        "holiday": _("closed for a holiday until {time}"),
    }[status.state].format(time=time)


def _read_password() -> str | None:
    """The password from standard input, or None when the two typed were not the same.

    At a terminal it is typed unseen, twice, since nobody can see a slip. Otherwise it
    is the first line, without the end of the line and with every space it has. One
    that is nothing, or too short, is not asked for a second time.
    """
    if not sys.stdin.isatty():
        return sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    try:
        first = getpass.getpass(_("Password: "))
        if not first.strip() or len(first) < access.MIN_PASSWORD_LENGTH:
            return first
        second = getpass.getpass(_("The same password again: "))
    except EOFError:
        return ""
    return first if first == second else None


def run_password_hash(args: argparse.Namespace, out: TextIO) -> int:
    """Print the hash of a password read from standard input, and which variable takes it.

    Nothing is stored and nothing is opened: the hash is for whoever sets up stocker to
    put where its environment is kept.
    """
    password = _read_password()
    if password is None:
        fail(_("The two were not the same. Nothing was made: run the command again."))
        return FAILED
    if not password.strip():
        fail(
            _(
                "No password was given. Give it on standard input: "
                "type it when asked, or pipe it in."
            )
        )
        return FAILED
    if len(password) < access.MIN_PASSWORD_LENGTH:
        fail(
            _("That password is too short. It needs at least {least} characters.").format(
                least=access.MIN_PASSWORD_LENGTH
            )
        )
        return FAILED
    print(access.hash_password(password), file=out)
    print(
        _(
            "The line above is the hash of that password. Set STOCKER_PASSWORD_HASH to it, "
            "leave STOCKER_PASSWORD unset, and start stocker again."
        ),
        file=out,
    )
    return OK


def run_restore(args: argparse.Namespace, out: TextIO) -> int:
    """Put the backup named in the place of the database, and say where the database
    that was there is kept.

    Only while no stocker runs on the data folder: one that does is found and the
    restore refused, with nothing changed. The settings are read here, for the data
    folder; the database is opened by nothing but the restore itself.
    """
    source = Path(args.file).expanduser()
    settings = Settings()
    try:
        kept = backup.restore_backup(settings, source, SystemClock().now())
    except backup.BackupError as error:
        fail(error.message)
        return FAILED
    # Only now: the restore is done and has let go of the database.
    tokens = backup.tokens_in(settings.data_dir)
    print(_("The backup {path} was restored.").format(path=source), file=out)
    if kept is None:
        print(_("There was no database before it."), file=out)
    else:
        print(
            _("The database that was there before is kept at {path}.").format(path=kept),
            file=out,
        )
    if tokens is None:
        print(
            _(
                "Start stocker again. Nobody is signed in any more. Saved places and keys "
                "of data sources are there only if the backup was made with them."
            ),
            file=out,
        )
        # Not "none came back": that is not known, and one that did works.
        print(
            _(
                "The access tokens in the restored database could not be listed. Any it "
                "holds works again, even if you deleted it after the backup was made: "
                "look under Access in Settings, and delete any you no longer use."
            ),
            file=out,
        )
        return OK
    if not tokens:
        print(
            _(
                "Start stocker again. Nobody is signed in any more. Saved places, keys of "
                "data sources and access tokens are there only if the backup was made "
                "with them."
            ),
            file=out,
        )
        return OK
    print(
        _(
            "Start stocker again. Nobody is signed in any more. Saved places and keys of "
            "data sources are there only if the backup was made with them."
        ),
        file=out,
    )
    # A token deleted because it leaked is good again: the person is told which are back.
    print(
        ngettext(
            "This backup brought back {count} access token, and it works again, even if "
            "you deleted it after the backup was made: {names}.",
            "This backup brought back {count} access tokens, and each works again, also "
            "any you deleted after the backup was made: {names}.",
            len(tokens),
        ).format(
            count=format_number(Decimal(len(tokens)), settings.locale, 0),
            names=", ".join(
                _("{name} (…{ending})").format(
                    name=_for_a_terminal(one.name), ending=_for_a_terminal(one.ending)
                )
                for one in tokens
            ),
        ),
        file=out,
    )
    print(_("Delete any you no longer use, under Access in Settings."), file=out)
    return OK


# What of a token's name is printed at most: a restored file may hold one of any length.
_NAME_SHOWN = 80
# What a terminal acts on and does not show: control characters (an escape, a new
# line), format characters (a mark that turns the reading order round), and the line
# and paragraph separators, which some terminals take for a new line.
_NOT_FOR_A_TERMINAL = ("Cc", "Cf", "Zl", "Zp")


def _for_a_terminal(text: str) -> str:
    """``text`` without what a terminal acts on and does not show, and no longer than
    a name is shown: one cut short ends in an ellipsis. A restored file may hold a
    name that stocker itself did not write."""
    shown = "".join(
        islice(
            (one for one in text if unicodedata.category(one) not in _NOT_FOR_A_TERMINAL),
            _NAME_SHOWN + 1,
        )
    )
    return shown if len(shown) <= _NAME_SHOWN else shown[:_NAME_SHOWN] + "…"


async def run_backup(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """Write a backup of the database to the file named, without its secrets unless
    they were asked for, and say what was left out.

    A file that is there already is never written over. A running stocker goes on
    running: the database is only read.
    """
    dest = Path(args.file).expanduser()
    engine = data.session_factory.kw["bind"]
    try:
        info = await asyncio.to_thread(
            backup.save_backup,
            engine,
            data.settings.data_dir,
            dest,
            with_secrets=args.with_secrets,
        )
    except backup.BackupError as error:
        fail(error.message)
        return FAILED
    print(_("A backup was written to {path}.").format(path=info.path), file=out)
    if info.with_secrets:
        print(
            _(
                "It holds your saved places for notifications, the keys of your data "
                "sources and your access tokens. Keep it where only you can read it."
            ),
            file=out,
        )
        return OK
    left_out = [
        ngettext(
            "{count} saved place was left out.",
            "{count} saved places were left out.",
            info.places_left_out,
        ).format(count=info.places_left_out)
        if info.places_left_out
        else "",
        ngettext(
            "{count} key of a data source was left out.",
            "{count} keys of data sources were left out.",
            info.keys_left_out,
        ).format(count=info.keys_left_out)
        if info.keys_left_out
        else "",
        ngettext(
            "{count} access token was left out.",
            "{count} access tokens were left out.",
            info.tokens_left_out,
        ).format(count=info.tokens_left_out)
        if info.tokens_left_out
        else "",
    ]
    said = [sentence for sentence in left_out if sentence]
    for sentence in said:
        print(sentence, file=out)
    if said:
        print(_("To have them in a backup, add --with-secrets."), file=out)
    return OK


def _bring_in(data: DataLayer, raw: bytes) -> Imported:
    """Read the file into a plan, then write the plan under the write lock. For a
    worker thread."""
    plan = plan_from_file(raw)
    with data.session_factory() as session:
        # From the start, so that the stocker found empty is still empty when written to.
        session.execute(text("BEGIN IMMEDIATE"))
        imported = import_write.import_data(
            session,
            data.settings,
            plan,
            registry=data.registry,
            exchanges=data.exchanges,
            now=data.clock.now(),
            locale=data.settings.locale,
        )
        session.commit()
        return imported


async def run_import(data: DataLayer, args: argparse.Namespace, out: TextIO) -> int:
    """Bring the JSON export named into this stocker, whole or not at all, and say what
    came in.

    A file that is refused is said why, with its place in the file, and nothing is
    stored. Nothing the file says is printed: it may hold addresses and keys.
    """
    source = Path(args.file).expanduser()
    try:
        # One byte more than may be taken, to tell a file of the limit from a longer one.
        with source.open("rb") as file:
            raw = file.read(MAX_JSON_BYTES + 1)
    except OSError:
        fail(_("The file {path} could not be read. Nothing was brought in.").format(path=source))
        return FAILED
    if len(raw) > MAX_JSON_BYTES:
        fail(
            _(
                "That file is too large: an export can be {most} MB at most. Nothing "
                "was brought in."
            ).format(most=MAX_JSON_BYTES // 1_048_576)
        )
        return FAILED
    try:
        imported = await asyncio.to_thread(_bring_in, data, raw)
    except ImportRefused as refused:
        for sentence in import_write.refusal_said(refused):
            fail(sentence)
        return FAILED
    # Never raises: what it follows is stored already.
    await after_trade.all_alerts_follow(data)
    for sentence in import_write.said_of(imported, data.settings.locale):
        print(sentence, file=out)
    print(
        _(
            "A stocker that is running reads the keys and the order of the data sources "
            "when it is next started."
        ),
        file=out,
    )
    # Waited for, and not begun in the background: closing the layer stops what is
    # there after a few seconds, and a command ends as soon as it has said its piece.
    # So the dividends are in line and the past exchange rates are stored before this
    # one ends. Never raises: a rate that could not be had is asked for again by the
    # page that needs it.
    await after_trade.after_import(data, imported.instrument_ids)
    return OK
