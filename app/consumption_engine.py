from datetime import datetime
from decimal import Decimal
from sqlalchemy import text
from fastapi import HTTPException

from app.recipe_engine import recipe_for_datetime


def theoretical_consumption_for_range(
    conn,
    branch_id: int,
    start_time: datetime,
    end_time: datetime,
):
    items = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.product_id,
                oi.variant_id,
                oi.quantity,
                oi.created_at,
                oi.status,
                o.id AS order_id
            FROM order_items oi
            JOIN orders o ON o.id=oi.order_id
            WHERE o.branch_id=:branch_id
              AND oi.created_at >= :start_time
              AND oi.created_at < :end_time
              AND oi.status NOT IN ('cancelled', 'void')
            ORDER BY oi.created_at
        """),
        {
            "branch_id": branch_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    totals = {}

    for item in items:
        recipe = recipe_for_datetime(
            conn,
            product_id=item["product_id"],
            variant_id=item["variant_id"],
            at_time=item["created_at"],
        )

        sold_qty = Decimal(str(item["quantity"]))

        for ri in recipe["items"]:
            ingredient_id = ri["ingredient_id"]
            recipe_qty = Decimal(str(ri["quantity"]))
            waste_percent = Decimal(str(ri["waste_percent"] or 0))

            theoretical = sold_qty * recipe_qty
            with_waste = theoretical * (
                Decimal("1") + waste_percent / Decimal("100")
            )

            key = ingredient_id

            if key not in totals:
                totals[key] = {
                    "ingredient_id": ingredient_id,
                    "ingredient_name": ri["ingredient_name"],
                    "unit_id": ri["unit_id"],
                    "unit_code": ri["unit_code"],
                    "quantity": Decimal("0"),
                }

            totals[key]["quantity"] += with_waste

    result = []

    for row in totals.values():
        result.append({
            **row,
            "quantity": str(row["quantity"]),
        })

    return result
