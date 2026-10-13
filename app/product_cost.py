from decimal import Decimal
from sqlalchemy import text

from app.cost_engine import D, ingredient_cost_at


def ingredient_average_cost(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
):
    value = conn.execute(
        text("""
            SELECT average_unit_cost
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).scalar_one_or_none()

    return D(value)


# THIP_HISTORICAL_PRODUCT_COST_V1
def active_recipe_cost(
    conn,
    *,
    warehouse_id: int,
    product_id: int,
    at_time,
):
    version = conn.execute(
        text("""
            SELECT
                rv.id,
                rv.version_no
            FROM recipe_versions rv
            JOIN recipes r
              ON r.id=rv.recipe_id
            WHERE r.product_id=:product_id
              AND rv.effective_from <= :at_time
              AND (
                    rv.effective_to IS NULL
                    OR rv.effective_to > :at_time
              )
            ORDER BY
                rv.effective_from DESC,
                rv.version_no DESC
            LIMIT 1
        """),
        {
            "product_id": product_id,
            "at_time": at_time,
        },
    ).mappings().first()

    if not version:
        return {
            "product_id": product_id,
            "recipe_version_id": None,
            "recipe_version_no": None,
            "total_cost": Decimal("0"),
            "complete_cost": False,
            "items": [],
        }

    rows = conn.execute(
        text("""
            SELECT
                ri.ingredient_id,
                i.name AS ingredient_name,
                ri.quantity,
                ri.unit_id,
                u.code AS recipe_unit,
                i.base_unit_id,
                bu.code AS base_unit
            FROM recipe_items ri
            JOIN ingredients i
              ON i.id=ri.ingredient_id
            JOIN units u
              ON u.id=ri.unit_id
            JOIN units bu
              ON bu.id=i.base_unit_id
            WHERE ri.recipe_version_id=:version_id
            ORDER BY ri.id
        """),
        {
            "version_id": version["id"],
        },
    ).mappings().all()

    items = []
    total_cost = Decimal("0")
    complete = True

    for row in rows:
        quantity = D(row["quantity"])

        if int(row["unit_id"]) == int(row["base_unit_id"]):
            base_quantity = quantity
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
                    "ingredient_id": row["ingredient_id"],
                    "unit_id": row["unit_id"],
                },
            ).scalar_one_or_none()

            if multiplier is None:
                base_quantity = Decimal("0")
                complete = False
            else:
                base_quantity = quantity * D(multiplier)

        avg_cost = ingredient_cost_at(
            conn,
            warehouse_id=warehouse_id,
            ingredient_id=row["ingredient_id"],
            at_time=at_time,
        )

        cost_exists = conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM ingredient_cost_history
                    WHERE warehouse_id=:warehouse_id
                      AND ingredient_id=:ingredient_id
                      AND effective_at <= :at_time
                )
            """),
            {
                "warehouse_id": warehouse_id,
                "ingredient_id": row["ingredient_id"],
                "at_time": at_time,
            },
        ).scalar_one()

        if not cost_exists:
            complete = False

        item_cost = base_quantity * avg_cost
        total_cost += item_cost

        items.append({
            "ingredient_id": int(row["ingredient_id"]),
            "ingredient_name": row["ingredient_name"],
            "recipe_quantity": quantity,
            "recipe_unit": row["recipe_unit"],
            "base_quantity": base_quantity,
            "base_unit": row["base_unit"],
            "average_unit_cost": avg_cost,
            "cost": item_cost,
        })

    return {
        "product_id": product_id,
        "recipe_version_id": int(version["id"]),
        "recipe_version_no": int(version["version_no"]),
        "total_cost": total_cost,
        "complete_cost": complete,
        "items": items,
    }
