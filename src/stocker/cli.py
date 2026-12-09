"""The ``stocker`` command line: the parser, and what each command is handed to.

``stocker serve`` and ``stocker dev`` run the web application. Every other command
does one thing with the data layer and exits: those of ``stocker.cli_data`` show
market data, those of ``stocker.cli_admin`` show and change settings, and those of
``stocker.cli_portfolio`` keep the portfolios and their trades and show what they
come to, and keep the watchlists. ``stocker password hash`` needs no data: it is run
without the settings being read or the database opened. ``stocker restore`` is run
the same way, since it must find the database closed, and reads the settings itself.
"""

import argparse
import asyncio
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import NoReturn, TextIO, get_args

import uvicorn

from stocker import cli_admin, cli_data, cli_portfolio, data_dir
from stocker.clock import SystemClock
from stocker.config import Settings
from stocker.datalayer import DataLayer
from stocker.db.session import make_engine, make_session_factory, run_migrations
from stocker.domain.lots import CostMethod, Side
from stocker.domain.minor_units import MINOR_UNITS, major_currency_or_none
from stocker.domain.types import Capability, InstrumentKind, Interval
from stocker.i18n import _
from stocker.services import access, user_settings
from stocker.services.csv_reader import DateForm, DecimalSign
from stocker.services.instruments import parse_canonical
from stocker.services.trade_import import PenceIn
from stocker.web.pages import STATIC_DIR

# Where scripts/fetch_tailwind.sh puts the Tailwind CLI, relative to the checkout.
TAILWIND = Path("bin") / "tailwindcss"
STYLESHEET_SOURCE = STATIC_DIR / "css" / "input.css"
STYLESHEET = STATIC_DIR / "css" / "app.css"

# What a command is: it is given the data layer, its arguments and where to print, and
# returns the exit code.
Command = Callable[[DataLayer, argparse.Namespace, TextIO], Awaitable[int]]
# A command that is given no data layer, and for which no database is opened or brought
# up to date first: it is given its arguments and where to print.
AloneCommand = Callable[[argparse.Namespace, TextIO], int]

DEFAULT_HISTORY_DAYS = 30
# A number as the command line takes it: digits, and a full stop before any decimals.
_NUMBER = re.compile(r"[0-9]+(\.[0-9]+)?")
# A split as the command line takes it, new shares for old: 3-for-1. No number here is
# long enough to be anything but a slip.
_RATIO = re.compile(r"(?P<new>[0-9]{1,9})-for-(?P<old>[0-9]{1,9})")
# A whole number as the command line takes it: the digits 0 to 9 and nothing else.
_WHOLE = re.compile(r"[0-9]+")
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
    """A count, a limit or the number of a row: plain digits, and not nothing.

    Only the digits 0 to 9: ``int`` alone would read the digits of other scripts, an
    underline between digits, a sign and the spaces round a number as well.
    """
    number = int(text) if _WHOLE.fullmatch(text) else 0
    if number < 1:
        raise argparse.ArgumentTypeError(
            _("{text} is not a whole number of at least 1.").format(text=text)
        )
    return number


def _currency(text: str) -> str:
    """A currency in its major unit, by its three letters in any capitals.

    A smaller unit (pence as GBp or GBX) is refused as it was typed, and in any
    capitals: read as its major currency, an amount typed with it would be stored a
    hundred times too large.
    """
    code = text.upper()
    for written in (text, code):
        if written in MINOR_UNITS:
            major, scale = MINOR_UNITS[written]
            raise argparse.ArgumentTypeError(
                _(
                    "{text} is a smaller unit of {major}, {scale} to one. Write {major}, "
                    "and any amount that goes with it in {major}."
                ).format(text=text, major=major, scale=scale)
            )
    if major_currency_or_none(code) is None:
        raise argparse.ArgumentTypeError(
            _("{text} is not a currency: write its three letters, like GBP or JPY.").format(
                text=text
            )
        )
    return code


def _number(text: str) -> Decimal:
    """A quantity, a price or an amount of money, written one way whatever the locale."""
    if _NUMBER.fullmatch(text) is None:
        raise argparse.ArgumentTypeError(
            _(
                "{text} is not a number: write it with a full stop and no grouping, like 1234.56."
            ).format(text=text)
        )
    return Decimal(text)


def _ratio(text: str) -> tuple[int, int]:
    """A split as it is written, new shares for old: ``(ratio_from, ratio_to)``.

    3-for-1 is ``(1, 3)``. Whether the two numbers make a split is not judged here.
    """
    written = _RATIO.fullmatch(text)
    if written is None:
        raise argparse.ArgumentTypeError(
            _(
                "{text} is not a split: write the new shares, -for- and the old ones, "
                "like 3-for-1, or 1-for-10 for a consolidation."
            ).format(text=text)
        )
    return int(written["old"]), int(written["new"])


class _Parser(argparse.ArgumentParser):
    """A parser that can be told never to repeat what was typed when it refuses it.

    ``silent`` is set for ``stocker providers`` and ``stocker password`` and everything
    under them: anything typed there by mistake may be an API key or a password, and the
    parser's own complaints quote what they complain about.
    """

    silent = False

    def error(self, message: str) -> NoReturn:
        if not self.silent:
            super().error(message)
        self.refuse(
            _(
                "That is not how this command is written. What was typed is not repeated "
                "here, in case it is a key or a password: see `{command} --help`."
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
    key.set_defaults(
        run=cli_admin.run_providers_key,
        refuse_arguments=key,
        refusal=_(
            "A key is never given on the command line, where others could read it. "
            "Give it on standard input: type it when asked, or pipe it in."
        ),
    )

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

    password = commands.add_parser(
        "password", help=_("Make what STOCKER_PASSWORD_HASH takes from a password.")
    )
    password.set_defaults(silent=password)
    password_actions = password.add_subparsers(dest="action", required=True)
    password_hash = password_actions.add_parser(
        "hash", help=_("Print the hash of a password read from standard input.")
    )
    # Taken in so that it can be refused without being repeated on the screen.
    password_hash.add_argument("on_the_command_line", nargs="*", help=argparse.SUPPRESS)
    password_hash.set_defaults(
        run_alone=cli_admin.run_password_hash,
        refuse_arguments=password_hash,
        refusal=_(
            "A password is never given on the command line, where others could read it. "
            "Give it on standard input: type it when asked, or pipe it in."
        ),
    )
    # Anything typed here by mistake may be a password.
    for silent in (password, password_hash):
        assert isinstance(silent, _Parser)
        silent.silent = True

    backup = commands.add_parser(
        "backup",
        help=_("Write a backup of the database to a file."),
        description=_(
            "Writes everything stocker has stored to one file, while stocker runs or "
            "not. Sign-ins and the password are never in it. Saved places for "
            "notifications, the keys of data sources and access tokens are left out "
            "unless --with-secrets is given. A file that is already there is never "
            "written over."
        ),
    )
    backup.add_argument("file", metavar="FILE", help=_("Where to write it."))
    backup.add_argument(
        "--with-secrets",
        action="store_true",
        help=_("Keep the saved places, keys and access tokens in it."),
    )
    backup.set_defaults(run=cli_admin.run_backup)

    restore = commands.add_parser(
        "restore",
        help=_("Put a backup in the place of the database. Stop stocker first."),
        description=_(
            "Puts the backup FILE in the place of the database in the data folder. "
            "Stop stocker first, every one that uses this data folder, and start it "
            "again afterwards. The database that was there is kept beside the new one, "
            "under a name that says when it was replaced. A backup made by an older "
            "stocker is brought up to date; one made by a newer stocker is refused."
        ),
    )
    restore.add_argument("file", metavar="FILE", help=_("The backup to restore."))
    restore.set_defaults(run_alone=cli_admin.run_restore)

    bring_in = commands.add_parser(
        "import",
        help=_("Bring a JSON export into a stocker that has nothing in it."),
        description=_(
            "Brings FILE, an export that stocker wrote, into this stocker: whole or not "
            "at all. This stocker has to have nothing in it yet: no portfolio, trade, "
            "watchlist, pinned stock or alert. The settings in the file take the place "
            "of the ones here. Every alert comes in paused. No data source is asked "
            "for anything."
        ),
    )
    bring_in.add_argument("file", metavar="FILE.json", help=_("The export to bring in."))
    bring_in.set_defaults(run=cli_admin.run_import)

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

    _portfolio_commands(commands)
    _trade_commands(commands, instrument)
    _holdings_commands(commands)
    _split_commands(commands, instrument)
    _dividend_commands(commands, instrument)
    _watchlist_commands(commands, instrument)
    sync = commands.add_parser(
        "sync",
        help=_(
            "Fetch the splits and dividends of everything you follow now, and bring "
            "its price history up to date."
        ),
        description=_(
            "What stocker does by itself once a day, done now: for every instrument "
            "that is held, on a watchlist or has an alert, the splits and dividends "
            "are fetched and applied, and then the stored daily price history is "
            "brought up to date. A coin, an index or a currency pair has no splits or "
            "dividends, and only its price history is fetched."
        ),
    )
    sync.set_defaults(run=cli_portfolio.run_sync)
    return parser


def _dividend_commands(
    commands: "argparse._SubParsersAction[_Parser]",
    instrument: Callable[[argparse.ArgumentParser], None],
) -> None:
    numbers = _("Numbers are written with a full stop and no grouping: 1234.56.")
    dividend = commands.add_parser(
        "dividend",
        help=_("List the dividends received, and confirm, correct, ignore or add one."),
        description=_(
            "Each dividend of a share you held on its ex-date has an entry in the "
            "portfolio that held it: an estimate, the amount per share times the shares "
            "held that day. Confirm one with what you really received, ignore it, or "
            "add one no provider reported. What you said of an entry stays as you left "
            "it: nothing fetched later changes it."
        ),
    )
    dividend.set_defaults(run=cli_portfolio.run_dividend)
    actions = dividend.add_subparsers(dest="action")

    def entry(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "id",
            type=_at_least_one,
            metavar="ID",
            help=_("Its number, as `dividend list` shows it."),
        )

    def received(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "total",
            type=_number,
            metavar="TOTAL",
            help=_("All that you received, after anything that was withheld."),
        )

    def extras(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--tax",
            type=_number,
            metavar="N",
            help=_("What was withheld from it before it reached you, in the dividend's currency."),
        )
        command.add_argument(
            "--paid", type=_day, metavar="YYYY-MM-DD", help=_("The day it was paid to you.")
        )

    listing = actions.add_parser(
        "list", help=_("List the dividend entries. This is what `dividend` alone does.")
    )
    listing.add_argument(
        "portfolio", nargs="?", metavar="PORTFOLIO", help=_("Only this portfolio's.")
    )

    confirming = actions.add_parser(
        "confirm",
        help=_("Say what you really received for an entry, which confirms it."),
        description=numbers,
    )
    entry(confirming)
    received(confirming)
    confirming.add_argument(
        "--currency",
        type=_currency,
        metavar="CCY",
        help=_(
            "The currency you received it in, when that changed. As the entry has it unless told."
        ),
    )
    extras(confirming)

    entry(
        actions.add_parser(
            "ignore", help=_("Leave an entry out of the dividends received, without deleting it.")
        )
    )
    entry(actions.add_parser("restore", help=_("Make an ignored entry count again.")))

    add = actions.add_parser(
        "add", help=_("Add a dividend no provider reported."), description=numbers
    )
    add.add_argument("portfolio", metavar="PORTFOLIO", help=_("The portfolio's name."))
    instrument(add)
    add.add_argument(
        "date",
        type=_day,
        metavar="EX-DATE",
        help=_("The ex-date: the first day the shares traded without the dividend."),
    )
    add.add_argument(
        "per_share",
        type=_number,
        metavar="PER-SHARE",
        help=_("What one share paid, as it was paid: pounds, never pence."),
    )
    add.add_argument(
        "shares",
        type=_number,
        metavar="SHARES",
        help=_("How many shares you held when that day began, as they were counted then."),
    )
    received(add)
    add.add_argument(
        "--currency",
        type=_currency,
        metavar="CCY",
        help=_("The currency the dividend was paid in. The instrument's unless told."),
    )
    add.add_argument(
        "--received-currency",
        type=_currency,
        metavar="CCY",
        help=_("The currency you received it in, when it is not the dividend's."),
    )
    extras(add)

    entry(actions.add_parser("delete", help=_("Delete a dividend entry you added.")))


def _split_commands(
    commands: "argparse._SubParsersAction[_Parser]",
    instrument: Callable[[argparse.ArgumentParser], None],
) -> None:
    split = commands.add_parser(
        "split",
        help=_("Add, correct, ignore or restore a stored split, or fetch an instrument's splits."),
        description=_(
            "The stored splits of an instrument are what its holdings and its alert "
            "targets are scaled by. A split you add, correct, ignore or restore stays "
            "as you left it: nothing fetched later changes it. After each change the "
            "alert targets of the instrument are worked out again, from each target as "
            "it was typed and the splits that now apply."
        ),
    )
    split.set_defaults(run=cli_portfolio.run_split)
    actions = split.add_subparsers(dest="action", required=True)

    def day(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "date",
            type=_day,
            metavar="YYYY-MM-DD",
            help=_("The first day the shares traded as split: the ex-date."),
        )

    def ratio(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "ratio",
            type=_ratio,
            metavar="RATIO",
            help=_("New shares for old: 3-for-1, or 1-for-10 for a consolidation."),
        )

    add = actions.add_parser("add", help=_("Add a split no provider reported."))
    correct = actions.add_parser("correct", help=_("Change the ratio of a stored split."))
    for command in (add, correct):
        instrument(command)
        day(command)
        ratio(command)
    ignore = actions.add_parser(
        "ignore", help=_("Stop a stored split from applying, without deleting it.")
    )
    restore = actions.add_parser("restore", help=_("Make an ignored split apply again."))
    for command in (ignore, restore):
        instrument(command)
        day(command)
    for command in (correct, restore):
        command.add_argument(
            "--two-splits",
            action="store_true",
            help=_(
                "Apply it although a split of the same ratio already applies within a "
                "few days of it: they really are two splits, not one under two dates."
            ),
        )
    sync = actions.add_parser(
        "sync", help=_("Fetch the splits and dividends of a stored instrument now.")
    )
    instrument(sync)


def _holdings_commands(commands: "argparse._SubParsersAction[_Parser]") -> None:
    holdings = commands.add_parser(
        "holdings",
        help=_("Show what is held, what it cost and what it has gained."),
        description=_(
            "Each instrument of each portfolio: how many are held, what they cost, the "
            "price now, and the gain since you bought, with how much of it came from "
            "the share price and how much from exchange rates. Then the totals. A gain "
            "from shares you sold is shown apart. What cannot be worked out is left out "
            "of the totals, and named under them."
        ),
    )
    holdings.add_argument(
        "portfolio",
        nargs="?",
        metavar="PORTFOLIO",
        help=_("Only this portfolio. Without it, all of them."),
    )
    holdings.add_argument(
        "--in",
        dest="display",
        type=_currency,
        metavar="CCY",
        help=_("The currency to show the gains in. The one in `stocker settings` unless told."),
    )
    holdings.set_defaults(run=cli_portfolio.run_holdings)

    settings = commands.add_parser(
        "settings", help=_("Show or change how holdings, gains and the pages are shown.")
    )
    settings.set_defaults(run=cli_portfolio.run_settings)
    actions = settings.add_subparsers(dest="action")
    currency = actions.add_parser(
        "display-currency", help=_("Choose the currency holdings and gains are shown in.")
    )
    currency.add_argument(
        "currency", type=_currency, metavar="CCY", help=_("Its three letters: GBP, JPY.")
    )
    dividends = actions.add_parser(
        "count-dividends", help=_("Count the dividends received in the gains shown, or not.")
    )
    dividends.add_argument(
        "switch", choices=("on", "off"), help=_("Whether dividends are counted in gains.")
    )
    theme = actions.add_parser("theme", help=_("Choose whether the pages are light or dark."))
    theme.add_argument(
        "theme",
        choices=("light", "dark", "system"),
        help=_("Light, dark, or system: whichever the device you read on is set to."),
    )
    colours = actions.add_parser(
        "colours", help=_("Choose the colour a rise is shown in, and a fall.")
    )
    colours.add_argument(
        "colours",
        choices=("green-up", "red-up"),
        help=_("green-up: a rise in green, a fall in red. red-up: the other way round."),
    )
    zone = actions.add_parser("time-zone", help=_("Choose the time zone times are shown in."))
    zone.add_argument(
        "zone",
        type=_time_zone,
        metavar="ZONE",
        help=_("Its name: Europe/London, America/New_York, UTC."),
    )
    sold = actions.add_parser(
        "sold-line", help=_("Show the line for shares you sold, or leave it off.")
    )
    sold.add_argument(
        "switch", choices=("on", "off"), help=_("Whether the line for shares you sold is shown.")
    )
    exchanges = actions.add_parser(
        "exchanges", help=_("Hide an exchange from the markets shown, or show it again.")
    )
    exchanges.add_argument(
        "change", choices=("hide", "show"), help=_("Whether to hide the exchange or show it.")
    )
    exchanges.add_argument(
        "mic",
        metavar="MIC",
        help=_("The exchange, by its code: XLON. `stocker exchanges` lists them."),
    )
    alerts = actions.add_parser(
        "alert-defaults",
        help=_("Choose what a new alert starts with. No alert you already have is changed."),
    )
    alerts.add_argument(
        "after_fire",
        choices=("spend", "keep"),
        help=_("spend: a new alert fires once. keep: it keeps alerting."),
    )
    alerts.add_argument(
        "--margin",
        type=_margin,
        metavar="N",
        help=_(
            "For an alert that keeps alerting: how far back across its target the price "
            "has to move, in percent of the target, before the alert is armed again. "
            "From 0 to 50. As it is unless told."
        ),
    )
    alerts.add_argument(
        "--cooldown",
        type=_cooldown,
        metavar="MINUTES",
        help=_(
            "For an alert that keeps alerting: the least number of minutes between two "
            "firings. From 0 to 10080, which is a week. As it is unless told."
        ),
    )


def _margin(text: str) -> Decimal:
    """How far the price has to move back, in percent, as it is typed after ``--margin``."""
    written = _NUMBER.fullmatch(text)
    if (
        written is None
        or len(written[1] or "") > 3
        or Decimal(text) > user_settings.MAX_REARM_MARGIN_PCT
    ):
        raise argparse.ArgumentTypeError(
            _(
                "{text} is not a margin: write a number from 0 to 50 with at most two "
                "decimals, like 2 or 2.5."
            ).format(text=text)
        )
    return Decimal(text)


def _cooldown(text: str) -> int:
    """A number of minutes from none to a week, as it is typed after ``--cooldown``."""
    # Digits only, and few enough of them to be read as a number at all.
    written = text.isascii() and text.isdigit() and len(text) <= 5
    if not written or int(text) > user_settings.MAX_COOLDOWN_MINUTES:
        raise argparse.ArgumentTypeError(
            _("{text} is not a number of minutes from 0 to 10080, which is a week.").format(
                text=text
            )
        )
    return int(text)


def _time_zone(text: str) -> str:
    """The name of a time zone, written as the time zone database has it."""
    if not user_settings.is_time_zone(text):
        raise argparse.ArgumentTypeError(
            _(
                "{text} is not a time zone stocker knows. Write its name, like "
                "Europe/London or America/New_York."
            ).format(text=text)
        )
    return text


def _portfolio_commands(commands: "argparse._SubParsersAction[_Parser]") -> None:
    portfolio = commands.add_parser(
        "portfolio",
        help=_("List the portfolios, and add, rename or delete one."),
        description=_(
            "A portfolio holds the trades of one account. It works out the cost of the "
            "shares you sold in one of two ways. First in, first out: the shares bought "
            "first are the ones sold first. Average cost: every share sold cost the "
            "average of all those held."
        ),
    )
    portfolio.set_defaults(run=cli_portfolio.run_portfolio)
    actions = portfolio.add_subparsers(dest="action")

    def name(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "name", metavar="NAME", help=_("The portfolio's name, in any capitals.")
        )

    how = _(
        "How the cost of shares you sold is worked out: fifo for First in, first out, "
        "average for Average cost."
    )

    actions.add_parser("list", help=_("List the portfolios. This is what `portfolio` alone does."))
    add = actions.add_parser("add", help=_("Add a portfolio."))
    add.add_argument("name", metavar="NAME", help=_("What to call it."))
    add.add_argument("--method", choices=get_args(CostMethod), default="fifo", help=how)
    change = actions.add_parser(
        "method", help=_("Change how a portfolio works out the cost of shares you sold.")
    )
    name(change)
    change.add_argument("method", choices=get_args(CostMethod), help=how)
    rename = actions.add_parser("rename", help=_("Give a portfolio another name."))
    rename.add_argument("name", metavar="OLD", help=_("Its name now, in any capitals."))
    rename.add_argument("new_name", metavar="NEW", help=_("Its new name."))
    delete = actions.add_parser("delete", help=_("Delete a portfolio."))
    name(delete)
    delete.add_argument(
        "--with-trades",
        action="store_true",
        help=_("Delete its trades and dividend entries with it. Without this, they stop it."),
    )


def _watchlist_commands(
    commands: "argparse._SubParsersAction[_Parser]",
    instrument: Callable[[argparse.ArgumentParser], None],
) -> None:
    watchlist = commands.add_parser(
        "watchlist",
        help=_("List the watchlists, add, rename or delete one, and say what is on it."),
        description=_(
            "A watchlist is a named list of instruments to keep an eye on: shares, funds, "
            "crypto, indices and currency pairs. One instrument can be on several lists, "
            "and is on each list once."
        ),
    )
    watchlist.set_defaults(run=cli_portfolio.run_watchlist)
    actions = watchlist.add_subparsers(dest="action")

    def name(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "name", metavar="NAME", help=_("The watchlist's name, in any capitals.")
        )

    actions.add_parser("list", help=_("List the watchlists. This is what `watchlist` alone does."))
    add = actions.add_parser("add", help=_("Add a watchlist, with nothing on it yet."))
    add.add_argument("name", metavar="NAME", help=_("What to call it."))
    rename = actions.add_parser("rename", help=_("Give a watchlist another name."))
    rename.add_argument("name", metavar="OLD", help=_("Its name now, in any capitals."))
    rename.add_argument("new_name", metavar="NEW", help=_("Its new name."))
    delete = actions.add_parser(
        "delete", help=_("Delete a watchlist and what is on it. No instrument is deleted.")
    )
    name(delete)
    put = actions.add_parser(
        "put",
        help=_("Put an instrument at the end of a watchlist, storing it if it is new."),
        description=_(
            "An instrument that is already on the watchlist stays as it is, and its note as well."
        ),
    )
    name(put)
    instrument(put)
    put.add_argument("--note", default="", metavar="TEXT", help=_("A note to keep beside it."))
    drop = actions.add_parser(
        "drop", help=_("Take an instrument off a watchlist. It stays stored.")
    )
    name(drop)
    instrument(drop)
    show = actions.add_parser(
        "show", help=_("Show what is on a watchlist, each instrument with its price now.")
    )
    show.add_argument(
        "name",
        nargs="?",
        metavar="NAME",
        help=_("Only this watchlist. Without it, what is on any of them, each instrument once."),
    )


def _trade_commands(
    commands: "argparse._SubParsersAction[_Parser]",
    instrument: Callable[[argparse.ArgumentParser], None],
) -> None:
    numbers = _("Numbers are written with a full stop and no grouping: 1234.56.")
    trade = commands.add_parser(
        "trade", help=_("Add, list or delete the trades of a portfolio."), description=numbers
    )
    trade.set_defaults(run=cli_portfolio.run_trade)
    actions = trade.add_subparsers(dest="action", required=True)

    add = actions.add_parser(
        "add",
        help=_("Add a trade: a buy, a sell, or shares received some other way."),
        description=numbers,
    )
    add.add_argument("portfolio", metavar="PORTFOLIO", help=_("The portfolio's name."))
    instrument(add)
    add.add_argument(
        "side",
        choices=get_args(Side),
        help=_("Whether it was bought, sold, or received without being bought."),
    )
    add.add_argument("date", type=_day, metavar="YYYY-MM-DD", help=_("The day of the trade."))
    add.add_argument(
        "quantity", type=_number, metavar="QUANTITY", help=_("How many, as traded that day.")
    )
    add.add_argument(
        "price",
        type=_number,
        metavar="PRICE",
        help=_("The price of one, in the instrument's currency: pounds, never pence."),
    )
    add.add_argument(
        "--fees", type=_number, default=Decimal(0), metavar="N", help=_("The fees charged.")
    )
    add.add_argument(
        "--fee-currency",
        metavar="CCY",
        help=_(
            "The currency of the fees: the instrument's or the one paid in. "
            "The instrument's unless told."
        ),
    )
    add.add_argument(
        "--paid-currency",
        metavar="CCY",
        help=_(
            "The currency that was paid in, or for a sell received in, when it is not "
            "the instrument's."
        ),
    )
    paid = add.add_mutually_exclusive_group()
    paid.add_argument(
        "--paid-total",
        type=_number,
        metavar="N",
        help=_(
            "All that was paid, in the paid currency, fees included; for a sell, all "
            "that came in after fees."
        ),
    )
    paid.add_argument(
        "--fx-rate",
        type=_number,
        metavar="N",
        help=_("Or the rate you got: how much of the paid currency one of the instrument's cost."),
    )
    add.add_argument("--note", default="", metavar="TEXT", help=_("A note to keep with it."))

    listing = actions.add_parser("list", help=_("List trades, each as it was traded."))
    listing.add_argument(
        "portfolio", nargs="?", metavar="PORTFOLIO", help=_("Only this portfolio's.")
    )
    listing.add_argument(
        "instrument",
        nargs="?",
        type=_instrument,
        metavar="CANONICAL",
        help=_("Only those in this instrument: XLON:VOD, CRYPTO:BTC-USD."),
    )
    delete = actions.add_parser("delete", help=_("Delete a trade."))
    delete.add_argument(
        "id", type=_at_least_one, metavar="ID", help=_("Its number, as `trade list` shows it.")
    )

    bring_in = actions.add_parser(
        "import",
        help=_("Bring in the trades of a CSV file."),
        description=_(
            "Brings the trades of FILE.csv into a portfolio, as the import page does. "
            "The file's first line heads its columns: symbol, date, quantity and price "
            "are needed; side, fees, fee currency, paid currency, paid total, fx rate, "
            "note, exchange and portfolio are taken when they are there. A stock is "
            "written with its exchange, like XLON:VOD. Every row is shown with what "
            "becomes of it: a row equal to a trade already there is left out, and so is "
            "one that cannot be brought in, with its line and why. The rest come in, all or "
            "none. Where the file does not say how its dates or numbers are written, or "
            "whether the prices of a share quoted in pence are in pounds or in pence, "
            "the option that says it has to be given. A file of 2 MB and 2,000 rows at "
            "most."
        ),
    )
    bring_in.add_argument("file", metavar="FILE.csv", help=_("The file of trades."))
    bring_in.add_argument(
        "--portfolio",
        required=True,
        metavar="NAME",
        help=_(
            "The portfolio the trades go into. A row that names a portfolio of its own "
            "goes into that one."
        ),
    )
    bring_in.add_argument(
        "--date-form",
        choices=get_args(DateForm),
        help=_(
            "How the dates are written: iso for 2026-03-04, dmy for 04/03/2026 (the day "
            "first), mdy for 03/04/2026 (the month first)."
        ),
    )
    bring_in.add_argument(
        "--decimal",
        choices=get_args(DecimalSign),
        help=_("The decimal sign of the numbers: point for 1,234.56, comma for 1.234,56."),
    )
    bring_in.add_argument(
        "--pence-in",
        choices=get_args(PenceIn),
        help=_(
            "For shares quoted in pence: whether the file's prices of them are in "
            "pounds or in pence."
        ),
    )
    bring_in.add_argument(
        "--dry-run",
        action="store_true",
        help=_(
            "Show what would become of every row, and bring no trade in. A stock the "
            "file names that is not stored yet is still stored, and the splits and "
            "dividends of its stocks are still fetched and stored: each row is "
            "judged by them."
        ),
    )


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


def _run_alone(command: AloneCommand, args: argparse.Namespace) -> int:
    """Run one command that is given no data layer: no settings are read here and no
    database is opened or brought up to date before it."""
    try:
        return command(args, sys.stdout)
    except Exception as error:
        # Only the class, as in ``_run``: the text of an error may repeat what was typed.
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
    secret_parser: _Parser | None = getattr(args, "refuse_arguments", None)
    if secret_parser is not None and (unknown or args.on_the_command_line):
        secret_parser.refuse(args.refusal)
    if unknown and silent is not None:
        silent.error("")
    if unknown:
        parser.error(_("unrecognized arguments: {arguments}").format(arguments=" ".join(unknown)))

    alone: AloneCommand | None = getattr(args, "run_alone", None)
    if alone is not None:
        sys.exit(_run_alone(alone, args))
    if args.command not in ("serve", "dev"):
        sys.exit(_run(args.run, args))

    settings = Settings()
    try:
        # Said here in a sentence, before anything is started: the application itself
        # refuses the same password, with a traceback.
        access.configured_hash(settings)
    except access.AccessError as error:
        cli_data.fail(error.message)
        sys.exit(cli_data.FAILED)

    # The same for the data folder: one that cannot be written in fails inside the
    # application's start, with a traceback, and a container then restarts for ever.
    refused = data_dir.check_writable(settings.data_dir)
    if refused is not None:
        cli_data.fail(refused)
        sys.exit(cli_data.FAILED)

    if args.command == "dev":
        build_stylesheet()

    # Exactly one worker: the scheduler lives in the web process and must not be duplicated.
    uvicorn.run(
        "stocker.main:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        workers=1,
        reload=args.command == "dev",
    )
