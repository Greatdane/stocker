"""Reading a JSON export back: the file, checked, as a plan of what to bring in.

``export.export_data`` writes the file and this reads exactly that, and nothing else:
a key the export does not write is refused, a key it writes and the file lacks is
refused, and a value of another type than it writes is refused. Each refusal is an
``ImportRefused`` that says where in the file it is, as ``portfolios[0].trades[3].price``
(counted from 0, as the file's own lists are).

Nothing here writes, and nothing but ``stocker_is_empty`` and ``refuse_unless_empty``
reads the database: ``read_plan`` is given what ``parse_export`` made of the bytes and
gives back an ``ImportPlan`` or raises. What writes a plan goes through the services,
and they refuse what only they can judge.

No float is ever made. A number with a point, an exponent, ``NaN`` or ``Infinity`` is
kept as a mark of what it was and refused where it is met: it may already have lost
digits where the file was written. An amount is a string of plain digits, and is read
as a ``Decimal`` from that text.

No sentence of a refusal repeats a value from the file: a file made with its secrets
holds addresses and keys, and a file that was edited by hand may hold one anywhere.
Nor does the place: it names a key of the file only when the key is a word of stocker's
own (``trades``, ``price``), a kind of thing a source can be asked for, or the four
characters of an exchange. A key that is anything else is not named, only where it is.

What is checked here, for the whole file, before anything could be written:

- the shape: every key, every type, every day and moment, every amount's digits;
- the words: a kind, a side, a way of working out cost, a status, a theme, a section;
- every currency, which is one in its major unit (GBP, never GBp or GBX);
- every number that names a stock, which names one the file has, and that no two
  stocks, portfolios, watchlists, dividends or splits in it are the same one;
- that no sell is for more than the portfolio holds when it is applied, by the trades
  and the splits of the file, in the order they are written in.

What only the services can say is left to them: a quantity of zero, fees in a third
currency, a day in the future, a name that is too long, an index that is traded, an
alert of an impossible shape, a source this stocker does not have.
"""

import json
import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal, cast, get_args

from sqlalchemy import select
from sqlalchemy.orm import Session

from stocker.db.models import (
    AfterFire,
    Alert,
    AlertDirection,
    AlertKind,
    AlertStatus,
    CorporateActionStatus,
    DashboardPin,
    DividendSource,
    DividendStatus,
    Instrument,
    NotifierKind,
    Portfolio,
    Transaction,
    Watchlist,
)
from stocker.db.session import LOCAL_USER_ID
from stocker.domain.dividend_maths import UnitCheck
from stocker.domain.exact import MAX_PLACES, places
from stocker.domain.lots import CostMethod, Oversold, Side, Trade, build_position, place
from stocker.domain.minor_units import major_currency_or_none
from stocker.domain.types import Capability, InstrumentKind, Split
from stocker.i18n import _
from stocker.services import export, user_settings
from stocker.services.alerts import AlertError, check_firing_again
from stocker.services.provider_config import CHAINS_KEY
from stocker.services.trades import MAX_WHOLE_DIGITS
from stocker.services.user_settings import AlertDefaults, DashboardSection, Theme

# The longest an amount can be written and still be read: far more digits than any
# amount stocker stores, and few enough that reading one is no work.
MAX_AMOUNT_LENGTH = 80

# Plain digits with an optional point: what ``format(value, "f")`` writes. ASCII only.
_AMOUNT = re.compile(r"-?[0-9]+(\.[0-9]+)?")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# What an exchange is named by: four capitals or digits. A name of the file that looks
# like one can be repeated in a refusal; nothing else the file chose is.
_MIC = re.compile(r"[A-Z0-9]{4}")
# The longest whole number read as one. Longer, and it is no count of anything.
_MAX_INT_DIGITS = 18

# The three parts of the stored chains, as ``provider_config`` writes them.
_CHAIN_PARTS = ("default", "per_exchange", "per_kind")


class ImportRefused(ValueError):
    """A file that is not brought in.

    ``message`` is a sentence for the person and ``where`` is the place in the file it
    is about, empty when it is about the file as a whole or about this stocker.
    Neither holds a value from the file.
    """

    def __init__(self, message: str, where: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.where = where


# --- the plan ---------------------------------------------------------------------------
#
# Each part of a plan says ``where`` in the file it was read from, so that a refusal
# by the service it is written through can name the place.


@dataclass(frozen=True, kw_only=True)
class PlannedChain:
    """One saved order of sources: for one exchange, for one kind, or the default."""

    capability: Capability
    providers: tuple[str, ...]
    # At most one of the two. Neither: the default.
    mic: str | None
    kind: InstrumentKind | None
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedSettings:
    """A person's settings, each as its setter in ``user_settings`` takes it."""

    display_currency: str
    count_dividends_in_gains: bool
    theme: Theme
    up_is_red: bool
    time_zone: str
    hidden_exchanges: tuple[str, ...]
    hide_sold_line: bool
    hidden_sections: tuple[DashboardSection, ...]
    show_paid_gain: bool
    alert_defaults: AlertDefaults
    # None: no order was ever saved. Else each saved chain, in the order of the file,
    # for ``provider_config.save_chain``; empty when what was saved holds no chain.
    provider_chains: tuple[PlannedChain, ...] | None
    # Each source that was switched on or off, by its id.
    provider_switches: tuple[tuple[str, bool], ...]


@dataclass(frozen=True, kw_only=True)
class PlannedSymbol:
    provider: str
    symbol: str
    exchange_code: str | None


@dataclass(frozen=True, kw_only=True)
class PlannedInstrument:
    """A stock as the file describes it. ``ref`` is its number in this file alone."""

    ref: int
    canonical_id: str | None
    kind: InstrumentKind
    mic: str | None
    ticker: str
    name: str
    quote_currency: str
    quote_unit_scale: int
    base_asset: str | None
    symbols: tuple[PlannedSymbol, ...]
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedSplit:
    instrument: int
    ex_date: date
    ratio_from: int
    ratio_to: int
    source: str
    status: CorporateActionStatus
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedTrade:
    instrument: int
    side: Side
    trade_date: date
    quantity: Decimal
    price: Decimal
    fees: Decimal
    fee_currency: str
    paid_currency: str
    paid_total: Decimal | None
    fx_rate: Decimal | None
    note: str
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedDividend:
    instrument: int
    ex_date: date
    pay_date: date | None
    currency: str
    per_share: Decimal
    shares_held: Decimal
    gross_total: Decimal
    tax_withheld: Decimal
    received_currency: str
    received_total: Decimal
    source: DividendSource
    status: DividendStatus
    unit_check: UnitCheck | None
    created_at: datetime
    updated_at: datetime
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedPortfolio:
    name: str
    cost_method: CostMethod
    note: str
    sort_order: int
    # In the order they are to be written in: by day, a day's sells last, then as the
    # file lists them (ruling 132). ``where`` of each is its place in the file.
    trades: tuple[PlannedTrade, ...]
    dividends: tuple[PlannedDividend, ...]
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedItem:
    instrument: int
    note: str
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedWatchlist:
    name: str
    sort_order: int
    # In their order on the list.
    items: tuple[PlannedItem, ...]
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedAlert:
    instrument: int
    kind: AlertKind
    direction: AlertDirection
    # The target of the day the file was written, after every split worked into it.
    threshold: Decimal
    # What was typed, and when (ruling 176).
    original_threshold: Decimal
    target_typed_at: datetime
    follow_pct: Decimal | None
    # Which of the plan's ``portfolios`` its cost follows, counted from 0. None: none,
    # or all of them.
    portfolio: int | None
    after_fire: AfterFire
    rearm_margin_pct: Decimal
    cooldown_minutes: int
    note: str
    # As it was. Every alert is brought in paused whatever this says (decision 14).
    status: AlertStatus
    # False: it fired and waits for the price to move back. It must still wait once it
    # is brought in (ruling 136).
    armed: bool
    last_fired_at: datetime | None
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedPlace:
    """A place alerts are sent to. Without an ``address`` it cannot be stored as one
    that works: every place of a file made without its secrets is like that, and so is
    one whose address could not be read when the file was made. Never an error."""

    kind: NotifierKind
    name: str
    enabled: bool
    # A secret: it is in no ``repr`` of a plan.
    address: str | None = field(repr=False)
    where: str


@dataclass(frozen=True, kw_only=True)
class PlannedKey:
    provider: str
    # A secret: it is in no ``repr`` of a plan.
    key: str = field(repr=False)
    where: str


@dataclass(frozen=True, kw_only=True)
class ImportPlan:
    """Everything a file holds, checked, in the order it is to be written in:
    settings, instruments, splits, portfolios with their trades and dividends,
    watchlists, pins, alerts, places and keys."""

    exported_at: datetime
    # The revision of the schema the file was written from. Not judged here.
    revision: str | None
    settings: PlannedSettings
    instruments: tuple[PlannedInstrument, ...]
    splits: tuple[PlannedSplit, ...]
    portfolios: tuple[PlannedPortfolio, ...]
    watchlists: tuple[PlannedWatchlist, ...]
    # The pinned stocks by their ``ref``, in their order on the dashboard.
    pins: tuple[int, ...]
    alerts: tuple[PlannedAlert, ...]
    places: tuple[PlannedPlace, ...]
    # None: the file was made without its secrets, and says nothing of keys.
    keys: tuple[PlannedKey, ...] | None

    @property
    def with_secrets(self) -> bool:
        """Whether the file was made with its secrets in it."""
        return self.keys is not None


# --- from bytes to what JSON holds -------------------------------------------------------


@dataclass(frozen=True)
class _Unreadable:
    """What stood in the file where no value could be read without losing something.

    It is no value of any type, so it is refused wherever it is met, with ``why``.
    """

    why: Literal["point", "not_a_number", "too_long", "twice"]


def _point(_text: str) -> _Unreadable:
    return _Unreadable("point")


def _constant(_text: str) -> _Unreadable:
    return _Unreadable("not_a_number")


def _whole(text: str) -> int | _Unreadable:
    if len(text.lstrip("-")) > _MAX_INT_DIGITS:
        return _Unreadable("too_long")
    return int(text)


def _named_once(pairs: list[tuple[str, Any]]) -> dict[str, Any] | _Unreadable:
    """A dictionary of the file, unless a key is written twice in it: the second would
    silently take the place of the first."""
    read = dict(pairs)
    return read if len(read) == len(pairs) else _Unreadable("twice")


def parse_export(raw: bytes) -> object:
    """What the bytes of a file hold as JSON, for ``read_plan``. No float is made.

    Raises ``ImportRefused`` for bytes that are not UTF-8 or not JSON, and for JSON
    nested deeper than can be read.
    """
    try:
        # A byte-order mark is taken off: some editors put one there.
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ImportRefused(
            _("This file is not text in UTF-8, so it is not an export from stocker.")
        ) from None
    try:
        return json.loads(
            text,
            parse_float=_point,
            parse_int=_whole,
            parse_constant=_constant,
            object_pairs_hook=_named_once,
        )
    except RecursionError:
        raise ImportRefused(
            _("This file is nested too deeply to be an export from stocker.")
        ) from None
    except ValueError:
        # ``JSONDecodeError`` is one. Its message quotes the file, and is not passed on.
        raise ImportRefused(
            _("This file is not JSON, so it is not an export from stocker.")
        ) from None


# --- reading one value -------------------------------------------------------------------


def _at(where: str, key: str) -> str:
    return f"{where}.{key}" if where else key


def _nth(where: str, index: int) -> str:
    return f"{where}[{index}]"


def _refuse_unreadable(value: object, where: str) -> None:
    if not isinstance(value, _Unreadable):
        return
    if value.why == "point":
        raise ImportRefused(
            _(
                "A number with a point or an exponent has to be written in quotes, in "
                'plain digits, like "0.1": written bare it may already have lost digits.'
            ),
            where,
        )
    if value.why == "twice":
        raise ImportRefused(_("A key is written twice here."), where)
    if value.why == "too_long":
        raise ImportRefused(_("This whole number is too long to be a count of anything."), where)
    raise ImportRefused(_("This is not a number."), where)


def _refuse_unwritable(text: str, where: str) -> None:
    """Refuse text that cannot be stored: JSON can spell half of a character that takes
    two halves (a lone surrogate), and no database takes one."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ImportRefused(
            _("This text holds half of a character, and cannot be stored."), where
        ) from None


def _dict(
    value: object,
    where: str,
    required: Collection[str],
    optional: Collection[str] = (),
) -> dict[str, Any]:
    """``value`` as a dictionary with every key of ``required`` and no key that is in
    neither.

    A key stocker does not know here is named only when it is a word of stocker's own,
    out of its place: any other may be a secret out of its place, and is not repeated.
    """
    _refuse_unreadable(value, where)
    if not isinstance(value, dict):
        raise ImportRefused(
            _("This has to be a group of named values, written between braces."), where
        )
    for key in value:
        if key in required or key in optional:
            continue
        if key in _OWN_WORDS:
            raise ImportRefused(_("stocker does not know this key here."), _at(where, key))
        raise ImportRefused(_("There is a key here that stocker does not know."), where)
    for key in required:
        if key not in value:
            raise ImportRefused(_("This is missing: there has to be one."), _at(where, key))
    return value


def _mapping(value: object, where: str) -> dict[str, Any]:
    """``value`` as a dictionary whose keys are names the file chose: ids of sources."""
    _refuse_unreadable(value, where)
    if not isinstance(value, dict):
        raise ImportRefused(
            _("This has to be a group of named values, written between braces."), where
        )
    for name in value:
        if not name:
            raise ImportRefused(_("A name here is empty."), where)
        _refuse_unwritable(name, where)
    return value


def _list(value: object, where: str) -> list[Any]:
    _refuse_unreadable(value, where)
    if not isinstance(value, list):
        raise ImportRefused(_("This has to be a list, written between square brackets."), where)
    return value


def _text(value: object, where: str) -> str:
    _refuse_unreadable(value, where)
    if not isinstance(value, str):
        raise ImportRefused(_("This has to be text, written in quotes."), where)
    _refuse_unwritable(value, where)
    return value


def _name(value: object, where: str) -> str:
    """Text that names something, and so is not empty."""
    text = _text(value, where)
    if not text:
        raise ImportRefused(_("This cannot be empty."), where)
    return text


def _text_or_none(value: object, where: str) -> str | None:
    return None if value is None else _name(value, where)


def _bool(value: object, where: str) -> bool:
    _refuse_unreadable(value, where)
    if not isinstance(value, bool):
        raise ImportRefused(_("This has to be true or false."), where)
    return value


def _int(value: object, where: str, *, least: int | None = None) -> int:
    _refuse_unreadable(value, where)
    # A bool is an int to Python, and is not a number.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ImportRefused(_("This has to be a whole number, written without quotes."), where)
    if least is not None and value < least:
        raise ImportRefused(
            _("This has to be a whole number of at least {least}.").format(least=least), where
        )
    return value


def _amount(value: object, where: str, *, of_a_trade: bool = False) -> Decimal:
    """An amount, read from its digits: a string, never a JSON number.

    ``of_a_trade``: no longer than ``add_trade`` stores one, ``MAX_WHOLE_DIGITS`` before
    the point and ``MAX_PLACES`` after, measured as it measures them. Every stored trade
    is within that. Other amounts are not all: what a dividend came to is a product,
    and can have more places.
    """
    _refuse_unreadable(value, where)
    if isinstance(value, bool) or not isinstance(value, str):
        raise ImportRefused(
            _(
                "This has to be a number written in quotes, in plain digits, like "
                '"12.50": written bare it may already have lost digits.'
            ),
            where,
        )
    if len(value) > MAX_AMOUNT_LENGTH or not _AMOUNT.fullmatch(value):
        raise ImportRefused(
            _(
                "This has to be a number in plain digits with a point, like "
                '"12.50": no spaces, no commas, no exponent.'
            ),
            where,
        )
    read = Decimal(value)
    if of_a_trade and (read.adjusted() >= MAX_WHOLE_DIGITS or places(read) > MAX_PLACES):
        raise ImportRefused(
            _(
                "A number of a trade can have {whole} digits before the decimal point "
                "and {places} after it at most."
            ).format(whole=MAX_WHOLE_DIGITS, places=MAX_PLACES),
            where,
        )
    return read


def _amount_or_none(value: object, where: str, *, of_a_trade: bool = False) -> Decimal | None:
    return None if value is None else _amount(value, where, of_a_trade=of_a_trade)


def _day(value: object, where: str) -> date:
    text = _text(value, where)
    if _DAY.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            pass
    raise ImportRefused(_("This has to be a day, written like 2026-03-04."), where)


def _day_or_none(value: object, where: str) -> date | None:
    return None if value is None else _day(value, where)


def _moment(value: object, where: str) -> datetime:
    """A moment with its offset from UTC, as ``datetime.isoformat`` writes one. In UTC."""
    text = _text(value, where)
    try:
        read = datetime.fromisoformat(text) if text.isascii() and "T" in text else None
        # A moment at the edge of the calendar cannot be moved to UTC.
        in_utc = None if read is None or read.tzinfo is None else read.astimezone(UTC)
    except (ValueError, OverflowError):
        in_utc = None
    if in_utc is None:
        raise ImportRefused(
            _(
                "This has to be a date and a time with its offset from UTC, written "
                "like 2026-03-04T14:40:00+00:00."
            ),
            where,
        )
    return in_utc


def _moment_or_none(value: object, where: str) -> datetime | None:
    return None if value is None else _moment(value, where)


def _one_of(value: object, where: str, vocabulary: Any) -> Any:
    """``value`` as one of the words of a ``Literal`` type."""
    words: tuple[str, ...] = get_args(vocabulary)
    text = _text(value, where)
    if text not in words:
        raise ImportRefused(
            _("This has to be one of these words: {words}.").format(words=", ".join(words)),
            where,
        )
    return text


def _one_of_or_none(value: object, where: str, vocabulary: Any) -> Any:
    return None if value is None else _one_of(value, where, vocabulary)


def _currency(value: object, where: str) -> str:
    code = _text(value, where)
    if major_currency_or_none(code) is None:
        raise ImportRefused(
            _(
                "This is not a currency stocker knows. Write its three-letter code in "
                "capitals, and pounds rather than pence: GBP, never GBp or GBX."
            ),
            where,
        )
    return code


# --- reading the parts -------------------------------------------------------------------

_TOP = (
    "stocker_export",
    "exported_at",
    "revision",
    "settings",
    "instruments",
    "portfolios",
    "splits",
    "watchlists",
    "pins",
    "alerts",
    "notifiers",
)
_TOP_WITH_SECRETS = ("provider_keys",)
_ALERT_DEFAULTS = ("after_fire", "rearm_margin_pct", "cooldown_minutes")
_INSTRUMENT = (
    "ref",
    "canonical_id",
    "kind",
    "mic",
    "ticker",
    "name",
    "quote_currency",
    "quote_unit_scale",
    "base_asset",
    "symbols",
)
_SYMBOL = ("symbol", "exchange_code")
_PORTFOLIO = ("name", "cost_method", "note", "sort_order", "trades", "dividends")
_TRADE = (
    "instrument",
    "side",
    "trade_date",
    "quantity",
    "price",
    "fees",
    "fee_currency",
    "paid_currency",
    "paid_total",
    "fx_rate",
    "note",
)
_DIVIDEND = (
    "instrument",
    "ex_date",
    "pay_date",
    "currency",
    "per_share",
    "shares_held",
    "gross_total",
    "tax_withheld",
    "received_currency",
    "received_total",
    "source",
    "status",
    "unit_check",
    "created_at",
    "updated_at",
)
_SPLIT = ("instrument", "ex_date", "ratio_from", "ratio_to", "source", "status")
_WATCHLIST = ("name", "sort_order", "items")
_ITEM = ("instrument", "note")
_ALERT = (
    "instrument",
    "kind",
    "direction",
    "threshold",
    "original_threshold",
    "target_typed_at",
    "follow_pct",
    "portfolio",
    "after_fire",
    "rearm_margin_pct",
    "cooldown_minutes",
    "note",
    "status",
    "armed",
    "last_fired_at",
)
_PLACE = ("kind", "name", "enabled")
_PLACE_WITH_SECRETS = ("address",)

# Every key the export writes, and every ``settings`` row it never does: the words of
# stocker's own, which a refusal can repeat. No other key of a file is one.
_OWN_WORDS: frozenset[str] = frozenset(
    {
        *_TOP,
        *_TOP_WITH_SECRETS,
        *export.SETTINGS_KEYS,
        "provider_switches",
        *export.LEFT_OUT,
        *_ALERT_DEFAULTS,
        *_INSTRUMENT,
        *_SYMBOL,
        *_PORTFOLIO,
        *_TRADE,
        *_DIVIDEND,
        *_SPLIT,
        *_WATCHLIST,
        *_ITEM,
        *_ALERT,
        *_PLACE,
        *_PLACE_WITH_SECRETS,
        *_CHAIN_PARTS,
    }
)


def _each[T](value: object, where: str, read: Callable[[object, str], T]) -> tuple[T, ...]:
    return tuple(read(one, _nth(where, index)) for index, one in enumerate(_list(value, where)))


def _alert_defaults(value: object, where: str) -> AlertDefaults:
    given = _dict(value, where, _ALERT_DEFAULTS)
    after_fire: AfterFire = _one_of(given["after_fire"], _at(where, "after_fire"), AfterFire)
    margin = _amount(given["rearm_margin_pct"], _at(where, "rearm_margin_pct"))
    cooldown = _int(given["cooldown_minutes"], _at(where, "cooldown_minutes"))
    try:
        # The rule, and the sentences, that the Settings page and every alert go by.
        check_firing_again(margin, cooldown)
    except AlertError as refused:
        raise ImportRefused(refused.message, _at(where, refused.field)) from None
    return AlertDefaults(after_fire, margin, cooldown)


def _chains_of(
    value: object, where: str, mic: str | None, kind: InstrumentKind | None
) -> Iterator[PlannedChain]:
    """Each chain of one part of the stored chains: a source's ids for each capability."""
    for capability, ids in _mapping(value, where).items():
        if capability not in get_args(Capability):
            raise ImportRefused(_("A name here is not something a source can be asked for."), where)
        here = _at(where, capability)
        providers = tuple(
            _name(one, _nth(here, index)) for index, one in enumerate(_list(ids, here))
        )
        yield PlannedChain(
            capability=cast(Capability, capability),
            providers=providers,
            mic=mic,
            kind=kind,
            where=here,
        )


def _chains(value: object, where: str) -> tuple[PlannedChain, ...] | None:
    """The stored order of the sources, each chain of it for ``save_chain``. None when
    none was saved."""
    if value is None:
        return None
    stored = _dict(value, where, (), _CHAIN_PARTS)
    found: list[PlannedChain] = []
    if "default" in stored:
        found += _chains_of(stored["default"], _at(where, "default"), None, None)
    part = _at(where, "per_exchange")
    for mic, chains in _mapping(stored.get("per_exchange", {}), part).items():
        found += _chains_of(chains, _at(part, mic) if _MIC.fullmatch(mic) else part, mic, None)
    part = _at(where, "per_kind")
    for kind, chains in _mapping(stored.get("per_kind", {}), part).items():
        if kind not in get_args(InstrumentKind):
            raise ImportRefused(_("A name here is not a kind of instrument."), part)
        found += _chains_of(chains, _at(part, kind), None, cast(InstrumentKind, kind))
    return tuple(found)


def _settings(value: object, where: str) -> PlannedSettings:
    given = _dict(value, where, (*export.SETTINGS_KEYS, "provider_switches"))

    def at(key: str) -> tuple[object, str]:
        return given[key], _at(where, key)

    zone, zone_at = at(user_settings.TIME_ZONE_KEY)
    if not user_settings.is_time_zone(_text(zone, zone_at)):
        raise ImportRefused(
            _("This is not a time zone this machine knows. One is written like Europe/London."),
            zone_at,
        )
    hidden_exchanges = _each(*at(user_settings.HIDDEN_EXCHANGES_KEY), _name)
    hidden_sections: tuple[DashboardSection, ...] = _each(
        *at(user_settings.HIDDEN_SECTIONS_KEY),
        lambda one, here: _one_of(one, here, DashboardSection),
    )
    switches, switches_at = at("provider_switches")
    theme: Theme = _one_of(*at(user_settings.THEME_KEY), Theme)
    return PlannedSettings(
        display_currency=_currency(*at(user_settings.DISPLAY_CURRENCY_KEY)),
        count_dividends_in_gains=_bool(*at(user_settings.COUNT_DIVIDENDS_KEY)),
        theme=theme,
        up_is_red=_bool(*at(user_settings.UP_IS_RED_KEY)),
        time_zone=cast(str, zone),
        hidden_exchanges=hidden_exchanges,
        hide_sold_line=_bool(*at(user_settings.HIDE_SOLD_LINE_KEY)),
        hidden_sections=hidden_sections,
        show_paid_gain=_bool(*at(user_settings.SHOW_PAID_GAIN_KEY)),
        alert_defaults=_alert_defaults(*at(user_settings.ALERT_DEFAULTS_KEY)),
        provider_chains=_chains(*at(CHAINS_KEY)),
        provider_switches=tuple(
            (provider, _bool(on, switches_at))
            for provider, on in _mapping(switches, switches_at).items()
        ),
    )


def _instrument(value: object, where: str) -> PlannedInstrument:
    given = _dict(value, where, _INSTRUMENT)
    symbols_at = _at(where, "symbols")
    symbols = []
    for provider, named in _mapping(given["symbols"], symbols_at).items():
        # The place is all the symbols of the stock: the id of a source is a name the
        # file chose, and is not repeated.
        one = _dict(named, symbols_at, _SYMBOL)
        symbols.append(
            PlannedSymbol(
                provider=provider,
                symbol=_name(one["symbol"], symbols_at),
                exchange_code=_text_or_none(one["exchange_code"], symbols_at),
            )
        )
    return PlannedInstrument(
        ref=_int(given["ref"], _at(where, "ref"), least=1),
        canonical_id=_text_or_none(given["canonical_id"], _at(where, "canonical_id")),
        kind=_one_of(given["kind"], _at(where, "kind"), InstrumentKind),
        mic=_text_or_none(given["mic"], _at(where, "mic")),
        ticker=_name(given["ticker"], _at(where, "ticker")),
        name=_text(given["name"], _at(where, "name")),
        quote_currency=_currency(given["quote_currency"], _at(where, "quote_currency")),
        quote_unit_scale=_int(given["quote_unit_scale"], _at(where, "quote_unit_scale"), least=1),
        base_asset=_text_or_none(given["base_asset"], _at(where, "base_asset")),
        symbols=tuple(symbols),
        where=where,
    )


def _trade(value: object, where: str) -> PlannedTrade:
    given = _dict(value, where, _TRADE)
    return PlannedTrade(
        instrument=_int(given["instrument"], _at(where, "instrument")),
        side=_one_of(given["side"], _at(where, "side"), Side),
        trade_date=_day(given["trade_date"], _at(where, "trade_date")),
        quantity=_amount(given["quantity"], _at(where, "quantity"), of_a_trade=True),
        price=_amount(given["price"], _at(where, "price"), of_a_trade=True),
        fees=_amount(given["fees"], _at(where, "fees"), of_a_trade=True),
        fee_currency=_currency(given["fee_currency"], _at(where, "fee_currency")),
        paid_currency=_currency(given["paid_currency"], _at(where, "paid_currency")),
        paid_total=_amount_or_none(given["paid_total"], _at(where, "paid_total"), of_a_trade=True),
        fx_rate=_amount_or_none(given["fx_rate"], _at(where, "fx_rate"), of_a_trade=True),
        note=_text(given["note"], _at(where, "note")),
        where=where,
    )


def _dividend(value: object, where: str) -> PlannedDividend:
    given = _dict(value, where, _DIVIDEND)
    return PlannedDividend(
        instrument=_int(given["instrument"], _at(where, "instrument")),
        ex_date=_day(given["ex_date"], _at(where, "ex_date")),
        pay_date=_day_or_none(given["pay_date"], _at(where, "pay_date")),
        currency=_currency(given["currency"], _at(where, "currency")),
        per_share=_amount(given["per_share"], _at(where, "per_share")),
        shares_held=_amount(given["shares_held"], _at(where, "shares_held")),
        gross_total=_amount(given["gross_total"], _at(where, "gross_total")),
        tax_withheld=_amount(given["tax_withheld"], _at(where, "tax_withheld")),
        received_currency=_currency(given["received_currency"], _at(where, "received_currency")),
        received_total=_amount(given["received_total"], _at(where, "received_total")),
        source=_one_of(given["source"], _at(where, "source"), DividendSource),
        status=_one_of(given["status"], _at(where, "status"), DividendStatus),
        unit_check=_one_of_or_none(given["unit_check"], _at(where, "unit_check"), UnitCheck),
        created_at=_moment(given["created_at"], _at(where, "created_at")),
        updated_at=_moment(given["updated_at"], _at(where, "updated_at")),
        where=where,
    )


def _in_write_order(trades: Sequence[PlannedTrade]) -> tuple[PlannedTrade, ...]:
    """By day, a day's sells last, then as the file lists them: the order a position is
    built in, so each is judged and stored in the place it will be counted in."""
    return tuple(sorted(trades, key=lambda trade: place(trade.trade_date, trade.side)))


def _portfolio(value: object, where: str) -> PlannedPortfolio:
    given = _dict(value, where, _PORTFOLIO)
    return PlannedPortfolio(
        name=_name(given["name"], _at(where, "name")),
        cost_method=_one_of(given["cost_method"], _at(where, "cost_method"), CostMethod),
        note=_text(given["note"], _at(where, "note")),
        sort_order=_int(given["sort_order"], _at(where, "sort_order")),
        # ``sorted`` keeps the order of the file among the trades it finds equal.
        trades=_in_write_order(_each(given["trades"], _at(where, "trades"), _trade)),
        dividends=_each(given["dividends"], _at(where, "dividends"), _dividend),
        where=where,
    )


def _split(value: object, where: str) -> PlannedSplit:
    given = _dict(value, where, _SPLIT)
    return PlannedSplit(
        instrument=_int(given["instrument"], _at(where, "instrument")),
        ex_date=_day(given["ex_date"], _at(where, "ex_date")),
        ratio_from=_int(given["ratio_from"], _at(where, "ratio_from"), least=1),
        ratio_to=_int(given["ratio_to"], _at(where, "ratio_to"), least=1),
        source=_name(given["source"], _at(where, "source")),
        status=_one_of(given["status"], _at(where, "status"), CorporateActionStatus),
        where=where,
    )


def _item(value: object, where: str) -> PlannedItem:
    given = _dict(value, where, _ITEM)
    return PlannedItem(
        instrument=_int(given["instrument"], _at(where, "instrument")),
        note=_text(given["note"], _at(where, "note")),
        where=where,
    )


def _watchlist(value: object, where: str) -> PlannedWatchlist:
    given = _dict(value, where, _WATCHLIST)
    return PlannedWatchlist(
        name=_name(given["name"], _at(where, "name")),
        sort_order=_int(given["sort_order"], _at(where, "sort_order")),
        items=_each(given["items"], _at(where, "items"), _item),
        where=where,
    )


def _same_name(name: str) -> str:
    """What two names have alike when they are one name to the services: the spaces
    around a name are not kept, and its capitals do not tell it from another."""
    return name.strip().casefold()


def _alert(value: object, where: str, portfolios: Mapping[str, int]) -> PlannedAlert:
    given = _dict(value, where, _ALERT)
    followed = _text_or_none(given["portfolio"], _at(where, "portfolio"))
    if followed is not None and _same_name(followed) not in portfolios:
        raise ImportRefused(_("No portfolio in this file has that name."), _at(where, "portfolio"))
    return PlannedAlert(
        instrument=_int(given["instrument"], _at(where, "instrument")),
        kind=_one_of(given["kind"], _at(where, "kind"), AlertKind),
        direction=_one_of(given["direction"], _at(where, "direction"), AlertDirection),
        threshold=_amount(given["threshold"], _at(where, "threshold")),
        original_threshold=_amount(given["original_threshold"], _at(where, "original_threshold")),
        target_typed_at=_moment(given["target_typed_at"], _at(where, "target_typed_at")),
        follow_pct=_amount_or_none(given["follow_pct"], _at(where, "follow_pct")),
        portfolio=None if followed is None else portfolios[_same_name(followed)],
        after_fire=_one_of(given["after_fire"], _at(where, "after_fire"), AfterFire),
        rearm_margin_pct=_amount(given["rearm_margin_pct"], _at(where, "rearm_margin_pct")),
        cooldown_minutes=_int(given["cooldown_minutes"], _at(where, "cooldown_minutes")),
        note=_text(given["note"], _at(where, "note")),
        status=_one_of(given["status"], _at(where, "status"), AlertStatus),
        armed=_bool(given["armed"], _at(where, "armed")),
        last_fired_at=_moment_or_none(given["last_fired_at"], _at(where, "last_fired_at")),
        where=where,
    )


def _place(value: object, where: str) -> PlannedPlace:
    given = _dict(value, where, _PLACE, _PLACE_WITH_SECRETS)
    address = given.get("address")
    return PlannedPlace(
        kind=_one_of(given["kind"], _at(where, "kind"), NotifierKind),
        name=_text(given["name"], _at(where, "name")),
        enabled=_bool(given["enabled"], _at(where, "enabled")),
        address=None if address is None else _name(address, _at(where, "address")),
        where=where,
    )


def _keys(value: object, where: str) -> tuple[PlannedKey, ...]:
    # The place is the whole of ``provider_keys``, never one key: no name in it is repeated.
    return tuple(
        PlannedKey(provider=provider, key=_name(key, where), where=where)
        for provider, key in _mapping(value, where).items()
    )


# --- what the parts have to do with each other -------------------------------------------


def _refuse_a_second[T](seen: set[T], one: T, where: str, message: Callable[[], str]) -> None:
    if one in seen:
        raise ImportRefused(message(), where)
    seen.add(one)


def _check_instruments(instruments: Sequence[PlannedInstrument]) -> None:
    refs: set[int] = set()
    canonical: set[str] = set()
    symbols: set[tuple[str, str]] = set()
    for one in instruments:
        _refuse_a_second(
            refs,
            one.ref,
            _at(one.where, "ref"),
            lambda: _("Two stocks in this file have this number."),
        )
        if one.canonical_id is not None:
            _refuse_a_second(
                canonical,
                one.canonical_id,
                _at(one.where, "canonical_id"),
                lambda: _("Two stocks in this file have this name. A stock is in a file once."),
            )
        for symbol in one.symbols:
            _refuse_a_second(
                symbols,
                (symbol.provider, symbol.symbol),
                _at(one.where, "symbols"),
                lambda: _(
                    "Two stocks in this file are known to one source by the same symbol. "
                    "A stock is in a file once."
                ),
            )


def _refuse_unless_in_file(ref: int, where: str, refs: Collection[int]) -> None:
    if ref not in refs:
        raise ImportRefused(_("No stock in this file has that number."), _at(where, "instrument"))


def refuse_if_oversold(
    portfolio: PlannedPortfolio, splits: Sequence[PlannedSplit], *, stored_too: bool = False
) -> None:
    """Refuse a sell for more than the portfolio holds when it is applied, by the
    trades of the file and ``splits``.

    ``splits`` are those of the file. With ``stored_too`` they are those that will be
    stored once the file is in: the file's and the ones the stocker it is brought into
    has already, for what writes a plan to judge the sells again with. The sentence
    then says so.

    A quantity that is not above zero is left to the service the trade is written
    through, which says what is wrong with it: no position can be built with one.
    """
    by_stock: dict[int, list[PlannedTrade]] = {}
    for trade in portfolio.trades:
        by_stock.setdefault(trade.instrument, []).append(trade)
    for ref, trades in by_stock.items():
        if not all(trade.quantity > 0 for trade in trades):
            continue
        # Every split of the stock that applies, whenever it begins, as ``add_trade``
        # judges: one a trade is dated before multiplies what was bought and what was
        # sold alike.
        applying = [
            Split(
                ex_date=split.ex_date,
                ratio_from=split.ratio_from,
                ratio_to=split.ratio_to,
                source=split.source,
            )
            for split in splits
            if split.instrument == ref and split.status != "ignored"
        ]
        # Numbered in the order they are written in, which is the order of their ids.
        numbered = [
            Trade(
                id=number,
                side=trade.side,
                trade_date=trade.trade_date,
                quantity=trade.quantity,
                price=trade.price,
                fee_currency=trade.fee_currency,
                paid_currency=trade.paid_currency,
                fees=trade.fees,
                paid_total=trade.paid_total,
                fx_rate=trade.fx_rate,
            )
            for number, trade in enumerate(trades)
        ]
        try:
            # Whether a sell is covered does not depend on the way cost is worked out.
            build_position(numbered, applying, portfolio.cost_method)
        except Oversold as oversold:
            raise ImportRefused(
                _(
                    "This sells more than the portfolio holds of the stock on that day, "
                    "by the trades of this file and the splits of the stock: those of "
                    "this file, and those this stocker has stored for it already."
                )
                if stored_too
                else _(
                    "This sells more than the portfolio holds of the stock on that day, "
                    "by the trades and the splits of this file."
                ),
                _at(trades[oversold.trade_id].where, "quantity"),
            ) from None
        except (ArithmeticError, ValueError):
            # Splits multiply a quantity, and enough of them make a count of shares
            # longer than any sum here is done with. Which trade it was is not known.
            raise ImportRefused(
                _(
                    "What this portfolio holds of a stock cannot be worked out: the "
                    "trades and the splits of this file make a number too long to count with."
                ),
                _at(portfolio.where, "trades"),
            ) from None


def _check_portfolios(
    portfolios: Sequence[PlannedPortfolio], splits: Sequence[PlannedSplit], refs: Collection[int]
) -> dict[str, int]:
    """Refuse what is wrong between the portfolios, their trades and the stocks. Each
    portfolio's place in the plan, by its name as the services compare names."""
    names: dict[str, int] = {}
    for index, portfolio in enumerate(portfolios):
        if _same_name(portfolio.name) in names:
            raise ImportRefused(
                _("Two portfolios in this file have this name, whatever their capitals."),
                _at(portfolio.where, "name"),
            )
        names[_same_name(portfolio.name)] = index
        for trade in portfolio.trades:
            _refuse_unless_in_file(trade.instrument, trade.where, refs)
        entered: set[tuple[int, date]] = set()
        for dividend in portfolio.dividends:
            _refuse_unless_in_file(dividend.instrument, dividend.where, refs)
            _refuse_a_second(
                entered,
                (dividend.instrument, dividend.ex_date),
                _at(dividend.where, "ex_date"),
                lambda: _(
                    "This portfolio has two dividends of this stock on this day. It can have one."
                ),
            )
        refuse_if_oversold(portfolio, splits)
    return names


def _check_splits(splits: Sequence[PlannedSplit], refs: Collection[int]) -> None:
    begun: set[tuple[int, date]] = set()
    for split in splits:
        _refuse_unless_in_file(split.instrument, split.where, refs)
        _refuse_a_second(
            begun,
            (split.instrument, split.ex_date),
            _at(split.where, "ex_date"),
            lambda: _("This stock has two splits on this day. It can have one."),
        )


def _check_watchlists(watchlists: Sequence[PlannedWatchlist], refs: Collection[int]) -> None:
    names: set[str] = set()
    for watchlist in watchlists:
        _refuse_a_second(
            names,
            _same_name(watchlist.name),
            _at(watchlist.where, "name"),
            lambda: _("Two watchlists in this file have this name, whatever their capitals."),
        )
        listed: set[int] = set()
        for item in watchlist.items:
            _refuse_unless_in_file(item.instrument, item.where, refs)
            _refuse_a_second(
                listed,
                item.instrument,
                _at(item.where, "instrument"),
                lambda: _("This stock is on this watchlist twice."),
            )


def _pins(value: object, where: str, refs: Collection[int]) -> tuple[int, ...]:
    pins = _each(value, where, _int)
    pinned: set[int] = set()
    for index, ref in enumerate(pins):
        if ref not in refs:
            raise ImportRefused(_("No stock in this file has that number."), _nth(where, index))
        _refuse_a_second(pinned, ref, _nth(where, index), lambda: _("This stock is pinned twice."))
    return pins


def read_plan(data: object) -> ImportPlan:
    """``data``, which is what ``parse_export`` made of a file, as a checked plan.

    Reads and writes nothing. Raises ``ImportRefused``, with the place, for anything
    the description of this module says is checked here.
    """
    if isinstance(data, _Unreadable) and data.why == "twice":
        # Braces at the top, with a key written twice in them.
        _refuse_unreadable(data, "")
    if not isinstance(data, dict) or "stocker_export" not in data:
        raise ImportRefused(
            _(
                "This file is not an export from stocker: an export says "
                '"stocker_export" at its top.'
            )
        )
    version = data["stocker_export"]
    _refuse_unreadable(version, "stocker_export")
    # ``True == 1`` to Python: only the number itself is the number.
    if type(version) is not int or version != export.EXPORT_VERSION:
        raise ImportRefused(
            _(
                "This export is of a kind this stocker cannot read: it reads kind "
                "{known} and no other."
            ).format(known=export.EXPORT_VERSION),
            "stocker_export",
        )
    given = _dict(data, "", _TOP, _TOP_WITH_SECRETS)

    instruments = _each(given["instruments"], "instruments", _instrument)
    _check_instruments(instruments)
    refs = {one.ref for one in instruments}
    splits = _each(given["splits"], "splits", _split)
    _check_splits(splits, refs)
    portfolios = _each(given["portfolios"], "portfolios", _portfolio)
    names = _check_portfolios(portfolios, splits, refs)
    watchlists = _each(given["watchlists"], "watchlists", _watchlist)
    _check_watchlists(watchlists, refs)
    alerts = _each(given["alerts"], "alerts", lambda one, here: _alert(one, here, names))
    for alert in alerts:
        _refuse_unless_in_file(alert.instrument, alert.where, refs)

    return ImportPlan(
        exported_at=_moment(given["exported_at"], "exported_at"),
        revision=_text_or_none(given["revision"], "revision"),
        settings=_settings(given["settings"], "settings"),
        instruments=instruments,
        splits=splits,
        portfolios=portfolios,
        watchlists=watchlists,
        pins=_pins(given["pins"], "pins", refs),
        alerts=alerts,
        places=_each(given["notifiers"], "notifiers", _place),
        keys=_keys(given["provider_keys"], "provider_keys") if "provider_keys" in given else None,
    )


def plan_from_file(raw: bytes) -> ImportPlan:
    """The bytes of a file as a checked plan: ``parse_export``, then ``read_plan``."""
    return read_plan(parse_export(raw))


# --- a file comes only into a stocker with nothing in it ---------------------------------


def _in_the_way(session: Session) -> str | None:
    """The sentence for the first thing found that a person made here, or None.

    A trade is in a portfolio, so the portfolio is what is named for it.
    """
    portfolio = session.scalars(
        select(Portfolio)
        .where(Portfolio.user_id == LOCAL_USER_ID)
        .order_by(Portfolio.sort_order, Portfolio.name)
        .limit(1)
    ).first()
    if portfolio is not None:
        return _(
            "This stocker already has a portfolio, {name}. A file comes only into a "
            "stocker with nothing in it: delete {name} on Holdings first."
        ).format(name=portfolio.name)
    if session.scalars(select(Transaction.id).limit(1)).first() is not None:
        return _(
            "This stocker already has a trade. A file comes only into a stocker with "
            "nothing in it: delete its portfolio on Holdings first."
        )
    watchlist = session.scalars(
        select(Watchlist)
        .where(Watchlist.user_id == LOCAL_USER_ID)
        .order_by(Watchlist.sort_order, Watchlist.name)
        .limit(1)
    ).first()
    if watchlist is not None:
        return _(
            "This stocker already has a watchlist, {name}. A file comes only into a "
            "stocker with nothing in it: delete {name} on Watchlists first."
        ).format(name=watchlist.name)
    pinned = session.scalars(
        select(Instrument)
        .join(DashboardPin, DashboardPin.instrument_id == Instrument.id)
        .order_by(DashboardPin.sort_order, DashboardPin.instrument_id)
        .limit(1)
    ).first()
    if pinned is not None:
        return _(
            "This stocker already has a pinned stock, {ticker}. A file comes only into "
            "a stocker with nothing in it: unpin {ticker} on the Dashboard first."
        ).format(ticker=pinned.ticker)
    watched = session.scalars(
        select(Instrument)
        .join(Alert, Alert.instrument_id == Instrument.id)
        .order_by(Alert.id)
        .limit(1)
    ).first()
    if watched is not None:
        return _(
            "This stocker already has an alert, on {ticker}. A file comes only into a "
            "stocker with nothing in it: delete the alert on Alerts first."
        ).format(ticker=watched.ticker)
    return None


def stocker_is_empty(session: Session) -> bool:
    """Whether a file can be brought in: no portfolio, watchlist, pin, alert or trade.

    Not ``user_settings.setup_wanted``, which is about the first steps: a stocker
    whose steps were gone through, with a setting, a key or a place saved, is still
    empty to a file as long as none of these five is in it.
    """
    return _in_the_way(session) is None


def refuse_unless_empty(session: Session) -> None:
    """Raise the ``ImportRefused`` that names the first thing in the way (ruling 138)."""
    sentence = _in_the_way(session)
    if sentence is not None:
        raise ImportRefused(sentence)
