from decimal import Decimal

from sqlalchemy import text

from app.cost_engine import (
    D,
    receive_purchase,
)


def purchase_preview(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    quantity,
    unit_id: int,
    unit_price,
):
    quantity = D(quantity)
    unit_price = D(unit_price)

    if quantity <= 0:
        raise ValueError(
            "Số lượng nhập phải lớn hơn 0."
        )

    if unit_price < 0:
        raise ValueError(
            "Đơn giá không được âm."
        )

    ingredient = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                i.base_unit_id,
                bu.code AS base_unit
            FROM ingredients i
            JOIN units bu
              ON bu.id=i.base_unit_id
            WHERE i.id=:ingredient_id
              AND i.is_active=true
        """),
        {
            "ingredient_id": ingredient_id,
        },
    ).mappings().first()

    if not ingredient:
        raise ValueError(
            "Không tìm thấy nguyên liệu."
        )

    unit = conn.execute(
        text("""
            SELECT id, code, name
            FROM units
            WHERE id=:unit_id
        """),
        {
            "unit_id": unit_id,
        },
    ).mappings().first()

    if not unit:
        raise ValueError(
            "Không tìm thấy đơn vị nhập."
        )

    if int(unit_id) == int(
        ingredient["base_unit_id"]
    ):
        multiplier = Decimal("1")
    else:
        multiplier = conn.execute(
            text("""
                SELECT base_quantity
                FROM ingredient_packagings
                WHERE ingredient_id=:ingredient_id
                  AND package_unit_id=:unit_id
                  AND is_active=true
                ORDER BY id DESC
                LIMIT 1
            """),
            {
                "ingredient_id": ingredient_id,
                "unit_id": unit_id,
            },
        ).scalar_one_or_none()

        if multiplier is None:
            raise ValueError(
                "Chưa cấu hình quy đổi đơn vị."
            )

        multiplier = D(multiplier)

    base_quantity = (
        quantity * multiplier
    )

    total_cost = (
        quantity * unit_price
    )

    purchase_base_cost = (
        total_cost / base_quantity
    )

    old = conn.execute(
        text("""
            SELECT
                quantity,
                inventory_value,
                average_unit_cost
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).mappings().first()

    old_quantity = (
        D(old["quantity"])
        if old
        else Decimal("0")
    )

    old_value = (
        D(old["inventory_value"])
        if old
        else Decimal("0")
    )

    old_average = (
        D(old["average_unit_cost"])
        if old
        else Decimal("0")
    )

    new_quantity = (
        old_quantity + base_quantity
    )

    new_value = (
        old_value + total_cost
    )

    if new_quantity > 0:
        new_average = (
            new_value / new_quantity
        )
    else:
        new_average = Decimal("0")

    return {
        "ingredient_id":
            int(ingredient["id"]),

        "ingredient_name":
            ingredient["name"],

        "quantity":
            quantity,

        "unit_id":
            int(unit["id"]),

        "unit_code":
            unit["code"],

        "unit_price":
            unit_price,

        "multiplier":
            multiplier,

        "base_quantity":
            base_quantity,

        "base_unit":
            ingredient["base_unit"],

        "total_cost":
            total_cost,

        "purchase_base_cost":
            purchase_base_cost,

        "old_quantity":
            old_quantity,

        "old_value":
            old_value,

        "old_average":
            old_average,

        "new_quantity":
            new_quantity,

        "new_value":
            new_value,

        "new_average":
            new_average,
    }


def receive_purchase_safe(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    quantity,
    unit_id: int,
    unit_price,
    supplier_name=None,
    invoice_no=None,
    note=None,
    created_by=None,
):
    preview = purchase_preview(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
        quantity=quantity,
        unit_id=unit_id,
        unit_price=unit_price,
    )

    result = receive_purchase(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
        quantity=quantity,
        unit_id=unit_id,
        unit_price=unit_price,
        supplier_name=supplier_name,
        invoice_no=invoice_no,
        note=note,
        created_by=created_by,
    )

    return {
        "preview": preview,
        "result": result,
    }


def list_recent_purchases(
    conn,
    *,
    warehouse_id: int,
    limit: int = 20,
):
    rows = conn.execute(
        text("""
            SELECT
                pr.id AS receipt_id,
                pr.received_at,
                pr.supplier_name,
                pr.invoice_no,

                pri.id AS item_id,
                pri.ingredient_id,
                i.name AS ingredient_name,

                pri.quantity,
                u.code AS unit_code,
                pri.unit_price,
                pri.base_quantity,
                bu.code AS base_unit,
                pri.base_unit_cost,
                pri.total_cost

            FROM purchase_receipts pr

            JOIN purchase_receipt_items pri
              ON pri.purchase_receipt_id=pr.id

            JOIN ingredients i
              ON i.id=pri.ingredient_id

            JOIN units u
              ON u.id=pri.unit_id

            JOIN units bu
              ON bu.id=i.base_unit_id

            WHERE pr.warehouse_id=:warehouse_id

            ORDER BY
                pr.received_at DESC,
                pri.id DESC

            LIMIT :limit
        """),
        {
            "warehouse_id": warehouse_id,
            "limit": limit,
        },
    ).mappings().all()

    return [
        dict(row)
        for row in rows
    ]
