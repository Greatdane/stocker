"""Instrument identity: a canonical id, the provider's exchange code, any unit scale.

Revision ID: 0002
Revises: 0001

Schema only. The instruments stored before this revision keep ``canonical_id`` NULL:
their exchange code was never stored, and a symbol such as ``AAPL`` alone does not
say which exchange it trades on, so SQL cannot resolve them. The application
resolves them after it starts (``stocker.services.instruments.repair_identities``).
Alerts are untouched: they are checked by the rows of ``instrument_symbols``, which
only gain a column.

``instruments`` is rebuilt, because SQLite cannot change a CHECK in place. Alerts
and symbols refer to that table, so the rebuild must run with foreign-key
enforcement off (with it on, dropping the old table fails or, worse, deletes the
symbols). ``stocker.db.session.schema_change`` provides that, in one transaction
that is checked for broken references before it is committed.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCALE_CHECK = "ck_instruments_quote_unit_scale"
_CANONICAL_UNIQUE = "uq_instruments_canonical_id"


def upgrade() -> None:
    with op.batch_alter_table("instruments") as batch:
        batch.add_column(sa.Column("canonical_id", sa.String(), nullable=True))
        batch.create_unique_constraint(op.f(_CANONICAL_UNIQUE), ["canonical_id"])
        # Was IN (1, 100): Kuwait quotes in fils, a thousand to the dinar.
        batch.drop_constraint(op.f(_SCALE_CHECK), type_="check")
        batch.create_check_constraint(op.f(_SCALE_CHECK), "quote_unit_scale >= 1")

    with op.batch_alter_table("instrument_symbols") as batch:
        batch.add_column(sa.Column("exchange_code", sa.String(), nullable=True))


def downgrade() -> None:
    """Back to revision 0001's tables. Every instrument, symbol and alert is kept.

    What is lost: canonical ids and exchange codes (the application works them out
    again after the next upgrade). A ticker and name the application has already
    rewritten stay as they are; revision 0001's code only displays them.

    Refused, changing nothing, while an instrument has a unit scale that revision
    0001 cannot hold.
    """
    wide = [
        f"{instrument_id} ({scale})"
        for instrument_id, scale in op.get_bind().execute(
            sa.text(
                "SELECT id, quote_unit_scale FROM instruments"
                " WHERE quote_unit_scale NOT IN (1, 100) ORDER BY id"
            )
        )
    ]
    if wide:
        raise RuntimeError(
            "Revision 0001 holds only unit scales 1 and 100. Delete these instruments "
            "(and their alerts) before downgrading, or stay on this revision: "
            "instrument id (scale) " + ", ".join(wide)
        )

    with op.batch_alter_table("instrument_symbols") as batch:
        batch.drop_column("exchange_code")

    with op.batch_alter_table("instruments") as batch:
        batch.drop_constraint(op.f(_CANONICAL_UNIQUE), type_="unique")
        batch.drop_column("canonical_id")
        batch.drop_constraint(op.f(_SCALE_CHECK), type_="check")
        batch.create_check_constraint(op.f(_SCALE_CHECK), "quote_unit_scale IN (1, 100)")
