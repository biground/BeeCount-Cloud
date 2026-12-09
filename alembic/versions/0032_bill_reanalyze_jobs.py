"""Durable jobs for batched transaction reanalysis."""

import sqlalchemy as sa
from alembic import op

revision = "0032_bill_reanalyze_jobs"
down_revision = "0031_ingest_receipts"
branch_labels = None
depends_on = None


def upgrade():
    table = "bill_reanalyze_jobs"
    op.create_table(
        table,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("batch_id", sa.String(36), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("operation_id", sa.String(64), nullable=False),
        sa.Column("item_operation_id", sa.String(64), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("tx_id", sa.String(255), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("image_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("result_json", sa.JSON()),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "ledger_id", "item_operation_id", name="uq_bill_reanalyze_item"),
    )
    op.create_index("ix_bill_reanalyze_jobs_batch_id", table, ["batch_id"])
    op.create_index("ix_bill_reanalyze_operation", table, ["user_id", "ledger_id", "operation_id"])
    op.create_index("ix_bill_reanalyze_tx", table, ["ledger_id", "tx_id", "created_at"])
    due = sa.text("retry_at IS NOT NULL")
    op.create_index("ix_bill_reanalyze_retry", table, ["retry_at"], sqlite_where=due, postgresql_where=due)


def downgrade():
    op.drop_table("bill_reanalyze_jobs")
