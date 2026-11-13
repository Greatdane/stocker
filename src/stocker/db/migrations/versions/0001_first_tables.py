"""First tables: users, instruments, alerts, notifiers, the notification log, settings.

Revision ID: 0001
Revises:

Decimal amounts are text (see ``DecimalText``) and timestamps are UTC without an
offset (see ``UtcDateTime``); a revision spells out the stored types and never imports
the models, so it keeps meaning the same thing as the models move on.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
    )

    op.create_table(
        "instruments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("mic", sa.String(), nullable=True),
        sa.Column("ticker", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("quote_currency", sa.String(), nullable=False),
        sa.Column("quote_unit_scale", sa.Integer(), nullable=False),
        sa.Column("base_asset", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_instruments")),
        sa.CheckConstraint(
            "kind IN ('share', 'etf', 'fund', 'crypto', 'index', 'fx')",
            name=op.f("ck_instruments_kind"),
        ),
        sa.CheckConstraint(
            "quote_unit_scale IN (1, 100)", name=op.f("ck_instruments_quote_unit_scale")
        ),
    )

    op.create_table(
        "instrument_symbols",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("symbol", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", "provider", name=op.f("pk_instrument_symbols")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_instrument_symbols_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("provider", "symbol", name=op.f("uq_instrument_symbols_provider")),
    )

    op.create_table(
        "alerts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), server_default="price", nullable=False),
        sa.Column("direction", sa.String(), nullable=False),
        sa.Column("threshold", sa.String(), nullable=False),
        sa.Column("original_threshold", sa.String(), nullable=False),
        sa.Column("after_fire", sa.String(), server_default="spend", nullable=False),
        sa.Column("rearm_margin_pct", sa.String(), server_default="2", nullable=False),
        sa.Column("cooldown_minutes", sa.Integer(), server_default="60", nullable=False),
        sa.Column("status", sa.String(), server_default="active", nullable=False),
        sa.Column("note", sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_fired_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alerts")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_alerts_user_id_users")),
        # An instrument that still has alerts cannot be deleted.
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_alerts_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("kind IN ('price')", name=op.f("ck_alerts_kind")),
        sa.CheckConstraint(
            "direction IN ('rises_to', 'falls_to')", name=op.f("ck_alerts_direction")
        ),
        sa.CheckConstraint("after_fire IN ('spend', 'keep')", name=op.f("ck_alerts_after_fire")),
        sa.CheckConstraint(
            "status IN ('active', 'paused', 'fired')", name=op.f("ck_alerts_status")
        ),
        sa.CheckConstraint("cooldown_minutes >= 0", name=op.f("ck_alerts_cooldown_minutes")),
    )

    op.create_table(
        "notifiers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("address_sealed", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifiers")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_notifiers_user_id_users")),
        sa.CheckConstraint("kind IN ('apprise', 'webhook')", name=op.f("ck_notifiers_kind")),
    )

    op.create_table(
        "notification_log",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("alert_id", sa.Integer(), nullable=True),
        sa.Column("sent_at", sa.DateTime(), nullable=False),
        sa.Column("cause", sa.String(), nullable=False),
        sa.Column("price", sa.String(), nullable=False),
        sa.Column("channel", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("body", sa.String(), nullable=False),
        sa.Column("delivered", sa.Boolean(), nullable=False),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("read_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification_log")),
        # The log outlives its alert.
        sa.ForeignKeyConstraint(
            ["alert_id"],
            ["alerts.id"],
            name=op.f("fk_notification_log_alert_id_alerts"),
            ondelete="SET NULL",
        ),
    )

    op.create_table(
        "settings",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "key", name=op.f("pk_settings")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_settings_user_id_users")),
    )


def downgrade() -> None:
    op.drop_table("settings")
    op.drop_table("notification_log")
    op.drop_table("notifiers")
    op.drop_table("alerts")
    op.drop_table("instrument_symbols")
    op.drop_table("instruments")
    op.drop_table("users")
