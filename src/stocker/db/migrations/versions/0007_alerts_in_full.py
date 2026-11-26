"""Every kind of alert, an outbox for notifications, and when a split was announced.

Revision ID: 0007
Revises: 0006

``alerts`` gains the two percent kinds (a move within a day, and a price that follows
the cost of what is held) with the columns they need, the moment each target was
typed, and whether an alert that keeps alerting is armed. ``notification_log`` gains
what turns it into an outbox: the stock a notification is about, the target it was
judged against, the channel it goes through, how often it was tried and when it is
tried next. ``corporate_actions`` gains the moment a split was announced.

SQLite cannot change a CHECK or add a reference in place, so ``alerts`` and
``notification_log`` are built anew and their rows copied across, each as it was: same
id, same columns in the same order, the new ones after them. ``notification_log``
refers to ``alerts``, so this runs with foreign-key enforcement off, as
``stocker.db.session.schema_change`` provides.

What the rows stored before this revision are given:

- An alert's target was typed the moment the alert was made. Every alert is armed, and
  its target is known.
- A notification is about the stock of its alert, where it still has one. One that
  went to a channel was tried once, one written into the app never; and none is tried
  again, whether it arrived or not: an old failure is not sent now.
- Every split was announced the moment it was found: none is announced again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_KIND_CHECK = "ck_alerts_kind"
_DIRECTION_CHECK = "ck_alerts_direction"
_SHAPE_CHECK = "ck_alerts_shape"
_PORTFOLIO_KEY = "fk_alerts_portfolio_id_portfolios"
_INSTRUMENT_KEY = "fk_notification_log_instrument_id_instruments"
_NOTIFIER_KEY = "fk_notification_log_notifier_id_notifiers"
_DUE_INDEX = "ix_notification_log_due"

# A percentage is stored as a decimal string, which SQLite would compare letter by
# letter: CAST compares the number.
_SHAPE = (
    "(kind = 'pct_day') = (direction = 'moves')"
    " AND (kind = 'pct_cost') = (follow_pct IS NOT NULL)"
    " AND (portfolio_id IS NULL OR kind = 'pct_cost')"
    " AND (follow_pct IS NULL OR CAST(follow_pct AS REAL) > 0)"
)


def upgrade() -> None:
    with op.batch_alter_table("alerts") as batch:
        # Empty until the rows are filled in below; refused empty after that.
        batch.add_column(sa.Column("target_typed_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("armed", sa.Boolean(), server_default=sa.true(), nullable=False))
        batch.add_column(sa.Column("follow_pct", sa.String(), nullable=True))
        batch.add_column(sa.Column("portfolio_id", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column("target_known", sa.Boolean(), server_default=sa.true(), nullable=False)
        )
        batch.create_foreign_key(
            op.f(_PORTFOLIO_KEY), "portfolios", ["portfolio_id"], ["id"], ondelete="CASCADE"
        )
        batch.drop_constraint(op.f(_KIND_CHECK), type_="check")
        batch.create_check_constraint(op.f(_KIND_CHECK), "kind IN ('price', 'pct_day', 'pct_cost')")
        batch.drop_constraint(op.f(_DIRECTION_CHECK), type_="check")
        batch.create_check_constraint(
            op.f(_DIRECTION_CHECK), "direction IN ('rises_to', 'falls_to', 'moves')"
        )
        batch.create_check_constraint(op.f(_SHAPE_CHECK), _SHAPE)

    # ``armed`` and ``target_known`` are 1 on every stored row by their default.
    op.execute("UPDATE alerts SET target_typed_at = created_at")

    with op.batch_alter_table("alerts") as batch:
        batch.alter_column("target_typed_at", existing_type=sa.DateTime(), nullable=False)

    with op.batch_alter_table("notification_log") as batch:
        batch.add_column(sa.Column("instrument_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("target", sa.String(), nullable=True))
        batch.add_column(sa.Column("notifier_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("attempts", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("payload", sa.JSON(), nullable=True))
        batch.create_foreign_key(
            op.f(_INSTRUMENT_KEY), "instruments", ["instrument_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_foreign_key(
            op.f(_NOTIFIER_KEY), "notifiers", ["notifier_id"], ["id"], ondelete="SET NULL"
        )
        batch.create_index(_DUE_INDEX, ["next_attempt_at"])

    op.execute(
        "UPDATE notification_log SET instrument_id ="
        " (SELECT alerts.instrument_id FROM alerts WHERE alerts.id = notification_log.alert_id)"
        " WHERE alert_id IS NOT NULL"
    )
    # ``next_attempt_at`` stays empty on every row: an old failure is not sent again.
    op.execute("UPDATE notification_log SET attempts = 1 WHERE channel != 'in_app'")

    op.add_column("corporate_actions", sa.Column("announced_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE corporate_actions SET announced_at = detected_at WHERE type = 'split'")


def downgrade() -> None:
    """Back to revision 0006's tables. Every price alert and every notification is kept.

    Refused, changing nothing, while an alert of a kind other than a typed price is
    stored: revision 0006 cannot hold one, and it cannot be made again from anything else.

    Two things are rewritten first, because revision 0006's code would otherwise act
    wrongly on what is left:

    - ``created_at`` becomes ``target_typed_at`` where the two differ. Revision 0006
      works every split after ``created_at`` into a target, and a target typed after a
      split would be divided by it. So an alert whose target was edited says afterwards
      that it was made when its target was last typed.
    - An active or paused alert that is not armed becomes ``fired``. Revision 0006
      spends every alert that fires; one that had fired and was waiting to arm again
      would fire at once, a paused one as soon as it was resumed.

    What is lost: when an unsent notification was to be tried again, so none is retried
    (each stays in the log as one that failed); how often each was tried; which stock a
    notification was about once its alert is deleted; the target a firing was judged
    against; what a webhook was to be sent; and when each split was announced (the
    next upgrade takes every stored split as announced).
    """
    bind = op.get_bind()
    percent: int = bind.execute(
        sa.text("SELECT count(*) FROM alerts WHERE kind != 'price'")
    ).scalar_one()
    if percent:
        raise RuntimeError(
            "Revision 0006 holds only alerts on a typed price, and downgrading would "
            f"delete the others: {percent} alert(s) on a day's move or on a price that "
            "follows your cost are stored. Delete those alerts before downgrading, or stay "
            "on this revision."
        )

    op.execute("UPDATE alerts SET created_at = target_typed_at WHERE target_typed_at != created_at")
    op.execute(
        "UPDATE alerts SET status = 'fired' WHERE status IN ('active', 'paused') AND armed = 0"
    )

    with op.batch_alter_table("corporate_actions") as batch:
        batch.drop_column("announced_at")

    with op.batch_alter_table("notification_log") as batch:
        batch.drop_index(_DUE_INDEX)
        batch.drop_constraint(op.f(_NOTIFIER_KEY), type_="foreignkey")
        batch.drop_constraint(op.f(_INSTRUMENT_KEY), type_="foreignkey")
        for column in (
            "payload",
            "next_attempt_at",
            "attempts",
            "notifier_id",
            "target",
            "instrument_id",
        ):
            batch.drop_column(column)

    with op.batch_alter_table("alerts") as batch:
        batch.drop_constraint(op.f(_SHAPE_CHECK), type_="check")
        batch.drop_constraint(op.f(_DIRECTION_CHECK), type_="check")
        batch.create_check_constraint(
            op.f(_DIRECTION_CHECK), "direction IN ('rises_to', 'falls_to')"
        )
        batch.drop_constraint(op.f(_KIND_CHECK), type_="check")
        batch.create_check_constraint(op.f(_KIND_CHECK), "kind IN ('price')")
        batch.drop_constraint(op.f(_PORTFOLIO_KEY), type_="foreignkey")
        for column in ("target_known", "portfolio_id", "follow_pct", "armed", "target_typed_at"):
            batch.drop_column(column)
