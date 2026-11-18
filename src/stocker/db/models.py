"""The tables behind instruments, alerts, notifications and the data layer.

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
    Integer,
    String,
    UniqueConstraint,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from stocker.db.base import Base, DecimalText, UtcDateTime
from stocker.domain.types import ExtendedSession, InstrumentKind, Interval, MarketState

AlertKind = Literal["price"]
AlertDirection = Literal["rises_to", "falls_to"]
AfterFire = Literal["spend", "keep"]
AlertStatus = Literal["active", "paused", "fired"]
NotifierKind = Literal["apprise", "webhook"]
CorporateActionType = Literal["split", "dividend"]
# applied: worked into holdings and stored bars. ignored: the user said it does not
# apply. manual: the user entered or corrected it.
CorporateActionStatus = Literal["applied", "ignored", "manual"]
# live: moves through the day. daily: one rate for a calendar day.
FxRateKind = Literal["live", "daily"]


def _one_of(column: str, vocabulary: Any) -> CheckConstraint:
    """A CHECK that keeps ``column`` within the values of a ``Literal`` type."""
    values = ", ".join(f"'{value}'" for value in get_args(vocabulary))
    return CheckConstraint(f"{column} IN ({values})", name=column)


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
    __tablename__ = "notification_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The log outlives its alert: deleting the alert leaves the row with no alert.
    alert_id: Mapped[int | None] = mapped_column(ForeignKey("alerts.id", ondelete="SET NULL"))
    sent_at: Mapped[datetime] = mapped_column(UtcDateTime)
    cause: Mapped[str] = mapped_column(String)
    price: Mapped[Decimal] = mapped_column(DecimalText)
    channel: Mapped[str] = mapped_column(String)
    title: Mapped[str] = mapped_column(String)
    body: Mapped[str] = mapped_column(String)
    delivered: Mapped[bool] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(String)
    read_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class Setting(Base):
    __tablename__ = "settings"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    key: Mapped[str] = mapped_column(String, primary_key=True)
    # none_as_null: a Python None is SQL NULL, which the column refuses, not JSON 'null'.
    value: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=False)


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
