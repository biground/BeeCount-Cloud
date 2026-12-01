"""Persist ledger-scoped notification receipts for retries and settlement."""
import sqlalchemy as sa
from alembic import op

revision = "0028_bill_receipts"
down_revision = "0027_tx_attachment_gc"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bill_notification_receipts",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("tx_id", sa.String(255)),
        sa.Column("package_name", sa.String(255)),
        sa.Column("happened_at", sa.DateTime(timezone=True)),
        sa.Column("amount_cents", sa.BigInteger()),
        sa.Column("tx_type", sa.String(16)),
        sa.Column("merchant", sa.Text()),
        sa.Column("order_ref", sa.String(64)),
        sa.Column("pending", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_bill_receipts_match", "bill_notification_receipts",
                    ["user_id", "ledger_id", "amount_cents", "happened_at"])


def downgrade():
    op.drop_table("bill_notification_receipts")
