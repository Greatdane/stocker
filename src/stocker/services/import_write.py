"""Bringing a JSON export in: a checked plan, written whole or not at all.

``import_plan`` reads a file into a plan and writes nothing. This writes a plan into
a stocker that has nothing in it: no portfolio, trade, watchlist, pinned stock or
alert. Everything is written in the caller's one transaction, and whatever refuses
any part of it refuses all of it: an ``ImportRefused`` that says where in the file,
with everything written until then rolled back.

Each thing is written through the service that owns it, so that every rule of a
typed trade, dividend, name or alert holds for one from a file: trades through
``trades.add_trades``, a portfolio's at once, dividends through
``dividends.add_manual``, alerts through ``services.alerts`` alone. What has no
service that takes a session is written here as rows: the stocks, as the file
describes them, their splits, and the places alerts are sent to, each after the
checks its own page makes.

Alerts come in paused, every one, whatever the file says of it. None is armed here:
one that had fired and waits for the price to move back still waits. Nothing is
sent, and no source is asked for anything.

What is here already and is not one of those five things is kept, and the file is
fitted to it:

- a stock that is stored, as a search stores one, is the stock the file means when
  it is quoted in the same currency and unit;
- a split that is stored and that the file has too is one split, and one the file
  lacks stays, and the sells of the file are judged again with it;
- a place that is saved here makes the places of the file come in switched off;
- a key that is saved here, or given in the environment, is kept, and the file's
  for that source is left out.

Settings are not: the file's take the place of what was set here.
"""

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import get_args

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from stocker.config import Settings
from stocker.db.models import (
    CorporateAction,
    DividendEntry,
    Instrument,
    InstrumentSymbol,
    Notifier,
    Setting,
)
from stocker.db.session import LOCAL_USER_ID, ensure_local_user
from stocker.domain.actions import MAX_SPLIT_TERM
from stocker.domain.exact import MAX_PLACES, places
from stocker.domain.exchanges import ExchangeTable
from stocker.domain.minor_units import MINOR_UNITS
from stocker.domain.types import InstrumentKind
from stocker.i18n import _, format_number, ngettext
from stocker.providers.notify.apprise_notifier import valid_apprise_address
from stocker.providers.notify.webhook_notifier import valid_webhook_address
from stocker.providers.registry import Registry, UnknownProvider
from stocker.secrets import seal
from stocker.services import alerts, dividends, pins, provider_config, user_settings, watchlists
from stocker.services.alert_dispatch import (
    IN_APP_CHANNEL,
    MAX_PLACE_ADDRESS_LENGTH,
    MAX_PLACE_NAME_LENGTH,
)
from stocker.services.alerts import AlertError, NewAlert
from stocker.services.corporate_actions import (
    SAME_SPLIT_DAYS,
    applying_splits,
    day_zone,
    exchange_day,
)
from stocker.services.dividends import DividendError
from stocker.services.import_plan import (
    ImportPlan,
    ImportRefused,
    PlannedAlert,
    PlannedDividend,
    PlannedInstrument,
    PlannedPlace,
    PlannedPortfolio,
    PlannedSettings,
    PlannedSplit,
    PlannedTrade,
    PlannedWatchlist,
    refuse_if_oversold,
    refuse_unless_empty,
)
from stocker.services.instruments import find_instrument, instrument_for_symbol
from stocker.services.pins import PinError
from stocker.services.portfolios import PortfolioError, create_portfolio
from stocker.services.splits import SPLITTABLE, rescale_alerts
from stocker.services.trades import (
    HOLDABLE,
    MAX_WHOLE_DIGITS,
    NewTrade,
    add_trades,
    check_trades,
)
from stocker.services.user_settings import DashboardSection
from stocker.services.watchlists import WatchlistError

logger = logging.getLogger(__name__)

# The longest a key of a source is taken, as the Data sources section has it.
MAX_KEY_LENGTH = 512
# What a stock of a file may be described with at most. Far more than any stock is,
# and few enough that a file made by hand cannot fill the database with one name.
MAX_TICKER_LENGTH = 64
MAX_STOCK_NAME_LENGTH = 200
MAX_SYMBOLS = 32
MAX_SOURCE_ID_LENGTH = 64

_MIC = re.compile(r"[A-Z0-9]{4}")
_SEPARATOR = ":"


@dataclass(frozen=True, kw_only=True)
class Imported:
    """What was brought in, counted, for the sentences that say so."""

    portfolios: int
    trades: int
    dividends: int
    # Those written. One this stocker had already is not counted.
    splits: int
    watchlists: int
    pins: int
    # Every one of them paused.
    alerts: int
    # The places written, and how many of those came in switched off because this
    # stocker had a place saved already.
    places: int
    places_switched_off: int
    # The places of the file that have no address in it, and so could not be brought in.
    places_left_out: int
    keys: int
    # The keys of the file for a source that has a key here already, saved or given
    # where stocker is started. The one here is kept.
    keys_left_out: int
    # The sources the file switches or has a key for that this stocker does not have,
    # or that take no key. What the file says of them was left out.
    sources_left_out: int
    # Every stock the file points at, as it is stored here now.
    instrument_ids: frozenset[int]


def import_data(
    session: Session,
    settings: Settings,
    plan: ImportPlan,
    *,
    registry: Registry,
    exchanges: ExchangeTable,
    now: datetime,
    locale: str,
) -> Imported:
    """Write ``plan`` into this stocker, which has to have nothing in it.

    The caller holds the write lock and commits. Raises ``ImportRefused`` for a
    stocker that has something in it, and for whatever of the plan cannot be stored,
    with its place in the file. Whenever it raises, everything the session has
    written is rolled back first, so that a caller that went on to commit would
    commit nothing: a file comes in whole or not at all.

    ``now`` is when everything is stored, and decides what is the future; ``locale``
    is the one a refusal's numbers are written for. No source is asked for anything.
    What follows a cost is worked out by the caller afterwards
    (``after_trade.all_alerts_follow``).
    """
    try:
        refuse_unless_empty(session)
        return _Writer(session, settings, plan, registry, exchanges, now, locale).write()
    except ImportRefused:
        session.rollback()
        raise
    except ArithmeticError:
        # Splits multiply a count of shares and divide a target, and enough of them
        # make a number longer than any sum here is done with.
        session.rollback()
        raise ImportRefused(
            _(
                "The splits of this file make a number too long to count with. Nothing "
                "was brought in."
            ),
            "splits",
        ) from None
    except SQLAlchemyError as error:
        session.rollback()
        # Only the class: the text of a database error names a statement.
        logger.warning("A file could not be brought in (%s)", type(error).__name__)
        raise ImportRefused(
            _("This file could not be stored as it is. Nothing was brought in.")
        ) from None
    except BaseException:
        session.rollback()
        raise


def _too_long(value: Decimal) -> bool:
    """Whether ``value`` is longer than any number that is typed is stored."""
    return value.adjusted() >= MAX_WHOLE_DIGITS or places(value) > MAX_PLACES


def _at(where: str, key: str) -> str:
    return f"{where}.{key}" if where else key


def _same_ratio(a_from: int, a_to: int, b_from: int, b_to: int) -> bool:
    """Two for one and four for two are one ratio."""
    return a_from * b_to == a_to * b_from


class _Writer:
    """One file on its way in. Everything is checked that can be before the first row
    is written; the services then check what only they can."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        plan: ImportPlan,
        registry: Registry,
        exchanges: ExchangeTable,
        now: datetime,
        locale: str,
    ) -> None:
        self._session = session
        self._settings = settings
        self._plan = plan
        self._registry = registry
        self._exchanges = exchanges
        self._now = now
        self._locale = locale
        self._known_sources = {spec.id: spec for spec in registry.all()}
        # By the number a stock has in the file: the stored row it is, once known.
        self._stored: dict[int, Instrument] = {}
        self._sources_left_out: set[str] = set()

    def write(self) -> Imported:
        plan = self._plan
        by_ref = {one.ref: one for one in plan.instruments}
        found = self._find_stored(plan.instruments)
        kinds: dict[int, InstrumentKind] = {
            ref: found[ref].kind if ref in found else by_ref[ref].kind for ref in by_ref
        }
        self._check_new_stocks([one for one in plan.instruments if one.ref not in found])
        self._check_what_is_held(kinds)
        to_write = self._splits_to_write(found, kinds)
        self._check_alert_numbers()
        places_to_write = self._checked_places()
        keys_to_write, keys_left_out = self._checked_keys()

        self._write_settings(plan.settings)
        self._write_stocks(found)
        for split in to_write:
            self._write_split(split)
        portfolio_ids = [self._write_portfolio(one) for one in plan.portfolios]
        for planned, portfolio_id in zip(plan.portfolios, portfolio_ids, strict=True):
            self._write_trades(planned.trades, portfolio_id)
        for planned, portfolio_id in zip(plan.portfolios, portfolio_ids, strict=True):
            for dividend in planned.dividends:
                self._write_dividend(dividend, portfolio_id)
        for watchlist in plan.watchlists:
            self._write_watchlist(watchlist)
        self._write_pins(plan.pins)
        for alert in plan.alerts:
            self._write_alert(alert, portfolio_ids)
        self._work_splits_into_targets()
        switched_off = self._write_places(places_to_write)
        for provider, key in keys_to_write:
            provider_config.set_api_key(self._session, self._settings, provider, key, self._now)
        self._session.flush()

        return Imported(
            portfolios=len(plan.portfolios),
            trades=sum(len(one.trades) for one in plan.portfolios),
            dividends=sum(len(one.dividends) for one in plan.portfolios),
            splits=len(to_write),
            watchlists=len(plan.watchlists),
            pins=len(plan.pins),
            alerts=len(plan.alerts),
            places=len(places_to_write),
            places_switched_off=switched_off,
            places_left_out=len(plan.places) - len(places_to_write),
            keys=len(keys_to_write),
            keys_left_out=keys_left_out,
            sources_left_out=len(self._sources_left_out),
            instrument_ids=frozenset(row.id for row in self._stored.values()),
        )

    # --- the stocks -------------------------------------------------------------------------

    def _find_stored(self, planned: Sequence[PlannedInstrument]) -> dict[int, Instrument]:
        """The stocks of the file that this stocker has stored already, by their number
        in the file (ruling 137a).

        A stock is the stored one of the same canonical id, or the one a source knows
        by the same symbol, when it is quoted in the same currency and unit.
        """
        found: dict[int, Instrument] = {}
        taken: set[int] = set()
        for one in planned:
            holders: dict[int, Instrument] = {}
            if one.canonical_id is not None:
                holder = find_instrument(self._session, one.canonical_id)
                if holder is not None:
                    holders[holder.id] = holder
            for symbol in one.symbols:
                holder = instrument_for_symbol(self._session, symbol.provider, symbol.symbol)
                if holder is not None:
                    holders[holder.id] = holder
            if not holders:
                continue
            if len(holders) > 1:
                raise ImportRefused(
                    _(
                        "This stocker has stored two stocks that this one could be: one "
                        "of this name, and another that a source knows by one of these "
                        "symbols. A file comes in only when it is clear which is meant."
                    ),
                    one.where,
                )
            (stored,) = holders.values()
            if stored.quote_currency != one.quote_currency:
                raise ImportRefused(
                    _(
                        "This stocker has stored this stock already, quoted in another "
                        "currency. Prices and targets in one currency mean nothing in another."
                    ),
                    _at(one.where, "quote_currency"),
                )
            if stored.quote_unit_scale != one.quote_unit_scale:
                raise ImportRefused(
                    _(
                        "This stocker has stored this stock already, quoted in another "
                        "unit of its currency."
                    ),
                    _at(one.where, "quote_unit_scale"),
                )
            if stored.id in taken:
                raise ImportRefused(
                    _("Two stocks in this file are one stock that this stocker has stored."),
                    one.where,
                )
            taken.add(stored.id)
            found[one.ref] = stored
        return found

    def _check_new_stocks(self, new: Sequence[PlannedInstrument]) -> None:
        """Refuse a stock that could not have been stored by stocker as it is described.

        The stocks are written as rows, through no service, so what a service would
        have kept to is checked here: only a file changed by hand fails any of it.
        """
        for one in new:
            if one.mic is not None and not _MIC.fullmatch(one.mic):
                raise ImportRefused(
                    _("An exchange is named by four capitals or digits, like XLON."),
                    _at(one.where, "mic"),
                )
            if len(one.ticker) > MAX_TICKER_LENGTH or one.ticker != one.ticker.strip():
                raise ImportRefused(
                    _("A ticker has {most} characters at most, and no space around it.").format(
                        most=MAX_TICKER_LENGTH
                    ),
                    _at(one.where, "ticker"),
                )
            if len(one.name) > MAX_STOCK_NAME_LENGTH:
                raise ImportRefused(
                    _("The name of a stock has {most} characters at most.").format(
                        most=MAX_STOCK_NAME_LENGTH
                    ),
                    _at(one.where, "name"),
                )
            if one.base_asset is not None and len(one.base_asset) > MAX_TICKER_LENGTH:
                raise ImportRefused(
                    _("This has {most} characters at most.").format(most=MAX_TICKER_LENGTH),
                    _at(one.where, "base_asset"),
                )
            if one.canonical_id is not None and not self._names(one.canonical_id, one):
                raise ImportRefused(
                    _(
                        "The one name of a stock is where it trades, a colon and its "
                        "ticker, like XLON:VOD. This is not the name of the stock described here."
                    ),
                    _at(one.where, "canonical_id"),
                )
            units = {1} | {
                scale for major, scale in MINOR_UNITS.values() if major == one.quote_currency
            }
            if one.quote_unit_scale not in units:
                raise ImportRefused(
                    _(
                        "This is how many of the unit a source quotes in make one of the "
                        "currency: 1, or 100 for a share quoted in pence. This currency "
                        "has no unit of that size."
                    ),
                    _at(one.where, "quote_unit_scale"),
                )
            symbols_at = _at(one.where, "symbols")
            if len(one.symbols) > MAX_SYMBOLS:
                raise ImportRefused(
                    _("A stock is known to {most} sources at most.").format(most=MAX_SYMBOLS),
                    symbols_at,
                )
            for symbol in one.symbols:
                if (
                    len(symbol.provider) > MAX_SOURCE_ID_LENGTH
                    or len(symbol.symbol) > MAX_TICKER_LENGTH
                    or len(symbol.exchange_code or "") > MAX_TICKER_LENGTH
                ):
                    raise ImportRefused(
                        _(
                            "A symbol, and the name of its source, has {most} characters at most."
                        ).format(most=MAX_TICKER_LENGTH),
                        symbols_at,
                    )

    @staticmethod
    def _names(canonical_id: str, one: PlannedInstrument) -> bool:
        """Whether ``canonical_id`` is the one name of the stock ``one`` describes."""
        venue, separator, ticker = canonical_id.partition(_SEPARATOR)
        if not separator or not venue or venue != venue.strip().upper() or ticker != one.ticker:
            return False
        return one.mic is None or venue == one.mic

    def _check_what_is_held(self, kinds: Mapping[int, InstrumentKind]) -> None:
        """Refuse a trade or a dividend of what can be watched and not held.

        The services refuse it too, in a sentence with the ticker in it: no sentence of
        a refusal here repeats what the file says.
        """
        for portfolio in self._plan.portfolios:
            held: tuple[PlannedTrade | PlannedDividend, ...] = (
                *portfolio.trades,
                *portfolio.dividends,
            )
            for part in held:
                if kinds[part.instrument] not in HOLDABLE:
                    raise ImportRefused(
                        _("An index or a currency pair can be watched, not held."),
                        _at(part.where, "instrument"),
                    )

    def _write_stocks(self, found: Mapping[int, Instrument]) -> None:
        for one in self._plan.instruments:
            stored = found.get(one.ref)
            if stored is None:
                stored = Instrument(
                    kind=one.kind,
                    mic=one.mic,
                    ticker=one.ticker,
                    name=one.name,
                    quote_currency=one.quote_currency,
                    quote_unit_scale=one.quote_unit_scale,
                    base_asset=one.base_asset,
                    canonical_id=one.canonical_id,
                    created_at=self._now,
                )
                self._session.add(stored)
                self._session.flush()
                known_to: set[str] = set()
            else:
                known_to = set(
                    self._session.scalars(
                        select(InstrumentSymbol.provider).where(
                            InstrumentSymbol.instrument_id == stored.id
                        )
                    )
                )
            for symbol in one.symbols:
                # A stored stock keeps the symbol it has for a source. One it has none
                # for is no other stock's: that one would have been the stock meant.
                if symbol.provider in known_to:
                    continue
                self._session.add(
                    InstrumentSymbol(
                        instrument_id=stored.id,
                        provider=symbol.provider,
                        symbol=symbol.symbol,
                        exchange_code=symbol.exchange_code,
                    )
                )
            self._stored[one.ref] = stored
        self._session.flush()

    # --- the splits -------------------------------------------------------------------------

    def _splits_to_write(
        self, found: Mapping[int, Instrument], kinds: Mapping[int, InstrumentKind]
    ) -> list[PlannedSplit]:
        """The splits of the file that this stocker does not have yet (ruling 180).

        One it has, on the same day and of the same ratio, is the same split when both
        apply or both are ignored, and the stored one stays as it is. With one ignored
        and the other applied the file is refused (ruling 182). One on the same day of
        another ratio refuses the
        file, and so does one of the same ratio within a few days of a stored one when
        both apply: two sources can give one split two days, and stored twice it would
        be applied twice. A stored split the file lacks stays, and every sell of the
        file is then judged again, with the splits that will be stored.
        """
        for split in self._plan.splits:
            if kinds[split.instrument] not in SPLITTABLE:
                raise ImportRefused(
                    _("Only a share or a fund splits."), _at(split.where, "instrument")
                )
            for key in ("ratio_from", "ratio_to"):
                if getattr(split, key) > MAX_SPLIT_TERM:
                    raise ImportRefused(
                        _("Each side of a split is a whole number up to {largest}.").format(
                            largest=MAX_SPLIT_TERM
                        ),
                        _at(split.where, key),
                    )
            if len(split.source) > MAX_SOURCE_ID_LENGTH:
                raise ImportRefused(
                    _("This has {most} characters at most.").format(most=MAX_SOURCE_ID_LENGTH),
                    _at(split.where, "source"),
                )
        stored: dict[int, list[CorporateAction]] = {
            ref: list(
                self._session.scalars(
                    select(CorporateAction).where(
                        CorporateAction.instrument_id == instrument.id,
                        CorporateAction.type == "split",
                    )
                )
            )
            for ref, instrument in found.items()
        }
        if not any(stored.values()):
            return list(self._plan.splits)

        to_write: list[PlannedSplit] = []
        for split in self._plan.splits:
            if not self._is_stored(split, stored.get(split.instrument, [])):
                to_write.append(split)
        merged = [
            *to_write,
            *(
                PlannedSplit(
                    instrument=ref,
                    ex_date=row.ex_date,
                    ratio_from=row.ratio_from or 1,
                    ratio_to=row.ratio_to or 1,
                    source=row.source,
                    status=row.status,
                    where="",
                )
                for ref, rows in stored.items()
                for row in rows
            ),
        ]
        for portfolio in self._plan.portfolios:
            refuse_if_oversold(portfolio, merged, stored_too=True)
        return to_write

    @staticmethod
    def _is_stored(split: PlannedSplit, stored: Iterable[CorporateAction]) -> bool:
        """Whether this stocker has ``split`` already. Refuses one it has otherwise."""
        same_day: CorporateAction | None = None
        for row in stored:
            ratio_from, ratio_to = row.ratio_from or 1, row.ratio_to or 1
            alike = _same_ratio(ratio_from, ratio_to, split.ratio_from, split.ratio_to)
            if row.ex_date == split.ex_date:
                if not alike:
                    raise ImportRefused(
                        _(
                            "This stocker has stored a split of this stock on this day "
                            "already, of another ratio. A file comes in only when the "
                            "two agree: correct the split on the stock's page first, or "
                            "bring the file into a stocker that has not stored this stock."
                        ),
                        split.where,
                    )
                # One split only when both apply or neither does (ruling 182). The
                # statuses "applied" and "manual" both apply; "ignored" does not. With
                # one ignored and the other not, either way of settling it would change
                # what is held without a word.
                if (row.status == "ignored") != (split.status == "ignored"):
                    raise ImportRefused(
                        _(
                            "This stocker has stored this split of this stock already, "
                            "and one of the two is ignored while the other is applied: "
                            "what is held would not be what the file says. Set the split "
                            "the same way here first, by ignoring or restoring it on the "
                            "stock's page, and bring the file in again. Or bring it into "
                            "a stocker that has stored nothing yet."
                        ),
                        split.where,
                    )
                same_day = row
            elif (
                alike
                and row.status != "ignored"
                and split.status != "ignored"
                and abs((row.ex_date - split.ex_date).days) <= SAME_SPLIT_DAYS
            ):
                raise ImportRefused(
                    _(
                        "This stocker has stored a split of this stock of the same ratio "
                        "within {days} days of this one, which is as likely as not the "
                        "same split. Both would be applied. Ignore the stored one on the "
                        "stock's page first, or correct its day to this one."
                    ).format(days=SAME_SPLIT_DAYS),
                    split.where,
                )
        return same_day is not None

    def _write_split(self, split: PlannedSplit) -> None:
        self._session.add(
            CorporateAction(
                instrument_id=self._plan_id(split.instrument),
                type="split",
                ex_date=split.ex_date,
                ratio_from=split.ratio_from,
                ratio_to=split.ratio_to,
                source=split.source,
                status=split.status,
                detected_at=self._now,
                # Announced by no sync: it is no news to the person whose file this is.
                announced_at=self._now,
            )
        )
        self._session.flush()

    def _plan_id(self, ref: int) -> int:
        return self._stored[ref].id

    # --- settings ---------------------------------------------------------------------------

    def _write_settings(self, planned: PlannedSettings) -> None:
        """The file's settings in the place of this stocker's, each through its setter."""
        session = self._session
        for mic in planned.hidden_exchanges:
            if not _MIC.fullmatch(mic.upper()):
                raise ImportRefused(
                    _("An exchange is named by four capitals or digits, like XLON."),
                    "settings.hidden_exchanges",
                )
        if _too_long(planned.alert_defaults.rearm_margin_pct):
            raise ImportRefused(
                _("A percent can have 18 decimal places at most."),
                "settings.alert_defaults.rearm_margin_pct",
            )
        user_settings.set_display_currency(session, planned.display_currency)
        user_settings.set_count_dividends_in_gains(session, planned.count_dividends_in_gains)
        user_settings.set_theme(session, planned.theme)
        user_settings.set_up_is_red(session, planned.up_is_red)
        user_settings.set_time_zone(session, planned.time_zone)
        user_settings.set_hidden_exchanges(session, planned.hidden_exchanges)
        user_settings.set_hide_sold_line(session, planned.hide_sold_line)
        for section in get_args(DashboardSection):
            # A section hidden here and shown in the file is shown again.
            shown = section not in planned.hidden_sections
            user_settings.set_section_shown(session, section, shown)
        user_settings.set_show_paid_gain(session, planned.show_paid_gain)
        user_settings.set_alert_defaults(session, planned.alert_defaults)
        self._write_chains(planned)
        for provider, enabled in planned.provider_switches:
            if provider not in self._known_sources:
                self._sources_left_out.add(provider)
                continue
            provider_config.set_enabled(session, self._registry, provider, enabled, self._now)

    def _write_chains(self, planned: PlannedSettings) -> None:
        """The orders sources are asked in: those of the file, and no other."""
        session = self._session
        row = session.get(Setting, (LOCAL_USER_ID, provider_config.CHAINS_KEY))
        saved = row.value if row is not None and isinstance(row.value, dict) else {}
        default = saved.get("default")
        for capability in list(default) if isinstance(default, dict) else []:
            provider_config.clear_chain(session, capability)
        for part, named in (("per_exchange", "mic"), ("per_kind", "kind")):
            entries = saved.get(part)
            for name, chains in entries.items() if isinstance(entries, dict) else ():
                for capability in list(chains) if isinstance(chains, dict) else []:
                    provider_config.clear_chain(session, capability, **{named: name})
        for chain in planned.provider_chains or ():
            try:
                provider_config.save_chain(
                    session,
                    self._registry,
                    chain.capability,
                    chain.providers,
                    mic=chain.mic,
                    kind=chain.kind,
                )
            except (ValueError, UnknownProvider):
                # Its own sentence: the one raised repeats a name from the file.
                raise ImportRefused(
                    _(
                        "This order of sources cannot be saved here: it is empty, names "
                        "a source twice, or names one this stocker does not have or "
                        "that cannot be asked for this."
                    ),
                    chain.where,
                ) from None

    # --- portfolios, trades and dividends ---------------------------------------------------

    def _write_portfolio(self, planned: PlannedPortfolio) -> int:
        try:
            portfolio = create_portfolio(
                self._session, planned.name, planned.cost_method, planned.note, now=self._now
            )
        except PortfolioError as refused:
            raise ImportRefused(refused.message, _at(planned.where, "name")) from None
        # Its place among the others, as it was: the service gives every new one the same.
        portfolio.sort_order = planned.sort_order
        self._session.flush()
        return portfolio.id

    def _write_trades(self, planned: Sequence[PlannedTrade], portfolio_id: int) -> None:
        """All the trades of a portfolio at once, under every rule of a typed one.

        The plan has them in the order they are judged and stored in. At once, since
        one at a time each is judged against all those before it, and a long history
        would hold the write lock for minutes (ruling 181).
        """
        news = [
            NewTrade(
                portfolio_id=portfolio_id,
                instrument_id=self._plan_id(trade.instrument),
                side=trade.side,
                trade_date=trade.trade_date,
                quantity=trade.quantity,
                price=trade.price,
                fees=trade.fees,
                fee_currency=trade.fee_currency,
                paid_currency=trade.paid_currency,
                paid_total=trade.paid_total,
                fx_rate=trade.fx_rate,
                note=trade.note,
            )
            for trade in planned
        ]
        # Judged first, to say where in the file the first one refused is.
        refusals = check_trades(self._session, news, now=self._now, locale=self._locale)
        for trade, refused in zip(planned, refusals, strict=True):
            if refused is not None:
                raise ImportRefused(refused.message, _in_file(trade.where, refused.field))
        add_trades(self._session, news, now=self._now, locale=self._locale)

    def _write_dividend(self, dividend: PlannedDividend, portfolio_id: int) -> None:
        """Through ``add_manual``, with its checks, then what the entry was (ruling 137b)."""
        try:
            entry = dividends.add_manual(
                self._session,
                portfolio_id=portfolio_id,
                instrument_id=self._plan_id(dividend.instrument),
                ex_date=dividend.ex_date,
                currency=dividend.currency,
                per_share=dividend.per_share,
                shares_held=dividend.shares_held,
                received_total=dividend.received_total,
                received_currency=dividend.received_currency,
                tax_withheld=dividend.tax_withheld,
                pay_date=dividend.pay_date,
                now=self._now,
            )
        except DividendError as refused:
            raise ImportRefused(refused.message, _in_file(dividend.where, refused.field)) from None
        # What it came to is worked out, here as where the file was written: never
        # taken from the file, where it may be any number.
        if entry.gross_total != dividend.gross_total:
            raise ImportRefused(
                _(
                    "What a dividend came to is its amount a share times the shares "
                    "held, and this is another number."
                ),
                _at(dividend.where, "gross_total"),
            )
        # The same number, in the digits the file has it in. Said to be changed: equal
        # numbers written with other digits are no change to the session.
        entry.gross_total = dividend.gross_total
        flag_modified(entry, "gross_total")
        _restore_entry(entry, dividend)
        self._session.flush()

    # --- watchlists and pins ----------------------------------------------------------------

    def _write_watchlist(self, planned: PlannedWatchlist) -> None:
        try:
            watchlist = watchlists.create_watchlist(self._session, planned.name, now=self._now)
        except WatchlistError as refused:
            raise ImportRefused(refused.message, _at(planned.where, "name")) from None
        watchlist.sort_order = planned.sort_order
        for item in planned.items:
            watchlists.add_item(
                self._session,
                watchlist.id,
                self._plan_id(item.instrument),
                item.note,
                now=self._now,
            )
        self._session.flush()

    def _write_pins(self, pinned: Sequence[int]) -> None:
        for index, ref in enumerate(pinned):
            try:
                pins.add_pin(self._session, self._plan_id(ref))
            except PinError as refused:
                raise ImportRefused(refused.message, f"pins[{index}]") from None

    # --- alerts -----------------------------------------------------------------------------

    def _check_alert_numbers(self) -> None:
        """Refuse a number of an alert that is longer than one that is typed is stored.

        The alerts service bounds the places of a target and not its length, and a
        split is worked into a target with a sum that a longer one would break.
        """
        for alert in self._plan.alerts:
            for key in ("threshold", "original_threshold", "follow_pct", "rearm_margin_pct"):
                value: Decimal | None = getattr(alert, key)
                if value is not None and _too_long(value):
                    raise ImportRefused(
                        _(
                            "A number of an alert can have {whole} digits before the "
                            "decimal point and {places} after it at most."
                        ).format(whole=MAX_WHOLE_DIGITS, places=MAX_PLACES),
                        _at(alert.where, key),
                    )

    def _write_alert(self, planned: PlannedAlert, portfolio_ids: Sequence[int]) -> None:
        """Made, given what the file says of its target and its firing, and paused:
        each through the alerts service, which is the one writer of alerts."""
        new = NewAlert(
            instrument_id=self._plan_id(planned.instrument),
            kind=planned.kind,
            direction=planned.direction,
            threshold=planned.threshold,
            follow_pct=planned.follow_pct,
            portfolio_id=None if planned.portfolio is None else portfolio_ids[planned.portfolio],
            after_fire=planned.after_fire,
            rearm_margin_pct=planned.rearm_margin_pct,
            cooldown_minutes=planned.cooldown_minutes,
            note=planned.note,
        )
        try:
            alert = alerts.create_alert(self._session, new, self._now)
            alerts.restore_target(
                self._session,
                alert.id,
                original_threshold=planned.original_threshold,
                target_typed_at=planned.target_typed_at,
            )
        except AlertError as refused:
            raise ImportRefused(refused.message, _in_file(planned.where, refused.field)) from None
        alerts.restore_firing(
            self._session, alert.id, armed=planned.armed, last_fired_at=planned.last_fired_at
        )
        # Every one, whatever it was: a new alert is active, and this pauses it.
        alerts.set_status(self._session, alert.id, "pause")

    def _work_splits_into_targets(self) -> None:
        """Work each typed price out again from what was typed and the splits stored
        now, as a sync of the splits does: the target the file has, when the splits are
        the file's, and how far it is worked out (``split_adjusted_through``)."""
        watched = {self._plan_id(alert.instrument) for alert in self._plan.alerts}
        for instrument in self._stored.values():
            if instrument.id not in watched or instrument.kind not in SPLITTABLE:
                continue
            today = exchange_day(self._now, instrument.mic, self._exchanges)
            rescale_alerts(
                self._session,
                instrument.id,
                applying_splits(self._session, instrument.id, today),
                day_zone(instrument.kind, instrument.mic, self._exchanges),
                today,
            )
        self._session.flush()

    # --- places and keys --------------------------------------------------------------------

    def _checked_places(self) -> list[PlannedPlace]:
        """The places of the file that have an address, each checked as the page that
        saves one checks it (ruling 137c). One without an address is no error: it is
        left out, and counted. No refusal here repeats an address or a name."""
        usable: list[PlannedPlace] = []
        for place in self._plan.places:
            if place.address is None:
                continue
            name = place.name.strip()
            if not name or name == IN_APP_CHANNEL or len(name) > MAX_PLACE_NAME_LENGTH:
                raise ImportRefused(
                    _("A saved place needs a name of {most} characters or fewer.").format(
                        most=MAX_PLACE_NAME_LENGTH
                    ),
                    _at(place.where, "name"),
                )
            valid = (
                len(place.address) <= MAX_PLACE_ADDRESS_LENGTH
                and place.address == place.address.strip()
                and (
                    valid_webhook_address(place.address)
                    if place.kind == "webhook"
                    else valid_apprise_address(place.address)
                )
            )
            if not valid:
                raise ImportRefused(
                    _("This is not an address stocker can send an alert to."),
                    _at(place.where, "address"),
                )
            usable.append(place)
        return usable

    def _write_places(self, places_to_write: Sequence[PlannedPlace]) -> int:
        """Store the places, sealed, and answer how many came in switched off.

        With a place saved here already they all do (ruling 178): two places named
        alike, both on, would send every alert twice.
        """
        if not places_to_write:
            return 0
        session = self._session
        one_here = session.scalars(select(Notifier.id).limit(1)).first() is not None
        ensure_local_user(session)
        switched_off = 0
        for place in places_to_write:
            assert place.address is not None
            enabled = place.enabled and not one_here
            switched_off += one_here
            session.add(
                Notifier(
                    user_id=LOCAL_USER_ID,
                    kind=place.kind,
                    name=place.name.strip(),
                    address_sealed=seal(place.address, self._settings),
                    enabled=enabled,
                )
            )
        session.flush()
        return switched_off

    def _checked_keys(self) -> tuple[list[tuple[str, str]], int]:
        """The keys of the file to save, and how many are left out for one kept here.

        A key that is saved here, or given where stocker is started, is the one that
        stays (ruling 179): saving the file's would put it before either. A key for a
        source this stocker does not have, or that takes none, is left out too. No
        refusal here repeats a key.
        """
        to_write: list[tuple[str, str]] = []
        kept_here = 0
        for planned in self._plan.keys or ():
            key = planned.key.strip()
            if not key or len(key) > MAX_KEY_LENGTH or not key.isprintable():
                raise ImportRefused(
                    _(
                        "A key is one line of letters, digits and signs, of {most} "
                        "characters at most."
                    ).format(most=MAX_KEY_LENGTH),
                    planned.where,
                )
            spec = self._known_sources.get(planned.provider)
            if spec is None or not spec.requires_api_key:
                self._sources_left_out.add(planned.provider)
                continue
            origin = provider_config.key_origin(self._session, self._settings, planned.provider)
            if origin in ("saved", "environment"):
                kept_here += 1
                continue
            to_write.append((planned.provider, key))
        return to_write, kept_here


def _in_file(where: str, field: str) -> str:
    """The place in the file of what a service calls ``field``."""
    named = {
        "instrument_id": "instrument",
        "portfolio_id": "portfolio",
        "follow": "follow_pct",
        "id": "",
    }.get(field, field)
    return _at(where, named) if named else where


def _restore_entry(entry: DividendEntry, dividend: PlannedDividend) -> None:
    """What ``add_manual`` cannot know of an entry it did not see made: where it came
    from, what was said of it, and when (ruling 137b). Through ``add_manual`` alone a
    confirmed one from a source would read as typed by hand, and an ignored estimate
    would come back confirmed when it is restored."""
    entry.source = dividend.source
    entry.status = dividend.status
    entry.unit_check = dividend.unit_check
    entry.created_at = dividend.created_at
    entry.updated_at = dividend.updated_at


# --- what is said of it -----------------------------------------------------------------


def _counted(count: int, pattern: str, locale: str) -> str:
    return pattern.format(count=format_number(Decimal(count), locale, 0))


def said_of(imported: Imported, locale: str) -> list[str]:
    """What a person is told once a file is in: how many of each came in, that the
    alerts are paused, and what was left out or switched off and why. A sentence for
    each thing there is one of, and none for none."""
    said = [_("The file was brought in. Your settings are now the ones in it.")]
    counts = (
        (
            imported.portfolios,
            ngettext(
                "{count} portfolio came in.", "{count} portfolios came in.", imported.portfolios
            ),
        ),
        (
            imported.trades,
            ngettext("{count} trade came in.", "{count} trades came in.", imported.trades),
        ),
        (
            imported.dividends,
            ngettext("{count} dividend came in.", "{count} dividends came in.", imported.dividends),
        ),
        (
            imported.splits,
            ngettext("{count} split came in.", "{count} splits came in.", imported.splits),
        ),
        (
            imported.watchlists,
            ngettext(
                "{count} watchlist came in.", "{count} watchlists came in.", imported.watchlists
            ),
        ),
        (
            imported.pins,
            ngettext(
                "{count} pinned stock came in.", "{count} pinned stocks came in.", imported.pins
            ),
        ),
        (
            imported.alerts,
            ngettext("{count} alert came in.", "{count} alerts came in.", imported.alerts),
        ),
    )
    said += [_counted(count, pattern, locale) for count, pattern in counts if count]
    if imported.alerts:
        said.append(_("Your alerts came in paused. Switch on the ones you still want."))
    sent_to = (
        (
            imported.places,
            ngettext(
                "{count} saved place for notifications came in.",
                "{count} saved places for notifications came in.",
                imported.places,
            ),
        ),
        (
            imported.keys,
            ngettext(
                "{count} key of a data source came in.",
                "{count} keys of data sources came in.",
                imported.keys,
            ),
        ),
    )
    said += [_counted(count, pattern, locale) for count, pattern in sent_to if count]
    notes = (
        (
            imported.places_switched_off,
            ngettext(
                "{count} saved place came in switched off, because this stocker had a "
                "saved place already: with both on, an alert could be sent twice. "
                "Switch on the ones you want under Notifications.",
                "{count} saved places came in switched off, because this stocker had a "
                "saved place already: with all of them on, an alert could be sent "
                "twice. Switch on the ones you want under Notifications.",
                imported.places_switched_off,
            ),
        ),
        (
            imported.places_left_out,
            ngettext(
                "{count} saved place in the file has no address there, and was not "
                "brought in. An export holds addresses only when it is made with them.",
                "{count} saved places in the file have no address there, and were not "
                "brought in. An export holds addresses only when it is made with them.",
                imported.places_left_out,
            ),
        ),
        (
            imported.keys_left_out,
            ngettext(
                "{count} key in the file was left out: this stocker has a key for that "
                "data source already, and keeps it.",
                "{count} keys in the file were left out: this stocker has keys for "
                "those data sources already, and keeps them.",
                imported.keys_left_out,
            ),
        ),
        (
            imported.sources_left_out,
            ngettext(
                "The file names {count} data source that this stocker does not have, or "
                "that takes no key. What it says of that one was left out.",
                "The file names {count} data sources that this stocker does not have, "
                "or that take no key. What it says of those was left out.",
                imported.sources_left_out,
            ),
        ),
    )
    said += [_counted(count, pattern, locale) for count, pattern in notes if count]
    return said


def refusal_said(refused: ImportRefused) -> list[str]:
    """What a person is told of a file that was not brought in: that nothing came in,
    why, and where in the file when it is about a place in it. No value of the file is
    in any of it."""
    said = [_("Nothing was brought in."), refused.message]
    if refused.where:
        said.append(
            _(
                "Where in the file: {where}. A number in square brackets counts from 0: "
                "[0] is the first of a list."
            ).format(where=refused.where)
        )
    return said
