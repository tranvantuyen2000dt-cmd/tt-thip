from decimal import Decimal
from datetime import datetime
from sqlalchemy import text
from fastapi import HTTPException


def create_recipe_version(
    conn,
    product_id: int,
    name: str,
    effective_from: datetime,
    items: list[dict],
    user_id: int | None = None,
    reason: str | None = None,
    variant_id: int | None = None,
):
    product = conn.execute(
        text("""
            SELECT id
            FROM products
            WHERE id=:product_id
              AND is_active=true
        """),
        {"product_id": product_id},
    ).scalar_one_or_none()

    if not product:
        raise HTTPException(404, "Không tìm thấy món")

    recipe = conn.execute(
        text("""
            SELECT id
            FROM recipes
            WHERE product_id=:product_id
              AND (
                    variant_id=:variant_id
                    OR (variant_id IS NULL AND :variant_id IS NULL)
                  )
            ORDER BY id
            LIMIT 1
        """),
        {
            "product_id": product_id,
            "variant_id": variant_id,
        },
    ).scalar_one_or_none()

    if not recipe:
        recipe = conn.execute(
            text("""
                INSERT INTO recipes (
                    product_id,
                    variant_id,
                    name,
                    is_active
                )
                VALUES (
                    :product_id,
                    :variant_id,
                    :name,
                    true
                )
                RETURNING id
            """),
            {
                "product_id": product_id,
                "variant_id": variant_id,
                "name": name,
            },
        ).scalar_one()

    # Khóa các version của recipe để tránh tạo trùng khi có 2 request cùng lúc.
    versions = conn.execute(
        text("""
            SELECT id, version_no, effective_from, effective_to
            FROM recipe_versions
            WHERE recipe_id=:recipe_id
            ORDER BY version_no
            FOR UPDATE
        """),
        {"recipe_id": recipe},
    ).mappings().all()

    # Không cho tạo version có effective_from trùng hẳn một version khác.
    for v in versions:
        if v["effective_from"] == effective_from:
            raise HTTPException(
                409,
                "Đã có công thức bắt đầu tại thời điểm này"
            )

    next_version = max([v["version_no"] for v in versions], default=0) + 1

    # Nếu version hiện tại kéo dài qua effective_from mới, đóng nó lại.
    conn.execute(
        text("""
            UPDATE recipe_versions
            SET effective_to=:effective_from
            WHERE recipe_id=:recipe_id
              AND effective_from < :effective_from
              AND (
                    effective_to IS NULL
                    OR effective_to > :effective_from
                  )
        """),
        {
            "recipe_id": recipe,
            "effective_from": effective_from,
        },
    )

    # Nếu đang backdate, lấy thời điểm version tiếp theo làm effective_to.
    next_start = conn.execute(
        text("""
            SELECT min(effective_from)
            FROM recipe_versions
            WHERE recipe_id=:recipe_id
              AND effective_from > :effective_from
        """),
        {
            "recipe_id": recipe,
            "effective_from": effective_from,
        },
    ).scalar_one_or_none()

    version_id = conn.execute(
        text("""
            INSERT INTO recipe_versions (
                recipe_id,
                version_no,
                effective_from,
                effective_to,
                reason,
                created_by
            )
            VALUES (
                :recipe_id,
                :version_no,
                :effective_from,
                :effective_to,
                :reason,
                :user_id
            )
            RETURNING id
        """),
        {
            "recipe_id": recipe,
            "version_no": next_version,
            "effective_from": effective_from,
            "effective_to": next_start,
            "reason": reason,
            "user_id": user_id,
        },
    ).scalar_one()

    for item in items:
        ingredient = conn.execute(
            text("""
                SELECT id, base_unit_id
                FROM ingredients
                WHERE id=:ingredient_id
                  AND is_active=true
            """),
            {"ingredient_id": item["ingredient_id"]},
        ).mappings().first()

        if not ingredient:
            raise HTTPException(
                404,
                f"Không tìm thấy nguyên liệu #{item['ingredient_id']}"
            )

        conn.execute(
            text("""
                INSERT INTO recipe_items (
                    recipe_version_id,
                    ingredient_id,
                    quantity,
                    unit_id,
                    waste_percent
                )
                VALUES (
                    :version_id,
                    :ingredient_id,
                    :quantity,
                    :unit_id,
                    :waste_percent
                )
            """),
            {
                "version_id": version_id,
                "ingredient_id": item["ingredient_id"],
                "quantity": Decimal(str(item["quantity"])),
                "unit_id": item.get("unit_id") or ingredient["base_unit_id"],
                "waste_percent": Decimal(str(item.get("waste_percent", 0))),
            },
        )

    return {
        "recipe_id": recipe,
        "recipe_version_id": version_id,
        "version_no": next_version,
        "effective_from": effective_from.isoformat(),
        "effective_to": next_start.isoformat() if next_start else None,
    }


def recipe_for_datetime(
    conn,
    product_id: int,
    at_time: datetime,
    variant_id: int | None = None,
):
    version = conn.execute(
        text("""
            SELECT
                r.id AS recipe_id,
                rv.id AS recipe_version_id,
                rv.version_no,
                rv.effective_from,
                rv.effective_to
            FROM recipes r
            JOIN recipe_versions rv ON rv.recipe_id=r.id
            WHERE r.product_id=:product_id
              AND (
                    r.variant_id=:variant_id
                    OR (r.variant_id IS NULL AND :variant_id IS NULL)
                  )
              AND rv.effective_from <= :at_time
              AND (
                    rv.effective_to IS NULL
                    OR rv.effective_to > :at_time
                  )
            ORDER BY rv.effective_from DESC
            LIMIT 1
        """),
        {
            "product_id": product_id,
            "variant_id": variant_id,
            "at_time": at_time,
        },
    ).mappings().first()

    if not version:
        raise HTTPException(
            404,
            "Không có công thức hiệu lực tại thời điểm này"
        )

    items = conn.execute(
        text("""
            SELECT
                ri.ingredient_id,
                i.name AS ingredient_name,
                ri.quantity,
                ri.unit_id,
                u.code AS unit_code,
                ri.waste_percent
            FROM recipe_items ri
            JOIN ingredients i ON i.id=ri.ingredient_id
            JOIN units u ON u.id=ri.unit_id
            WHERE ri.recipe_version_id=:version_id
            ORDER BY ri.id
        """),
        {"version_id": version["recipe_version_id"]},
    ).mappings().all()

    return {
        **dict(version),
        "items": [dict(x) for x in items],
    }
