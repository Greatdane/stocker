"""The stock exchanges Stocker knows, and how each provider writes a symbol on them.

The exchanges are data, not code: they are read from the table that ships with
Stocker, and a file of the same shape in the data directory can replace an
entry or add one. An exchange is known by its ISO 10383 market identifier code
(MIC).

The table says where a symbol trades. It never says what currency or unit a
stock is priced in: that always comes from the provider.
"""

import logging
import re
import tomllib
import zoneinfo
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any

from stocker.domain.minor_units import MINOR_UNITS, is_currency

logger = logging.getLogger(__name__)

# The user's own entries, in the data directory.
OVERRIDE_FILE = "exchanges.toml"

_BUNDLED_PACKAGE = "stocker.data"
_BUNDLED_FILE = "exchanges.toml"

_MIC = re.compile(r"[A-Z0-9]{4}", re.ASCII)
_TICKER = "{ticker}"
# In a ticker, a share class is always written after a full stop.
_CLASS_MARK = "."
# A day of the year, as the table writes it: 6 January is "01-06".
_MONTH_DAY = re.compile(r"(\d{2})-(\d{2})", re.ASCII)
# A year every month and day of the year can be tried in: it has a 29 February.
_A_LEAP_YEAR = 2000
# A single day, as the table writes it: 16 December 2026 is "2026-12-16".
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)

_EXCHANGE_KEYS = frozenset(
    {
        "name",
        "short_name",
        "country",
        "timezone",
        "currency",
        "calendar",
        "closed_yearly",
        "closed",
        "symbols",
    }
)
_SYMBOLS_KEYS = frozenset({"format", "exchange_codes", "suffixes", "class_separator"})


class ExchangeTableError(Exception):
    """The exchange table cannot be used. The message says what is wrong, and in which file."""


@dataclass(frozen=True)
class ProviderSymbols:
    """How one provider writes the symbols of one exchange."""

    # The ticker followed by the provider's suffix for the exchange, if it has one.
    format: str
    # The provider's own codes that mean this exchange.
    exchange_codes: tuple[str, ...] = ()
    # Further suffixes that mean this exchange when a symbol is read.
    suffixes: tuple[str, ...] = ()
    # What the provider writes where a ticker has the full stop of a share class.
    class_separator: str | None = None

    @property
    def suffix(self) -> str:
        """What ``format`` puts after the ticker."""
        return self.format.removeprefix(_TICKER)


@dataclass(frozen=True)
class Exchange:
    mic: str
    name: str
    country: str
    timezone: str
    # The exchange's main currency, in its major unit. Not the currency of any one stock.
    currency: str
    # An exchange_calendars name; None means the opening hours are not known.
    calendar: str | None
    # What the row of markets calls it, usually its city. None: it goes by its name.
    short_name: str | None = None
    # By provider id.
    symbols: Mapping[str, ProviderSymbols] = field(default_factory=dict)
    # Days with no trading every year that the calendar has as trading days: the month
    # and day, and the first year it is closed.
    closed_yearly: Mapping[tuple[int, int], int] = field(default_factory=dict)
    # Single days with no trading that the calendar has as trading days.
    closed: frozenset[date] = frozenset()

    def __post_init__(self) -> None:
        # Copies that cannot be changed, so one table can be shared by everything.
        object.__setattr__(self, "symbols", MappingProxyType(dict(self.symbols)))
        object.__setattr__(self, "closed_yearly", MappingProxyType(dict(self.closed_yearly)))
        object.__setattr__(self, "closed", frozenset(self.closed))

    def closed_every_year_on(self, day: date) -> bool:
        """True when ``day`` is one the table closes every year, in a year it does."""
        since = self.closed_yearly.get((day.month, day.day))
        return since is not None and day.year >= since

    def closed_on(self, day: date) -> bool:
        """True when the table closes ``day``: by itself, or as a day of every year."""
        return day in self.closed or self.closed_every_year_on(day)


class ExchangeTable:
    """The exchanges, and the two-way mapping between a provider's symbols and theirs.

    Raises ``ExchangeTableError`` if an entry is not valid or two entries disagree.
    """

    def __init__(self, exchanges: Iterable[Exchange]) -> None:
        self._by_mic: dict[str, Exchange] = {}
        # Provider id -> the provider's exchange code -> MIC.
        self._by_code: dict[str, dict[str, str]] = {}
        # Provider id -> suffix -> the MICs it is used for.
        self._by_suffix: dict[str, dict[str, set[str]]] = {}
        for exchange in exchanges:
            _check(exchange)
            if exchange.mic in self._by_mic:
                raise ExchangeTableError(f"[{exchange.mic}] is there twice")
            self._by_mic[exchange.mic] = exchange
            for provider, symbols in exchange.symbols.items():
                codes = self._by_code.setdefault(provider, {})
                for code in symbols.exchange_codes:
                    claimed_by = codes.setdefault(code, exchange.mic)
                    if claimed_by != exchange.mic:
                        raise ExchangeTableError(
                            f"the {provider} exchange code {code!r} is claimed by both "
                            f"[{claimed_by}] and [{exchange.mic}]"
                        )
                suffixes = self._by_suffix.setdefault(provider, {})
                for suffix in (symbols.suffix, *symbols.suffixes):
                    suffixes.setdefault(suffix, set()).add(exchange.mic)

    def get(self, mic: str) -> Exchange | None:
        return self._by_mic.get(mic)

    def all(self) -> list[Exchange]:
        """Every exchange, in the order of their MICs."""
        return [self._by_mic[mic] for mic in sorted(self._by_mic)]

    def to_symbol(self, provider: str, mic: str, ticker: str) -> str | None:
        """``ticker`` on the exchange ``mic`` as ``provider`` writes it.

        None if the exchange is not known, or the provider has no way to write it.
        """
        symbols = self._symbols(provider, mic)
        if symbols is None:
            return None
        if symbols.class_separator is not None:
            ticker = ticker.replace(_CLASS_MARK, symbols.class_separator)
        return symbols.format.replace(_TICKER, ticker)

    def from_symbol(
        self, provider: str, symbol: str, exchange_code: str | None
    ) -> tuple[str, str] | None:
        """The MIC and ticker that ``provider``'s ``symbol`` stands for, or None.

        ``exchange_code`` is the provider's own code for the exchange, when it
        gave one. A code the table knows decides the exchange. Without one, a
        suffix that exactly one exchange uses decides it. Nothing is guessed: a
        symbol with neither is None, and so is a symbol that is not written the
        way the exchange its code names is written.
        """
        mic = None
        if exchange_code is not None:
            mic = self._by_code.get(provider, {}).get(exchange_code)
        if mic is None:
            mic = self._mic_for_suffix(provider, symbol)
        if mic is None:
            return None
        symbols = self._symbols(provider, mic)
        if symbols is None:
            return None
        fitting = [s for s in (symbols.suffix, *symbols.suffixes) if symbol.endswith(s)]
        if not fitting:
            return None
        ticker = symbol.removesuffix(max(fitting, key=len))
        if not ticker:
            return None
        if symbols.class_separator is not None:
            ticker = ticker.replace(symbols.class_separator, _CLASS_MARK)
        return mic, ticker

    def _symbols(self, provider: str, mic: str) -> ProviderSymbols | None:
        exchange = self._by_mic.get(mic)
        return None if exchange is None else exchange.symbols.get(provider)

    def _mic_for_suffix(self, provider: str, symbol: str) -> str | None:
        """The one exchange that uses the longest suffix ``symbol`` ends with."""
        suffixes = self._by_suffix.get(provider, {})
        fitting = [suffix for suffix in suffixes if suffix and symbol.endswith(suffix)]
        if not fitting:
            return None
        mics = suffixes[max(fitting, key=len)]
        if len(mics) != 1:
            return None
        (mic,) = mics
        return mic


def load_exchange_table(data_dir: Path | None = None) -> ExchangeTable:
    """The bundled exchanges, with the user's own entries from ``data_dir`` over them.

    An entry in the user's file replaces the bundled entry with the same MIC,
    or adds a new exchange. It replaces the whole bundled entry, except the days
    closed every year and the single closed days, each of which it keeps unless it
    gives its own ``closed_yearly`` or ``closed``: an empty table or list there
    closes none. A user file that cannot be used is reported
    in the log and left out altogether. Raises ``ExchangeTableError`` if the
    bundled file itself is broken.
    """
    bundled = _parse(_bundled_text(), _BUNDLED_FILE)
    table = _table(bundled, _BUNDLED_FILE)
    if data_dir is None:
        return table
    path = data_dir / OVERRIDE_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return table
    except (OSError, UnicodeDecodeError) as error:
        _report_ignored(path, f"it cannot be read ({type(error).__name__})")
        return table
    try:
        own = _parse(text, str(path), {exchange.mic: exchange for exchange in bundled})
        merged = {exchange.mic: exchange for exchange in (*bundled, *own)}
        return _table(merged.values(), str(path))
    except ExchangeTableError as error:
        _report_ignored(path, str(error))
        return table


def _report_ignored(path: Path, reason: str) -> None:
    logger.error(
        "The exchange file %s is ignored, and only the built-in exchanges are used: %s",
        path,
        reason,
    )


def _bundled_text() -> str:
    return resources.files(_BUNDLED_PACKAGE).joinpath(_BUNDLED_FILE).read_text(encoding="utf-8")


def _table(exchanges: Iterable[Exchange], source: str) -> ExchangeTable:
    try:
        return ExchangeTable(exchanges)
    except ExchangeTableError as error:
        raise ExchangeTableError(f"{source}: {error}") from error


def _check(exchange: Exchange) -> None:
    """Raise ``ExchangeTableError`` unless every field of ``exchange`` can be used."""
    mic = exchange.mic
    if not _MIC.fullmatch(mic):
        raise ExchangeTableError(
            f"{mic!r} is not a market identifier code (four capital letters or digits)"
        )
    try:
        zoneinfo.ZoneInfo(exchange.timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise ExchangeTableError(
            f"[{mic}] the time zone {exchange.timezone!r} is not known"
        ) from error
    if not is_currency(exchange.currency):
        raise ExchangeTableError(f"[{mic}] {exchange.currency!r} is not a currency code")
    if exchange.currency in MINOR_UNITS:
        major = MINOR_UNITS[exchange.currency][0]
        raise ExchangeTableError(
            f"[{mic}] {exchange.currency!r} is a minor unit; give the currency itself ({major!r})"
        )
    for provider, symbols in exchange.symbols.items():
        # The suffix is what is read back, so the ticker has to come first, and once.
        if not symbols.format.startswith(_TICKER) or symbols.format.count(_TICKER) != 1:
            raise ExchangeTableError(
                f"[{mic}] the {provider} format {symbols.format!r} must be {_TICKER} "
                "followed by the suffix, if there is one"
            )


def _parse(
    text: str, source: str, replaced: Mapping[str, Exchange] = MappingProxyType({})
) -> list[Exchange]:
    """The entries of an exchange file. ``source`` names the file in an error.

    ``replaced`` holds, by MIC, the entries this file's take the place of: an entry
    that says nothing of the days closed every year, or of the single closed days,
    keeps those of the one it replaces.
    """
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ExchangeTableError(f"{source}: not valid TOML: {error}") from error
    try:
        return [_exchange(mic, entry, replaced.get(mic)) for mic, entry in document.items()]
    except ExchangeTableError as error:
        raise ExchangeTableError(f"{source}: {error}") from error


def _exchange(mic: str, entry: Any, replaced: Exchange | None = None) -> Exchange:
    where = f"[{mic}]"
    table = _a_table(entry, where, _EXCHANGE_KEYS)
    closed_yearly: Mapping[tuple[int, int], int]
    if "closed_yearly" in table:
        closed_yearly = _closed_yearly(table["closed_yearly"], f"[{mic}.closed_yearly]")
    else:
        # Not said: a day the bundled entry closes stays closed. An empty table opens it.
        closed_yearly = {} if replaced is None else replaced.closed_yearly
    if "closed" in table:
        closed = _closed(table["closed"], where)
    else:
        # The same for a single day: an empty list opens the days the bundled entry closes.
        closed = frozenset() if replaced is None else replaced.closed
    calendar = table.get("calendar")
    if calendar is not None:
        calendar = _a_string(table, "calendar", where)
    short_name = table.get("short_name")
    if short_name is not None:
        short_name = _a_string(table, "short_name", where)
    symbols = {
        provider: _provider_symbols(provider_entry, f"[{mic}.symbols.{provider}]")
        for provider, provider_entry in _a_table(
            table.get("symbols", {}), f"[{mic}.symbols]", None
        ).items()
    }
    return Exchange(
        mic=mic,
        name=_a_string(table, "name", where),
        country=_a_string(table, "country", where),
        timezone=_a_string(table, "timezone", where),
        currency=_a_string(table, "currency", where),
        calendar=calendar,
        short_name=short_name,
        symbols=symbols,
        closed_yearly=closed_yearly,
        closed=closed,
    )


def _closed_yearly(entry: Any, where: str) -> dict[tuple[int, int], int]:
    closed: dict[tuple[int, int], int] = {}
    for written, since in _a_table(entry, where, None).items():
        if written == "closed":
            raise ExchangeTableError(_misplaced_closed(where))
        match = _MONTH_DAY.fullmatch(written)
        if match is None:
            raise ExchangeTableError(
                f"{where}: {written!r} is not a day of the year (write 6 January as 01-06)"
            )
        month, day = int(match[1]), int(match[2])
        try:
            date(_A_LEAP_YEAR, month, day)
        except ValueError as error:
            raise ExchangeTableError(f"{where}: {written!r} is not a day of the year") from error
        # A bool is an int to Python, and is not a year.
        if isinstance(since, bool) or not isinstance(since, int) or not 1900 <= since <= 9999:
            raise ExchangeTableError(
                f"{where}: {written!r} needs the first year it is closed, as a number like 2024"
            )
        closed[(month, day)] = since
    return closed


def _misplaced_closed(where: str) -> str:
    """What to say of a ``closed`` that TOML read as a key of the sub-table ``where``."""
    mic = where.strip("[]").split(".", 1)[0]
    return (
        f"{where}: 'closed' must come before the entry's first [{mic}. ...] table, "
        f"with the other keys of [{mic}]"
    )


def _closed(entry: Any, where: str) -> frozenset[date]:
    if not isinstance(entry, list):
        raise ExchangeTableError(f"{where} needs 'closed' as a list of dates")
    return frozenset(_a_date(written, f"{where} closed") for written in entry)


def _a_date(value: Any, where: str) -> date:
    # TOML has dates of its own, and a date in quotation marks does as well.
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise ExchangeTableError(f"{where}: {value!r} is not a date (write it as 2026-12-24)")


def _provider_symbols(entry: Any, where: str) -> ProviderSymbols:
    table = _a_table(entry, where, _SYMBOLS_KEYS)
    separator = table.get("class_separator")
    if separator is not None:
        separator = _a_string(table, "class_separator", where)
    return ProviderSymbols(
        format=_a_string(table, "format", where),
        exchange_codes=_strings(table, "exchange_codes", where),
        suffixes=_strings(table, "suffixes", where),
        class_separator=separator,
    )


def _a_table(value: Any, where: str, allowed: frozenset[str] | None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExchangeTableError(f"{where} must be a table")
    if allowed is not None:
        unknown = sorted(set(value) - allowed)
        if "closed" in unknown:
            raise ExchangeTableError(_misplaced_closed(where))
        if unknown:
            raise ExchangeTableError(f"{where} has a key that is not known: {unknown[0]!r}")
    return value


def _a_string(table: dict[str, Any], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value:
        raise ExchangeTableError(f"{where} needs {key!r}, as text that is not empty")
    return value


def _strings(table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ExchangeTableError(f"{where} needs {key!r} as a list of text that is not empty")
    return tuple(value)
