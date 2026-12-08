from decimal import Decimal
import secrets

from sqlalchemy import text

from app.pos_service import (
    POS_SOURCE,
    _actor,
    _audit,
    _recalculate_order,
    open_sale,
    pay_session,
    cancel_order,
)


def D(value):
    if value is None:
        return Decimal("0")

    if isinstance(
        value,
        Decimal,
    ):
        return value

    return Decimal(
        str(value)
    )


def _branch(
    conn,
    *,
    branch_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                store_id,
                name,
                code,
                status
            FROM branches
            WHERE id=:branch_id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy chi nhánh."
        )

    if row["status"] != "active":
        raise ValueError(
            "Chi nhánh đang ngưng hoạt động."
        )

    return row


def _has_role(
    conn,
    *,
    user_id: int,
    codes,
):
    return bool(
        conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1

                    FROM user_roles ur

                    JOIN roles r
                      ON r.id=
                         ur.role_id

                    WHERE ur.user_id=
                            :user_id

                      AND r.code=
                            ANY(
                                CAST(
                                    :codes
                                    AS VARCHAR[]
                                )
                            )
                )
            """),
            {
                "user_id":
                    user_id,

                "codes":
                    list(codes),
            },
        ).scalar_one()
    )


def _open_cashier_shift(
    conn,
    *,
    branch_id: int,
    for_update=False,
):
    sql = """
        SELECT *
        FROM pos_cashier_shifts
        WHERE branch_id=:branch_id
          AND status='OPEN'
        ORDER BY id DESC
        LIMIT 1
    """

    if for_update:
        sql += " FOR UPDATE"

    return conn.execute(
        text(sql),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().first()


# ======================================================================
# SAFE OPEN SALE
# ======================================================================

def safe_open_sale(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    table_id=None,
    takeaway=False,
    note=None,
):
    if not takeaway:

        if table_id is None:
            raise ValueError(
                "Phải chọn bàn."
            )

        row = conn.execute(
            text("""
                SELECT
                    id,
                    status,
                    code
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

        if not row:
            raise ValueError(
                "Không tìm thấy bàn."
            )

        if row["status"] != "available":
            raise ValueError(
                "Bàn đang khóa hoặc chưa sẵn sàng."
            )

    return open_sale(
        conn,
        actor_user_id=
            actor_user_id,
        branch_id=
            branch_id,
        table_id=
            table_id,
        takeaway=
            takeaway,
        note=
            note,
    )


# ======================================================================
# PRODUCT CHOICES
# ======================================================================

def product_choices(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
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

    product = conn.execute(
        text("""
            SELECT
                p.id,
                p.name,
                p.base_price
            FROM products p

            JOIN branches b
              ON b.store_id=
                 p.store_id

            WHERE p.id=
                    :product_id

              AND b.id=
                    :branch_id

              AND p.is_active=true
        """),
        {
            "product_id":
                product_id,

            "branch_id":
                branch_id,
        },
    ).mappings().first()

    if not product:
        raise ValueError(
            "Món không tồn tại hoặc đang tắt."
        )

    variants = conn.execute(
        text("""
            SELECT
                id,
                name,
                price_delta
            FROM product_variants
            WHERE product_id=:product_id
              AND is_active=true
            ORDER BY id
        """),
        {
            "product_id":
                product_id,
        },
    ).mappings().all()

    groups = conn.execute(
        text("""
            SELECT
                id,
                name,
                min_select,
                max_select
            FROM product_option_groups
            WHERE product_id=:product_id
            ORDER BY id
        """),
        {
            "product_id":
                product_id,
        },
    ).mappings().all()

    result_groups = []

    for group in groups:

        options = conn.execute(
            text("""
                SELECT
                    id,
                    name,
                    price_delta
                FROM product_options
                WHERE option_group_id=
                        :group_id
                  AND is_active=true
                ORDER BY id
            """),
            {
                "group_id":
                    group["id"],
            },
        ).mappings().all()

        result_groups.append({
            **dict(group),
            "options": [
                dict(x)
                for x in options
            ],
        })

    return {
        "product":
            dict(product),

        "variants": [
            dict(x)
            for x in variants
        ],

        "option_groups":
            result_groups,
    }


# ======================================================================
# DRAFT CART
# ======================================================================

def update_draft_quantity(
    conn,
    *,
    actor_user_id: int,
    order_item_id: int,
    quantity,
):
    quantity = D(
        quantity
    )

    if quantity <= 0:
        raise ValueError(
            "Số lượng phải lớn hơn 0."
        )

    row = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.order_id,
                oi.quantity,
                oi.unit_price,
                oi.status,

                o.branch_id,
                o.status
                    AS order_status,
                o.source

            FROM order_items oi

            JOIN orders o
              ON o.id=
                 oi.order_id

            WHERE oi.id=
                    :order_item_id

            FOR UPDATE OF oi, o
        """),
        {
            "order_item_id":
                order_item_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    if row["source"] != POS_SOURCE:
        raise ValueError(
            "Không chỉnh món lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            row["branch_id"],
    )

    if (
        row["order_status"]
        != "draft"
        or row["status"]
        != "draft"
    ):
        raise ValueError(
            "Chỉ chỉnh số lượng "
            "trước khi xác nhận."
        )

    line_total = (
        D(row["unit_price"])
        * quantity
    )

    conn.execute(
        text("""
            UPDATE order_items
            SET
                quantity=:quantity,
                line_total=:line_total
            WHERE id=:id
        """),
        {
            "quantity":
                quantity,

            "line_total":
                line_total,

            "id":
                order_item_id,
        },
    )

    totals = _recalculate_order(
        conn,
        order_id=
            row["order_id"],
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_DRAFT_QUANTITY_CHANGED",
        entity_type=
            "order_item",
        entity_id=
            order_item_id,
        before={
            "quantity":
                str(
                    row["quantity"]
                ),
        },
        after={
            "quantity":
                str(quantity),

            "line_total":
                str(line_total),
        },
    )

    return {
        "order_item_id":
            int(order_item_id),

        "quantity":
            quantity,

        **totals,
    }


def remove_draft_item(
    conn,
    *,
    actor_user_id: int,
    order_item_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.order_id,
                oi.status,

                o.branch_id,
                o.status
                    AS order_status,
                o.source

            FROM order_items oi

            JOIN orders o
              ON o.id=
                 oi.order_id

            WHERE oi.id=
                    :order_item_id

            FOR UPDATE OF oi, o
        """),
        {
            "order_item_id":
                order_item_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    if row["source"] != POS_SOURCE:
        raise ValueError(
            "Không xóa món lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            row["branch_id"],
    )

    if (
        row["order_status"]
        != "draft"
        or row["status"]
        != "draft"
    ):
        raise ValueError(
            "Chỉ xóa món trước khi xác nhận."
        )

    consumed = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM pos_order_item_consumptions
                WHERE order_item_id=
                    :order_item_id
            )
        """),
        {
            "order_item_id":
                order_item_id,
        },
    ).scalar_one()

    if consumed:
        raise ValueError(
            "Món đã phát sinh tiêu hao kho."
        )

    conn.execute(
        text("""
            DELETE FROM order_item_options
            WHERE order_item_id=:id
        """),
        {
            "id":
                order_item_id,
        },
    )

    conn.execute(
        text("""
            DELETE FROM order_items
            WHERE id=:id
        """),
        {
            "id":
                order_item_id,
        },
    )

    totals = _recalculate_order(
        conn,
        order_id=
            row["order_id"],
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_DRAFT_ITEM_REMOVED",
        entity_type=
            "order_item",
        entity_id=
            order_item_id,
    )

    return {
        "removed":
            True,

        "order_item_id":
            int(order_item_id),

        **totals,
    }


# ======================================================================
# DISCOUNT
# ======================================================================

def apply_discount(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    discount_type: str,
    discount_value,
    reason: str,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                status,
                source,
                subtotal,
                discount_total,
                grand_total
            FROM orders
            WHERE id=:order_id
            FOR UPDATE
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy order."
        )

    if row["source"] != POS_SOURCE:
        raise ValueError(
            "Không giảm giá order lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.discount",
        branch_id=
            row["branch_id"],
    )

    if row["status"] != "draft":
        raise ValueError(
            "Giảm giá chỉ được áp dụng "
            "trước khi xác nhận."
        )

    reason = (
        reason or ""
    ).strip()

    if not reason:
        raise ValueError(
            "Phải nhập lý do giảm giá."
        )

    mode = (
        discount_type
        or ""
    ).strip().upper()

    value = D(
        discount_value
    )

    if value < 0:
        raise ValueError(
            "Giá trị giảm không hợp lệ."
        )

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

    if mode == "PERCENT":

        if value > 100:
            raise ValueError(
                "Phần trăm giảm tối đa 100%."
            )

        discount_total = (
            subtotal
            * value
            / Decimal("100")
        )

    elif mode == "FIXED":

        discount_total = value

    else:

        raise ValueError(
            "Loại giảm giá chỉ nhận "
            "PERCENT hoặc FIXED."
        )

    if discount_total > subtotal:
        discount_total = subtotal

    grand_total = (
        subtotal
        - discount_total
    )

    conn.execute(
        text("""
            UPDATE orders
            SET
                subtotal=:subtotal,
                discount_total=
                    :discount_total,
                grand_total=
                    :grand_total,
                discount_type=
                    :discount_type,
                discount_value=
                    :discount_value,
                discount_reason=
                    :discount_reason,
                discount_by=
                    :discount_by,
                discount_at=
                    now()
            WHERE id=:order_id
        """),
        {
            "subtotal":
                subtotal,

            "discount_total":
                discount_total,

            "grand_total":
                grand_total,

            "discount_type":
                mode,

            "discount_value":
                value,

            "discount_reason":
                reason,

            "discount_by":
                actor["id"],

            "order_id":
                order_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_DISCOUNT_APPLIED",
        entity_type=
            "order",
        entity_id=
            order_id,
        before={
            "discount_total":
                str(
                    row["discount_total"]
                ),
        },
        after={
            "type":
                mode,

            "value":
                str(value),

            "discount_total":
                str(discount_total),

            "grand_total":
                str(grand_total),

            "reason":
                reason,
        },
    )

    return {
        "order_id":
            int(order_id),

        "subtotal":
            subtotal,

        "discount_type":
            mode,

        "discount_value":
            value,

        "discount_total":
            discount_total,

        "grand_total":
            grand_total,
    }


# ======================================================================
# KITCHEN BOARD
# ======================================================================

def kitchen_board(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    station=None,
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

    station = (
        str(station)
        .strip()
        .upper()
        if station
        else None
    )

    rows = conn.execute(
        text("""
            SELECT
                oi.id
                    AS order_item_id,

                o.id
                    AS order_id,

                o.order_no,

                t.name
                    AS table_name,

                t.code
                    AS table_code,

                oi.product_name_snapshot
                    AS product_name,

                oi.variant_name_snapshot
                    AS variant_name,

                oi.quantity,
                oi.status,
                oi.note,

                p.production_station,

                oi.created_at,

                ROUND(
                    EXTRACT(
                        EPOCH FROM (
                            now()
                            - oi.created_at
                        )
                    ) / 60
                )::integer
                    AS age_minutes

            FROM order_items oi

            JOIN orders o
              ON o.id=
                 oi.order_id

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN restaurant_tables t
              ON t.id=
                 ds.table_id

            JOIN products p
              ON p.id=
                 oi.product_id

            WHERE o.branch_id=
                    :branch_id

              AND o.source=
                    'POS_V1'

              AND o.status IN (
                    'confirmed',
                    'paid'
              )

              AND oi.status IN (
                    'confirmed',
                    'preparing',
                    'ready'
              )

              AND (
                    CAST(
                        :station
                        AS VARCHAR
                    )
                    IS NULL

                    OR UPPER(
                        COALESCE(
                            p.production_station,
                            ''
                        )
                    )
                    =
                    CAST(
                        :station
                        AS VARCHAR
                    )
              )

            ORDER BY
                CASE oi.status
                    WHEN 'confirmed'
                    THEN 1

                    WHEN 'preparing'
                    THEN 2

                    WHEN 'ready'
                    THEN 3

                    ELSE 9
                END,

                oi.created_at,
                oi.id
        """),
        {
            "branch_id":
                branch_id,

            "station":
                station,
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


# ======================================================================
# TABLE ADMIN
# ======================================================================

def admin_layout(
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
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    areas = conn.execute(
        text("""
            SELECT
                id,
                name,
                sort_order
            FROM areas
            WHERE branch_id=:branch_id
            ORDER BY
                sort_order,
                id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()

    tables = conn.execute(
        text("""
            SELECT
                t.id,
                t.area_id,
                t.name,
                t.code,
                t.qr_token,
                t.capacity,
                t.status,

                a.name
                    AS area_name,

                (
                    SELECT ds.id
                    FROM dining_sessions ds
                    WHERE ds.table_id=t.id
                      AND ds.status='open'
                    ORDER BY ds.opened_at DESC
                    LIMIT 1
                )
                    AS open_session_id

            FROM restaurant_tables t

            LEFT JOIN areas a
              ON a.id=
                 t.area_id

            WHERE t.branch_id=
                    :branch_id

            ORDER BY
                a.sort_order
                    NULLS LAST,
                t.id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()

    return {
        "areas": [
            dict(x)
            for x in areas
        ],

        "tables": [
            dict(x)
            for x in tables
        ],
    }


def create_area(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    _branch(
        conn,
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên khu vực không được trống."
        )

    area_id = conn.execute(
        text("""
            INSERT INTO areas (
                branch_id,
                name,
                sort_order
            )
            VALUES (
                :branch_id,
                :name,
                0
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,

            "name":
                name,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_AREA_CREATED",
        entity_type=
            "area",
        entity_id=
            area_id,
        after={
            "name":
                name,
        },
    )

    return {
        "id":
            int(area_id),

        "name":
            name,
    }


def create_table(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    code: str,
    area_id=None,
    capacity=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    code = (
        code or ""
    ).strip().upper()

    if not name:
        raise ValueError(
            "Tên bàn không được trống."
        )

    if not code:
        raise ValueError(
            "Mã bàn không được trống."
        )

    if code == "TAKEAWAY":
        raise ValueError(
            "TAKEAWAY là mã bàn hệ thống."
        )

    if area_id is not None:

        valid = conn.execute(
            text("""
                SELECT id
                FROM areas
                WHERE id=:area_id
                  AND branch_id=:branch_id
            """),
            {
                "area_id":
                    area_id,

                "branch_id":
                    branch_id,
            },
        ).scalar_one_or_none()

        if valid is None:
            raise ValueError(
                "Khu vực không hợp lệ."
            )

    cap = (
        None
        if capacity in (
            None,
            "",
        )
        else int(capacity)
    )

    if (
        cap is not None
        and cap <= 0
    ):
        raise ValueError(
            "Sức chứa phải lớn hơn 0."
        )

    qr_token = (
        "THIP-"
        + secrets.token_urlsafe(24)
    )

    table_id = conn.execute(
        text("""
            INSERT INTO restaurant_tables (
                branch_id,
                area_id,
                name,
                code,
                qr_token,
                capacity,
                status
            )
            VALUES (
                :branch_id,
                :area_id,
                :name,
                :code,
                :qr_token,
                :capacity,
                'available'
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,

            "area_id":
                area_id,

            "name":
                name,

            "code":
                code,

            "qr_token":
                qr_token,

            "capacity":
                cap,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_TABLE_CREATED",
        entity_type=
            "restaurant_table",
        entity_id=
            table_id,
        after={
            "name":
                name,

            "code":
                code,
        },
    )

    return {
        "id":
            int(table_id),

        "name":
            name,

        "code":
            code,

        "qr_token":
            qr_token,
    }


def update_table(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    table_id: int,
    name=None,
    status=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    row = conn.execute(
        text("""
            SELECT *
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

    if not row:
        raise ValueError(
            "Không tìm thấy bàn."
        )

    if row["code"] == "TAKEAWAY":
        raise ValueError(
            "Không chỉnh bàn TAKEAWAY."
        )

    new_name = (
        row["name"]
        if name is None
        else str(name).strip()
    )

    if not new_name:
        raise ValueError(
            "Tên bàn không được trống."
        )

    new_status = (
        row["status"]
        if status is None
        else str(status)
            .strip()
            .lower()
    )

    if new_status not in {
        "available",
        "disabled",
    }:
        raise ValueError(
            "Chỉ nhận available hoặc disabled."
        )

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
                table_id,
        },
    ).scalar_one_or_none()

    if (
        open_session is not None
        and new_status == "disabled"
    ):
        raise ValueError(
            "Bàn đang có session mở."
        )

    conn.execute(
        text("""
            UPDATE restaurant_tables
            SET
                name=:name,
                status=:status
            WHERE id=:table_id
        """),
        {
            "name":
                new_name,

            "status":
                new_status,

            "table_id":
                table_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_TABLE_UPDATED",
        entity_type=
            "restaurant_table",
        entity_id=
            table_id,
        before=
            dict(row),
        after={
            "name":
                new_name,

            "status":
                new_status,
        },
    )

    return {
        "id":
            int(table_id),

        "name":
            new_name,

        "status":
            new_status,
    }


# ======================================================================
# MENU ADMIN
# ======================================================================

def admin_menu(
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
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch(
        conn,
        branch_id=
            branch_id,
    )

    categories = conn.execute(
        text("""
            SELECT
                id,
                name,
                sort_order,
                is_active
            FROM categories
            WHERE store_id=:store_id
            ORDER BY
                sort_order,
                id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    products = conn.execute(
        text("""
            SELECT
                p.id,
                p.category_id,
                p.sku,
                p.name,
                p.base_price,
                p.production_station,
                p.is_active,

                EXISTS (
                    SELECT 1
                    FROM recipes r
                    WHERE r.product_id=p.id
                      AND r.is_active=true
                )
                    AS recipe_ready

            FROM products p

            WHERE p.store_id=
                    :store_id

            ORDER BY
                p.category_id
                    NULLS LAST,
                p.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    variants = conn.execute(
        text("""
            SELECT
                pv.id,
                pv.product_id,
                pv.name,
                pv.price_delta,
                pv.is_active

            FROM product_variants pv

            JOIN products p
              ON p.id=
                 pv.product_id

            WHERE p.store_id=
                    :store_id

            ORDER BY
                pv.product_id,
                pv.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    groups = conn.execute(
        text("""
            SELECT
                pog.id,
                pog.product_id,
                pog.name,
                pog.min_select,
                pog.max_select

            FROM product_option_groups pog

            JOIN products p
              ON p.id=
                 pog.product_id

            WHERE p.store_id=
                    :store_id

            ORDER BY
                pog.product_id,
                pog.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    options = conn.execute(
        text("""
            SELECT
                po.id,
                po.option_group_id,
                po.name,
                po.price_delta,
                po.is_active

            FROM product_options po

            JOIN product_option_groups pog
              ON pog.id=
                 po.option_group_id

            JOIN products p
              ON p.id=
                 pog.product_id

            WHERE p.store_id=
                    :store_id

            ORDER BY
                po.option_group_id,
                po.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    return {
        "categories": [
            dict(x)
            for x in categories
        ],

        "products": [
            dict(x)
            for x in products
        ],

        "variants": [
            dict(x)
            for x in variants
        ],

        "option_groups": [
            dict(x)
            for x in groups
        ],

        "options": [
            dict(x)
            for x in options
        ],
    }


def create_category(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch(
        conn,
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên nhóm món không được trống."
        )

    category_id = conn.execute(
        text("""
            INSERT INTO categories (
                store_id,
                name,
                sort_order,
                is_active
            )
            VALUES (
                :store_id,
                :name,
                0,
                true
            )
            RETURNING id
        """),
        {
            "store_id":
                branch["store_id"],

            "name":
                name,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_CATEGORY_CREATED",
        entity_type=
            "category",
        entity_id=
            category_id,
        after={
            "name":
                name,
        },
    )

    return {
        "id":
            int(category_id),

        "name":
            name,
    }


def create_product(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    base_price,
    category_id=None,
    sku=None,
    production_station=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch(
        conn,
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên món không được trống."
        )

    price = D(
        base_price
    )

    if price < 0:
        raise ValueError(
            "Giá món không được âm."
        )

    # THIP_CAT_GUARD_V1: nhóm món phải thuộc đúng cửa hàng của chi nhánh
    if category_id is not None and not conn.execute(
        text("SELECT EXISTS(SELECT 1 FROM categories WHERE id=:c AND store_id=:s)"),
        {"c": category_id, "s": branch["store_id"]},
    ).scalar():
        raise ValueError("Nhóm món không thuộc quán này.")

    product_id = conn.execute(
        text("""
            INSERT INTO products (
                store_id,
                category_id,
                sku,
                name,
                base_price,
                production_station,
                is_active
            )
            VALUES (
                :store_id,
                :category_id,
                :sku,
                :name,
                :base_price,
                :station,
                false
            )
            RETURNING id
        """),
        {
            "store_id":
                branch["store_id"],

            "category_id":
                category_id,

            "sku":
                (
                    str(sku).strip()
                    if sku
                    else None
                ),

            "name":
                name,

            "base_price":
                price,

            "station":
                (
                    str(
                        production_station
                    ).strip().upper()
                    if production_station
                    else None
                ),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_PRODUCT_CREATED",
        entity_type=
            "product",
        entity_id=
            product_id,
        after={
            "name":
                name,

            "base_price":
                str(price),

            "is_active":
                False,
        },
    )

    return {
        "id":
            int(product_id),

        "name":
            name,

        "base_price":
            price,

        "is_active":
            False,
    }


def update_product(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    base_price=None,
    is_active=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    row = conn.execute(
        text("""
            SELECT
                p.*
            FROM products p

            JOIN branches b
              ON b.store_id=
                 p.store_id

            WHERE p.id=
                    :product_id

              AND b.id=
                    :branch_id

            FOR UPDATE OF p
        """),
        {
            "product_id":
                product_id,

            "branch_id":
                branch_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    price = (
        D(row["base_price"])
        if base_price is None
        else D(base_price)
    )

    if price < 0:
        raise ValueError(
            "Giá món không được âm."
        )

    active = (
        row["is_active"]
        if is_active is None
        else bool(is_active)
    )

    if (
        active
        and not row["is_active"]
    ):
        recipe_ready = conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM recipes
                    WHERE product_id=
                            :product_id
                      AND is_active=true
                )
            """),
            {
                "product_id":
                    product_id,
            },
        ).scalar_one()

        if not recipe_ready:
            pass  # THIP_ALLOW_NO_RECIPE_POS_V24 - recipe chỉ cảnh báo, không chặn bán.

    conn.execute(
        text("""
            UPDATE products
            SET
                base_price=:base_price,
                is_active=:is_active
            WHERE id=:product_id
        """),
        {
            "base_price":
                price,

            "is_active":
                active,

            "product_id":
                product_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_PRODUCT_UPDATED",
        entity_type=
            "product",
        entity_id=
            product_id,
        before={
            "base_price":
                str(
                    row["base_price"]
                ),

            "is_active":
                row["is_active"],
        },
        after={
            "base_price":
                str(price),

            "is_active":
                active,
        },
    )

    return {
        "id":
            int(product_id),

        "base_price":
            price,

        "is_active":
            active,
    }


def create_variant(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    name: str,
    price_delta=0,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên size không được trống."
        )

    variant_id = conn.execute(
        text("""
            INSERT INTO product_variants (
                product_id,
                name,
                price_delta,
                is_active
            )
            VALUES (
                :product_id,
                :name,
                :price_delta,
                true
            )
            RETURNING id
        """),
        {
            "product_id":
                product_id,

            "name":
                name,

            "price_delta":
                D(price_delta),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_VARIANT_CREATED",
        entity_type=
            "product_variant",
        entity_id=
            variant_id,
    )

    return {
        "id":
            int(variant_id),

        "name":
            name,
    }


def create_option_group(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    name: str,
    min_select=0,
    max_select=1,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    group_id = conn.execute(
        text("""
            INSERT INTO product_option_groups (
                product_id,
                name,
                min_select,
                max_select
            )
            VALUES (
                :product_id,
                :name,
                :min_select,
                :max_select
            )
            RETURNING id
        """),
        {
            "product_id":
                product_id,

            "name":
                str(name).strip(),

            "min_select":
                int(min_select),

            "max_select":
                int(max_select),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_OPTION_GROUP_CREATED",
        entity_type=
            "product_option_group",
        entity_id=
            group_id,
    )

    return {
        "id":
            int(group_id),
    }


def create_option(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    group_id: int,
    name: str,
    price_delta=0,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    option_id = conn.execute(
        text("""
            INSERT INTO product_options (
                option_group_id,
                name,
                price_delta,
                is_active
            )
            VALUES (
                :group_id,
                :name,
                :price_delta,
                true
            )
            RETURNING id
        """),
        {
            "group_id":
                group_id,

            "name":
                str(name).strip(),

            "price_delta":
                D(price_delta),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_OPTION_CREATED",
        entity_type=
            "product_option",
        entity_id=
            option_id,
    )

    return {
        "id":
            int(option_id),
    }


# ======================================================================
# CASHIER SHIFT
# ======================================================================

def _shift_totals(
    conn,
    *,
    branch_id: int,
    start_time,
    end_time,
):
    payments = conn.execute(
        text("""
            SELECT
                COALESCE(
                    SUM(amount)
                    FILTER (
                        WHERE method='CASH'
                    ),
                    0
                )
                    AS cash_sales,

                COALESCE(
                    SUM(amount)
                    FILTER (
                        WHERE method='QR'
                    ),
                    0
                )
                    AS qr_sales,

                COALESCE(
                    SUM(amount),
                    0
                )
                    AS gross_sales

            FROM payments

            WHERE branch_id=
                    :branch_id

              AND status='completed'

              AND source='POS_V1'

              AND paid_at >=
                    :start_time

              AND paid_at <
                    :end_time
        """),
        {
            "branch_id":
                branch_id,

            "start_time":
                start_time,

            "end_time":
                end_time,
        },
    ).mappings().one()

    refunds = conn.execute(
        text("""
            SELECT
                COALESCE(
                    SUM(amount)
                    FILTER (
                        WHERE method='CASH'
                    ),
                    0
                )
                    AS cash_refunds,

                COALESCE(
                    SUM(amount)
                    FILTER (
                        WHERE method='QR'
                    ),
                    0
                )
                    AS qr_refunds,

                COALESCE(
                    SUM(amount),
                    0
                )
                    AS refund_total

            FROM pos_refunds

            WHERE branch_id=
                    :branch_id

              AND created_at >=
                    :start_time

              AND created_at <
                    :end_time
        """),
        {
            "branch_id":
                branch_id,

            "start_time":
                start_time,

            "end_time":
                end_time,
        },
    ).mappings().one()

    order_count = conn.execute(
        text("""
            SELECT COUNT(*)

            FROM orders o

            WHERE o.branch_id=
                    :branch_id

              AND o.source=
                    'POS_V1'

              AND o.status=
                    'paid'

              AND EXISTS (
                    SELECT 1

                    FROM payments p

                    WHERE p.dining_session_id=
                            o.dining_session_id

                      AND p.status=
                            'completed'

                      AND p.source=
                            'POS_V1'

                      AND p.paid_at >=
                            :start_time

                      AND p.paid_at <
                            :end_time
              )
        """),
        {
            "branch_id":
                branch_id,

            "start_time":
                start_time,

            "end_time":
                end_time,
        },
    ).scalar_one()

    cash_sales = D(
        payments["cash_sales"]
    )

    qr_sales = D(
        payments["qr_sales"]
    )

    gross_sales = D(
        payments["gross_sales"]
    )

    cash_refunds = D(
        refunds["cash_refunds"]
    )

    qr_refunds = D(
        refunds["qr_refunds"]
    )

    refund_total = D(
        refunds["refund_total"]
    )

    return {
        "cash_sales":
            cash_sales,

        "qr_sales":
            qr_sales,

        "gross_sales":
            gross_sales,

        "cash_refunds":
            cash_refunds,

        "qr_refunds":
            qr_refunds,

        "refund_total":
            refund_total,

        "net_sales":
            gross_sales
            - refund_total,

        "order_count":
            int(order_count),
    }


def current_cashier_shift(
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

    row = _open_cashier_shift(
        conn,
        branch_id=
            branch_id,
    )

    if not row:
        return None

    now = conn.execute(
        text("SELECT now()")
    ).scalar_one()

    totals = _shift_totals(
        conn,
        branch_id=
            branch_id,
        start_time=
            row["opened_at"],
        end_time=
            now,
    )

    expected_cash = (
        D(row["opening_cash"])
        + totals["cash_sales"]
        - totals["cash_refunds"]
    )

    return {
        **dict(row),

        **totals,

        "expected_cash":
            expected_cash,
    }


def open_cashier_shift(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    opening_cash,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.shift.manage",
        branch_id=
            branch_id,
    )

    existing = _open_cashier_shift(
        conn,
        branch_id=
            branch_id,
        for_update=True,
    )

    if existing:
        return {
            **dict(existing),
            "idempotent":
                True,
        }

    opening_cash = D(
        opening_cash
    )

    if opening_cash < 0:
        raise ValueError(
            "Tiền đầu ca không được âm."
        )

    shift_id = conn.execute(
        text("""
            INSERT INTO pos_cashier_shifts (
                branch_id,
                opened_by,
                opening_cash,
                status
            )
            VALUES (
                :branch_id,
                :opened_by,
                :opening_cash,
                'OPEN'
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,

            "opened_by":
                actor["id"],

            "opening_cash":
                opening_cash,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_CASHIER_SHIFT_OPENED",
        entity_type=
            "pos_cashier_shift",
        entity_id=
            shift_id,
        after={
            "opening_cash":
                str(opening_cash),
        },
    )

    return {
        "id":
            int(shift_id),

        "branch_id":
            int(branch_id),

        "opening_cash":
            opening_cash,

        "status":
            "OPEN",

        "idempotent":
            False,
    }


def close_cashier_shift(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    actual_cash,
    note=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.shift.manage",
        branch_id=
            branch_id,
    )

    shift = _open_cashier_shift(
        conn,
        branch_id=
            branch_id,
        for_update=True,
    )

    if not shift:
        raise ValueError(
            "Không có ca thu ngân đang mở."
        )

    if (
        int(shift["opened_by"])
        != int(actor["id"])
        and not _has_role(
            conn,
            user_id=
                actor["id"],
            codes=[
                "OWNER",
                "MANAGER",
            ],
        )
    ):
        raise PermissionError(
            "Chỉ người mở ca hoặc "
            "OWNER/MANAGER được đóng ca."
        )

    actual_cash = D(
        actual_cash
    )

    if actual_cash < 0:
        raise ValueError(
            "Tiền thực tế không được âm."
        )

    closed_at = conn.execute(
        text("SELECT now()")
    ).scalar_one()

    totals = _shift_totals(
        conn,
        branch_id=
            branch_id,
        start_time=
            shift["opened_at"],
        end_time=
            closed_at,
    )

    expected_cash = (
        D(shift["opening_cash"])
        + totals["cash_sales"]
        - totals["cash_refunds"]
    )

    difference = (
        actual_cash
        - expected_cash
    )

    conn.execute(
        text("""
            UPDATE pos_cashier_shifts
            SET
                status='CLOSED',
                closed_by=
                    :closed_by,
                closed_at=
                    :closed_at,
                actual_cash=
                    :actual_cash,
                expected_cash=
                    :expected_cash,
                difference_cash=
                    :difference_cash,
                cash_sales=
                    :cash_sales,
                qr_sales=
                    :qr_sales,
                refund_total=
                    :refund_total,
                net_sales=
                    :net_sales,
                order_count=
                    :order_count,
                note=
                    :note
            WHERE id=:shift_id
        """),
        {
            "closed_by":
                actor["id"],

            "closed_at":
                closed_at,

            "actual_cash":
                actual_cash,

            "expected_cash":
                expected_cash,

            "difference_cash":
                difference,

            "cash_sales":
                totals["cash_sales"],

            "qr_sales":
                totals["qr_sales"],

            "refund_total":
                totals["refund_total"],

            "net_sales":
                totals["net_sales"],

            "order_count":
                totals["order_count"],

            "note":
                note,

            "shift_id":
                shift["id"],
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_CASHIER_SHIFT_CLOSED",
        entity_type=
            "pos_cashier_shift",
        entity_id=
            shift["id"],
        after={
            "expected_cash":
                str(expected_cash),

            "actual_cash":
                str(actual_cash),

            "difference":
                str(difference),

            "net_sales":
                str(
                    totals["net_sales"]
                ),
        },
    )

    return {
        "shift_id":
            int(shift["id"]),

        **totals,

        "opening_cash":
            D(
                shift["opening_cash"]
            ),

        "expected_cash":
            expected_cash,

        "actual_cash":
            actual_cash,

        "difference_cash":
            difference,

        "status":
            "CLOSED",
    }


# ======================================================================
# SAFE PAYMENT
# ======================================================================

def pay_session_safe(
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
                id,
                branch_id,
                status,
                source
            FROM dining_sessions
            WHERE id=:session_id
            FOR UPDATE
        """),
        {
            "session_id":
                session_id,
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy session."
        )

    if session["source"] != POS_SOURCE:
        raise ValueError(
            "Không thanh toán session lịch sử."
        )

    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.pay",
        branch_id=
            session["branch_id"],
    )

    shift = _open_cashier_shift(
        conn,
        branch_id=
            session["branch_id"],
    )

    if not shift:
        raise ValueError(
            "Chưa mở ca thu ngân. "
            "Hãy mở ca trước khi thanh toán."
        )

    draft_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM orders
            WHERE dining_session_id=
                    :session_id
              AND source='POS_V1'
              AND status='draft'
        """),
        {
            "session_id":
                session_id,
        },
    ).scalar_one()

    if draft_count:
        raise ValueError(
            "Còn order chưa xác nhận."
        )

    confirmed_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM orders
            WHERE dining_session_id=
                    :session_id
              AND source='POS_V1'
              AND status='confirmed'
        """),
        {
            "session_id":
                session_id,
        },
    ).scalar_one()

    if confirmed_count == 0:
        raise ValueError(
            "Không có order hợp lệ "
            "để thanh toán."
        )

    return pay_session(
        conn,
        actor_user_id=
            actor_user_id,
        session_id=
            session_id,
        method=
            method,
        amount=
            amount,
        request_id=
            request_id,
        reference=
            reference,
    )


# ======================================================================
# CANCEL + RELEASE TABLE
# ======================================================================

def cancel_order_and_close(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    note=None,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                dining_session_id,
                source
            FROM orders
            WHERE id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy order."
        )

    result = cancel_order(
        conn,
        actor_user_id=
            actor_user_id,
        order_id=
            order_id,
        note=
            note,
    )

    remaining = conn.execute(
        text("""
            SELECT COUNT(*)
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
                row[
                    "dining_session_id"
                ],
        },
    ).scalar_one()

    session_closed = False

    if remaining == 0:

        session = conn.execute(
            text("""
                SELECT
                    ds.id,
                    ds.table_id,
                    ds.status,

                    t.code
                        AS table_code

                FROM dining_sessions ds

                JOIN restaurant_tables t
                  ON t.id=
                     ds.table_id

                WHERE ds.id=
                        :session_id

                FOR UPDATE OF ds, t
            """),
            {
                "session_id":
                    row[
                        "dining_session_id"
                    ],
            },
        ).mappings().first()

        if (
            session
            and session["status"]
                == "open"
        ):
            conn.execute(
                text("""
                    UPDATE dining_sessions
                    SET
                        status='closed',
                        closed_at=now(),
                        closed_by=
                            :user_id
                    WHERE id=:id
                """),
                {
                    "user_id":
                        actor_user_id,

                    "id":
                        session["id"],
                },
            )

            if (
                session["table_code"]
                != "TAKEAWAY"
            ):
                conn.execute(
                    text("""
                        UPDATE restaurant_tables
                        SET status='available'
                        WHERE id=:table_id
                    """),
                    {
                        "table_id":
                            session[
                                "table_id"
                            ],
                    },
                )

            session_closed = True

    return {
        **result,

        "session_closed":
            session_closed,
    }


# ======================================================================
# REFUND / VOID
# ======================================================================

def refund_payment(
    conn,
    *,
    actor_user_id: int,
    payment_id: int,
    refund_type: str,
    amount,
    reason: str,
    request_id: str,
):
    payment = conn.execute(
        text("""
            SELECT
                *
            FROM payments
            WHERE id=:payment_id
            FOR UPDATE
        """),
        {
            "payment_id":
                payment_id,
        },
    ).mappings().first()

    if not payment:
        raise ValueError(
            "Không tìm thấy payment."
        )

    if payment["source"] != POS_SOURCE:
        raise ValueError(
            "Không refund payment lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.refund",
        branch_id=
            payment["branch_id"],
    )

    if payment["status"] != "completed":
        raise ValueError(
            "Payment không ở trạng thái completed."
        )

    if not _open_cashier_shift(
        conn,
        branch_id=
            payment["branch_id"],
    ):
        raise ValueError(
            "Phải mở ca thu ngân trước khi refund."
        )

    request_id = (
        request_id or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id."
        )

    existing = conn.execute(
        text("""
            SELECT *
            FROM pos_refunds
            WHERE branch_id=:branch_id
              AND request_id=:request_id
            LIMIT 1
        """),
        {
            "branch_id":
                payment["branch_id"],

            "request_id":
                request_id,
        },
    ).mappings().first()

    if existing:
        return {
            **dict(existing),

            "idempotent":
                True,
        }

    already = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(amount),
                    0
                )
                FROM pos_refunds
                WHERE payment_id=
                    :payment_id
            """),
            {
                "payment_id":
                    payment_id,
            },
        ).scalar_one()
    )

    remaining = (
        D(payment["amount"])
        - already
    )

    if remaining <= 0:
        raise ValueError(
            "Payment đã được refund hết."
        )

    kind = (
        refund_type
        or ""
    ).strip().upper()

    if kind not in {
        "REFUND",
        "VOID",
    }:
        raise ValueError(
            "refund_type chỉ nhận REFUND hoặc VOID."
        )

    if kind == "VOID":
        refund_amount = remaining

    else:
        refund_amount = D(
            amount
        )

    if (
        refund_amount <= 0
        or refund_amount > remaining
    ):
        raise ValueError(
            f"Số tiền hoàn tối đa {remaining}."
        )

    reason = (
        reason or ""
    ).strip()

    if not reason:
        raise ValueError(
            "Phải nhập lý do hoàn tiền."
        )

    refund_id = conn.execute(
        text("""
            INSERT INTO pos_refunds (
                branch_id,
                dining_session_id,
                payment_id,
                refund_type,
                method,
                amount,
                reason,
                request_id,
                created_by
            )
            VALUES (
                :branch_id,
                :session_id,
                :payment_id,
                :refund_type,
                :method,
                :amount,
                :reason,
                :request_id,
                :created_by
            )
            RETURNING id
        """),
        {
            "branch_id":
                payment["branch_id"],

            "session_id":
                payment[
                    "dining_session_id"
                ],

            "payment_id":
                payment_id,

            "refund_type":
                kind,

            "method":
                payment["method"],

            "amount":
                refund_amount,

            "reason":
                reason,

            "request_id":
                request_id,

            "created_by":
                actor["id"],
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            payment["branch_id"],
        action=
            "POS_PAYMENT_REFUNDED",
        entity_type=
            "payment",
        entity_id=
            payment_id,
        after={
            "refund_id":
                int(refund_id),

            "refund_type":
                kind,

            "amount":
                str(refund_amount),

            "inventory_reversed":
                False,

            "reason":
                reason,
        },
    )

    return {
        "id":
            int(refund_id),

        "payment_id":
            int(payment_id),

        "refund_type":
            kind,

        "method":
            payment["method"],

        "amount":
            refund_amount,

        "remaining_after":
            remaining
            - refund_amount,

        "inventory_reversed":
            False,

        "idempotent":
            False,
    }


# ======================================================================
# HISTORY
# ======================================================================

def history_orders(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    business_date,
    search="",
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.history",
        branch_id=
            branch_id,
    )

    search = (
        search or ""
    ).strip()

    q = (
        "%"
        + search
        + "%"
    )

    rows = conn.execute(
        text("""
            SELECT
                o.id,
                o.order_no,
                o.status,

                o.subtotal,
                o.discount_total,
                o.grand_total,

                o.discount_type,
                o.discount_value,
                o.discount_reason,

                o.created_at,

                ds.id
                    AS session_id,

                ds.opened_at,
                ds.closed_at,

                t.name
                    AS table_name,

                t.code
                    AS table_code,

                u.full_name
                    AS created_by_name,

                COALESCE(
                    pay.paid_total,
                    0
                )
                    AS paid_total,

                COALESCE(
                    pay.methods,
                    ''
                )
                    AS payment_methods,

                pay.primary_payment_id,

                COALESCE(
                    ref.refund_total,
                    0
                )
                    AS refund_total

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN restaurant_tables t
              ON t.id=
                 ds.table_id

            LEFT JOIN users u
              ON u.id=
                 o.created_by

            LEFT JOIN LATERAL (
                SELECT
                    SUM(p.amount)
                        AS paid_total,

                    STRING_AGG(
                        DISTINCT p.method,
                        ', '
                    )
                        AS methods,

                    MAX(p.id)
                        AS primary_payment_id,

                    MAX(p.paid_at)
                        AS last_paid_at

                FROM payments p

                WHERE p.dining_session_id=
                        ds.id

                  AND p.status=
                        'completed'

                  AND p.source=
                        'POS_V1'
            ) pay
              ON true

            LEFT JOIN LATERAL (
                SELECT
                    SUM(r.amount)
                        AS refund_total

                FROM pos_refunds r

                WHERE r.dining_session_id=
                        ds.id
            ) ref
              ON true

            WHERE o.branch_id=
                    :branch_id

              AND o.source=
                    'POS_V1'

              AND (
                    COALESCE(
                        pay.last_paid_at,
                        o.created_at
                    )
                    AT TIME ZONE
                    'Asia/Ho_Chi_Minh'
                  )::date
                    =
                    CAST(
                        :business_date
                        AS DATE
                    )

              AND (
                    :search=''

                    OR o.order_no
                        ILIKE :q

                    OR t.name
                        ILIKE :q

                    OR t.code
                        ILIKE :q
              )

            ORDER BY
                COALESCE(
                    pay.last_paid_at,
                    o.created_at
                )
                DESC,

                o.id DESC

            LIMIT 200
        """),
        {
            "branch_id":
                branch_id,

            "business_date":
                str(business_date),

            "search":
                search,

            "q":
                q,
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


# ======================================================================
# RECEIPT
# ======================================================================

def receipt_detail(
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

                t.name
                    AS table_name,

                t.code
                    AS table_code,

                b.name
                    AS branch_name,

                s.name
                    AS store_name,

                u.full_name
                    AS created_by_name

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN restaurant_tables t
              ON t.id=
                 ds.table_id

            JOIN branches b
              ON b.id=
                 o.branch_id

            JOIN stores s
              ON s.id=
                 b.store_id

            LEFT JOIN users u
              ON u.id=
                 o.created_by

            WHERE o.id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy hóa đơn."
        )

    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.history",
        branch_id=
            order["branch_id"],
    )

    items = conn.execute(
        text("""
            SELECT *
            FROM order_items
            WHERE order_id=:order_id
              AND status NOT IN (
                    'cancelled',
                    'void'
              )
            ORDER BY id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().all()

    payments = conn.execute(
        text("""
            SELECT *
            FROM payments
            WHERE dining_session_id=
                    :session_id
              AND status='completed'
              AND source='POS_V1'
            ORDER BY id
        """),
        {
            "session_id":
                order[
                    "dining_session_id"
                ],
        },
    ).mappings().all()

    refunds = conn.execute(
        text("""
            SELECT *
            FROM pos_refunds
            WHERE dining_session_id=
                    :session_id
            ORDER BY id
        """),
        {
            "session_id":
                order[
                    "dining_session_id"
                ],
        },
    ).mappings().all()

    paid_total = sum(
        (
            D(x["amount"])
            for x in payments
        ),
        Decimal("0"),
    )

    refund_total = sum(
        (
            D(x["amount"])
            for x in refunds
        ),
        Decimal("0"),
    )

    return {
        "order":
            dict(order),

        "items": [
            dict(x)
            for x in items
        ],

        "payments": [
            dict(x)
            for x in payments
        ],

        "refunds": [
            dict(x)
            for x in refunds
        ],

        "paid_total":
            paid_total,

        "refund_total":
            refund_total,

        "net_paid":
            paid_total
            - refund_total,
    }


# ======================================================================
# DASHBOARD
# ======================================================================

def dashboard_range(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    start_time,
    end_time,
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.dashboard",
        branch_id=
            branch_id,
    )

    totals = _shift_totals(
        conn,
        branch_id=
            branch_id,
        start_time=
            start_time,
        end_time=
            end_time,
    )

    discount_total = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(o.discount_total),
                    0
                )

                FROM orders o

                WHERE o.branch_id=
                        :branch_id

                  AND o.source=
                        'POS_V1'

                  AND o.status=
                        'paid'

                  AND EXISTS (
                        SELECT 1

                        FROM payments p

                        WHERE
                            p.dining_session_id=
                                o.dining_session_id

                          AND p.status=
                                'completed'

                          AND p.source=
                                'POS_V1'

                          AND p.paid_at >=
                                :start_time

                          AND p.paid_at <
                                :end_time
                  )
            """),
            {
                "branch_id":
                    branch_id,

                "start_time":
                    start_time,

                "end_time":
                    end_time,
            },
        ).scalar_one()
    )

    cancelled_count = int(
        conn.execute(
            text("""
                SELECT COUNT(*)
                FROM orders
                WHERE branch_id=
                        :branch_id

                  AND source=
                        'POS_V1'

                  AND status=
                        'cancelled'

                  AND created_at >=
                        :start_time

                  AND created_at <
                        :end_time
            """),
            {
                "branch_id":
                    branch_id,

                "start_time":
                    start_time,

                "end_time":
                    end_time,
            },
        ).scalar_one()
    )

    cogs = D(
        conn.execute(
            text("""
                SELECT COALESCE(
                    SUM(
                        ABS(
                            ich.total_cost
                        )
                    ),
                    0
                )

                FROM pos_order_item_consumptions c

                JOIN ingredient_cost_history ich
                  ON ich.transaction_id=
                     c.inventory_transaction_id

                JOIN order_items oi
                  ON oi.id=
                     c.order_item_id

                JOIN orders o
                  ON o.id=
                     oi.order_id

                WHERE o.branch_id=
                        :branch_id

                  AND o.source=
                        'POS_V1'

                  AND o.status=
                        'paid'

                  AND EXISTS (
                        SELECT 1

                        FROM payments p

                        WHERE
                            p.dining_session_id=
                                o.dining_session_id

                          AND p.status=
                                'completed'

                          AND p.source=
                                'POS_V1'

                          AND p.paid_at >=
                                :start_time

                          AND p.paid_at <
                                :end_time
                  )
            """),
            {
                "branch_id":
                    branch_id,

                "start_time":
                    start_time,

                "end_time":
                    end_time,
            },
        ).scalar_one()
    )

    top_items = conn.execute(
        text("""
            SELECT
                oi.product_id,

                oi.product_name_snapshot
                    AS product_name,

                SUM(oi.quantity)
                    AS quantity,

                SUM(oi.line_total)
                    AS revenue

            FROM order_items oi

            JOIN orders o
              ON o.id=
                 oi.order_id

            WHERE o.branch_id=
                    :branch_id

              AND o.source=
                    'POS_V1'

              AND o.status=
                    'paid'

              AND oi.status NOT IN (
                    'cancelled',
                    'void'
              )

              AND EXISTS (
                    SELECT 1

                    FROM payments p

                    WHERE
                        p.dining_session_id=
                            o.dining_session_id

                      AND p.status=
                            'completed'

                      AND p.source=
                            'POS_V1'

                      AND p.paid_at >=
                            :start_time

                      AND p.paid_at <
                            :end_time
              )

            GROUP BY
                oi.product_id,
                oi.product_name_snapshot

            ORDER BY
                quantity DESC,
                revenue DESC

            LIMIT 10
        """),
        {
            "branch_id":
                branch_id,

            "start_time":
                start_time,

            "end_time":
                end_time,
        },
    ).mappings().all()

    net_revenue = D(
        totals["net_sales"]
    )

    gross_profit = (
        net_revenue
        - cogs
    )

    average_ticket = (
        net_revenue
        / Decimal(
            totals["order_count"]
        )
        if totals["order_count"]
        else Decimal("0")
    )

    return {
        **totals,

        "discount_total":
            discount_total,

        "cancelled_count":
            cancelled_count,

        "cogs":
            cogs,

        "gross_profit":
            gross_profit,

        "average_ticket":
            average_ticket,

        "top_items": [
            dict(x)
            for x in top_items
        ],
    }


def dashboard_today(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    bounds = conn.execute(
        text("""
            SELECT
                (
                    date_trunc(
                        'day',
                        now()
                        AT TIME ZONE
                        'Asia/Ho_Chi_Minh'
                    )
                    AT TIME ZONE
                    'Asia/Ho_Chi_Minh'
                )
                    AS start_time,

                (
                    (
                        date_trunc(
                            'day',
                            now()
                            AT TIME ZONE
                            'Asia/Ho_Chi_Minh'
                        )
                        + interval '1 day'
                    )
                    AT TIME ZONE
                    'Asia/Ho_Chi_Minh'
                )
                    AS end_time
        """)
    ).mappings().one()

    result = dashboard_range(
        conn,
        actor_user_id=
            actor_user_id,
        branch_id=
            branch_id,
        start_time=
            bounds["start_time"],
        end_time=
            bounds["end_time"],
    )

    return {
        "start_time":
            bounds["start_time"],

        "end_time":
            bounds["end_time"],

        **result,
    }


# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_BOARD
# ======================================================================
_thip_kitchen_board_before_v11 = kitchen_board

def kitchen_board(conn, *, actor_user_id: int, branch_id: int, station=None):
    from app import kitchen_routing_v1 as _kr
    result=_thip_kitchen_board_before_v11(
        conn, actor_user_id=actor_user_id, branch_id=branch_id, station=station
    )
    cfg=_kr.raw_config(conn,branch_id=branch_id)
    names={x['code']:x['name'] for x in cfg['stations'] if x['is_active']}
    wanted=str(station or '').strip().upper() or None
    def filt(rows):
        out=[]
        for raw in rows or []:
            row=dict(raw)
            code=str(row.get('production_station') or '').strip().upper()
            if not code or code not in names: continue
            if wanted and code!=wanted: continue
            row['production_station_code']=code
            row['production_station']=names[code]
            out.append(row)
        return out
    if isinstance(result,dict):
        out=dict(result)
        for key in ('confirmed','preparing','ready'):
            if key in out: out[key]=[] if not cfg['enabled'] else filt(out.get(key))
        return out
    if isinstance(result,list):
        return [] if not cfg['enabled'] else filt(result)
    return result
