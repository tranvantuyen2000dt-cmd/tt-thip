from decimal import Decimal
from sqlalchemy import text
from fastapi import HTTPException


def confirm_inventory_detection(
    conn,
    detection_id: int,
    ingredient_id: int,
    quantity: Decimal,
    unit_id: int,
    user_id: int,
):
    detection = conn.execute(
        text("""
            SELECT
                d.id,
                d.capture_session_id,
                d.status,
                s.warehouse_id,
                s.capture_type
            FROM inventory_ai_detections d
            JOIN inventory_capture_sessions s
              ON s.id = d.capture_session_id
            WHERE d.id = :detection_id
            FOR UPDATE
        """),
        {"detection_id": detection_id},
    ).mappings().first()

    if not detection:
        raise HTTPException(404, "Không tìm thấy AI detection")

    if detection["status"] == "confirmed":
        raise HTTPException(409, "Detection này đã được xác nhận")

    ingredient = conn.execute(
        text("""
            SELECT id, base_unit_id
            FROM ingredients
            WHERE id = :ingredient_id
              AND is_active = true
        """),
        {"ingredient_id": ingredient_id},
    ).mappings().first()

    if not ingredient:
        raise HTTPException(404, "Không tìm thấy nguyên liệu")

    if unit_id != ingredient["base_unit_id"]:
        packaging = conn.execute(
            text("""
                SELECT base_quantity
                FROM ingredient_packagings
                WHERE ingredient_id = :ingredient_id
                  AND package_unit_id = :unit_id
                  AND is_active = true
                LIMIT 1
            """),
            {
                "ingredient_id": ingredient_id,
                "unit_id": unit_id,
            },
        ).mappings().first()

        if not packaging:
            raise HTTPException(
                400,
                "Chưa có quy đổi đơn vị cho nguyên liệu này"
            )

        base_quantity = quantity * Decimal(str(packaging["base_quantity"]))
    else:
        base_quantity = quantity

    capture_type = detection["capture_type"].lower()

    if capture_type in ("out", "export", "stock_out"):
        signed_base_quantity = -abs(base_quantity)
        transaction_type = "OUT"

    elif capture_type in ("in", "import", "stock_in"):
        signed_base_quantity = abs(base_quantity)
        transaction_type = "IN"

    else:
        raise HTTPException(
            400,
            f"capture_type chưa hỗ trợ: {capture_type}"
        )

    warehouse_id = detection["warehouse_id"]

    current = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id = :warehouse_id
              AND ingredient_id = :ingredient_id
            FOR UPDATE
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).scalar_one_or_none()

    current = Decimal(str(current or 0))
    new_balance = current + signed_base_quantity

    if new_balance < 0:
        raise HTTPException(
            409,
            f"Tồn kho không đủ. Hiện có {current}, cần xuất {abs(signed_base_quantity)}"
        )

    tx_id = conn.execute(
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
                :transaction_type,
                :quantity,
                :unit_id,
                :base_quantity,
                'AI_CAPTURE',
                :reference_id,
                :user_id
            )
            RETURNING id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "transaction_type": transaction_type,
            "quantity": quantity,
            "unit_id": unit_id,
            "base_quantity": signed_base_quantity,
            "reference_id": str(detection_id),
            "user_id": user_id,
        },
    ).scalar_one()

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
                :quantity,
                now()
            )
            ON CONFLICT (warehouse_id, ingredient_id)
            DO UPDATE SET
                quantity = EXCLUDED.quantity,
                updated_at = now()
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "quantity": new_balance,
        },
    )

    confirmation_id = conn.execute(
        text("""
            INSERT INTO inventory_confirmations (
                detection_id,
                confirmed_ingredient_id,
                confirmed_quantity,
                confirmed_unit_id,
                inventory_transaction_id,
                confirmed_by
            )
            VALUES (
                :detection_id,
                :ingredient_id,
                :quantity,
                :unit_id,
                :tx_id,
                :user_id
            )
            RETURNING id
        """),
        {
            "detection_id": detection_id,
            "ingredient_id": ingredient_id,
            "quantity": quantity,
            "unit_id": unit_id,
            "tx_id": tx_id,
            "user_id": user_id,
        },
    ).scalar_one()

    conn.execute(
        text("""
            UPDATE inventory_ai_detections
            SET status = 'confirmed'
            WHERE id = :detection_id
        """),
        {"detection_id": detection_id},
    )

    return {
        "confirmation_id": confirmation_id,
        "inventory_transaction_id": tx_id,
        "warehouse_id": warehouse_id,
        "ingredient_id": ingredient_id,
        "balance_before": str(current),
        "balance_after": str(new_balance),
        "transaction_type": transaction_type,
    }
