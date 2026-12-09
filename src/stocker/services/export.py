"""Taking your data out: everything a person made as one JSON file, and the trades as CSV.

The JSON file is what a person made and set, and nothing a source supplied: no price,
no history, no rate, no quote, no market value, no estimate of a dividend, no health
of a source and no notification that was sent. Of the stocks only those something of
the person's points at: a trade, a dividend, a watchlist, a pin or an alert.

Every money, price, quantity and rate in it is a string of plain digits, so that no
digit is lost on the way out or back in; a day is ``YYYY-MM-DD`` and a moment is ISO
8601 in UTC. A stock is named by a number, ``ref``, that means something in that file
alone.

Secrets: the hash a password is kept as, the sign-ins and the access tokens are never
in it, asked or not. The addresses of the saved places and the saved keys of the
sources are in it only when asked for, and then as they were typed, not sealed: the
file is read by a stocker that may have another ``STOCKER_SECRET_KEY``. A key given in
the environment is deployment, is not in the database, and is never in it.

``import_plan`` reads the JSON file back: a key added to it here is added there.

Each function takes a session and reads on the calling thread. Nothing here writes.
"""

import csv
import io
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from stocker.config import Settings
from stocker.db.models import (
    Alert,
    CorporateAction,
    DashboardPin,
    DividendEntry,
    Instrument,
    InstrumentSymbol,
    Notifier,
    Portfolio,
    ProviderSetting,
    Setting,
    Transaction,
    WatchlistItem,
)
from stocker.db.session import LOCAL_USER_ID
from stocker.secrets import SecretError, unseal
from stocker.services import user_settings
from stocker.services.access import HASH_KEY
from stocker.services.portfolios import list_portfolios
from stocker.services.provider_config import CHAINS_KEY
from stocker.services.watchlists import list_watchlists

EXPORT_VERSION = 1

CSV_COLUMNS = (
    "portfolio",
    "symbol",
    "date",
    "side",
    "quantity",
    "price",
    "fees",
    "fee_currency",
    "paid_currency",
    "paid_total",
    "fx_rate",
    "note",
)

# What the CSV is written in when it is made into a file: UTF-8 that begins with a
# byte-order mark. Without the mark a spreadsheet reads the file in the encoding of
# its own country, and an accent in a note comes out as two wrong letters.
CSV_ENCODING = "utf-8-sig"

# What a spreadsheet takes a cell that begins with it to be: a formula, or with ' a
# cell whose first character is not shown.
_RUN_BY_A_SPREADSHEET = ("=", "+", "-", "@", "'", "\t", "\r")


def _alert_defaults(session: Session) -> dict[str, str | int]:
    defaults = user_settings.alert_defaults(session)
    return {
        "after_fire": defaults.after_fire,
        "rearm_margin_pct": _digits(defaults.rearm_margin_pct),
        "cooldown_minutes": defaults.cooldown_minutes,
    }


def _chains(session: Session) -> dict[str, Any] | None:
    """The order sources are asked in, as it is stored, or None when none is saved.

    A part of what is stored that holds nothing is not written: an order that was
    saved and then forgotten leaves an empty part behind, which says what no part
    says. With no part left, none is saved. So a file is the same file after it was
    brought in and written again.
    """
    row = session.get(Setting, (LOCAL_USER_ID, CHAINS_KEY))
    if row is None or not isinstance(row.value, dict):
        return None
    written: dict[str, Any] = {}
    for part, chains in row.value.items():
        if part != "default" and isinstance(chains, dict):
            # By exchange, or by kind: one of them with no order left is not written.
            chains = {name: saved for name, saved in chains.items() if saved != {}}
        if chains != {}:
            written[part] = chains
    return written or None


# Every ``settings`` row that is exported, by its key, and how it is read. Each is read
# as the pages read it, so a setting never set is written as its default and a stored
# value of the wrong shape is too. The table is never read whole: a key that is not
# here is not in a file.
_SETTINGS: dict[str, Callable[[Session], Any]] = {
    user_settings.DISPLAY_CURRENCY_KEY: user_settings.display_currency,
    user_settings.COUNT_DIVIDENDS_KEY: user_settings.count_dividends_in_gains,
    user_settings.THEME_KEY: user_settings.theme,
    user_settings.UP_IS_RED_KEY: user_settings.up_is_red,
    user_settings.TIME_ZONE_KEY: user_settings.time_zone,
    user_settings.HIDDEN_EXCHANGES_KEY: lambda session: sorted(
        user_settings.hidden_exchanges(session)
    ),
    user_settings.HIDE_SOLD_LINE_KEY: user_settings.hide_sold_line,
    user_settings.HIDDEN_SECTIONS_KEY: lambda session: sorted(
        user_settings.hidden_sections(session)
    ),
    user_settings.SHOW_PAID_GAIN_KEY: user_settings.show_paid_gain,
    user_settings.ALERT_DEFAULTS_KEY: _alert_defaults,
    CHAINS_KEY: _chains,
}
SETTINGS_KEYS: tuple[str, ...] = tuple(_SETTINGS)
# Every ``settings`` row that is never exported: the hash a password is kept as, which
# is a secret; and what stocker stores by itself, that the first steps were gone
# through and when the daily job ran (``scheduler.jobs`` names those two).
LEFT_OUT: frozenset[str] = frozenset(
    {
        HASH_KEY,
        user_settings.SETUP_DONE_KEY,
        "daily_sync_started_at",
        "daily_sync_completed_at",
    }
)


@dataclass(frozen=True)
class Unreadable:
    """How many saved secrets cannot be unsealed, and so are in no export."""

    places: int
    keys: int


def export_name(now: datetime) -> str:
    """What a downloaded export is called: its day and time in UTC."""
    return f"stocker-export-{now.astimezone(UTC):%Y-%m-%d-%H%M}.json"


def trades_name(now: datetime) -> str:
    """What a downloaded CSV of trades is called: its day and time in UTC."""
    return f"stocker-trades-{now.astimezone(UTC):%Y-%m-%d-%H%M}.csv"


def as_text_cell(value: str) -> str:
    """A person's text as a CSV cell that no spreadsheet runs.

    A cell that begins with ``= + - @``, a tab or a carriage return is taken for a
    formula, so a ``'`` is put before it, which a spreadsheet reads as "this is text".
    One that begins with ``'`` gets one too, so that the reader, which takes one off,
    gives back exactly what was written.
    """
    return "'" + value if value.startswith(_RUN_BY_A_SPREADSHEET) else value


def _digits(value: Decimal) -> str:
    """A number in plain digits with a point, every digit it has and no exponent."""
    return format(value, "f")


def _digits_or_none(value: Decimal | None) -> str | None:
    return None if value is None else _digits(value)


def _day(value: date | None) -> str | None:
    return None if value is None else value.isoformat()


def _moment(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _unsealed(sealed: str, settings: Settings) -> str | None:
    """What was sealed, or None when it cannot be read with this secret key."""
    try:
        return unseal(sealed, settings)
    except SecretError:
        return None


def _places(session: Session) -> list[Notifier]:
    return list(
        session.scalars(
            select(Notifier).where(Notifier.user_id == LOCAL_USER_ID).order_by(Notifier.id)
        )
    )


def _keyed(session: Session) -> list[ProviderSetting]:
    """The sources that have a key saved in the database. One from the environment is
    in no row, and so in no export."""
    return list(
        session.scalars(
            select(ProviderSetting)
            .where(ProviderSetting.api_key_sealed.is_not(None))
            .order_by(ProviderSetting.provider)
        )
    )


def unreadable(session: Session, settings: Settings) -> Unreadable:
    """How many saved places and saved keys an export with secrets would leave out,
    because they were sealed with another ``STOCKER_SECRET_KEY`` than this one."""
    places = sum(_unsealed(place.address_sealed, settings) is None for place in _places(session))
    keys = sum(_unsealed(row.api_key_sealed or "", settings) is None for row in _keyed(session))
    return Unreadable(places=places, keys=keys)


def _revision(session: Session) -> str | None:
    """The revision of the schema the data was read from, as ``alembic_version`` has it."""
    found: str | None = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
    return found


def _settings(session: Session) -> dict[str, Any]:
    written = {key: read(session) for key, read in _SETTINGS.items()}
    # A source switched on or off by the person; one left as it comes is not here.
    written["provider_switches"] = {
        row.provider: row.enabled
        for row in session.scalars(
            select(ProviderSetting)
            .where(ProviderSetting.enabled.is_not(None))
            .order_by(ProviderSetting.provider)
        )
    }
    return written


def _trade(row: Transaction, refs: dict[int, int]) -> dict[str, Any]:
    return {
        "instrument": refs[row.instrument_id],
        "side": row.side,
        "trade_date": _day(row.trade_date),
        "quantity": _digits(row.quantity),
        "price": _digits(row.price),
        "fees": _digits(row.fees),
        "fee_currency": row.fee_currency,
        "paid_currency": row.paid_currency,
        "paid_total": _digits_or_none(row.paid_total),
        "fx_rate": _digits_or_none(row.fx_rate),
        "note": row.note,
    }


def _dividend(row: DividendEntry, refs: dict[int, int]) -> dict[str, Any]:
    return {
        "instrument": refs[row.instrument_id],
        "ex_date": _day(row.ex_date),
        "pay_date": _day(row.pay_date),
        "currency": row.currency,
        "per_share": _digits(row.per_share),
        "shares_held": _digits(row.shares_held),
        "gross_total": _digits(row.gross_total),
        "tax_withheld": _digits(row.tax_withheld),
        "received_currency": row.received_currency,
        "received_total": _digits(row.received_total),
        "source": row.source,
        "status": row.status,
        "unit_check": row.unit_check,
        "created_at": _moment(row.created_at),
        "updated_at": _moment(row.updated_at),
    }


def _alert(row: Alert, refs: dict[int, int], names: dict[int, str]) -> dict[str, Any]:
    return {
        "instrument": refs[row.instrument_id],
        "kind": row.kind,
        "direction": row.direction,
        # The target of today: after every split worked into it.
        "threshold": _digits(row.threshold),
        # What was typed, and when: with these a stocker the file is brought into can
        # take a split out of the target again, as this one can.
        "original_threshold": _digits(row.original_threshold),
        "target_typed_at": _moment(row.target_typed_at),
        "follow_pct": _digits_or_none(row.follow_pct),
        "portfolio": None if row.portfolio_id is None else names[row.portfolio_id],
        "after_fire": row.after_fire,
        "rearm_margin_pct": _digits(row.rearm_margin_pct),
        "cooldown_minutes": row.cooldown_minutes,
        "note": row.note,
        "status": row.status,
        "armed": row.armed,
        "last_fired_at": _moment(row.last_fired_at),
    }


def _instrument(row: Instrument, ref: int, symbols: Iterable[InstrumentSymbol]) -> dict[str, Any]:
    return {
        "ref": ref,
        "canonical_id": row.canonical_id,
        "kind": row.kind,
        "mic": row.mic,
        "ticker": row.ticker,
        "name": row.name,
        "quote_currency": row.quote_currency,
        "quote_unit_scale": row.quote_unit_scale,
        "base_asset": row.base_asset,
        "symbols": {
            one.provider: {"symbol": one.symbol, "exchange_code": one.exchange_code}
            for one in symbols
        },
    }


def _is_untouched_estimate(row: DividendEntry) -> bool:
    """Worked out from what a source reported, and nobody has said anything of it: the
    next refresh works it out afresh, and it is the source's figure, not the person's."""
    return row.source == "auto" and row.status == "estimated"


def export_data(
    session: Session, settings: Settings, *, with_secrets: bool, now: datetime
) -> dict[str, Any]:
    """Everything a person made and set, as what ``json.dumps`` writes as it stands.

    With ``with_secrets`` the address of each saved place and the saved key of each
    source are in it, as they were typed. One that cannot be unsealed is left out, its
    place still listed without an address; ``unreadable`` counts them. Without, no
    place has an ``address`` and there is no ``provider_keys`` at all.

    Reads only. A number that is not a string here is a count, a place in an order, a
    ratio of a split or how many of a quoted unit make a major one: never an amount.
    """
    portfolios = list_portfolios(session)
    names = {row.id: row.name for row in portfolios}
    # Within a day the buys come before the sells, then the order they were stored in:
    # the order a file is brought in by, so that the file written after is this one.
    # It is ``lots.place`` and then the id, as ``lots.in_order`` has it, said again in
    # SQL: a change to either is a change to both, and a test holds them together.
    trades = list(
        session.scalars(
            select(Transaction)
            .where(Transaction.user_id == LOCAL_USER_ID)
            .order_by(Transaction.trade_date, Transaction.side == "sell", Transaction.id)
        )
    )
    dividends = [
        row
        for row in session.scalars(
            select(DividendEntry).order_by(DividendEntry.ex_date, DividendEntry.id)
        )
        if row.portfolio_id in names and not _is_untouched_estimate(row)
    ]
    watchlists = list_watchlists(session)
    items = {
        watchlist.id: list(
            session.scalars(
                select(WatchlistItem)
                .where(WatchlistItem.watchlist_id == watchlist.id)
                .order_by(
                    WatchlistItem.sort_order, WatchlistItem.added_at, WatchlistItem.instrument_id
                )
            )
        )
        for watchlist in watchlists
    }
    pinned = list(
        session.scalars(
            select(DashboardPin.instrument_id)
            .where(DashboardPin.user_id == LOCAL_USER_ID)
            .order_by(DashboardPin.sort_order, DashboardPin.instrument_id)
        )
    )
    alerts = list(
        session.scalars(select(Alert).where(Alert.user_id == LOCAL_USER_ID).order_by(Alert.id))
    )

    # Only the stocks that something of the person's points at, numbered in the order
    # they were stored in.
    pointed_at = {
        *(row.instrument_id for row in trades),
        *(row.instrument_id for row in dividends),
        *(item.instrument_id for on_it in items.values() for item in on_it),
        *pinned,
        *(row.instrument_id for row in alerts),
    }
    instruments = list(
        session.scalars(
            select(Instrument).where(Instrument.id.in_(pointed_at)).order_by(Instrument.id)
        )
    )
    refs = {row.id: number for number, row in enumerate(instruments, start=1)}
    symbols: dict[int, list[InstrumentSymbol]] = {row.id: [] for row in instruments}
    for symbol in session.scalars(
        select(InstrumentSymbol)
        .where(InstrumentSymbol.instrument_id.in_(pointed_at))
        .order_by(InstrumentSymbol.instrument_id, InstrumentSymbol.provider)
    ):
        symbols[symbol.instrument_id].append(symbol)
    splits = list(
        session.scalars(
            select(CorporateAction)
            .where(CorporateAction.type == "split", CorporateAction.instrument_id.in_(pointed_at))
            .order_by(CorporateAction.instrument_id, CorporateAction.ex_date, CorporateAction.id)
        )
    )

    places: list[dict[str, Any]] = []
    for place in _places(session):
        written: dict[str, Any] = {"kind": place.kind, "name": place.name, "enabled": place.enabled}
        address = _unsealed(place.address_sealed, settings) if with_secrets else None
        if address is not None:
            written["address"] = address
        places.append(written)

    data: dict[str, Any] = {
        "stocker_export": EXPORT_VERSION,
        "exported_at": _moment(now),
        "revision": _revision(session),
        "settings": _settings(session),
        "instruments": [_instrument(row, refs[row.id], symbols[row.id]) for row in instruments],
        "portfolios": [
            {
                "name": row.name,
                "cost_method": row.cost_method,
                "note": row.note,
                "sort_order": row.sort_order,
                "trades": [_trade(one, refs) for one in trades if one.portfolio_id == row.id],
                "dividends": [
                    _dividend(one, refs) for one in dividends if one.portfolio_id == row.id
                ],
            }
            for row in portfolios
        ],
        "splits": [
            {
                "instrument": refs[row.instrument_id],
                "ex_date": _day(row.ex_date),
                "ratio_from": row.ratio_from,
                "ratio_to": row.ratio_to,
                "source": row.source,
                "status": row.status,
            }
            for row in splits
        ],
        "watchlists": [
            {
                "name": row.name,
                "sort_order": row.sort_order,
                "items": [
                    {"instrument": refs[item.instrument_id], "note": item.note}
                    for item in items[row.id]
                ],
            }
            for row in watchlists
        ],
        "pins": [refs[instrument_id] for instrument_id in pinned],
        "alerts": [_alert(row, refs, names) for row in alerts],
        "notifiers": places,
    }
    if with_secrets:
        keys: dict[str, str] = {}
        for row in _keyed(session):
            key = _unsealed(row.api_key_sealed or "", settings)
            if key:
                keys[row.provider] = key
        data["provider_keys"] = keys
    return data


def _symbol(instrument: Instrument) -> str:
    """The one name a stock has: its canonical id, or what that would be from its columns."""
    if instrument.canonical_id:
        return instrument.canonical_id
    if instrument.mic:
        return f"{instrument.mic}:{instrument.ticker}"
    return instrument.ticker


def trades_csv(session: Session, portfolio_id: int | None = None) -> str:
    """The stored trades as CSV, of one portfolio or of all: a header, then a row for
    each trade, by day and then in the order they were stored.

    A number is plain digits with a point, as it is stored; the price is in the major
    unit, pounds for a share quoted in pence. A cell that holds a person's text or a
    stock's name goes through ``as_text_cell``. Rows end with CR LF, as RFC 4180 has it.
    """
    query = (
        select(Transaction, Portfolio.name, Instrument)
        .join(Portfolio, Portfolio.id == Transaction.portfolio_id)
        .join(Instrument, Instrument.id == Transaction.instrument_id)
        .where(Transaction.user_id == LOCAL_USER_ID)
        .order_by(Transaction.trade_date, Transaction.id)
    )
    if portfolio_id is not None:
        query = query.where(Transaction.portfolio_id == portfolio_id)
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for trade, portfolio_name, instrument in session.execute(query):
        writer.writerow(
            (
                as_text_cell(portfolio_name),
                as_text_cell(_symbol(instrument)),
                trade.trade_date.isoformat(),
                trade.side,
                _digits(trade.quantity),
                _digits(trade.price),
                _digits(trade.fees),
                trade.fee_currency,
                trade.paid_currency,
                "" if trade.paid_total is None else _digits(trade.paid_total),
                "" if trade.fx_rate is None else _digits(trade.fx_rate),
                as_text_cell(trade.note),
            )
        )
    return out.getvalue()


def trades_file(session: Session, portfolio_id: int | None = None) -> bytes:
    """``trades_csv`` as the bytes of a file: UTF-8, beginning with a byte-order mark."""
    return trades_csv(session, portfolio_id).encode(CSV_ENCODING)
