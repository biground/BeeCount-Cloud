"""Durable async bill receipts and request identity for sync and securities."""

import sqlalchemy as sa
from alembic import op

revision = "0031_ingest_receipts"
down_revision = "0030_ashare_portfolio"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sync_operation_receipts", sa.Column("request_hash", sa.String(64)))
    op.create_table(
        "portfolio_trade_receipts",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("operation_id", sa.String(64), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=False),
    )
    table = "bill_notification_receipts"
    for column in (
        sa.Column("currency", sa.String(16)),
        sa.Column("queued_payload", sa.JSON()),
        sa.Column("result_json", sa.JSON()),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    ):
        op.add_column(table, column)
    op.create_index("ix_bill_receipts_order", table, ["user_id", "ledger_id", "order_ref"])
    due = sa.text("retry_at IS NOT NULL")
    op.create_index("ix_bill_receipts_retry", table, ["retry_at"], sqlite_where=due, postgresql_where=due)


def downgrade():
    table = "bill_notification_receipts"
    op.drop_index("ix_bill_receipts_retry", table_name=table)
    op.drop_index("ix_bill_receipts_order", table_name=table)
    for column in ("attempts", "retry_at", "result_json", "queued_payload", "currency"):
        op.drop_column(table, column)
    op.drop_table("portfolio_trade_receipts")
    op.drop_column("sync_operation_receipts", "request_hash")
