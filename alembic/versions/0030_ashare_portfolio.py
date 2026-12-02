"""A-share trades, fee templates and public quote cache."""
from alembic import op
import sqlalchemy as sa

revision = "0030_ashare_portfolio"
down_revision = "0029_health_diagnosis_cache"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("portfolio_fee_configs",
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("commission_rate", sa.Numeric(12, 8), nullable=False),
        sa.Column("min_commission", sa.Numeric(18, 2), nullable=False),
        sa.Column("stamp_duty_rate", sa.Numeric(12, 8), nullable=False),
        sa.Column("transfer_fee_rate", sa.Numeric(12, 8), nullable=False),
        sa.Column("initial_cash", sa.Numeric(20, 2)))
    op.create_table("portfolio_trades",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ledger_id", sa.String(36), sa.ForeignKey("ledgers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("symbol", sa.String(6), nullable=False), sa.Column("name", sa.String(128), nullable=False),
        sa.Column("asset_type", sa.String(8), nullable=False), sa.Column("side", sa.String(8), nullable=False),
        sa.Column("price", sa.Numeric(20, 4), nullable=False), sa.Column("shares", sa.Integer, nullable=False),
        *[sa.Column(name, sa.Numeric(20, 2), nullable=False) for name in
          ("gross_amount", "commission", "stamp_duty", "transfer_fee", "total_fee", "net_amount")],
        sa.Column("traded_at", sa.DateTime(timezone=True), nullable=False), sa.Column("note", sa.Text, nullable=False))
    op.create_index("ix_portfolio_trades_user_id", "portfolio_trades", ["user_id"])
    op.create_index("ix_portfolio_trades_ledger_id", "portfolio_trades", ["ledger_id"])
    op.create_table("portfolio_quotes", sa.Column("symbol", sa.String(6), primary_key=True),
        sa.Column("price", sa.Numeric(20, 4), nullable=False),
        sa.Column("previous_close", sa.Numeric(20, 4), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))


def downgrade():
    op.drop_table("portfolio_quotes")
    op.drop_index("ix_portfolio_trades_ledger_id", table_name="portfolio_trades")
    op.drop_index("ix_portfolio_trades_user_id", table_name="portfolio_trades")
    op.drop_table("portfolio_trades")
    op.drop_table("portfolio_fee_configs")
