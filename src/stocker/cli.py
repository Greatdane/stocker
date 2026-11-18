"""The ``stocker`` command line: the parser, and what each command is handed to.

``stocker serve`` and ``stocker dev`` run the web application. Every other command
does one thing with the data layer and exits: those of ``stocker.cli_data`` show
market data, those of ``stocker.cli_admin`` show and change settings.
"""

import argparse
import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from pathlib import Path
from typing import NoReturn, TextIO, get_args

import uvicorn

from stocker import cli_admin, cli_data
from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.session import make_engine, make_session_factory, run_migrations
from stocker.domain.types import Capability, InstrumentKind, Interval
from stocker.i18n import _
from stocker.services.instruments import parse_canonical
from stocker.web.pages import STATIC_DIR

# Where scripts/fetch_tailwind.sh puts the Tailwind CLI, relative to the checkout.
TAILWIND = Path("bin") / "tailwindcss"
STYLESHEET_SOURCE = STATIC_DIR / "css" / "input.css"
STYLESHEET = STATIC_DIR / "css" / "app.css"

# What a command is: it is given the data layer, its arguments and where to print, and
# returns the exit code.
Command = Callable[[DataLayer, argparse.Namespace, TextIO], Awaitable[int]]

DEFAULT_HISTORY_DAYS = 30
DEFAULT_SEARCH_LIMIT = 10


def build_stylesheet() -> None:
    """Build ``app.css`` from ``input.css``, or say how to make that possible."""
    if not TAILWIND.is_file():
        print(
            _(
                "The pages will be unstyled: run scripts/fetch_tailwind.sh to get the "
                "Tailwind CLI, then start stocker dev again."
            )
        )
        return
    subprocess.run(
        [str(TAILWIND), "-i", str(STYLESHEET_SOURCE), "-o", str(STYLESHEET), "--minify"],
        check=True,
    )


def _instrument(text: str) -> str:
    """An instrument as it is written on the command line: ``XLON:VOD``."""
    try:
        venue, ticker = parse_canonical(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            _(
                "{text} is not an instrument: write the exchange, a colon and the ticker, "
                "like XLON:VOD or CRYPTO:BTC-USD."
            ).format(text=text)
        ) from None
    return f"{venue}:{ticker}"


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            _("{text} is not a date: write it like 2026-11-07.").format(text=text)
        ) from None


def _at_least_one(text: str) -> int:
    try:
        number = int(text)
    except ValueError:
        number = 0
    if number < 1:
        raise argparse.ArgumentTypeError(
            _("{text} is not a whole number of at least 1.").format(text=text)
        )
    return number


class _Parser(argparse.ArgumentParser):
    """A parser that can be told never to repeat what was typed when it refuses it.

    ``silent`` is set for ``stocker providers`` and everything under it: anything typed
    there by mistake may be an API key, and the parser's own complaints quote what they
    complain about.
    """

    silent = False

    def error(self, message: str) -> NoReturn:
        if not self.silent:
            super().error(message)
        self.refuse(
            _(
                "That is not how this command is written. What was typed is not repeated "
                "here, in case it is a key: see `{command} --help`."
            ).format(command=self.prog)
        )

    def refuse(self, sentence: str) -> NoReturn:
        """End with a usage error that says ``sentence``, which holds nothing typed."""
        super().error(sentence)


def _parser() -> _Parser:
    # Every command's parser is a ``_Parser`` too: subparsers are of their parent's class.
    parser = _Parser(prog="stocker")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help=_("Run stocker."))
    commands.add_parser("dev", help=_("Run stocker for working on it, restarting on a change."))

    def instrument(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "instrument",
            type=_instrument,
            metavar="CANONICAL",
            help=_("The exchange, a colon and the ticker: XLON:VOD, CRYPTO:BTC-USD, FX:GBPJPY."),
        )

    quote = commands.add_parser("quote", help=_("Show the current price of instruments."))
    quote.add_argument(
        "instruments",
        nargs="+",
        type=_instrument,
        metavar="CANONICAL",
        help=_("The exchange, a colon and the ticker: XLON:VOD, CRYPTO:BTC-USD, FX:GBPJPY."),
    )
    quote.set_defaults(run=cli_data.run_quote)

    fx = commands.add_parser("fx", help=_("Show an exchange rate."))
    fx.add_argument("base", metavar="BASE", help=_("The currency one unit of which is priced."))
    fx.add_argument("quote", metavar="QUOTE", help=_("The currency the price is in."))
    fx.add_argument(
        "--on", type=_day, metavar="YYYY-MM-DD", help=_("The rate for that day, not today's.")
    )
    fx.set_defaults(run=cli_data.run_fx)

    history = commands.add_parser("history", help=_("Show the price history of an instrument."))
    instrument(history)
    history.add_argument(
        "--interval",
        choices=get_args(Interval),
        default="1d",
        help=_("How long each bar covers."),
    )
    history.add_argument(
        "--days",
        type=_at_least_one,
        default=DEFAULT_HISTORY_DAYS,
        metavar="N",
        help=_("How many days back to go."),
    )
    history.set_defaults(run=cli_data.run_history)

    splits = commands.add_parser("splits", help=_("Show the share splits of an instrument."))
    instrument(splits)
    splits.set_defaults(run=cli_data.run_splits)

    dividends = commands.add_parser("dividends", help=_("Show the dividends of an instrument."))
    instrument(dividends)
    dividends.set_defaults(run=cli_data.run_dividends)

    search = commands.add_parser("search", help=_("Look for an instrument by name or ticker."))
    search.add_argument("query", metavar="QUERY", help=_("What to look for."))
    search.add_argument(
        "--limit",
        type=_at_least_one,
        default=DEFAULT_SEARCH_LIMIT,
        metavar="N",
        help=_("How many to show at most."),
    )
    search.set_defaults(run=cli_data.run_search)

    providers = commands.add_parser("providers", help=_("Show and set up the data providers."))
    providers.set_defaults(run=cli_admin.run_providers, silent=providers)
    actions = providers.add_subparsers(dest="action")

    def provider(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "id", metavar="ID", help=_("The provider, as `stocker providers` names it.")
        )

    key = actions.add_parser(
        "key", help=_("Save a provider's API key, read from standard input, and try it.")
    )
    provider(key)
    key.add_argument("--clear", action="store_true", help=_("Forget the saved key."))
    # Taken in so that it can be refused without being repeated on the screen.
    key.add_argument("on_the_command_line", nargs="*", help=argparse.SUPPRESS)
    key.set_defaults(run=cli_admin.run_providers_key, refuse_arguments=key)

    for word, enabled, text in (
        ("enable", True, _("Switch a provider on.")),
        ("disable", False, _("Switch a provider off.")),
    ):
        switch = actions.add_parser(word, help=text)
        provider(switch)
        switch.set_defaults(run=cli_admin.run_providers_switch, enabled=enabled)

    chain = actions.add_parser(
        "chain", help=_("Show or save which providers are asked for something, in order.")
    )
    chain.add_argument("capability", choices=get_args(Capability), help=_("What is asked for."))
    chain.add_argument(
        "ids", nargs="*", metavar="ID", help=_("The providers to ask, first one first.")
    )
    narrower = chain.add_mutually_exclusive_group()
    narrower.add_argument("--exchange", metavar="MIC", help=_("The chain for that exchange alone."))
    narrower.add_argument(
        "--kind", choices=get_args(InstrumentKind), help=_("The chain for that kind alone.")
    )
    chain.add_argument(
        "--reset", action="store_true", help=_("Forget the saved chain: back to the default.")
    )
    chain.set_defaults(run=cli_admin.run_providers_chain)

    limits = actions.add_parser("limits", help=_("Show or set how often a provider may be asked."))
    provider(limits)
    limits.add_argument(
        "--per-minute", type=_at_least_one, metavar="N", help=_("Requests a minute, sustained.")
    )
    limits.add_argument(
        "--burst", type=_at_least_one, metavar="N", help=_("Requests at once, at most.")
    )
    limits.set_defaults(run=cli_admin.run_providers_limits)

    test = actions.add_parser("test", help=_("Try a provider, and say what works."))
    provider(test)
    test.add_argument(
        "symbol",
        nargs="?",
        metavar="SYMBOL",
        help=_("A symbol as the provider writes it, for a provider that is tried on one."),
    )
    test.set_defaults(run=cli_admin.run_providers_test)

    for silent in (providers, *actions.choices.values()):
        assert isinstance(silent, _Parser)
        silent.silent = True

    instruments = commands.add_parser("instruments", help=_("Look after the stored instruments."))
    jobs = instruments.add_subparsers(dest="action", required=True)
    repair = jobs.add_parser(
        "repair", help=_("Give each stored instrument that has none its exchange and ticker.")
    )
    repair.add_argument(
        "--all", action="store_true", help=_("Work them out again for every instrument.")
    )
    repair.set_defaults(run=cli_admin.run_instruments_repair)
    link = jobs.add_parser(
        "link", help=_("Tell stocker what a provider calls a stored instrument.")
    )
    instrument(link)
    link.add_argument("provider", metavar="PROVIDER", help=_("The provider's id."))
    link.add_argument("symbol", metavar="SYMBOL", help=_("The symbol as that provider writes it."))
    link.set_defaults(run=cli_admin.run_instruments_link)

    exchanges = commands.add_parser("exchanges", help=_("List the exchanges stocker knows."))
    exchanges.set_defaults(run=cli_admin.run_exchanges)
    return parser


async def _with_data_layer(
    command: Command, args: argparse.Namespace, settings: Settings, out: TextIO
) -> int:
    engine = make_engine(settings)
    try:
        run_migrations(engine)
        data = cli_admin.make_data_layer(settings, SystemClock(), make_session_factory(engine))
        try:
            return await command(data, args, out)
        finally:
            await data.aclose()
    finally:
        engine.dispose()


def _run(command: Command, args: argparse.Namespace) -> int:
    """Run one command on a data layer of its own, and return its exit code.

    No scheduler lock is taken: a command may run beside ``stocker serve``.
    """
    try:
        return asyncio.run(_with_data_layer(command, args, Settings(), sys.stdout))
    except Exception as error:
        # Only the class: the text of an error may repeat a key or an address. Nobody
        # who types a command is helped by a traceback.
        cli_data.fail(
            _("stocker could not do that: something went wrong ({error}).").format(
                error=type(error).__name__
            )
        )
        return cli_data.FAILED


def main(argv: Sequence[str] | None = None) -> None:
    """Run the command ``argv`` names. Every command but ``serve`` and ``dev`` ends by
    exiting with its code: 0, 1 if something could not be had, 2 if it was mistyped."""
    parser = _parser()
    # Unknown arguments are taken in, not left to the parser to refuse: it would print
    # them, and one of them may be a key.
    args, unknown = parser.parse_known_args(argv)
    silent: _Parser | None = getattr(args, "silent", None)
    key_parser: _Parser | None = getattr(args, "refuse_arguments", None)
    if key_parser is not None and (unknown or args.on_the_command_line):
        key_parser.refuse(
            _(
                "A key is never given on the command line, where others could read it. "
                "Give it on standard input: type it when asked, or pipe it in."
            )
        )
    if unknown and silent is not None:
        silent.error("")
    if unknown:
        parser.error(_("unrecognized arguments: {arguments}").format(arguments=" ".join(unknown)))

    if args.command not in ("serve", "dev"):
        sys.exit(_run(args.run, args))

    if args.command == "dev":
        build_stylesheet()

    settings = Settings()
    # Exactly one worker: the scheduler lives in the web process and must not be duplicated.
    uvicorn.run(
        "stocker.main:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        workers=1,
        reload=args.command == "dev",
    )
