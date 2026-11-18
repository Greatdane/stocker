"""Portfolios, trades, dividend entries and watchlists; the split an alert is adjusted to.

Revision ID: 0004
Revises: 0003

Five new tables, and one nullable column added to ``alerts`` in place: no table is
rebuilt, so no row stored before this revision changes. An alert stored before has
the new column empty.

Every quantity, price, amount and rate is a decimal string, as in revision 0003. No
CHECK compares one as a number.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("alerts", sa.Column("split_adjusted_through", sa.Date(), nullable=True))

    op.create_table(
        "portfolios",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("cost_method", sa.String(), server_default="fifo", nullable=False),
        sa.Column("note", sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_portfolios")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_portfolios_user_id_users")
        ),
        sa.UniqueConstraint("user_id", "name", name=op.f("uq_portfolios_user_name")),
        sa.CheckConstraint(
            "cost_method IN ('fifo', 'average')", name=op.f("ck_portfolios_cost_method")
        ),
    )

    op.create_table(
        "transactions",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("quantity", sa.String(), nullable=False),
        sa.Column("price", sa.String(), nullable=False),
        sa.Column("fees", sa.String(), server_default="0", nullable=False),
        sa.Column("fee_currency", sa.String(), nullable=False),
        sa.Column("paid_currency", sa.String(), nullable=False),
        sa.Column("paid_total", sa.String(), nullable=True),
        sa.Column("fx_rate", sa.String(), nullable=True),
        sa.Column("note", sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transactions")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_transactions_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_transactions_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_transactions_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "side IN ('buy', 'sell', 'received')", name=op.f("ck_transactions_side")
        ),
        sa.CheckConstraint(
            "NOT (paid_total IS NOT NULL AND fx_rate IS NOT NULL)",
            name=op.f("ck_transactions_one_of_total_or_rate"),
        ),
    )
    op.create_index(
        "ix_transactions_portfolio_instrument",
        "transactions",
        ["portfolio_id", "instrument_id", "trade_date"],
    )

    op.create_table(
        "dividends",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("portfolio_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("pay_date", sa.Date(), nullable=True),
        sa.Column("currency", sa.String(), nullable=False),
        sa.Column("per_share", sa.String(), nullable=False),
        sa.Column("shares_held", sa.String(), nullable=False),
        sa.Column("gross_total", sa.String(), nullable=False),
        sa.Column("tax_withheld", sa.String(), server_default="0", nullable=False),
        sa.Column("received_currency", sa.String(), nullable=False),
        sa.Column("received_total", sa.String(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("unit_check", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dividends")),
        sa.ForeignKeyConstraint(
            ["portfolio_id"],
            ["portfolios.id"],
            name=op.f("fk_dividends_portfolio_id_portfolios"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_dividends_instrument_id_instruments"),
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "portfolio_id",
            "instrument_id",
            "ex_date",
            name=op.f("uq_dividends_portfolio_instrument_ex_date"),
        ),
        sa.CheckConstraint("source IN ('auto', 'manual')", name=op.f("ck_dividends_source")),
        sa.CheckConstraint(
            "status IN ('estimated', 'confirmed', 'ignored')", name=op.f("ck_dividends_status")
        ),
        # NULL passes: the check has not been made.
        sa.CheckConstraint(
            "unit_check IN ('ok', 'too_small', 'too_large')",
            name=op.f("ck_dividends_unit_check"),
        ),
    )

    op.create_table(
        "watchlists",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_watchlists")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_watchlists_user_id_users")
        ),
        sa.UniqueConstraint("user_id", "name", name=op.f("uq_watchlists_user_name")),
    )

    op.create_table(
        "watchlist_items",
        sa.Column("watchlist_id", sa.Integer(), nullable=False),
        sa.Column("instrument_id", sa.Integer(), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("note", sa.String(), server_default=sa.text("''"), nullable=False),
        sa.Column("added_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("watchlist_id", "instrument_id", name=op.f("pk_watchlist_items")),
        sa.ForeignKeyConstraint(
            ["watchlist_id"],
            ["watchlists.id"],
            name=op.f("fk_watchlist_items_watchlist_id_watchlists"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_watchlist_items_instrument_id_instruments"),
            ondelete="CASCADE",
        ),
    )


def downgrade() -> None:
    """Back to revision 0003's tables. Everything stored before this revision is kept.

    What is lost: portfolios and watchlists with nothing in them.

    Refused, changing nothing, while any of these is stored, because none of it can
    be fetched again: a trade, a dividend entry, an item on a watchlist (it may carry
    a note), or an alert whose target a split has been worked into. That last one is
    more than a loss: without ``split_adjusted_through``, the next upgrade would
    leave the column empty and the same split would be worked into the target again.
    """
    bind = op.get_bind()

    def count(statement: str) -> int:
        found: int = bind.execute(sa.text(statement)).scalar_one()
        return found

    trades = count("SELECT count(*) FROM transactions")
    dividends = count("SELECT count(*) FROM dividends")
    items = count("SELECT count(*) FROM watchlist_items")
    alerts = count("SELECT count(*) FROM alerts WHERE split_adjusted_through IS NOT NULL")
    if trades or dividends or items or alerts:
        raise RuntimeError(
            "Revision 0003 cannot hold trades, dividend entries, watchlist items or the "
            "split an alert's target was last adjusted to, and downgrading would delete "
            f"them: {trades} trade(s), {dividends} dividend entry(ies), {items} watchlist "
            f"item(s) and {alerts} alert(s) adjusted for a split are stored. An alert "
            "that lost its record would be adjusted for the same split again after the "
            "next upgrade. Delete the trades, dividend entries and watchlist items, and "
            "delete those alerts, before downgrading, or stay on this revision."
        )

    op.drop_table("watchlist_items")
    op.drop_table("watchlists")
    op.drop_table("dividends")
    op.drop_index("ix_transactions_portfolio_instrument", table_name="transactions")
    op.drop_table("transactions")
    op.drop_table("portfolios")
    op.drop_column("alerts", "split_adjusted_through")
