from decimal import Decimal
from sqlalchemy import text
from fastapi import HTTPException


def _to_base_quantity(conn, ingredient_id, quantity, unit_id):
    ingredient = conn.execute(
        text("""
            SELECT base_unit_id
            FROM ingredients
            WHERE id=:ingredient_id
        """),
        {"ingredient_id": ingredient_id},
    ).mappings().first()

    if not ingredient:
        raise HTTPException(404, "Không tìm thấy nguyên liệu")

    if unit_id == ingredient["base_unit_id"]:
        return Decimal(str(quantity))

    pkg = conn.execute(
        text("""
            SELECT base_quantity
            FROM ingredient_packagings
            WHERE ingredient_id=:ingredient_id
              AND package_unit_id=:unit_id
              AND is_active=true
            LIMIT 1
        """),
        {
            "ingredient_id": ingredient_id,
            "unit_id": unit_id,
        },
    ).mappings().first()

    if not pkg:
        raise HTTPException(400, "Chưa có quy đổi đơn vị")

    return Decimal(str(quantity)) * Decimal(str(pkg["base_quantity"]))


def confirm_stock_count(
    conn,
    detection_id: int,
    user_id: int,
):
    d = conn.execute(
        text("""
            SELECT
                d.id,
                d.ingredient_id,
                d.detected_quantity,
                d.detected_unit_id,
                d.status,
                s.id AS capture_session_id,
                s.warehouse_id
            FROM inventory_ai_detections d
            JOIN inventory_capture_sessions s
              ON s.id=d.capture_session_id
            WHERE d.id=:id
            FOR UPDATE
        """),
        {"id": detection_id},
    ).mappings().first()

    if not d:
        raise HTTPException(404, "Không tìm thấy detection")

    if d["status"] == "confirmed":
        raise HTTPException(409, "Detection đã xác nhận")

    if d["detected_quantity"] is None:
        raise HTTPException(400, "Chưa có số lượng thực tế")

    actual_base = _to_base_quantity(
        conn,
        d["ingredient_id"],
        d["detected_quantity"],
        d["detected_unit_id"],
    )

    system_qty = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id": d["warehouse_id"],
            "ingredient_id": d["ingredient_id"],
        },
    ).scalar_one_or_none()

    system_qty = Decimal(str(system_qty or 0))
    variance = actual_base - system_qty

    stock_count_id = conn.execute(
        text("""
            INSERT INTO stock_counts (
                warehouse_id,
                status,
                count_type,
                confirmed_at,
                confirmed_by
            )
            VALUES (
                :warehouse_id,
                'confirmed',
                'daily',
                now(),
                :user_id
            )
            RETURNING id
        """),
        {
            "warehouse_id": d["warehouse_id"],
            "user_id": user_id,
        },
    ).scalar_one()

    item_id = conn.execute(
        text("""
            INSERT INTO stock_count_items (
                stock_count_id,
                ingredient_id,
                system_quantity,
                actual_quantity,
                variance_quantity,
                unit_id,
                confirmed_by,
                confirmed_at
            )
            SELECT
                :stock_count_id,
                :ingredient_id,
                :system_qty,
                :actual_qty,
                :variance,
                base_unit_id,
                :user_id,
                now()
            FROM ingredients
            WHERE id=:ingredient_id
            RETURNING id
        """),
        {
            "stock_count_id": stock_count_id,
            "ingredient_id": d["ingredient_id"],
            "system_qty": system_qty,
            "actual_qty": actual_base,
            "variance": variance,
            "user_id": user_id,
        },
    ).scalar_one()

    conn.execute(
        text("""
            UPDATE inventory_ai_detections
            SET status='confirmed'
            WHERE id=:id
        """),
        {"id": detection_id},
    )

    return {
        "stock_count_id": stock_count_id,
        "stock_count_item_id": item_id,
        "warehouse_id": d["warehouse_id"],
        "ingredient_id": d["ingredient_id"],
        "system_quantity": str(system_qty),
        "actual_quantity": str(actual_base),
        "variance_quantity": str(variance),
    }


def apply_stock_adjustment(conn, stock_count_item_id: int, user_id: int):
    item = conn.execute(
        text("""
            SELECT
                sci.id,
                sci.ingredient_id,
                sci.system_quantity,
                sci.actual_quantity,
                sci.variance_quantity,
                sc.warehouse_id
            FROM stock_count_items sci
            JOIN stock_counts sc ON sc.id=sci.stock_count_id
            WHERE sci.id=:id
            FOR UPDATE
        """),
        {"id": stock_count_item_id},
    ).mappings().first()

    if not item:
        raise HTTPException(404, "Không tìm thấy stock count item")

    exists = conn.execute(
        text("""
            SELECT id
            FROM inventory_transactions
            WHERE reference_type='STOCK_COUNT'
              AND reference_id=:ref
            LIMIT 1
        """),
        {"ref": str(stock_count_item_id)},
    ).scalar_one_or_none()

    if exists:
        raise HTTPException(409, "Kiểm kê này đã cấn tồn")

    variance = Decimal(str(item["variance_quantity"]))

    base_unit_id = conn.execute(
        text("""
            SELECT base_unit_id
            FROM ingredients
            WHERE id=:id
        """),
        {"id": item["ingredient_id"]},
    ).scalar_one()

    if variance != 0:
        conn.execute(
            text("""
                INSERT INTO inventory_transactions (
                    warehouse_id,
                    ingredient_id,
                    transaction_type,
                    quantity,
                    unit_id,
                    base_quantity,
                    reference_type,
                    reference_id,
                    created_by
                )
                VALUES (
                    :warehouse_id,
                    :ingredient_id,
                    'ADJUST',
                    :qty,
                    :unit_id,
                    :qty,
                    'STOCK_COUNT',
                    :ref,
                    :user_id
                )
            """),
            {
                "warehouse_id": item["warehouse_id"],
                "ingredient_id": item["ingredient_id"],
                "qty": variance,
                "unit_id": base_unit_id,
                "ref": str(stock_count_item_id),
                "user_id": user_id,
            },
        )

    conn.execute(
        text("""
            INSERT INTO inventory_balances (
                warehouse_id,
                ingredient_id,
                quantity,
                updated_at
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :actual,
                now()
            )
            ON CONFLICT (warehouse_id, ingredient_id)
            DO UPDATE SET
                quantity=:actual,
                updated_at=now()
        """),
        {
            "warehouse_id": item["warehouse_id"],
            "ingredient_id": item["ingredient_id"],
            "actual": item["actual_quantity"],
        },
    )

    return {
        "before": str(item["system_quantity"]),
        "after": str(item["actual_quantity"]),
        "variance": str(item["variance_quantity"]),
    }
