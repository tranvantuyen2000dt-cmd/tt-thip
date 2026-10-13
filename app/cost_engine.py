from decimal import Decimal
from sqlalchemy import text


def D(value):
    return Decimal(str(value or 0))


def packaging_multiplier(
    conn,
    *,
    ingredient_id: int,
    unit_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                i.base_unit_id,
                ip.base_quantity
            FROM ingredients i
            LEFT JOIN ingredient_packagings ip
              ON ip.ingredient_id=i.id
             AND ip.package_unit_id=:unit_id
             AND ip.is_active=true
            WHERE i.id=:ingredient_id
            ORDER BY ip.id DESC NULLS LAST
            LIMIT 1
        """),
        {
            "ingredient_id": ingredient_id,
            "unit_id": unit_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError("Không tìm thấy nguyên liệu")

    if int(row["base_unit_id"]) == int(unit_id):
        return Decimal("1")

    if row["base_quantity"] is None:
        raise ValueError(
            "Chưa cấu hình quy đổi đơn vị cho nguyên liệu"
        )

    return D(row["base_quantity"])


def get_cost_balance(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    for_update: bool = False,
):
    suffix = " FOR UPDATE" if for_update else ""

    row = conn.execute(
        text(f"""
            SELECT
                warehouse_id,
                ingredient_id,
                quantity,
                inventory_value,
                average_unit_cost,
                updated_at
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
            {suffix}
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).mappings().first()

    if row:
        return dict(row)

    return {
        "warehouse_id": warehouse_id,
        "ingredient_id": ingredient_id,
        "quantity": Decimal("0"),
        "inventory_value": Decimal("0"),
        "average_unit_cost": Decimal("0"),
        "updated_at": None,
    }


def receive_purchase(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    quantity,
    unit_id: int,
    unit_price,
    supplier_name: str | None = None,
    invoice_no: str | None = None,
    note: str | None = None,
    created_by: int | None = None,
):
    quantity = D(quantity)
    unit_price = D(unit_price)

    if quantity <= 0:
        raise ValueError("Số lượng nhập phải lớn hơn 0")

    if unit_price < 0:
        raise ValueError("Đơn giá không được âm")

    multiplier = packaging_multiplier(
        conn,
        ingredient_id=ingredient_id,
        unit_id=unit_id,
    )

    base_quantity = quantity * multiplier
    total_cost = quantity * unit_price

    if base_quantity <= 0:
        raise ValueError("Base quantity không hợp lệ")

    base_unit_cost = total_cost / base_quantity

    receipt_id = conn.execute(
        text("""
            INSERT INTO purchase_receipts (
                warehouse_id,
                supplier_name,
                invoice_no,
                note,
                created_by
            )
            VALUES (
                :warehouse_id,
                :supplier_name,
                :invoice_no,
                :note,
                :created_by
            )
            RETURNING id
        """),
        {
            "warehouse_id": warehouse_id,
            "supplier_name": supplier_name,
            "invoice_no": invoice_no,
            "note": note,
            "created_by": created_by,
        },
    ).scalar_one()

    receipt_item_id = conn.execute(
        text("""
            INSERT INTO purchase_receipt_items (
                purchase_receipt_id,
                ingredient_id,
                quantity,
                unit_id,
                base_quantity,
                unit_price,
                total_cost,
                base_unit_cost
            )
            VALUES (
                :receipt_id,
                :ingredient_id,
                :quantity,
                :unit_id,
                :base_quantity,
                :unit_price,
                :total_cost,
                :base_unit_cost
            )
            RETURNING id
        """),
        {
            "receipt_id": receipt_id,
            "ingredient_id": ingredient_id,
            "quantity": quantity,
            "unit_id": unit_id,
            "base_quantity": base_quantity,
            "unit_price": unit_price,
            "total_cost": total_cost,
            "base_unit_cost": base_unit_cost,
        },
    ).scalar_one()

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
                note,
                created_by
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                'IN',
                :quantity,
                :unit_id,
                :base_quantity,
                'PURCHASE_RECEIPT',
                :reference_id,
                :note,
                :created_by
            )
            RETURNING id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "quantity": quantity,
            "unit_id": unit_id,
            "base_quantity": base_quantity,
            "reference_id": str(receipt_item_id),
            "note": note,
            "created_by": created_by,
        },
    ).scalar_one()

    # Ledger lượng hiện hữu.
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
                :base_quantity,
                now()
            )

            ON CONFLICT (
                warehouse_id,
                ingredient_id
            )
            DO UPDATE SET
                quantity =
                    inventory_balances.quantity
                    + EXCLUDED.quantity,
                updated_at=now()
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "base_quantity": base_quantity,
        },
    )

    old = get_cost_balance(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
        for_update=True,
    )

    old_qty = D(old["quantity"])
    old_value = D(old["inventory_value"])
    old_avg = D(old["average_unit_cost"])

    new_qty = old_qty + base_quantity
    new_value = old_value + total_cost

    new_avg = (
        new_value / new_qty
        if new_qty > 0
        else Decimal("0")
    )

    conn.execute(
        text("""
            INSERT INTO ingredient_cost_balances (
                warehouse_id,
                ingredient_id,
                quantity,
                inventory_value,
                average_unit_cost,
                updated_at
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :quantity,
                :inventory_value,
                :average_unit_cost,
                now()
            )

            ON CONFLICT (
                warehouse_id,
                ingredient_id
            )
            DO UPDATE SET
                quantity=EXCLUDED.quantity,
                inventory_value=EXCLUDED.inventory_value,
                average_unit_cost=EXCLUDED.average_unit_cost,
                updated_at=now()
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "quantity": new_qty,
            "inventory_value": new_value,
            "average_unit_cost": new_avg,
        },
    )

    conn.execute(
        text("""
            INSERT INTO ingredient_cost_history (
                warehouse_id,
                ingredient_id,
                transaction_id,
                event_type,
                base_quantity,
                unit_cost,
                total_cost,
                quantity_before,
                quantity_after,
                value_before,
                value_after,
                average_cost_before,
                average_cost_after,
                reference_type,
                reference_id,
                created_by
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :transaction_id,
                'PURCHASE_IN',
                :base_quantity,
                :unit_cost,
                :total_cost,
                :quantity_before,
                :quantity_after,
                :value_before,
                :value_after,
                :average_cost_before,
                :average_cost_after,
                'PURCHASE_RECEIPT',
                :reference_id,
                :created_by
            )
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "transaction_id": tx_id,
            "base_quantity": base_quantity,
            "unit_cost": base_unit_cost,
            "total_cost": total_cost,
            "quantity_before": old_qty,
            "quantity_after": new_qty,
            "value_before": old_value,
            "value_after": new_value,
            "average_cost_before": old_avg,
            "average_cost_after": new_avg,
            "reference_id": str(receipt_item_id),
            "created_by": created_by,
        },
    )

    return {
        "receipt_id": receipt_id,
        "receipt_item_id": receipt_item_id,
        "transaction_id": tx_id,
        "quantity": str(quantity),
        "base_quantity": str(base_quantity),
        "total_cost": str(total_cost),
        "base_unit_cost": str(base_unit_cost),
        "average_unit_cost": str(new_avg),
        "cost_quantity": str(new_qty),
        "inventory_value": str(new_value),
    }


def current_unit_cost(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
):
    row = get_cost_balance(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
    )

    return D(row["average_unit_cost"])


def ingredient_cost_at(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    at_time,
):
    cost = conn.execute(
        text("""
            SELECT average_cost_after
            FROM ingredient_cost_history
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
              AND effective_at <= :at_time
            ORDER BY effective_at DESC, id DESC
            LIMIT 1
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "at_time": at_time,
        },
    ).scalar_one_or_none()

    return D(cost)
