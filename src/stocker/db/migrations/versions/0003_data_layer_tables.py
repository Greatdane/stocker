"""Data-layer tables: bars, corporate actions, rates, cached quotes, provider state.

Revision ID: 0003
Revises: 0002

Seven new tables and nothing else: no existing table is touched, so no row stored
before this revision changes.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INTERVALS = "interval IN ('1d', '30m', '5m')"


def upgrade() -> None:
    op.create_table(
        "price_series",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("interval", sa.String(), nullable=False),
        sa.Column("adjusted_through", sa.Date(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", "interval", name=op.f("pk_price_series")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_price_series_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(_INTERVALS, name=op.f("ck_price_series_interval")),
    )

    op.create_table(
        "price_bars",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("interval", sa.String(), nullable=False),
        sa.Column("ts", sa.DateTime(), nullable=False),
        sa.Column("open", sa.String(), nullable=False),
        sa.Column("high", sa.String(), nullable=False),
        sa.Column("low", sa.String(), nullable=False),
        sa.Column("close", sa.String(), nullable=False),
        sa.Column("volume", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("instrument_id", "interval", "ts", name=op.f("pk_price_bars")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_price_bars_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(_INTERVALS, name=op.f("ck_price_bars_interval")),
    )

    op.create_table(
        "corporate_actions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("type", sa.String(), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("ratio_from", sa.Integer(), nullable=True),
        sa.Column("ratio_to", sa.Integer(), nullable=True),
        sa.Column("amount", sa.String(), nullable=True),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("status", sa.String(), server_default="applied", nullable=False),
        sa.Column("detected_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_corporate_actions")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_corporate_actions_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "instrument_id",
            "type",
            "ex_date",
            name=op.f("uq_corporate_actions_instrument_type_ex_date"),
        ),
        sa.CheckConstraint("type IN ('split', 'dividend')", name=op.f("ck_corporate_actions_type")),
        sa.CheckConstraint(
            "status IN ('applied', 'ignored', 'manual')",
            name=op.f("ck_corporate_actions_status"),
        ),
        # Each "IS NOT NULL" is needed: a comparison with NULL is neither true nor
        # false, and a CHECK lets that through.
        sa.CheckConstraint(
            "(type = 'split'"
            " AND ratio_from IS NOT NULL AND ratio_from > 0"
            " AND ratio_to IS NOT NULL AND ratio_to > 0"
            " AND amount IS NULL AND currency IS NULL)"
            " OR (type = 'dividend'"
            " AND amount IS NOT NULL AND currency IS NOT NULL"
            " AND ratio_from IS NULL AND ratio_to IS NULL)",
            name=op.f("ck_corporate_actions_shape"),
        ),
    )

    op.create_table(
        "fx_rates",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("base", sa.String(), nullable=False),
        sa.Column("quote", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("on_date", sa.Date(), nullable=False),
        sa.Column("rate_date", sa.Date(), nullable=False),
        sa.Column("rate", sa.String(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fx_rates")),
        sa.UniqueConstraint(
            "base", "quote", "kind", "on_date", name=op.f("uq_fx_rates_pair_kind_on_date")
        ),
        sa.CheckConstraint("kind IN ('live', 'daily')", name=op.f("ck_fx_rates_kind")),
    )

    op.create_table(
        "quotes_cache",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("price", sa.String(), nullable=False),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("prev_close", sa.String(), nullable=True),
        sa.Column("as_of", sa.DateTime(), nullable=False),
        sa.Column("market_state", sa.String(), nullable=True),
        sa.Column("extended_price", sa.String(), nullable=True),
        sa.Column("extended_as_of", sa.DateTime(), nullable=True),
        sa.Column("extended_session", sa.String(), nullable=True),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", name=op.f("pk_quotes_cache")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_quotes_cache_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
    )

    op.create_table(
        "provider_settings",
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=True),
        sa.Column("api_key_sealed", sa.String(), nullable=True),
        sa.Column("options", sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("capabilities", sa.JSON(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("provider", name=op.f("pk_provider_settings")),
    )

    op.create_table(
        "provider_health",
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_success_at", sa.DateTime(), nullable=True),
        sa.Column("last_failure_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(), nullable=True),
        sa.Column("blocked_until", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("provider", name=op.f("pk_provider_health")),
    )


def downgrade() -> None:
    """Back to revision 0002's tables. Instruments, alerts and the log are untouched.

    What is lost is everything in the seven tables. Bars, rates, cached quotes and
    provider health are fetched again after the next upgrade. Not recoverable: saved
    provider API keys and other provider settings, and any corporate action the user
    marked ignored or entered by hand.
    """
    op.drop_table("provider_health")
    op.drop_table("provider_settings")
    op.drop_table("quotes_cache")
    op.drop_table("fx_rates")
    op.drop_table("corporate_actions")
    op.drop_table("price_bars")
    op.drop_table("price_series")
