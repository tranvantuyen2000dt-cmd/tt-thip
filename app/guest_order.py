from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO

import secrets
import qrcode

from sqlalchemy import text

from app.pos_service import (
    POS_SOURCE,
    _actor,
    _audit,
    open_sale,
    add_order_item,
    confirm_order,
)


def D(value):
    if value is None:
        return Decimal("0")

    if isinstance(value, Decimal):
        return value

    return Decimal(str(value))


def _table(
    conn,
    *,
    qr_token: str,
    lock=False,
):
    sql = """
        SELECT
            t.id,
            t.branch_id,
            t.name,
            t.code,
            t.qr_token,
            t.status,

            b.store_id,
            b.name AS branch_name,

            s.name AS store_name

        FROM restaurant_tables t

        JOIN branches b
          ON b.id=t.branch_id

        JOIN stores s
          ON s.id=b.store_id

        WHERE t.qr_token=:qr_token
          AND t.code <> 'TAKEAWAY'
    """

    if lock:
        sql += " FOR UPDATE OF t"

    row = conn.execute(
        text(sql),
        {
            "qr_token":
                qr_token,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "QR bàn không hợp lệ."
        )

    if row["status"] == "disabled":
        raise ValueError(
            "Bàn đang tạm khóa."
        )

    return row


def _legacy_session_exists(
    conn,
    *,
    table_id: int,
):
    return bool(
        conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1

                    FROM dining_sessions

                    WHERE table_id=:table_id
                      AND status='open'

                      AND COALESCE(
                            source,
                            ''
                          )
                          <>
                          :source
                )
            """),
            {
                "table_id":
                    table_id,

                "source":
                    POS_SOURCE,
            },
        ).scalar_one()
    )


def guest_menu(
    conn,
    *,
    qr_token: str,
):
    table = _table(
        conn,
        qr_token=qr_token,
    )

    products = conn.execute(
        text("""
            SELECT
                p.id,
                p.name,
                p.base_price,

                c.name
                    AS category_name

            FROM products p

            LEFT JOIN categories c
              ON c.id=p.category_id

            WHERE p.store_id=:store_id
              AND p.is_active=true

            ORDER BY
                c.sort_order NULLS LAST,
                p.id
        """),
        {
            "store_id":
                table["store_id"],
        },
    ).mappings().all()

    menu = []

    for product in products:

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
                    product["id"],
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
                    product["id"],
            },
        ).mappings().all()

        group_data = []

        for group in groups:

            options = conn.execute(
                text("""
                    SELECT
                        id,
                        name,
                        price_delta

                    FROM product_options

                    WHERE option_group_id=:group_id
                      AND is_active=true

                    ORDER BY id
                """),
                {
                    "group_id":
                        group["id"],
                },
            ).mappings().all()

            group_data.append({
                **dict(group),

                "options": [
                    dict(x)
                    for x in options
                ],
            })

        menu.append({
            **dict(product),

            "variants": [
                dict(x)
                for x in variants
            ],

            "option_groups":
                group_data,
        })

    return {
        "table": {
            "id":
                table["id"],

            "name":
                table["name"],

            "code":
                table["code"],

            "branch_name":
                table["branch_name"],

            "store_name":
                table["store_name"],
        },

        "menu":
            menu,
    }


def _price_item(
    conn,
    *,
    store_id: int,
    item,
):
    product_id = int(
        item["product_id"]
    )

    quantity = D(
        item.get(
            "quantity",
            1,
        )
    )

    if quantity <= 0 or quantity > 99:
        raise ValueError(
            "Số lượng món không hợp lệ."
        )

    product = conn.execute(
        text("""
            SELECT
                id,
                name,
                base_price

            FROM products

            WHERE id=:product_id
              AND store_id=:store_id
              AND is_active=true
        """),
        {
            "product_id":
                product_id,

            "store_id":
                store_id,
        },
    ).mappings().first()

    if not product:
        raise ValueError(
            "Món không tồn tại hoặc đã tắt."
        )

    variant = None

    variant_id = item.get(
        "variant_id"
    )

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
                    int(variant_id),

                "product_id":
                    product_id,
            },
        ).mappings().first()

        if not variant:
            raise ValueError(
                "Size không hợp lệ."
            )

    option_ids = [
        int(x)
        for x
        in (
            item.get("option_ids")
            or []
        )
    ]

    if len(option_ids) != len(set(option_ids)):
        raise ValueError(
            "Không chọn topping trùng."
        )

    options = []

    if option_ids:

        options = conn.execute(
            text("""
                SELECT
                    po.id,
                    po.name,
                    po.price_delta,

                    pog.id
                        AS group_id

                FROM product_options po

                JOIN product_option_groups pog
                  ON pog.id=po.option_group_id

                WHERE po.id = ANY(
                        CAST(
                            :ids
                            AS BIGINT[]
                        )
                      )

                  AND po.is_active=true
                  AND pog.product_id=:product_id
            """),
            {
                "ids":
                    option_ids,

                "product_id":
                    product_id,
            },
        ).mappings().all()

        if len(options) != len(option_ids):
            raise ValueError(
                "Topping không thuộc món."
            )

    groups = conn.execute(
        text("""
            SELECT
                id,
                min_select,
                max_select

            FROM product_option_groups

            WHERE product_id=:product_id
        """),
        {
            "product_id":
                product_id,
        },
    ).mappings().all()

    count_by_group = {}

    for option in options:

        group_id = option[
            "group_id"
        ]

        count_by_group[group_id] = (
            count_by_group.get(
                group_id,
                0,
            )
            + 1
        )

    for group in groups:

        count = count_by_group.get(
            group["id"],
            0,
        )

        if (
            count < group["min_select"]
            or count > group["max_select"]
        ):
            raise ValueError(
                "Số topping không đúng yêu cầu."
            )

    unit_price = D(
        product["base_price"]
    )

    if variant:
        unit_price += D(
            variant["price_delta"]
        )

    for option in options:
        unit_price += D(
            option["price_delta"]
        )

    return {
        "product_id":
            product_id,

        "variant_id":
            (
                variant["id"]
                if variant
                else None
            ),

        "product_name":
            product["name"],

        "variant_name":
            (
                variant["name"]
                if variant
                else None
            ),

        "quantity":
            quantity,

        "unit_price":
            unit_price,

        "line_total":
            unit_price * quantity,

        "note":
            (
                str(
                    item.get("note")
                    or ""
                ).strip()
                or None
            ),

        "options": [
            {
                "option_id":
                    x["id"],

                "name":
                    x["name"],

                "price_delta":
                    D(
                        x["price_delta"]
                    ),
            }
            for x in options
        ],
    }


def submit_request(
    conn,
    *,
    qr_token: str,
    payload,
):
    table = _table(
        conn,
        qr_token=qr_token,
        lock=True,
    )

    if _legacy_session_exists(
        conn,
        table_id=table["id"],
    ):
        raise ValueError(
            "Bàn đang có phiên cũ. "
            "Vui lòng gọi nhân viên hỗ trợ."
        )

    request_id = str(
        payload.get("request_id")
        or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id."
        )

    existing = conn.execute(
        text("""
            SELECT
                id,
                public_token,
                status,
                total_amount

            FROM guest_order_requests

            WHERE table_id=:table_id
              AND request_id=:request_id

            LIMIT 1
        """),
        {
            "table_id":
                table["id"],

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

    pending = conn.execute(
        text("""
            SELECT COUNT(*)

            FROM guest_order_requests

            WHERE table_id=:table_id
              AND status='PENDING'

              AND created_at >
                    now()
                    - interval '15 minutes'
        """),
        {
            "table_id":
                table["id"],
        },
    ).scalar_one()

    if pending >= 10:
        raise ValueError(
            "Bàn đang có nhiều yêu cầu chờ xử lý."
        )

    items = payload.get(
        "items"
    ) or []

    if (
        not isinstance(items, list)
        or not items
        or len(items) > 30
    ):
        raise ValueError(
            "Danh sách món không hợp lệ."
        )

    priced = [
        _price_item(
            conn,
            store_id=table["store_id"],
            item=item,
        )
        for item in items
    ]

    total = sum(
        (
            x["line_total"]
            for x in priced
        ),
        Decimal("0"),
    )

    public_token = secrets.token_urlsafe(
        32
    )

    db_request_id = conn.execute(
        text("""
            INSERT INTO guest_order_requests (
                branch_id,
                table_id,
                public_token,
                request_id,
                status,
                guest_name,
                note,
                total_amount
            )
            VALUES (
                :branch_id,
                :table_id,
                :public_token,
                :request_id,
                'PENDING',
                :guest_name,
                :note,
                :total_amount
            )
            RETURNING id
        """),
        {
            "branch_id":
                table["branch_id"],

            "table_id":
                table["id"],

            "public_token":
                public_token,

            "request_id":
                request_id,

            "guest_name":
                (
                    str(
                        payload.get(
                            "guest_name"
                        )
                        or ""
                    ).strip()[:120]
                    or None
                ),

            "note":
                (
                    str(
                        payload.get("note")
                        or ""
                    ).strip()
                    or None
                ),

            "total_amount":
                total,
        },
    ).scalar_one()

    for item in priced:

        item_id = conn.execute(
            text("""
                INSERT INTO guest_order_request_items (
                    guest_order_request_id,
                    product_id,
                    variant_id,
                    product_name_snapshot,
                    variant_name_snapshot,
                    unit_price_snapshot,
                    quantity,
                    line_total_snapshot,
                    note
                )
                VALUES (
                    :request_id,
                    :product_id,
                    :variant_id,
                    :product_name,
                    :variant_name,
                    :unit_price,
                    :quantity,
                    :line_total,
                    :note
                )
                RETURNING id
            """),
            {
                "request_id":
                    db_request_id,

                "product_id":
                    item["product_id"],

                "variant_id":
                    item["variant_id"],

                "product_name":
                    item["product_name"],

                "variant_name":
                    item["variant_name"],

                "unit_price":
                    item["unit_price"],

                "quantity":
                    item["quantity"],

                "line_total":
                    item["line_total"],

                "note":
                    item["note"],
            },
        ).scalar_one()

        for option in item["options"]:

            conn.execute(
                text("""
                    INSERT INTO guest_order_request_item_options (
                        guest_order_request_item_id,
                        option_id,
                        name_snapshot,
                        price_delta
                    )
                    VALUES (
                        :item_id,
                        :option_id,
                        :name,
                        :price_delta
                    )
                """),
                {
                    "item_id":
                        item_id,

                    "option_id":
                        option["option_id"],

                    "name":
                        option["name"],

                    "price_delta":
                        option["price_delta"],
                },
            )

    return {
        "id":
            int(db_request_id),

        "public_token":
            public_token,

        "status":
            "PENDING",

        "total_amount":
            total,

        "idempotent":
            False,
    }


def request_status(
    conn,
    *,
    public_token: str,
):
    row = conn.execute(
        text("""
            SELECT
                r.id,
                r.status,
                r.total_amount,
                r.reject_reason,
                r.created_at,
                r.reviewed_at,

                t.name
                    AS table_name,

                o.order_no

            FROM guest_order_requests r

            JOIN restaurant_tables t
              ON t.id=r.table_id

            LEFT JOIN orders o
              ON o.id=r.approved_order_id

            WHERE r.public_token=:token
        """),
        {
            "token":
                public_token,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy yêu cầu."
        )

    return dict(row)


def _create_addon_order(
    conn,
    *,
    branch_id: int,
    session_id: int,
    actor_user_id: int,
    request_id: int,
):
    columns = conn.execute(
        text("""
            SELECT
                column_name,
                is_nullable,
                column_default

            FROM information_schema.columns

            WHERE table_schema='public'
              AND table_name='orders'
        """)
    ).mappings().all()

    known = {
        "branch_id":
            branch_id,

        "dining_session_id":
            session_id,

        "order_no":
            (
                "QR-"
                + datetime.now(
                    timezone.utc
                ).strftime(
                    "%y%m%d%H%M%S"
                )
                + "-"
                + secrets.token_hex(3).upper()
            ),

        "status":
            "draft",

        "source":
            POS_SOURCE,

        "created_by":
            actor_user_id,

        "subtotal":
            Decimal("0"),

        "discount_total":
            Decimal("0"),

        "grand_total":
            Decimal("0"),

        "note":
            (
                "QR guest request "
                f"#{request_id}"
            ),
    }

    col_names = {
        x["column_name"]
        for x in columns
    }

    values = {
        k: v
        for k, v in known.items()
        if k in col_names
    }

    mandatory_unknown = [
        x["column_name"]

        for x in columns

        if x["is_nullable"] == "NO"
        and x["column_default"] is None
        and x["column_name"] not in values
        and x["column_name"] != "id"
    ]

    if mandatory_unknown:
        raise RuntimeError(
            "Orders có cột bắt buộc chưa được map: "
            + ", ".join(
                mandatory_unknown
            )
        )

    names = list(
        values.keys()
    )

    sql = """
        INSERT INTO orders (
            {columns}
        )
        VALUES (
            {values}
        )
        RETURNING id, order_no
    """.format(
        columns=", ".join(names),

        values=", ".join(
            ":" + x
            for x in names
        ),
    )

    return conn.execute(
        text(sql),
        values,
    ).mappings().one()


def list_requests(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    status="PENDING",
):
    _actor(
        conn,
        actor_user_id=actor_user_id,
        permission_code="pos.guest.manage",
        branch_id=branch_id,
    )

    rows = conn.execute(
        text("""
            SELECT
                r.*,

                t.name
                    AS table_name,

                t.code
                    AS table_code

            FROM guest_order_requests r

            JOIN restaurant_tables t
              ON t.id=r.table_id

            WHERE r.branch_id=:branch_id

              AND (
                    :status='ALL'
                    OR r.status=:status
                  )

            ORDER BY
                CASE
                    WHEN r.status='PENDING'
                    THEN 0
                    ELSE 1
                END,

                r.created_at DESC

            LIMIT 100
        """),
        {
            "branch_id":
                branch_id,

            "status":
                status,
        },
    ).mappings().all()

    output = []

    for row in rows:

        items = conn.execute(
            text("""
                SELECT
                    id,
                    product_name_snapshot,
                    variant_name_snapshot,
                    quantity,
                    line_total_snapshot,
                    note

                FROM guest_order_request_items

                WHERE guest_order_request_id=:request_id

                ORDER BY id
            """),
            {
                "request_id":
                    row["id"],
            },
        ).mappings().all()

        output.append({
            **dict(row),

            "items": [
                dict(x)
                for x in items
            ],
        })

    return output


def approve_request(
    conn,
    *,
    actor_user_id: int,
    request_id: int,
):
    request = conn.execute(
        text("""
            SELECT *
            FROM guest_order_requests
            WHERE id=:request_id
            FOR UPDATE
        """),
        {
            "request_id":
                request_id,
        },
    ).mappings().first()

    if not request:
        raise ValueError(
            "Không tìm thấy yêu cầu."
        )

    actor = _actor(
        conn,
        actor_user_id=actor_user_id,
        permission_code="pos.guest.manage",
        branch_id=request["branch_id"],
    )

    if request["status"] == "APPROVED":

        return {
            "request_id":
                request["id"],

            "status":
                "APPROVED",

            "session_id":
                request["approved_session_id"],

            "order_id":
                request["approved_order_id"],

            "idempotent":
                True,
        }

    if request["status"] != "PENDING":
        raise ValueError(
            "Yêu cầu không còn chờ duyệt."
        )

    if _legacy_session_exists(
        conn,
        table_id=request["table_id"],
    ):
        raise ValueError(
            "Bàn đang có session ngoài POS. "
            "Không tự ghép order."
        )

    warehouse_id = conn.execute(
        text("""
            SELECT id
            FROM warehouses
            WHERE branch_id=:branch_id
            ORDER BY id
            LIMIT 1
        """),
        {
            "branch_id":
                request["branch_id"],
        },
    ).scalar_one_or_none()

    if warehouse_id is None:
        raise ValueError(
            "Chi nhánh chưa có kho."
        )

    session_id = conn.execute(
        text("""
            SELECT id

            FROM dining_sessions

            WHERE table_id=:table_id
              AND status='open'
              AND source=:source

            ORDER BY opened_at DESC

            LIMIT 1

            FOR UPDATE
        """),
        {
            "table_id":
                request["table_id"],

            "source":
                POS_SOURCE,
        },
    ).scalar_one_or_none()

    if session_id is None:

        sale = open_sale(
            conn,
            actor_user_id=actor["id"],
            branch_id=request["branch_id"],
            table_id=request["table_id"],
            takeaway=False,
            note=(
                "QR guest request "
                f"#{request_id}"
            ),
        )

        session_id = int(
            sale["session_id"]
        )

        order_id = int(
            sale["order_id"]
        )

    else:

        order = _create_addon_order(
            conn,
            branch_id=request["branch_id"],
            session_id=int(session_id),
            actor_user_id=actor["id"],
            request_id=request_id,
        )

        order_id = int(
            order["id"]
        )

    items = conn.execute(
        text("""
            SELECT *
            FROM guest_order_request_items

            WHERE guest_order_request_id=:request_id

            ORDER BY id
        """),
        {
            "request_id":
                request_id,
        },
    ).mappings().all()

    for item in items:

        options = conn.execute(
            text("""
                SELECT option_id

                FROM guest_order_request_item_options

                WHERE guest_order_request_item_id=:item_id

                ORDER BY id
            """),
            {
                "item_id":
                    item["id"],
            },
        ).mappings().all()

        add_order_item(
            conn,
            actor_user_id=actor["id"],
            order_id=order_id,
            product_id=item["product_id"],
            quantity=item["quantity"],
            variant_id=item["variant_id"],
            options=[
                {
                    "option_id":
                        x["option_id"],

                    "quantity":
                        Decimal("1"),
                }
                for x in options
            ],
            note=item["note"],
        )

    current_total = D(
        conn.execute(
            text("""
                SELECT grand_total
                FROM orders
                WHERE id=:order_id
            """),
            {
                "order_id":
                    order_id,
            },
        ).scalar_one()
    )

    requested_total = D(
        request["total_amount"]
    )

    if current_total != requested_total:

        raise ValueError(
            "Giá menu đã thay đổi sau khi khách gửi. "
            "Yêu cầu chưa được duyệt."
        )

    confirm_order(
        conn,
        actor_user_id=actor["id"],
        order_id=order_id,
        warehouse_id=int(
            warehouse_id
        ),
    )

    conn.execute(
        text("""
            UPDATE guest_order_requests

            SET
                status='APPROVED',

                approved_session_id=
                    :session_id,

                approved_order_id=
                    :order_id,

                reviewed_by=
                    :reviewed_by,

                reviewed_at=
                    now(),

                updated_at=
                    now()

            WHERE id=:request_id
        """),
        {
            "session_id":
                session_id,

            "order_id":
                order_id,

            "reviewed_by":
                actor["id"],

            "request_id":
                request_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=request["branch_id"],
        action="QR_GUEST_ORDER_APPROVED",
        entity_type="guest_order_request",
        entity_id=request_id,
        after={
            "session_id":
                session_id,

            "order_id":
                order_id,

            "total":
                str(
                    requested_total
                ),
        },
    )

    return {
        "request_id":
            request_id,

        "status":
            "APPROVED",

        "session_id":
            session_id,

        "order_id":
            order_id,

        "idempotent":
            False,
    }


def reject_request(
    conn,
    *,
    actor_user_id: int,
    request_id: int,
    reason: str,
):
    row = conn.execute(
        text("""
            SELECT *
            FROM guest_order_requests
            WHERE id=:request_id
            FOR UPDATE
        """),
        {
            "request_id":
                request_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy yêu cầu."
        )

    actor = _actor(
        conn,
        actor_user_id=actor_user_id,
        permission_code="pos.guest.manage",
        branch_id=row["branch_id"],
    )

    if row["status"] != "PENDING":
        raise ValueError(
            "Yêu cầu không còn chờ duyệt."
        )

    reason = (
        reason
        or ""
    ).strip()

    if not reason:
        raise ValueError(
            "Phải nhập lý do từ chối."
        )

    conn.execute(
        text("""
            UPDATE guest_order_requests

            SET
                status='REJECTED',
                reject_reason=:reason,
                reviewed_by=:user_id,
                reviewed_at=now(),
                updated_at=now()

            WHERE id=:request_id
        """),
        {
            "reason":
                reason,

            "user_id":
                actor["id"],

            "request_id":
                request_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=row["branch_id"],
        action="QR_GUEST_ORDER_REJECTED",
        entity_type="guest_order_request",
        entity_id=request_id,
        after={
            "reason":
                reason,
        },
    )

    return {
        "request_id":
            request_id,

        "status":
            "REJECTED",
    }


def qr_links(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    _actor(
        conn,
        actor_user_id=actor_user_id,
        permission_code="pos.guest.manage",
        branch_id=branch_id,
    )

    rows = conn.execute(
        text("""
            SELECT
                id,
                name,
                code,
                qr_token,
                status

            FROM restaurant_tables

            WHERE branch_id=:branch_id
              AND code <> 'TAKEAWAY'

            ORDER BY id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()

    return [
        {
            **dict(x),

            "url":
                (
                    "https://thip.vn/q/"
                    + x["qr_token"]
                ),
        }
        for x in rows
    ]


def qr_link_for_table(
    conn,
    *,
    actor_user_id: int,
    table_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                name,
                code,
                qr_token

            FROM restaurant_tables

            WHERE id=:table_id
              AND code <> 'TAKEAWAY'
        """),
        {
            "table_id":
                table_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy bàn."
        )

    _actor(
        conn,
        actor_user_id=actor_user_id,
        permission_code="pos.guest.manage",
        branch_id=row["branch_id"],
    )

    return {
        **dict(row),

        "url":
            (
                "https://thip.vn/q/"
                + row["qr_token"]
            ),
    }


def qr_png_bytes(
    url: str,
):
    qr = qrcode.QRCode(
        version=None,
        error_correction=
            qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )

    qr.add_data(
        url
    )

    qr.make(
        fit=True
    )

    image = qr.make_image(
        fill_color="black",
        back_color="white",
    )

    buffer = BytesIO()

    image.save(
        buffer,
        format="PNG",
    )

    return buffer.getvalue()
