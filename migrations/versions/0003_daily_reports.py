"""THIP daily report schedules

Revision ID: 0003_daily_reports
Revises: 0002_inventory_recipe_ai_capture
Create Date: 2026-08-23
"""

from alembic import op
import sqlalchemy as sa

revision = "0003_daily_reports"
down_revision = "0002_inventory_recipe_ai_capture"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "report_schedules",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("report_type", sa.String(50), nullable=False, server_default="daily_loss"),
        sa.Column("telegram_chat_id", sa.String(100), nullable=False),
        sa.Column("send_hour", sa.Integer(), nullable=False, server_default="22"),
        sa.Column("send_minute", sa.Integer(), nullable=False, server_default="30"),
        sa.Column("timezone", sa.String(60), nullable=False, server_default="Asia/Ho_Chi_Minh"),
        sa.Column("only_when_anomaly", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_sent_date", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "branch_id",
            "report_type",
            "telegram_chat_id",
            name="uq_report_schedule"
        ),
    )


def downgrade():
    op.drop_table("report_schedules")
