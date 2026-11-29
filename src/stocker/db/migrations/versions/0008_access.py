"""Who is signed in, and the access tokens of the API.

Revision ID: 0008
Revises: 0007

Two new tables. ``sessions`` has a row for each browser signed in with the password,
and ``api_tokens`` one for each access token; neither holds the value itself, only its
SHA-256. No stored row of any other table is touched: nothing is updated, nothing
rebuilt.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sessions")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_sessions_user_id_users")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_sessions_token_hash")),
    )
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("hint", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_tokens")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_api_tokens_user_id_users")
        ),
        sa.UniqueConstraint("token_hash", name=op.f("uq_api_tokens_token_hash")),
    )


def downgrade() -> None:
    """Back to revision 0007's tables.

    What is lost: everyone is signed out and every access token is gone, for good: a
    token cannot be had again, a new one has to be made and given to whatever used the
    old. The stored hash of the password goes too, and with it the note that the
    first-run steps were done; a later stocker stores the hash again from its
    environment when it starts. Every other setting, and every row of every other
    table, stays as it is. Nothing holds this back.
    """
    op.execute("DELETE FROM settings WHERE key IN ('access_password_hash', 'setup_done')")
    op.drop_table("api_tokens")
    op.drop_table("sessions")
