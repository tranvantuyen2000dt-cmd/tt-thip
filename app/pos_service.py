from collections import defaultdict
from decimal import Decimal

from sqlalchemy import text

from app.cost_engine import D
from app.cost_posting import (
    post_inventory_transaction_cost,
)
from app.identity import (
    user_has_permission,
)


POS_SOURCE = "POS_V1"


def _actor(
    conn,
    *,
    actor_user_id: int,
    permission_code: str,
    branch_id: int,
):
    user = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:id
        """),
        {
            "id": actor_user_id,
        },
    ).mappings().first()

    if not user:
        raise PermissionError(
            "Không tìm thấy tài khoản THIP."
        )

    if user["status"] != "active":
        raise PermissionError(
            "Tài khoản đang bị khóa."
        )

    if not user_has_permission(
        conn,
        user_id=actor_user_id,
        permission_code=permission_code,
        branch_id=branch_id,
    ):
        raise PermissionError(
            "Không có quyền "
            + permission_code
        )

    return user


def _audit(
    conn,
    *,
    actor,
    branch_id,
    action,
    entity_type,
    entity_id,
    before=None,
    after=None,
):
    import json

    conn.execute(
        text("""
            INSERT INTO audit_logs (
                organization_id,
                branch_id,
                user_id,
                action,
                entity_type,
                entity_id,
                before_data,
                after_data
            )
            VALUES (
                :organization_id,
                :branch_id,
                :user_id,
                :action,
                :entity_type,
                :entity_id,
                CAST(:before_data AS JSON),
                CAST(:after_data AS JSON)
            )
        """),
        {
            "organization_id":
                actor["organization_id"],
            "branch_id":
                branch_id,
            "user_id":
                actor["id"],
            "action":
                action,
            "entity_type":
                entity_type,
            "entity_id":
                str(entity_id),
            "before_data":
                (
                    json.dumps(
                        before,
                        ensure_ascii=False,
                        default=str,
                    )
                    if before is not None
                    else None
                ),
            "after_data":
                (
                    json.dumps(
                        after,
                        ensure_ascii=False,
                        default=str,
                    )
                    if after is not None
                    else None
                ),
        },
    )


def _validate_warehouse(
    conn,
    *,
    warehouse_id: int,
    branch_id: int,
):
    row = conn.execute(
        text("""
            SELECT id
            FROM warehouses
            WHERE id=:warehouse_id
              AND branch_id=:branch_id
        """),
        {
            "warehouse_id":
                warehouse_id,
            "branch_id":
                branch_id,
        },
    ).scalar_one_or_none()

    if row is None:
        raise ValueError(
            "Kho không thuộc chi nhánh của đơn."
        )


def _base_factor(
    conn,
    *,
    ingredient_id: int,
    unit_id: int,
):
    row = conn.execute(
        text("""
            SELECT base_unit_id
            FROM ingredients
            WHERE id=:ingredient_id
        """),
        {
            "ingredient_id":
                ingredient_id,
        },
    ).scalar_one_or_none()

    if row is None:
        raise ValueError(
            f"Nguyên liệu #{ingredient_id} không tồn tại."
        )

    if int(row) == int(unit_id):
        return Decimal("1"), int(row)

    packaging = conn.execute(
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
            "ingredient_id":
                ingredient_id,
            "unit_id":
                unit_id,
        },
    ).scalar_one_or_none()

    if packaging is None:
        raise ValueError(
            "Không quy đổi được đơn vị recipe "
            f"cho nguyên liệu #{ingredient_id}."
        )

    return D(packaging), int(row)


def _active_recipe(
    conn,
    *,
    product_id: int,
    variant_id,
    at_time,
):
    # ---------------------------------------------------------
    # PostgreSQL không suy ra kiểu của NULL bind trong:
    # ambiguous NULL bind predicate
    #
    # Vì vậy tách hẳn 2 nhánh:
    # - Không variant -> recipe.variant_id IS NULL
    # - Có variant -> ưu tiên exact variant, fallback base recipe
    # ---------------------------------------------------------

    if variant_id is None:

        recipe = conn.execute(
            text("""
                SELECT
                    id,
                    product_id,
                    variant_id
                FROM recipes
                WHERE product_id=:product_id
                  AND is_active=true
                  AND variant_id IS NULL
                ORDER BY id DESC
                LIMIT 1
            """),
            {
                "product_id":
                    product_id,
            },
        ).mappings().first()

    else:

        recipe = conn.execute(
            text("""
                SELECT
                    id,
                    product_id,
                    variant_id
                FROM recipes
                WHERE product_id=:product_id
                  AND is_active=true
                  AND (
                        variant_id=
                            CAST(
                                :variant_id
                                AS BIGINT
                            )
                        OR variant_id IS NULL
                  )
                ORDER BY
                    CASE
                        WHEN variant_id=
                            CAST(
                                :variant_id
                                AS BIGINT
                            )
                        THEN 0
                        ELSE 1
                    END,
                    id DESC
                LIMIT 1
            """),
            {
                "product_id":
                    product_id,
                "variant_id":
                    int(variant_id),
            },
        ).mappings().first()

    if not recipe:
        raise ValueError(
            "Món chưa có công thức đang hoạt động."
        )

    version = conn.execute(
        text("""
            SELECT
                id,
                version_no
            FROM recipe_versions
            WHERE recipe_id=:recipe_id
              AND effective_from <= :at_time
              AND (
                    effective_to IS NULL
                    OR effective_to > :at_time
              )
            ORDER BY
                effective_from DESC,
                version_no DESC
            LIMIT 1
        """),
        {
            "recipe_id":
                recipe["id"],
            "at_time":
                at_time,
        },
    ).mappings().first()

    if not version:
        raise ValueError(
            "Không có recipe version hợp lệ "
            "tại thời điểm bán."
        )

    return recipe, version


def _recalculate_order(
    conn,
    *,
    order_id: int,
):
    subtotal = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(line_total),
                    0
                )
                FROM order_items
                WHERE order_id=:order_id
                  AND status NOT IN (
                      'cancelled',
                      'void'
                  )
            """),
            {
                "order_id":
                    order_id,
            },
        ).scalar_one()
    )

    discount = D(
        conn.execute(
            text("""
                SELECT discount_total
                FROM orders
                WHERE id=:order_id
            """),
            {
                "order_id":
                    order_id,
            },
        ).scalar_one()
    )

    grand = subtotal - discount

    if grand < 0:
        grand = Decimal("0")

    conn.execute(
        text("""
            UPDATE orders
            SET
                subtotal=:subtotal,
                grand_total=:grand_total
            WHERE id=:order_id
        """),
        {
            "subtotal":
                subtotal,
            "grand_total":
                grand,
            "order_id":
                order_id,
        },
    )

    return {
        "subtotal":
            subtotal,
        "discount_total":
            discount,
        "grand_total":
            grand,
    }


def list_tables(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.view",
        branch_id=
            branch_id,
    )

    return conn.execute(
        text("""
            SELECT
                t.id,
                t.code,
                t.name,
                t.capacity,
                t.status AS stored_status,
                a.name AS area_name,

                s.id AS open_session_id,
                s.session_code,

                CASE
                    WHEN t.code='TAKEAWAY'
                    THEN 'available'

                    WHEN s.id IS NOT NULL
                    THEN 'occupied'

                    ELSE t.status
                END AS effective_status

            FROM restaurant_tables t

            LEFT JOIN areas a
              ON a.id=t.area_id

            LEFT JOIN LATERAL (
                SELECT
                    ds.id,
                    ds.session_code
                FROM dining_sessions ds
                WHERE ds.table_id=t.id
                  AND ds.status='open'
                ORDER BY ds.opened_at DESC
                LIMIT 1
            ) s
              ON true

            WHERE t.branch_id=:branch_id

            ORDER BY
                CASE
                    WHEN t.code='TAKEAWAY'
                    THEN 1
                    ELSE 0
                END,
                a.sort_order NULLS LAST,
                t.id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()


def list_menu(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.view",
        branch_id=
            branch_id,
    )

    return conn.execute(
        text("""
            SELECT
                p.id,
                p.sku,
                p.name,
                p.base_price,
                p.production_station,
                c.name AS category_name
            FROM products p
            JOIN branches b
              ON b.id=:branch_id
             AND b.store_id=p.store_id
            LEFT JOIN categories c
              ON c.id=p.category_id
            WHERE p.is_active=true
            ORDER BY
                c.sort_order NULLS LAST,
                p.id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()


def open_sale(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    table_id=None,
    takeaway: bool = False,
    note=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            branch_id,
    )

    if takeaway:
        table = conn.execute(
            text("""
                SELECT
                    id,
                    branch_id,
                    code,
                    name,
                    status
                FROM restaurant_tables
                WHERE branch_id=:branch_id
                  AND code='TAKEAWAY'
                FOR UPDATE
            """),
            {
                "branch_id":
                    branch_id,
            },
        ).mappings().first()

    else:
        if table_id is None:
            raise ValueError(
                "Phải chọn bàn hoặc takeaway=true."
            )

        table = conn.execute(
            text("""
                SELECT
                    id,
                    branch_id,
                    code,
                    name,
                    status
                FROM restaurant_tables
                WHERE id=:table_id
                  AND branch_id=:branch_id
                FOR UPDATE
            """),
            {
                "table_id":
                    table_id,
                "branch_id":
                    branch_id,
            },
        ).mappings().first()

    if not table:
        raise ValueError(
            "Không tìm thấy bàn."
        )

    is_takeaway = (
        table["code"] == "TAKEAWAY"
    )

    # THIP_TABLE_STATUS_SAFETY_V2
    if (
        not is_takeaway
        and table["status"] != "available"
    ):
        raise ValueError(
            "Bàn đang khóa hoặc không sẵn sàng."
        )

    if not is_takeaway:
        open_session = conn.execute(
            text("""
                SELECT id
                FROM dining_sessions
                WHERE table_id=:table_id
                  AND status='open'
                LIMIT 1
            """),
            {
                "table_id":
                    table["id"],
            },
        ).scalar_one_or_none()

        if open_session is not None:
            raise ValueError(
                "Bàn đang có phiên mở "
                f"(session #{open_session})."
            )

    session_code = conn.execute(
        text("""
            SELECT
                'SES-'
                || to_char(
                    now(),
                    'YYYYMMDDHH24MISS'
                )
                || '-'
                || nextval(
                    'pos_session_no_seq'
                )::text
        """)
    ).scalar_one()

    session_id = conn.execute(
        text("""
            INSERT INTO dining_sessions (
                branch_id,
                table_id,
                session_code,
                status,
                opened_at,
                source,
                opened_by
            )
            VALUES (
                :branch_id,
                :table_id,
                :session_code,
                'open',
                now(),
                :source,
                :opened_by
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,
            "table_id":
                table["id"],
            "session_code":
                session_code,
            "source":
                POS_SOURCE,
            "opened_by":
                actor["id"],
        },
    ).scalar_one()

    order_no = conn.execute(
        text("""
            SELECT
                'ORD-'
                || to_char(
                    now(),
                    'YYYYMMDD'
                )
                || '-'
                || nextval(
                    'pos_order_no_seq'
                )::text
        """)
    ).scalar_one()

    order_id = conn.execute(
        text("""
            INSERT INTO orders (
                branch_id,
                dining_session_id,
                order_no,
                status,
                subtotal,
                discount_total,
                grand_total,
                note,
                source,
                created_by
            )
            VALUES (
                :branch_id,
                :session_id,
                :order_no,
                'draft',
                0,
                0,
                0,
                :note,
                :source,
                :created_by
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,
            "session_id":
                session_id,
            "order_no":
                order_no,
            "note":
                note,
            "source":
                POS_SOURCE,
            "created_by":
                actor["id"],
        },
    ).scalar_one()

    if not is_takeaway:
        conn.execute(
            text("""
                UPDATE restaurant_tables
                SET status='occupied'
                WHERE id=:table_id
            """),
            {
                "table_id":
                    table["id"],
            },
        )

    _audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="POS_SESSION_OPENED",
        entity_type="dining_session",
        entity_id=session_id,
        after={
            "table_id":
                int(table["id"]),
            "table_code":
                table["code"],
            "order_id":
                int(order_id),
            "order_no":
                order_no,
            "takeaway":
                bool(is_takeaway),
        },
    )

    return {
        "session_id":
            int(session_id),
        "session_code":
            session_code,
        "table_id":
            int(table["id"]),
        "table_code":
            table["code"],
        "table_name":
            table["name"],
        "takeaway":
            bool(is_takeaway),
        "order_id":
            int(order_id),
        "order_no":
            order_no,
        "status":
            "open",
    }


def add_order_item(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    product_id: int,
    quantity,
    variant_id=None,
    options=None,
    note=None,
):
    quantity = D(quantity)

    if quantity <= 0:
        raise ValueError(
            "Số lượng món phải > 0."
        )

    order = conn.execute(
        text("""
            SELECT
                o.id,
                o.branch_id,
                o.status,
                o.source
            FROM orders o
            WHERE o.id=:order_id
            FOR UPDATE
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy order."
        )

    if order["source"] != POS_SOURCE:
        raise ValueError(
            "Order lịch sử không thuộc POS V1."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            order["branch_id"],
    )

    if order["status"] != "draft":
        raise ValueError(
            "Chỉ được thêm món khi order đang draft."
        )

    product = conn.execute(
        text("""
            SELECT
                p.id,
                p.name,
                p.base_price,
                p.store_id
            FROM products p
            JOIN branches b
              ON b.id=:branch_id
             AND b.store_id=p.store_id
            WHERE p.id=:product_id
              AND p.is_active=true
        """),
        {
            "branch_id":
                order["branch_id"],
            "product_id":
                product_id,
        },
    ).mappings().first()

    if not product:
        raise ValueError(
            "Món không tồn tại hoặc đang khóa."
        )

    variant = None
    variant_delta = Decimal("0")

    if variant_id is not None:
        variant = conn.execute(
            text("""
                SELECT
                    id,
                    name,
                    price_delta
                FROM product_variants
                WHERE id=:variant_id
                  AND product_id=:product_id
                  AND is_active=true
            """),
            {
                "variant_id":
                    variant_id,
                "product_id":
                    product_id,
            },
        ).mappings().first()

        if not variant:
            raise ValueError(
                "Variant không hợp lệ."
            )

        variant_delta = D(
            variant["price_delta"]
        )

    selected_options = []
    option_total = Decimal("0")

    options = options or []

    for option_req in options:
        option_id = int(
            option_req["option_id"]
        )

        option_qty = D(
            option_req.get(
                "quantity",
                1,
            )
        )

        if option_qty <= 0:
            raise ValueError(
                "Số lượng option phải > 0."
            )

        opt = conn.execute(
            text("""
                SELECT
                    po.id,
                    po.name,
                    po.price_delta,
                    po.option_group_id,
                    pog.min_select,
                    pog.max_select
                FROM product_options po
                JOIN product_option_groups pog
                  ON pog.id=po.option_group_id
                WHERE po.id=:option_id
                  AND po.is_active=true
                  AND pog.product_id=:product_id
            """),
            {
                "option_id":
                    option_id,
                "product_id":
                    product_id,
            },
        ).mappings().first()

        if not opt:
            raise ValueError(
                f"Option #{option_id} không hợp lệ."
            )

        selected_options.append({
            "option_id":
                int(opt["id"]),
            "name":
                opt["name"],
            "price_delta":
                D(opt["price_delta"]),
            "quantity":
                option_qty,
            "group_id":
                int(opt["option_group_id"]),
            "max_select":
                int(opt["max_select"]),
        })

        option_total += (
            D(opt["price_delta"])
            * option_qty
        )

    groups = defaultdict(
        lambda: Decimal("0")
    )

    for x in selected_options:
        groups[x["group_id"]] += (
            x["quantity"]
        )

    for x in selected_options:
        if (
            groups[x["group_id"]]
            > Decimal(
                str(x["max_select"])
            )
        ):
            raise ValueError(
                "Chọn quá số option cho phép."
            )

    required_groups = conn.execute(
        text("""
            SELECT
                id,
                name,
                min_select
            FROM product_option_groups
            WHERE product_id=:product_id
              AND min_select > 0
        """),
        {
            "product_id":
                product_id,
        },
    ).mappings().all()

    for group in required_groups:
        if (
            groups[
                int(group["id"])
            ]
            < Decimal(
                str(group["min_select"])
            )
        ):
            raise ValueError(
                "Thiếu option bắt buộc: "
                + group["name"]
            )

    unit_price = (
        D(product["base_price"])
        + variant_delta
        + option_total
    )

    line_total = (
        unit_price
        * quantity
    )

    item_id = conn.execute(
        text("""
            INSERT INTO order_items (
                order_id,
                product_id,
                variant_id,
                product_name_snapshot,
                variant_name_snapshot,
                unit_price,
                quantity,
                line_total,
                status,
                note,
                created_by
            )
            VALUES (
                :order_id,
                :product_id,
                :variant_id,
                :product_name,
                :variant_name,
                :unit_price,
                :quantity,
                :line_total,
                'draft',
                :note,
                :created_by
            )
            RETURNING id
        """),
        {
            "order_id":
                order_id,
            "product_id":
                product_id,
            "variant_id":
                variant_id,
            "product_name":
                product["name"],
            "variant_name":
                (
                    variant["name"]
                    if variant
                    else None
                ),
            "unit_price":
                unit_price,
            "quantity":
                quantity,
            "line_total":
                line_total,
            "note":
                note,
            "created_by":
                actor["id"],
        },
    ).scalar_one()

    for opt in selected_options:
        conn.execute(
            text("""
                INSERT INTO order_item_options (
                    order_item_id,
                    option_id,
                    name_snapshot,
                    price_delta,
                    quantity
                )
                VALUES (
                    :order_item_id,
                    :option_id,
                    :name,
                    :price_delta,
                    :quantity
                )
            """),
            {
                "order_item_id":
                    item_id,
                "option_id":
                    opt["option_id"],
                "name":
                    opt["name"],
                "price_delta":
                    opt["price_delta"],
                "quantity":
                    opt["quantity"],
            },
        )

    totals = _recalculate_order(
        conn,
        order_id=
            order_id,
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            order["branch_id"],
        action="POS_ITEM_ADDED",
        entity_type="order_item",
        entity_id=item_id,
        after={
            "order_id":
                int(order_id),
            "product_id":
                int(product_id),
            "product_name":
                product["name"],
            "quantity":
                str(quantity),
            "unit_price":
                str(unit_price),
            "line_total":
                str(line_total),
        },
    )

    return {
        "order_item_id":
            int(item_id),
        "order_id":
            int(order_id),
        "product_id":
            int(product_id),
        "product_name":
            product["name"],
        "quantity":
            quantity,
        "unit_price":
            unit_price,
        "line_total":
            line_total,
        **totals,
    }


def _consume_order_item(
    conn,
    *,
    actor,
    warehouse_id: int,
    item,
):
    existing = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM pos_order_item_consumptions
            WHERE order_item_id=:order_item_id
        """),
        {
            "order_item_id":
                item["id"],
        },
    ).scalar_one()

    if existing:
        return {
            "status":
                "ALREADY_CONSUMED",
            "order_item_id":
                int(item["id"]),
        }

    recipe, version = _active_recipe(
        conn,
        product_id=
            int(item["product_id"]),
        variant_id=
            item["variant_id"],
        at_time=
            item["created_at"],
    )

    rows = conn.execute(
        text("""
            SELECT
                ingredient_id,
                quantity,
                unit_id,
                waste_percent
            FROM recipe_items
            WHERE recipe_version_id=
                :recipe_version_id
            ORDER BY id
        """),
        {
            "recipe_version_id":
                version["id"],
        },
    ).mappings().all()

    if not rows:
        raise ValueError(
            "Recipe version không có nguyên liệu."
        )

    required = defaultdict(
        lambda: Decimal("0")
    )

    base_units = {}

    for row in rows:
        factor, base_unit_id = (
            _base_factor(
                conn,
                ingredient_id=
                    int(row["ingredient_id"]),
                unit_id=
                    int(row["unit_id"]),
            )
        )

        waste_factor = (
            Decimal("1")
            + D(
                row["waste_percent"]
            )
            / Decimal("100")
        )

        base_qty = (
            D(row["quantity"])
            * factor
            * waste_factor
            * D(item["quantity"])
        )

        ingredient_id = int(
            row["ingredient_id"]
        )

        required[
            ingredient_id
        ] += base_qty

        base_units[
            ingredient_id
        ] = base_unit_id

    locked = {}

    for ingredient_id in sorted(
        required.keys()
    ):
        qty = conn.execute(
            text("""
                SELECT quantity
                FROM inventory_balances
                WHERE warehouse_id=
                    :warehouse_id
                  AND ingredient_id=
                    :ingredient_id
                FOR UPDATE
            """),
            {
                "warehouse_id":
                    warehouse_id,
                "ingredient_id":
                    ingredient_id,
            },
        ).scalar_one_or_none()

        current = D(qty)

        needed = required[
            ingredient_id
        ]

        if current < needed:
            name = conn.execute(
                text("""
                    SELECT name
                    FROM ingredients
                    WHERE id=:id
                """),
                {
                    "id":
                        ingredient_id,
                },
            ).scalar_one()

            raise ValueError(
                f"Không đủ tồn {name}. "
                f"Có {current}, cần {needed}."
            )

        locked[
            ingredient_id
        ] = current

    results = []

    for ingredient_id in sorted(
        required.keys()
    ):
        needed = required[
            ingredient_id
        ]

        current = locked[
            ingredient_id
        ]

        new_balance = (
            current - needed
        )

        conn.execute(
            text("""
                UPDATE inventory_balances
                SET
                    quantity=:quantity,
                    updated_at=now()
                WHERE warehouse_id=
                    :warehouse_id
                  AND ingredient_id=
                    :ingredient_id
            """),
            {
                "quantity":
                    new_balance,
                "warehouse_id":
                    warehouse_id,
                "ingredient_id":
                    ingredient_id,
            },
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
                    note,
                    created_by
                )
                VALUES (
                    :warehouse_id,
                    :ingredient_id,
                    'OUT',
                    :quantity,
                    :unit_id,
                    :base_quantity,
                    'POS_ORDER_ITEM',
                    :reference_id,
                    :note,
                    :created_by
                )
                RETURNING id
            """),
            {
                "warehouse_id":
                    warehouse_id,
                "ingredient_id":
                    ingredient_id,
                "quantity":
                    -needed,
                "unit_id":
                    base_units[
                        ingredient_id
                    ],
                "base_quantity":
                    -needed,
                "reference_id":
                    str(item["id"]),
                "note":
                    (
                        "POS order item #"
                        + str(item["id"])
                    ),
                "created_by":
                    actor["id"],
            },
        ).scalar_one()

        cost_result = (
            post_inventory_transaction_cost(
                conn,
                transaction_id=
                    int(tx_id),
            )
        )

        conn.execute(
            text("""
                INSERT INTO
                pos_order_item_consumptions (
                    order_item_id,
                    recipe_version_id,
                    ingredient_id,
                    base_quantity,
                    inventory_transaction_id,
                    created_by
                )
                VALUES (
                    :order_item_id,
                    :recipe_version_id,
                    :ingredient_id,
                    :base_quantity,
                    :transaction_id,
                    :created_by
                )
            """),
            {
                "order_item_id":
                    item["id"],
                "recipe_version_id":
                    version["id"],
                "ingredient_id":
                    ingredient_id,
                "base_quantity":
                    needed,
                "transaction_id":
                    tx_id,
                "created_by":
                    actor["id"],
            },
        )

        results.append({
            "ingredient_id":
                ingredient_id,
            "base_quantity":
                needed,
            "transaction_id":
                int(tx_id),
            "cost_status":
                cost_result.get(
                    "status"
                )
                if isinstance(
                    cost_result,
                    dict,
                )
                else None,
        })

    return {
        "status":
            "CONSUMED",
        "recipe_id":
            int(recipe["id"]),
        "recipe_version_id":
            int(version["id"]),
        "ingredients":
            results,
    }


def confirm_order(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    warehouse_id: int,
):
    order = conn.execute(
        text("""
            SELECT
                o.id,
                o.branch_id,
                o.status,
                o.source,
                o.dining_session_id
            FROM orders o
            WHERE o.id=:order_id
            FOR UPDATE
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy order."
        )

    if order["source"] != POS_SOURCE:
        raise ValueError(
            "Không được xác nhận order lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            order["branch_id"],
    )

    _validate_warehouse(
        conn,
        warehouse_id=
            warehouse_id,
        branch_id=
            order["branch_id"],
    )

    if order["status"] in {
        "paid",
        "cancelled",
        "void",
    }:
        raise ValueError(
            "Order đã đóng."
        )

    items = conn.execute(
        text("""
            SELECT
                id,
                product_id,
                variant_id,
                quantity,
                status,
                created_at
            FROM order_items
            WHERE order_id=:order_id
              AND status NOT IN (
                    'cancelled',
                    'void'
              )
            ORDER BY id
            FOR UPDATE
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().all()

    if not items:
        raise ValueError(
            "Order chưa có món."
        )

    consumptions = []

    for item in items:
        consumption = (
            _consume_order_item(
                conn,
                actor=actor,
                warehouse_id=
                    warehouse_id,
                item=item,
            )
        )

        consumptions.append(
            consumption
        )

        if item["status"] == "draft":
            conn.execute(
                text("""
                    UPDATE order_items
                    SET status='confirmed'
                    WHERE id=:id
                """),
                {
                    "id":
                        item["id"],
                },
            )

            conn.execute(
                text("""
                    INSERT INTO order_item_events (
                        order_item_id,
                        event_type,
                        from_status,
                        to_status,
                        user_id
                    )
                    VALUES (
                        :order_item_id,
                        'CONFIRMED',
                        'draft',
                        'confirmed',
                        :user_id
                    )
                """),
                {
                    "order_item_id":
                        item["id"],
                    "user_id":
                        actor["id"],
                },
            )

    _recalculate_order(
        conn,
        order_id=
            order_id,
    )

    conn.execute(
        text("""
            UPDATE orders
            SET status='confirmed'
            WHERE id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            order["branch_id"],
        action="POS_ORDER_CONFIRMED",
        entity_type="order",
        entity_id=order_id,
        after={
            "warehouse_id":
                int(warehouse_id),
            "item_count":
                len(items),
        },
    )

    return {
        "order_id":
            int(order_id),
        "status":
            "confirmed",
        "consumptions":
            consumptions,
    }


def set_order_item_status(
    conn,
    *,
    actor_user_id: int,
    order_item_id: int,
    target_status: str,
    note=None,
):
    item = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.order_id,
                oi.status,
                o.branch_id,
                o.source,
                o.status AS order_status
            FROM order_items oi
            JOIN orders o
              ON o.id=oi.order_id
            WHERE oi.id=:id
            FOR UPDATE OF oi
        """),
        {
            "id":
                order_item_id,
        },
    ).mappings().first()

    if not item:
        raise ValueError(
            "Không tìm thấy món."
        )

    if item["source"] != POS_SOURCE:
        raise ValueError(
            "Không sửa món lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.prepare",
        branch_id=
            item["branch_id"],
    )

    target_status = (
        target_status
        .strip()
        .lower()
    )

    transitions = {
        "confirmed":
            "preparing",
        "preparing":
            "ready",
        "ready":
            "served",
    }

    old = item["status"]

    if old == target_status:
        return {
            "order_item_id":
                int(order_item_id),
            "status":
                old,
            "idempotent":
                True,
        }

    expected = transitions.get(
        old
    )

    if expected != target_status:
        raise ValueError(
            f"Không thể chuyển {old} "
            f"→ {target_status}."
        )

    conn.execute(
        text("""
            UPDATE order_items
            SET status=:status
            WHERE id=:id
        """),
        {
            "status":
                target_status,
            "id":
                order_item_id,
        },
    )

    conn.execute(
        text("""
            INSERT INTO order_item_events (
                order_item_id,
                event_type,
                from_status,
                to_status,
                user_id,
                note
            )
            VALUES (
                :order_item_id,
                'STATUS_CHANGED',
                :from_status,
                :to_status,
                :user_id,
                :note
            )
        """),
        {
            "order_item_id":
                order_item_id,
            "from_status":
                old,
            "to_status":
                target_status,
            "user_id":
                actor["id"],
            "note":
                note,
        },
    )

    return {
        "order_item_id":
            int(order_item_id),
        "from_status":
            old,
        "status":
            target_status,
        "idempotent":
            False,
    }


def cancel_order(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    note=None,
):
    order = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                status,
                source
            FROM orders
            WHERE id=:id
            FOR UPDATE
        """),
        {
            "id":
                order_id,
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy order."
        )

    if order["source"] != POS_SOURCE:
        raise ValueError(
            "Không hủy order lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.cancel",
        branch_id=
            order["branch_id"],
    )

    if order["status"] == "cancelled":
        return {
            "order_id":
                int(order_id),
            "status":
                "cancelled",
            "idempotent":
                True,
        }

    if order["status"] == "paid":
        raise ValueError(
            "Order đã thanh toán."
        )

    items = conn.execute(
        text("""
            SELECT
                id,
                status
            FROM order_items
            WHERE order_id=:order_id
            FOR UPDATE
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().all()

    consumed_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM pos_order_item_consumptions c
            JOIN order_items oi
              ON oi.id=c.order_item_id
            WHERE oi.order_id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    ).scalar_one()

    for item in items:
        if item["status"] in {
            "cancelled",
            "void",
        }:
            continue

        conn.execute(
            text("""
                UPDATE order_items
                SET status='cancelled'
                WHERE id=:id
            """),
            {
                "id":
                    item["id"],
            },
        )

        conn.execute(
            text("""
                INSERT INTO order_item_events (
                    order_item_id,
                    event_type,
                    from_status,
                    to_status,
                    user_id,
                    note
                )
                VALUES (
                    :item_id,
                    'CANCELLED',
                    :from_status,
                    'cancelled',
                    :user_id,
                    :note
                )
            """),
            {
                "item_id":
                    item["id"],
                "from_status":
                    item["status"],
                "user_id":
                    actor["id"],
                "note":
                    note,
            },
        )

    conn.execute(
        text("""
            UPDATE orders
            SET status='cancelled'
            WHERE id=:id
        """),
        {
            "id":
                order_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            order["branch_id"],
        action="POS_ORDER_CANCELLED",
        entity_type="order",
        entity_id=order_id,
        before={
            "status":
                order["status"],
        },
        after={
            "status":
                "cancelled",
            "inventory_reversed":
                False,
            "consumption_rows":
                int(consumed_count),
            "note":
                note,
        },
    )

    return {
        "order_id":
            int(order_id),
        "status":
            "cancelled",
        "inventory_reversed":
            False,
        "consumption_rows":
            int(consumed_count),
        "idempotent":
            False,
    }


def get_order_detail(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
):
    order = conn.execute(
        text("""
            SELECT
                o.*,
                ds.session_code,
                ds.table_id,
                ds.status AS session_status,
                t.code AS table_code,
                t.name AS table_name
            FROM orders o
            JOIN dining_sessions ds
              ON ds.id=o.dining_session_id
            JOIN restaurant_tables t
              ON t.id=ds.table_id
            WHERE o.id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy order."
        )

    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.view",
        branch_id=
            order["branch_id"],
    )

    items = conn.execute(
        text("""
            SELECT *
            FROM order_items
            WHERE order_id=:order_id
            ORDER BY id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().all()

    return {
        "order":
            dict(order),
        "items":
            [
                dict(x)
                for x in items
            ],
    }


def get_session_bill(
    conn,
    *,
    actor_user_id: int,
    session_id: int,
):
    session = conn.execute(
        text("""
            SELECT
                ds.*,
                t.code AS table_code,
                t.name AS table_name
            FROM dining_sessions ds
            JOIN restaurant_tables t
              ON t.id=ds.table_id
            WHERE ds.id=:id
        """),
        {
            "id":
                session_id,
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy session."
        )

    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.view",
        branch_id=
            session["branch_id"],
    )

    total = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(grand_total),
                    0
                )
                FROM orders
                WHERE dining_session_id=
                    :session_id
                  AND status NOT IN (
                    'cancelled',
                    'void'
                  )
            """),
            {
                "session_id":
                    session_id,
            },
        ).scalar_one()
    )

    paid = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(amount),
                    0
                )
                FROM payments
                WHERE dining_session_id=
                    :session_id
                  AND status='completed'
            """),
            {
                "session_id":
                    session_id,
            },
        ).scalar_one()
    )

    return {
        "session":
            dict(session),
        "bill_total":
            total,
        "paid_total":
            paid,
        "outstanding":
            max(
                Decimal("0"),
                total - paid,
            ),
    }


def pay_session(
    conn,
    *,
    actor_user_id: int,
    session_id: int,
    method: str,
    amount,
    request_id: str,
    reference=None,
):
    session = conn.execute(
        text("""
            SELECT
                ds.*,
                t.code AS table_code
            FROM dining_sessions ds
            JOIN restaurant_tables t
              ON t.id=ds.table_id
            WHERE ds.id=:id
            FOR UPDATE OF ds
        """),
        {
            "id":
                session_id,
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy session."
        )

    if session["source"] != POS_SOURCE:
        raise ValueError(
            "Không thanh toán session lịch sử "
            "bằng POS V1."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.pay",
        branch_id=
            session["branch_id"],
    )

    method = (
        method
        .strip()
        .upper()
    )

    if method not in {
        "CASH",
        "QR",
    }:
        raise ValueError(
            "Phương thức chỉ nhận CASH hoặc QR."
        )

    request_id = (
        request_id or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id thanh toán."
        )

    existing = conn.execute(
        text("""
            SELECT
                id,
                dining_session_id,
                amount,
                method,
                status
            FROM payments
            WHERE branch_id=:branch_id
              AND request_id=:request_id
            LIMIT 1
        """),
        {
            "branch_id":
                session["branch_id"],
            "request_id":
                request_id,
        },
    ).mappings().first()

    if existing:
        if (
            int(
                existing[
                    "dining_session_id"
                ]
            )
            != int(session_id)
        ):
            raise ValueError(
                "request_id đã dùng cho "
                "session khác."
            )

        return {
            "payment_id":
                int(existing["id"]),
            "session_id":
                int(session_id),
            "amount":
                D(existing["amount"]),
            "method":
                existing["method"],
            "status":
                existing["status"],
            "idempotent":
                True,
        }

    if session["status"] != "open":
        raise ValueError(
            "Session đã đóng."
        )

    total = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(grand_total),
                    0
                )
                FROM orders
                WHERE dining_session_id=
                    :session_id
                  AND status NOT IN (
                    'cancelled',
                    'void'
                  )
            """),
            {
                "session_id":
                    session_id,
            },
        ).scalar_one()
    )

    paid = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(amount),
                    0
                )
                FROM payments
                WHERE dining_session_id=
                    :session_id
                  AND status='completed'
            """),
            {
                "session_id":
                    session_id,
            },
        ).scalar_one()
    )

    outstanding = (
        total - paid
    )

    amount = D(amount)

    if amount <= 0:
        raise ValueError(
            "Số tiền thanh toán phải > 0."
        )

    if outstanding <= 0:
        raise ValueError(
            "Hóa đơn đã đủ tiền."
        )

    if amount > outstanding:
        raise ValueError(
            f"Thanh toán vượt bill. "
            f"Còn phải thu {outstanding}."
        )

    payment_id = conn.execute(
        text("""
            INSERT INTO payments (
                branch_id,
                dining_session_id,
                method,
                amount,
                status,
                reference,
                paid_at,
                source,
                created_by,
                request_id
            )
            VALUES (
                :branch_id,
                :session_id,
                :method,
                :amount,
                'completed',
                :reference,
                now(),
                :source,
                :created_by,
                :request_id
            )
            RETURNING id
        """),
        {
            "branch_id":
                session["branch_id"],
            "session_id":
                session_id,
            "method":
                method,
            "amount":
                amount,
            "reference":
                reference,
            "source":
                POS_SOURCE,
            "created_by":
                actor["id"],
            "request_id":
                request_id,
        },
    ).scalar_one()

    new_paid = (
        paid + amount
    )

    closed = False

    if new_paid >= total:
        conn.execute(
            text("""
                UPDATE orders
                SET status='paid'
                WHERE dining_session_id=
                    :session_id
                  AND status NOT IN (
                    'cancelled',
                    'void'
                  )
            """),
            {
                "session_id":
                    session_id,
            },
        )

        conn.execute(
            text("""
                UPDATE dining_sessions
                SET
                    status='closed',
                    closed_at=now(),
                    closed_by=:closed_by
                WHERE id=:session_id
            """),
            {
                "closed_by":
                    actor["id"],
                "session_id":
                    session_id,
            },
        )

        if session["table_code"] != "TAKEAWAY":
            conn.execute(
                text("""
                    UPDATE restaurant_tables
                    SET status='available'
                    WHERE id=:table_id
                """),
                {
                    "table_id":
                        session["table_id"],
                },
            )

        closed = True

    _audit(
        conn,
        actor=actor,
        branch_id=
            session["branch_id"],
        action="POS_PAYMENT_COMPLETED",
        entity_type="payment",
        entity_id=payment_id,
        after={
            "session_id":
                int(session_id),
            "method":
                method,
            "amount":
                str(amount),
            "bill_total":
                str(total),
            "paid_total":
                str(new_paid),
            "session_closed":
                closed,
        },
    )

    return {
        "payment_id":
            int(payment_id),
        "session_id":
            int(session_id),
        "amount":
            amount,
        "method":
            method,
        "bill_total":
            total,
        "paid_total":
            new_paid,
        "outstanding":
            max(
                Decimal("0"),
                total - new_paid,
            ),
        "session_closed":
            closed,
        "status":
            "completed",
        "idempotent":
            False,
    }


# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_NO_RECIPE
# Missing recipe: confirm sale, skip inventory consumption for that item.
# Preserve the dictionary return contract consumed by confirm_order.
# ======================================================================
_thip_consume_order_item_before_kitchen_v11 = _consume_order_item

def _consume_order_item(conn, *, actor, warehouse_id, item):
    try:
        return _thip_consume_order_item_before_kitchen_v11(
            conn, actor=actor, warehouse_id=warehouse_id, item=item
        )
    except ValueError as exc:
        if str(exc).strip() == "Món chưa có công thức đang hoạt động.":
            return {
                "status": "SKIPPED_NO_RECIPE",
                "order_item_id": int(item["id"]),
                "recipe_id": None,
                "recipe_version_id": None,
                "ingredients": [],
            }
        raise
