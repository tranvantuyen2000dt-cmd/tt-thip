"""THIP loss investigation

Revision ID: 0004_loss_investigation
Revises: 0003_daily_reports
Create Date: 2026-08-23
"""

from alembic import op
import sqlalchemy as sa

revision = "0004_loss_investigation"
down_revision = "0003_daily_reports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "staff_shifts",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("shift_name", sa.String(100), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_index(
        "ix_staff_shifts_branch_time",
        "staff_shifts",
        ["branch_id", "started_at"]
    )

    op.create_table(
        "order_item_events",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("order_item_id", sa.BigInteger(), sa.ForeignKey("order_items.id"), nullable=False),
        sa.Column("event_type", sa.String(60), nullable=False),
        sa.Column("from_status", sa.String(30), nullable=True),
        sa.Column("to_status", sa.String(30), nullable=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_index(
        "ix_order_item_events_item_time",
        "order_item_events",
        ["order_item_id", "created_at"]
    )

    op.create_table(
        "loss_investigations",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("severity", sa.String(30), nullable=False),
        sa.Column("actual_usage", sa.Numeric(18,4), nullable=True),
        sa.Column("theoretical_usage", sa.Numeric(18,4), nullable=True),
        sa.Column("variance_quantity", sa.Numeric(18,4), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="open"),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "loss_investigation_evidence",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("investigation_id", sa.BigInteger(), sa.ForeignKey("loss_investigations.id"), nullable=False),
        sa.Column("evidence_type", sa.String(60), nullable=False),
        sa.Column("reference_type", sa.String(60), nullable=True),
        sa.Column("reference_id", sa.String(100), nullable=True),
        sa.Column("quantity", sa.Numeric(18,4), nullable=True),
        sa.Column("confidence", sa.Numeric(5,4), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade():
    op.drop_table("loss_investigation_evidence")
    op.drop_table("loss_investigations")
    op.drop_index("ix_order_item_events_item_time", table_name="order_item_events")
    op.drop_table("order_item_events")
    op.drop_index("ix_staff_shifts_branch_time", table_name="staff_shifts")
    op.drop_table("staff_shifts")
