"""The tables behind instruments, alerts, notifications, the data layer, portfolios and pins.

Timestamps have no default on purpose: the caller passes the moment (from the
``Clock``), so tests decide what "now" is.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, get_args

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import Mapped, mapped_column

from stocker.db.base import Base, DecimalText, UtcDateTime
from stocker.domain.dividend_maths import UnitCheck
from stocker.domain.lots import CostMethod, Side
from stocker.domain.types import ExtendedSession, InstrumentKind, Interval, MarketState

# price: a price that is typed. pct_day: a move within a day, from the previous close.
# pct_cost: a price that follows the cost of what is held.
AlertKind = Literal["price", "pct_day", "pct_cost"]
# moves: either way, and the direction of a "pct_day" alert and of no other.
AlertDirection = Literal["rises_to", "falls_to", "moves"]
AfterFire = Literal["spend", "keep"]
AlertStatus = Literal["active", "paused", "fired"]
NotifierKind = Literal["apprise", "webhook"]
CorporateActionType = Literal["split", "dividend"]
# applied: worked into holdings and stored bars. ignored: the user said it does not
# apply. manual: the user entered or corrected it.
CorporateActionStatus = Literal["applied", "ignored", "manual"]
# live: moves through the day. daily: one rate for a calendar day.
FxRateKind = Literal["live", "daily"]
# auto: worked out from a dividend a provider reported. manual: the user entered it.
DividendSource = Literal["auto", "manual"]
# estimated: worked out, not yet confirmed by the user. confirmed: the user says it
# was received as stored. ignored: the user says it was not received.
DividendStatus = Literal["estimated", "confirmed", "ignored"]


def _one_of(column: str, vocabulary: Any) -> CheckConstraint:
    """A CHECK that keeps ``column`` within the values of a ``Literal`` type."""
    values = ", ".join(f"'{value}'" for value in get_args(vocabulary))
    return CheckConstraint(f"{column} IN ({values})", name=column)


def _typed_when_created(context: DefaultExecutionContext) -> datetime | None:
    """The moment an alert's target was typed, for one stored without it: when it was made.

    Nothing for an alert stored without that either, which the table then refuses.
    """
    values: dict[str, Any] = context.get_current_parameters()  # type: ignore[no-untyped-call]
    created_at: datetime | None = values.get("created_at")
    return created_at


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String)


class Instrument(Base):
    __tablename__ = "instruments"
    __table_args__ = (
        _one_of("kind", InstrumentKind),
        CheckConstraint("quote_unit_scale >= 1", name="quote_unit_scale"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[InstrumentKind] = mapped_column(String)
    mic: Mapped[str | None] = mapped_column(String)
    ticker: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    # ISO code of the major unit (GBP, never GBX). Prices are stored in this unit.
    quote_currency: Mapped[str] = mapped_column(String)
    # How many of the provider's quoted units make one major unit: 100 for pence,
    # 1000 for Kuwaiti fils, else 1.
    quote_unit_scale: Mapped[int] = mapped_column(Integer)
    # Crypto and fx only.
    base_asset: Mapped[str | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # VENUE:TICKER, the one name an instrument has whichever provider prices it.
    # NULL = not resolved yet. Declared last, where revision 0002 added the column.
    canonical_id: Mapped[str | None] = mapped_column(String, unique=True)


class InstrumentSymbol(Base):
    """The name one data provider uses for an instrument."""

    __tablename__ = "instrument_symbols"
    __table_args__ = (UniqueConstraint("provider", "symbol"),)

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    provider: Mapped[str] = mapped_column(String, primary_key=True)
    symbol: Mapped[str] = mapped_column(String)
    # The provider's code for the exchange, as it returned it. NULL = it gave none,
    # or the row was stored before the code was kept.
    exchange_code: Mapped[str | None] = mapped_column(String)


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        _one_of("kind", AlertKind),
        _one_of("direction", AlertDirection),
        _one_of("after_fire", AfterFire),
        _one_of("status", AlertStatus),
        CheckConstraint("cooldown_minutes >= 0", name="cooldown_minutes"),
        # What each kind has and has not. A percentage is a decimal string, which SQLite
        # would compare letter by letter ("0.0" comes after "0"): CAST compares the number.
        CheckConstraint(
            "(kind = 'pct_day') = (direction = 'moves')"
            " AND (kind = 'pct_cost') = (follow_pct IS NOT NULL)"
            " AND (portfolio_id IS NULL OR kind = 'pct_cost')"
            " AND (follow_pct IS NULL OR CAST(follow_pct AS REAL) > 0)",
            name="shape",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # An instrument that still has alerts cannot be deleted.
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    kind: Mapped[AlertKind] = mapped_column(String, default="price", server_default="price")
    direction: Mapped[AlertDirection] = mapped_column(String)
    threshold: Mapped[Decimal] = mapped_column(DecimalText)
    original_threshold: Mapped[Decimal] = mapped_column(DecimalText)
    after_fire: Mapped[AfterFire] = mapped_column(String, default="spend", server_default="spend")
    rearm_margin_pct: Mapped[Decimal] = mapped_column(
        DecimalText, default=Decimal("2"), server_default="2"
    )
    cooldown_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    status: Mapped[AlertStatus] = mapped_column(String, default="active", server_default="active")
    # text("''"): Alembic's comparison misreads a plain empty-string default as "no default".
    note: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    last_fired_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The ex-date of the latest split worked into ``threshold``. NULL = none yet.
    # Declared here, where revision 0004 added the column.
    split_adjusted_through: Mapped[date | None] = mapped_column(Date)
    # The five that follow are declared last, where revision 0007 added them.
    # The moment ``original_threshold`` was typed: a split before it is not worked into
    # the target. An alert stored without it takes the moment it was made.
    target_typed_at: Mapped[datetime] = mapped_column(UtcDateTime, default=_typed_when_created)
    # False: it has fired, keeps alerting, and waits for the price to move back.
    armed: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    # How far from the cost, in percent: above it for "rises_to", below it for
    # "falls_to". Set exactly when ``kind`` is "pct_cost", and above nothing.
    follow_pct: Mapped[Decimal | None] = mapped_column(DecimalText)
    # The portfolio whose cost is followed: only with "pct_cost". NULL = all of them.
    # Deleting the portfolio deletes the alert.
    portfolio_id: Mapped[int | None] = mapped_column(
        ForeignKey("portfolios.id", ondelete="CASCADE")
    )
    # False: nothing is held where it looks, so there is no cost to follow.
    target_known: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class Notifier(Base):
    __tablename__ = "notifiers"
    __table_args__ = (_one_of("kind", NotifierKind),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[NotifierKind] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    # The address is a secret: only its encrypted form is stored, and it is never logged.
    address_sealed: Mapped[str] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class NotificationLog(Base):
    """One notification to one channel: what was said, and whether it is still to be sent."""

    __tablename__ = "notification_log"
    __table_args__ = (Index("ix_notification_log_due", "next_attempt_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The log outlives its alert: deleting the alert leaves the row with no alert.
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id", ondelete="SET NULL"))
    sent_at: Mapped[datetime] = mapped_column(UtcDateTime)
    cause: Mapped[str] = mapped_column(String)
    # Empty for a notification that is not about a price.
    price: Mapped[Decimal | None] = mapped_column(DecimalText)
    channel: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    body: Mapped[str] = mapped_column(String)
    delivered: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The six that follow are declared last, where revision 0007 added them.
    # The stock it is about, which it still says once its alert is deleted. NULL = not
    # known, or the instrument is deleted.
    instrument_id: Mapped[int | None] = mapped_column(
        ForeignKey("instruments.id", ondelete="SET NULL")
    )
    # The price target the firing was judged against. NULL for a move within a day and
    # for a notice that is not a firing.
    target: Mapped[Decimal | None] = mapped_column(DecimalText)
    # The channel it goes through. NULL for one written into the app, and once the
    # channel is deleted.
    notifier_id: Mapped[int | None] = mapped_column(ForeignKey("notifiers.id", ondelete="SET NULL"))
    # How many times it has been sent, whether or not it arrived.
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # When it is to be sent, or sent again. NULL = nothing to send: it arrived, it was
    # written into the app, or it was given up.
    next_attempt_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # What a webhook is sent. NULL for every other channel.
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))


class Setting(Base):
    __tablename__ = "settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    # none_as_null: a Python None is SQL NULL, which the column refuses, not JSON 'null'.
    value: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)


class SignIn(Base):
    """One browser signed in with the password, until it signs out or the sign-in runs out.

    The cookie holds a random value; only its SHA-256 is kept, so nobody who reads this
    table can sign in with what is in it.
    """

    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # 64 hex characters.
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # From this moment on it is good no longer.
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)


class ApiToken(Base):
    """An access token for the API, named by whoever made it.

    The token is shown once, when it is made; only its SHA-256 and its last four
    characters are kept.
    """

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String)
    # 64 hex characters.
    token_hash: Mapped[str] = mapped_column(String, unique=True)
    # The token's last four characters, to tell one from another by.
    hint: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # Stamped at most once a minute; empty until the token is first used.
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class PriceSeries(Base):
    """What is known about one instrument's stored bars at one interval.

    A series is always replaced whole, so one row says for all its bars where they
    came from and which splits are already worked into them.
    """

    __tablename__ = "price_series"
    __table_args__ = (_one_of("interval", Interval),)

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    interval: Mapped[Interval] = mapped_column(String, primary_key=True)
    # Every split with an ex-date up to this day is already worked into the bars.
    adjusted_through: Mapped[date] = mapped_column(Date)
    provider: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime)


class PriceBar(Base):
    """One bar of price history: split-adjusted, not dividend-adjusted.

    Prices are in the major unit of the instrument's quote currency. A missing bar is
    a missing row, never a zero.
    """

    __tablename__ = "price_bars"
    __table_args__ = (_one_of("interval", Interval),)

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    interval: Mapped[Interval] = mapped_column(String, primary_key=True)
    # For a daily bar, midnight UTC of the bar's own calendar date; otherwise its start.
    ts: Mapped[datetime] = mapped_column(UtcDateTime, primary_key=True)
    open: Mapped[Decimal] = mapped_column(DecimalText)
    high: Mapped[Decimal] = mapped_column(DecimalText)
    low: Mapped[Decimal] = mapped_column(DecimalText)
    close: Mapped[Decimal] = mapped_column(DecimalText)
    volume: Mapped[int | None] = mapped_column(Integer)


class CorporateAction(Base):
    """A split or a dividend as a provider reports it, per share."""

    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "type",
            "ex_date",
            name="uq_corporate_actions_instrument_type_ex_date",
        ),
        _one_of("type", CorporateActionType),
        _one_of("status", CorporateActionStatus),
        # A split is its two ratios and nothing else; a dividend is its amount and
        # currency and nothing else. Each "IS NOT NULL" is needed: a comparison with
        # NULL is neither true nor false, and a CHECK lets that through.
        CheckConstraint(
            "(type = 'split'"
            " AND ratio_from IS NOT NULL AND ratio_from > 0"
            " AND ratio_to IS NOT NULL AND ratio_to > 0"
            " AND amount IS NULL AND currency IS NULL)"
            " OR (type = 'dividend'"
            " AND amount IS NOT NULL AND currency IS NOT NULL"
            " AND ratio_from IS NULL AND ratio_to IS NULL)",
            name="shape",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id", ondelete="CASCADE"))
    type: Mapped[CorporateActionType] = mapped_column(String)
    ex_date: Mapped[date] = mapped_column(Date)
    # Splits only: ``ratio_to`` new shares for every ``ratio_from`` old ones.
    ratio_from: Mapped[int | None] = mapped_column(Integer)
    ratio_to: Mapped[int | None] = mapped_column(Integer)
    # Dividends only: per share, in the major unit of ``currency``.
    amount: Mapped[Decimal | None] = mapped_column(DecimalText)
    currency: Mapped[str | None] = mapped_column(String)
    # The ``id`` of the provider that reported it.
    source: Mapped[str] = mapped_column(String)
    status: Mapped[CorporateActionStatus] = mapped_column(
        String, default="applied", server_default="applied"
    )
    detected_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # Splits only: when its notice was written, or when it was found that none is
    # needed. NULL = not announced or judged yet. Declared last, where revision 0007
    # added the column.
    announced_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class FxRateRow(Base):
    """One ``base`` buys ``rate`` of ``quote``."""

    __tablename__ = "fx_rates"
    __table_args__ = (
        UniqueConstraint("base", "quote", "kind", "on_date", name="uq_fx_rates_pair_kind_on_date"),
        _one_of("kind", FxRateKind),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    base: Mapped[str] = mapped_column(String)
    quote: Mapped[str] = mapped_column(String)
    kind: Mapped[FxRateKind] = mapped_column(String)
    # The date that was asked for.
    on_date: Mapped[date] = mapped_column(Date)
    # The date the source says the rate is from: Friday's for a Saturday. For a live
    # rate, the same as ``on_date``.
    rate_date: Mapped[date] = mapped_column(Date)
    rate: Mapped[Decimal] = mapped_column(DecimalText)
    provider: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime)


class QuoteCache(Base):
    """The latest quote fetched for each stored instrument.

    Written by the quote service for the pages that the next plans add. Nothing reads
    it back yet: it is not read at start-up, and a restart asks the providers again.
    """

    __tablename__ = "quotes_cache"

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    # In the major unit of ``currency``, like every stored price.
    price: Mapped[Decimal] = mapped_column(DecimalText)
    currency: Mapped[str] = mapped_column(String)
    prev_close: Mapped[Decimal | None] = mapped_column(DecimalText)
    as_of: Mapped[datetime] = mapped_column(UtcDateTime)
    market_state: Mapped[MarketState | None] = mapped_column(String)
    extended_price: Mapped[Decimal | None] = mapped_column(DecimalText)
    extended_as_of: Mapped[datetime | None] = mapped_column(UtcDateTime)
    extended_session: Mapped[ExtendedSession | None] = mapped_column(String)
    provider: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime)


class ProviderSetting(Base):
    """What the user has chosen for one data provider."""

    __tablename__ = "provider_settings"

    provider: Mapped[str] = mapped_column(String, primary_key=True)
    # NULL = the provider's own default.
    enabled: Mapped[bool | None] = mapped_column(Boolean)
    # The key is a secret: only its encrypted form is stored, and it is never logged.
    api_key_sealed: Mapped[str | None] = mapped_column(String)
    options: Mapped[dict[str, Any]] = mapped_column(
        JSON(none_as_null=True), default=dict, server_default=text("'{}'"), nullable=False
    )
    # What the provider was found able to do with this key. NULL = not probed.
    capabilities: Mapped[list[str] | None] = mapped_column(JSON(none_as_null=True))
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class ProviderHealth(Base):
    """How one data provider has been answering, kept across restarts."""

    __tablename__ = "provider_health"

    provider: Mapped[str] = mapped_column(String, primary_key=True)
    state: Mapped[str] = mapped_column(String)
    consecutive_failures: Mapped[int] = mapped_column(Integer)
    last_success_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_failure_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_error: Mapped[str | None] = mapped_column(String)
    # A provider that refused requests is left alone until this moment.
    blocked_until: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Portfolio(Base):
    """One account's holdings. Holdings and gains are worked out, never stored."""

    __tablename__ = "portfolios"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_portfolios_user_name"),
        _one_of("cost_method", CostMethod),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String)
    # How the cost of what was sold is worked out. Changing it changes no other row.
    cost_method: Mapped[CostMethod] = mapped_column(String, default="fifo", server_default="fifo")
    note: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Transaction(Base):
    """One trade, stored as it was traded: no split ever rewrites it.

    No CHECK compares a quantity or an amount as a number, because each is a decimal
    string: the services refuse a wrong sign or size.
    """

    __tablename__ = "transactions"
    __table_args__ = (
        _one_of("side", Side),
        # What was paid in another currency is given as its total or as the rate,
        # never both: the two could disagree.
        CheckConstraint(
            "NOT (paid_total IS NOT NULL AND fx_rate IS NOT NULL)", name="one_of_total_or_rate"
        ),
        Index(
            "ix_transactions_portfolio_instrument", "portfolio_id", "instrument_id", "trade_date"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    # Deleting a portfolio deletes its trades.
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id", ondelete="CASCADE"))
    # An instrument that has a trade cannot be deleted.
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    side: Mapped[Side] = mapped_column(String)
    trade_date: Mapped[date] = mapped_column(Date)
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    # Per share, in the major unit of the instrument's quote currency.
    price: Mapped[Decimal] = mapped_column(DecimalText)
    fees: Mapped[Decimal] = mapped_column(DecimalText, default=Decimal("0"), server_default="0")
    fee_currency: Mapped[str] = mapped_column(String)
    paid_currency: Mapped[str] = mapped_column(String)
    # In ``paid_currency``. NULL = not given.
    paid_total: Mapped[Decimal | None] = mapped_column(DecimalText)
    fx_rate: Mapped[Decimal | None] = mapped_column(DecimalText)
    note: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class DividendEntry(Base):
    """What one portfolio received, or is taken to have received, from one dividend."""

    __tablename__ = "dividends"
    __table_args__ = (
        UniqueConstraint(
            "portfolio_id",
            "instrument_id",
            "ex_date",
            name="uq_dividends_portfolio_instrument_ex_date",
        ),
        _one_of("source", DividendSource),
        _one_of("status", DividendStatus),
        # NULL passes: the check has not been made.
        _one_of("unit_check", UnitCheck),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Deleting a portfolio deletes its dividend entries.
    portfolio_id: Mapped[int] = mapped_column(ForeignKey("portfolios.id", ondelete="CASCADE"))
    # An instrument that has a dividend entry cannot be deleted.
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id", ondelete="RESTRICT"))
    ex_date: Mapped[date] = mapped_column(Date)
    pay_date: Mapped[date | None] = mapped_column(Date)
    # The dividend's own currency, which can differ from the listing's. The four
    # amounts that follow are in it.
    currency: Mapped[str] = mapped_column(String)
    # As paid on the ex-date, never split-adjusted.
    per_share: Mapped[Decimal] = mapped_column(DecimalText)
    # As they were counted on the ex-date.
    shares_held: Mapped[Decimal] = mapped_column(DecimalText)
    gross_total: Mapped[Decimal] = mapped_column(DecimalText)
    tax_withheld: Mapped[Decimal] = mapped_column(
        DecimalText, default=Decimal("0"), server_default="0"
    )
    received_currency: Mapped[str] = mapped_column(String)
    # In ``received_currency``.
    received_total: Mapped[Decimal] = mapped_column(DecimalText)
    source: Mapped[DividendSource] = mapped_column(String)
    status: Mapped[DividendStatus] = mapped_column(String)
    # Whether ``per_share`` looks like the major unit beside the price of the day.
    unit_check: Mapped[UnitCheck | None] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Watchlist(Base):
    __tablename__ = "watchlists"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_watchlists_user_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    name: Mapped[str] = mapped_column(String)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class WatchlistItem(Base):
    """One instrument on one watchlist. It goes when either of them is deleted."""

    __tablename__ = "watchlist_items"

    watchlist_id: Mapped[int] = mapped_column(
        ForeignKey("watchlists.id", ondelete="CASCADE"), primary_key=True
    )
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    note: Mapped[str] = mapped_column(String, default="", server_default=text("''"))
    added_at: Mapped[datetime] = mapped_column(UtcDateTime)


class DashboardPin(Base):
    """One instrument pinned to the user's dashboard. It goes when the instrument is deleted."""

    __tablename__ = "dashboard_pins"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class FundamentalsRow(Base):
    """The latest market value and price to earnings a source gave for an instrument.

    One row an instrument, replaced whole by each answer. An answer with no figure in
    it is a row too: the source was asked, and is not asked again for a while. It goes
    when the instrument is deleted.
    """

    __tablename__ = "fundamentals"

    instrument_id: Mapped[int] = mapped_column(
        ForeignKey("instruments.id", ondelete="CASCADE"), primary_key=True
    )
    # In the major unit of ``market_cap_currency``. Empty when the source had none.
    market_cap: Mapped[Decimal | None] = mapped_column(DecimalText)
    # An ISO code in its major unit. Empty exactly when ``market_cap`` is.
    market_cap_currency: Mapped[str | None] = mapped_column(String)
    trailing_pe: Mapped[Decimal | None] = mapped_column(DecimalText)
    # When the source answered.
    as_of: Mapped[datetime] = mapped_column(UtcDateTime)
    provider: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime)
