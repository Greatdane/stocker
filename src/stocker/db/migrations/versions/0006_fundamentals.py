"""What a source says a company is worth and how its price stands to its earnings.

Revision ID: 0006
Revises: 0005

One new table, one row an instrument: the latest answer, with when the source gave it
and who the source was. No stored row of any other table is touched.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fundamentals",
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("market_cap", sa.String(), nullable=True),
        sa.Column("market_cap_currency", sa.String(), nullable=True),
        sa.Column("trailing_pe", sa.String(), nullable=True),
        sa.Column("as_of", sa.DateTime(), nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("instrument_id", name=op.f("pk_fundamentals")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_fundamentals_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    """Back to revision 0005's tables.

    What is lost: the stored market values and price to earnings. Their source can be
    asked for them again, so nothing holds this back.
    """
    op.drop_table("fundamentals")
