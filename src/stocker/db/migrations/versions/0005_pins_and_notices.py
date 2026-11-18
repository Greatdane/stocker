"""Stocks pinned to the dashboard; a notification that needs no price.

Revision ID: 0005
Revises: 0004

One new table, and ``notification_log.price`` may now be empty: a notification that
is not about a price has none. SQLite cannot change a column in place, so
``notification_log`` is built anew and its rows copied across, each as it was: same
id, same columns in the same order. Nothing refers to that table.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dashboard_pins",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("user_id", "instrument_id", name=op.f("pk_dashboard_pins")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_dashboard_pins_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_dashboard_pins_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
    )

    with op.batch_alter_table("notification_log") as batch:
        batch.alter_column("price", existing_type=sa.String(), nullable=True)


def downgrade() -> None:
    """Back to revision 0004's tables. Every notification that has a price is kept.

    What is lost: which stocks were pinned to the dashboard. They can be pinned again.

    Refused, changing nothing, while a notification without a price is stored:
    revision 0004 cannot hold one, and it cannot be fetched again.
    """
    bind = op.get_bind()
    unpriced: int = bind.execute(
        sa.text("SELECT count(*) FROM notification_log WHERE price IS NULL")
    ).scalar_one()
    if unpriced:
        raise RuntimeError(
            "Revision 0004 cannot hold a notification without a price, and downgrading "
            f"would delete them: {unpriced} notification(s) without a price are stored. "
            "Delete those notifications before downgrading, or stay on this revision."
        )

    with op.batch_alter_table("notification_log") as batch:
        batch.alter_column("price", existing_type=sa.String(), nullable=False)

    op.drop_table("dashboard_pins")
