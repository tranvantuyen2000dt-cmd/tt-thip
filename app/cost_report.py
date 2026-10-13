from decimal import Decimal
from sqlalchemy import text

from app.cost_engine import D


def ingredient_cost_report(
    conn,
    *,
    warehouse_id: int,
):
    rows = conn.execute(
        text("""
            SELECT
                i.id AS ingredient_id,
                i.name AS ingredient_name,
                u.code AS unit_code,

                COALESCE(
                    ib.quantity,
                    0
                ) AS inventory_quantity,

                COALESCE(
                    cb.quantity,
                    0
                ) AS cost_quantity,

                COALESCE(
                    cb.average_unit_cost,
                    0
                ) AS average_unit_cost,

                COALESCE(
                    cb.inventory_value,
                    0
                ) AS inventory_value

            FROM ingredients i

            JOIN units u
              ON u.id=i.base_unit_id

            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=:warehouse_id

            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=:warehouse_id

            WHERE i.is_active=true

            ORDER BY i.name
        """),
        {
            "warehouse_id": warehouse_id,
        },
    ).mappings().all()

    result = []

    for row in rows:
        item = dict(row)

        inventory_qty = D(
            item["inventory_quantity"]
        )

        cost_qty = D(
            item["cost_quantity"]
        )

        item["quantity_match"] = (
            inventory_qty == cost_qty
        )

        result.append(item)

    return result


def total_inventory_value(
    conn,
    *,
    warehouse_id: int,
):
    return D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(inventory_value),
                    0
                )
                FROM ingredient_cost_balances
                WHERE warehouse_id=:warehouse_id
            """),
            {
                "warehouse_id": warehouse_id,
            },
        ).scalar_one()
    )
