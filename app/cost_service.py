from decimal import Decimal
from sqlalchemy import text

from app.cost_engine import (
    D,
    packaging_multiplier,
    get_cost_balance,
    receive_purchase,
)


def initialize_opening_cost(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    unit_cost,
    created_by: int | None = None,
    note: str | None = None,
):
    """
    Khởi tạo GIÁ VỐN cho lượng tồn hiện tại.

    Không thay đổi quantity inventory_balances.
    Không tạo inventory transaction.
    Chỉ tạo cost balance + audit cost history.

    unit_cost là giá trên BASE UNIT.
    Ví dụ syrup base unit ML:
        100 = 100đ / ML
    """

    unit_cost = D(unit_cost)

    if unit_cost < 0:
        raise ValueError("Giá vốn không được âm")

    inventory_qty = D(
        conn.execute(
            text("""
                SELECT quantity
                FROM inventory_balances
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
            """),
            {
                "warehouse_id": warehouse_id,
                "ingredient_id": ingredient_id,
            },
        ).scalar_one_or_none()
    )

    if inventory_qty < 0:
        raise ValueError(
            "Không thể khởi tạo giá vốn khi tồn kho âm"
        )

    existing = conn.execute(
        text("""
            SELECT
                quantity,
                inventory_value,
                average_unit_cost
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
            FOR UPDATE
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).mappings().first()

    if existing:
        existing_qty = D(existing["quantity"])
        existing_value = D(existing["inventory_value"])

        if existing_qty != 0 or existing_value != 0:
            raise ValueError(
                "Nguyên liệu đã có giá vốn. "
                "Không được khởi tạo tồn đầu lần nữa."
            )

    inventory_value = inventory_qty * unit_cost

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
            "quantity": inventory_qty,
            "inventory_value": inventory_value,
            "average_unit_cost": unit_cost,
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
                NULL,
                'OPENING_COST',
                :quantity,
                :unit_cost,
                :inventory_value,
                0,
                :quantity,
                0,
                :inventory_value,
                0,
                :unit_cost,
                'OPENING_COST',
                :reference_id,
                :created_by
            )
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "quantity": inventory_qty,
            "unit_cost": unit_cost,
            "inventory_value": inventory_value,
            "reference_id": note or "INITIAL_COST",
            "created_by": created_by,
        },
    )

    return {
        "warehouse_id": warehouse_id,
        "ingredient_id": ingredient_id,
        "quantity": str(inventory_qty),
        "unit_cost": str(unit_cost),
        "inventory_value": str(inventory_value),
    }


def initialize_opening_cost_by_package(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    package_unit_id: int,
    package_price,
    created_by: int | None = None,
    note: str | None = None,
):
    """
    Cho phép nhập giá dễ hiểu theo bao bì.

    Ví dụ:
        1 CHAI = 520 ML
        giá chai = 52.000đ

    => base unit cost = 100đ / ML
    """

    package_price = D(package_price)

    if package_price < 0:
        raise ValueError("Giá bao bì không được âm")

    multiplier = packaging_multiplier(
        conn,
        ingredient_id=ingredient_id,
        unit_id=package_unit_id,
    )

    if multiplier <= 0:
        raise ValueError("Quy cách bao bì không hợp lệ")

    base_unit_cost = package_price / multiplier

    result = initialize_opening_cost(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
        unit_cost=base_unit_cost,
        created_by=created_by,
        note=note,
    )

    result["package_price"] = str(package_price)
    result["package_base_quantity"] = str(multiplier)

    return result


def cost_inventory_status(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                i.id AS ingredient_id,
                i.name AS ingredient_name,
                u.code AS base_unit,
                COALESCE(ib.quantity, 0) AS inventory_quantity,
                COALESCE(cb.quantity, 0) AS cost_quantity,
                COALESCE(cb.inventory_value, 0) AS inventory_value,
                COALESCE(cb.average_unit_cost, 0) AS average_unit_cost
            FROM ingredients i
            JOIN units u
              ON u.id=i.base_unit_id
            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=:warehouse_id
            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=:warehouse_id
            WHERE i.id=:ingredient_id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError("Không tìm thấy nguyên liệu")

    result = dict(row)

    result["quantity_match"] = (
        D(result["inventory_quantity"])
        == D(result["cost_quantity"])
    )

    return result


def purchase_ingredient(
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
    """
    Wrapper nhập hàng có bảo vệ.

    Nếu kho đã có tồn nhưng chưa khởi tạo cost balance,
    không cho nhập hàng để tránh tính average sai.
    """

    inventory_qty = D(
        conn.execute(
            text("""
                SELECT quantity
                FROM inventory_balances
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
            """),
            {
                "warehouse_id": warehouse_id,
                "ingredient_id": ingredient_id,
            },
        ).scalar_one_or_none()
    )

    cost_exists = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM ingredient_cost_balances
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
            )
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).scalar_one()

    if inventory_qty > 0 and not cost_exists:
        raise ValueError(
            "Kho đang có tồn nhưng chưa khởi tạo giá vốn tồn đầu."
        )

    return receive_purchase(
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
