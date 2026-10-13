"""THIP inventory, recipe versioning, production, AI capture

Revision ID: 0002_inventory_recipe_ai_capture
Revises: 0001_thip_core
Create Date: 2026-08-23
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_inventory_recipe_ai_capture"
down_revision = "0001_thip_core"
branch_labels = None
depends_on = None


def upgrade():
    # =========================
    # UNITS / INGREDIENT MASTER
    # =========================
    op.create_table(
        "units",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("code", sa.String(30), nullable=False, unique=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("unit_type", sa.String(30), nullable=False),
    )

    op.create_table(
        "ingredients",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("store_id", sa.BigInteger(), sa.ForeignKey("stores.id"), nullable=False),
        sa.Column("sku", sa.String(80), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("base_unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("ingredient_type", sa.String(40), nullable=False, server_default="raw"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ingredients_store", "ingredients", ["store_id"])

    op.create_table(
        "ingredient_aliases",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("alias", sa.String(200), nullable=False),
        sa.UniqueConstraint("ingredient_id", "alias", name="uq_ingredient_alias"),
    )

    op.create_table(
        "ingredient_packagings",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("package_unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("base_quantity", sa.Numeric(16, 4), nullable=False),
        sa.Column("barcode", sa.String(100), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )

    # ==========
    # WAREHOUSE
    # ==========
    op.create_table(
        "warehouses",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("name", sa.String(150), nullable=False),
        sa.Column("code", sa.String(50), nullable=False),
        sa.Column("warehouse_type", sa.String(40), nullable=False, server_default="main"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.UniqueConstraint("branch_id", "code", name="uq_warehouse_branch_code"),
    )

    op.create_table(
        "inventory_balances",
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), primary_key=True),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), primary_key=True),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "inventory_transactions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("transaction_type", sa.String(40), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("base_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("reference_type", sa.String(60), nullable=True),
        sa.Column("reference_id", sa.String(100), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_inventory_tx_wh_ing_time",
        "inventory_transactions",
        ["warehouse_id", "ingredient_id", "created_at"]
    )

    # =======================
    # STOCK COUNT / ADJUSTMENT
    # =======================
    op.create_table(
        "stock_counts",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="draft"),
        sa.Column("count_type", sa.String(30), nullable=False, server_default="daily"),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("confirmed_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
    )

    op.create_table(
        "stock_count_items",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("stock_count_id", sa.BigInteger(), sa.ForeignKey("stock_counts.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("system_quantity", sa.Numeric(18, 4), nullable=False, server_default="0"),
        sa.Column("actual_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("variance_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=True),
        sa.Column("confirmed_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )

    # =====================
    # AI IMAGE CAPTURE FLOW
    # =====================
    op.create_table(
        "inventory_capture_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("capture_type", sa.String(40), nullable=False),
        sa.Column("source", sa.String(30), nullable=False, server_default="telegram"),
        sa.Column("telegram_chat_id", sa.String(80), nullable=True),
        sa.Column("telegram_message_id", sa.String(80), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="processing"),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "inventory_capture_images",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("capture_session_id", sa.BigInteger(), sa.ForeignKey("inventory_capture_sessions.id"), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("file_hash", sa.String(128), nullable=True),
        sa.Column("telegram_file_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "inventory_ai_detections",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("capture_session_id", sa.BigInteger(), sa.ForeignKey("inventory_capture_sessions.id"), nullable=False),
        sa.Column("image_id", sa.BigInteger(), sa.ForeignKey("inventory_capture_images.id"), nullable=True),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=True),
        sa.Column("detected_name", sa.String(255), nullable=True),
        sa.Column("detected_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("detected_unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=True),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=True),
        sa.Column("raw_ai_data", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "inventory_confirmations",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("detection_id", sa.BigInteger(), sa.ForeignKey("inventory_ai_detections.id"), nullable=False),
        sa.Column("confirmed_ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("confirmed_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("confirmed_unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("inventory_transaction_id", sa.BigInteger(), sa.ForeignKey("inventory_transactions.id"), nullable=True),
        sa.Column("confirmed_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    # =================
    # RECIPE VERSIONING
    # =================
    op.create_table(
        "recipes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("product_id", sa.BigInteger(), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("variant_id", sa.BigInteger(), sa.ForeignKey("product_variants.id"), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "recipe_versions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("recipe_id", sa.BigInteger(), sa.ForeignKey("recipes.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("recipe_id", "version_no", name="uq_recipe_version"),
    )

    op.create_table(
        "recipe_items",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("recipe_version_id", sa.BigInteger(), sa.ForeignKey("recipe_versions.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("waste_percent", sa.Numeric(7, 4), nullable=False, server_default="0"),
    )

    # ======================
    # PRODUCTION / BREW BATCH
    # ======================
    op.create_table(
        "production_recipes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("store_id", sa.BigInteger(), sa.ForeignKey("stores.id"), nullable=False),
        sa.Column("output_ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )

    op.create_table(
        "production_recipe_versions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("production_recipe_id", sa.BigInteger(), sa.ForeignKey("production_recipes.id"), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_to", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expected_output_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("output_unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=True),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("production_recipe_id", "version_no", name="uq_production_recipe_version"),
    )

    op.create_table(
        "production_recipe_items",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("production_recipe_version_id", sa.BigInteger(), sa.ForeignKey("production_recipe_versions.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
    )

    op.create_table(
        "production_batches",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("production_recipe_version_id", sa.BigInteger(), sa.ForeignKey("production_recipe_versions.id"), nullable=False),
        sa.Column("batch_code", sa.String(100), nullable=False, unique=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="completed"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
    )

    op.create_table(
        "production_batch_inputs",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("production_batch_id", sa.BigInteger(), sa.ForeignKey("production_batches.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("base_quantity", sa.Numeric(18, 4), nullable=False),
    )

    op.create_table(
        "production_batch_outputs",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("production_batch_id", sa.BigInteger(), sa.ForeignKey("production_batches.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("unit_id", sa.BigInteger(), sa.ForeignKey("units.id"), nullable=False),
        sa.Column("base_quantity", sa.Numeric(18, 4), nullable=False),
        sa.Column("waste_quantity", sa.Numeric(18, 4), nullable=False, server_default="0"),
    )

    # =================
    # LOSS / ANOMALY AI
    # =================
    op.create_table(
        "inventory_anomalies",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("branch_id", sa.BigInteger(), sa.ForeignKey("branches.id"), nullable=False),
        sa.Column("warehouse_id", sa.BigInteger(), sa.ForeignKey("warehouses.id"), nullable=False),
        sa.Column("ingredient_id", sa.BigInteger(), sa.ForeignKey("ingredients.id"), nullable=False),
        sa.Column("business_date", sa.Date(), nullable=False),
        sa.Column("expected_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("actual_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("variance_quantity", sa.Numeric(18, 4), nullable=True),
        sa.Column("variance_percent", sa.Numeric(8, 4), nullable=True),
        sa.Column("severity", sa.String(30), nullable=False),
        sa.Column("confidence", sa.Numeric(5, 4), nullable=True),
        sa.Column("reason_code", sa.String(80), nullable=True),
        sa.Column("explanation", sa.Text(), nullable=True),
        sa.Column("evidence", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_inventory_anomaly_date",
        "inventory_anomalies",
        ["branch_id", "business_date", "severity"]
    )


def downgrade():
    op.drop_table("inventory_anomalies")
    op.drop_table("production_batch_outputs")
    op.drop_table("production_batch_inputs")
    op.drop_table("production_batches")
    op.drop_table("production_recipe_items")
    op.drop_table("production_recipe_versions")
    op.drop_table("production_recipes")
    op.drop_table("recipe_items")
    op.drop_table("recipe_versions")
    op.drop_table("recipes")
    op.drop_table("inventory_confirmations")
    op.drop_table("inventory_ai_detections")
    op.drop_table("inventory_capture_images")
    op.drop_table("inventory_capture_sessions")
    op.drop_table("stock_count_items")
    op.drop_table("stock_counts")
    op.drop_table("inventory_transactions")
    op.drop_table("inventory_balances")
    op.drop_table("warehouses")
    op.drop_table("ingredient_packagings")
    op.drop_table("ingredient_aliases")
    op.drop_table("ingredients")
    op.drop_table("units")
