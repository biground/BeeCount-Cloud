"""Persist period-scoped consumption health reports."""
import sqlalchemy as sa
from alembic import op

revision = "0029_health_diagnosis_cache"
down_revision = "0028_bill_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "health_diagnosis_cache",
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("period", sa.String(16), primary_key=True),
        sa.Column("period_start", sa.String(10), primary_key=True),
        sa.Column("tz_offset_minutes", sa.Integer(), primary_key=True),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("health_diagnosis_cache")
