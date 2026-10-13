from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
import secrets

from sqlalchemy import text

from app.pos_service import (
    _actor,
    _audit,
)

import app.pos_ops_v3 as ops


ZERO = Decimal("0")


def D(value):
    if value is None:
        return ZERO

    if isinstance(
        value,
        Decimal,
    ):
        return value

    return Decimal(
        str(value)
    )


def actor_id(auth):
    if isinstance(
        auth,
        dict,
    ):
        for key in (
            "user_id",
            "id",
        ):
            if auth.get(key) is not None:
                return int(
                    auth[key]
                )

    for key in (
        "user_id",
        "id",
    ):
        value=getattr(
            auth,
            key,
            None,
        )

        if value is not None:
            return int(value)

    raise ValueError(
        "Không xác định được user."
    )


def ctx(
    conn,
    branch_id,
):
    row=conn.execute(
        text("""
            SELECT
                b.id AS branch_id,
                b.store_id,
                s.organization_id

            FROM branches b

            JOIN stores s
              ON s.id=b.store_id

            WHERE b.id=:branch_id
        """),
        {
            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy chi nhánh."
        )

    return dict(row)


def permit(
    conn,
    *,
    user_id,
    branch_id,
    permission,
):
    return _actor(
        conn,
        actor_user_id=
            int(user_id),

        permission_code=
            permission,

        branch_id=
            int(branch_id),
    )


def audit(
    conn,
    *,
    actor,
    branch_id,
    action,
    entity_type,
    entity_id,
    after=None,
):
    return _audit(
        conn,
        actor=actor,
        branch_id=
            int(branch_id),

        action=
            action,

        entity_type=
            entity_type,

        entity_id=
            entity_id,

        after=
            after,
    )


def loyalty_setting(
    conn,
    store_id,
):
    row=conn.execute(
        text("""
            SELECT *
            FROM loyalty_settings
            WHERE store_id=:store_id
        """),
        {
            "store_id":
                int(store_id),
        },
    ).mappings().first()

    if not row:
        conn.execute(
            text("""
                INSERT INTO loyalty_settings(
                    store_id
                )
                VALUES(
                    :store_id
                )
                ON CONFLICT(store_id)
                DO NOTHING
            """),
            {
                "store_id":
                    int(store_id),
            },
        )

        row=conn.execute(
            text("""
                SELECT *
                FROM loyalty_settings
                WHERE store_id=:store_id
            """),
            {
                "store_id":
                    int(store_id),
            },
        ).mappings().one()

    return dict(row)


def account(
    conn,
    customer_id,
    *,
    lock=False,
):
    sql="""
        SELECT *
        FROM loyalty_accounts
        WHERE customer_id=:customer_id
    """

    if lock:
        sql += " FOR UPDATE"

    row=conn.execute(
        text(sql),
        {
            "customer_id":
                int(customer_id),
        },
    ).mappings().first()

    if row:
        return dict(row)

    conn.execute(
        text("""
            INSERT INTO loyalty_accounts(
                customer_id
            )
            VALUES(
                :customer_id
            )
            ON CONFLICT(customer_id)
            DO NOTHING
        """),
        {
            "customer_id":
                int(customer_id),
        },
    )

    sql="""
        SELECT *
        FROM loyalty_accounts
        WHERE customer_id=:customer_id
    """

    if lock:
        sql += " FOR UPDATE"

    return dict(
        conn.execute(
            text(sql),
            {
                "customer_id":
                    int(customer_id),
            },
        ).mappings().one()
    )


def apply_points_change(
    conn,
    *,
    customer_id,
    points_change,
    transaction_type,
    request_id,
    source_type=None,
    source_id=None,
    related_transaction_id=None,
    note=None,
    created_by=None,
    allow_clamp=False,
):
    points_change=int(
        points_change
    )

    acc=account(
        conn,
        customer_id,
        lock=True,
    )

    existing=conn.execute(
        text("""
            SELECT *
            FROM loyalty_transactions

            WHERE account_id=:account_id
              AND request_id=:request_id
        """),
        {
            "account_id":
                acc["id"],

            "request_id":
                request_id,
        },
    ).mappings().first()

    if existing:
        return {
            "transaction":
                dict(existing),

            "idempotent":
                True,
        }

    current=int(
        acc["points_balance"]
    )

    delta=points_change

    if current+delta < 0:

        if (
            allow_clamp
            and delta < 0
        ):
            delta=-current

        else:
            raise ValueError(
                "Không đủ điểm."
            )

    new_balance=current+delta

    if new_balance < 0:
        raise ValueError(
            "Không được để số dư điểm âm."
        )

    conn.execute(
        text("""
            UPDATE loyalty_accounts

            SET
                points_balance=
                    :points_balance,

                lifetime_earned=
                    lifetime_earned
                    + CASE
                        WHEN :delta > 0
                         AND :transaction_type
                             IN (
                                'EARN',
                                'ADJUST_EARN'
                             )
                        THEN :delta
                        ELSE 0
                      END,

                lifetime_redeemed=
                    lifetime_redeemed
                    + CASE
                        WHEN :delta < 0
                        THEN ABS(:delta)
                        ELSE 0
                      END,

                updated_at=now()

            WHERE id=:account_id
        """),
        {
            "points_balance":
                new_balance,

            "delta":
                delta,

            "transaction_type":
                transaction_type,

            "account_id":
                acc["id"],
        },
    )

    tx=conn.execute(
        text("""
            INSERT INTO loyalty_transactions(
                account_id,
                transaction_type,
                points_change,
                balance_after,
                source_type,
                source_id,
                related_transaction_id,
                request_id,
                note,
                created_by
            )
            VALUES(
                :account_id,
                :transaction_type,
                :points_change,
                :balance_after,
                :source_type,
                :source_id,
                :related_transaction_id,
                :request_id,
                :note,
                :created_by
            )
            RETURNING *
        """),
        {
            "account_id":
                acc["id"],

            "transaction_type":
                transaction_type,

            "points_change":
                delta,

            "balance_after":
                new_balance,

            "source_type":
                source_type,

            "source_id":
                (
                    str(source_id)
                    if source_id
                    is not None
                    else None
                ),

            "related_transaction_id":
                related_transaction_id,

            "request_id":
                request_id,

            "note":
                note,

            "created_by":
                created_by,
        },
    ).mappings().one()

    return {
        "transaction":
            dict(tx),

        "idempotent":
            False,
    }


# ======================================================================
# CUSTOMERS
# ======================================================================

def list_customers(
    conn,
    *,
    auth,
    branch_id,
    search="",
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    q=(
        "%"
        +str(search or "").strip()
        +"%"
    )

    rows=conn.execute(
        text("""
            SELECT
                c.id,
                c.full_name,
                c.phone,
                c.email,
                c.birthday,
                c.note,
                c.is_active,
                c.created_at,

                COALESCE(
                    la.points_balance,
                    0
                ) AS points_balance,

                COUNT(o.id)
                    FILTER(
                        WHERE o.status='paid'
                    )
                    AS paid_order_count,

                COALESCE(
                    SUM(o.grand_total)
                    FILTER(
                        WHERE o.status='paid'
                    ),
                    0
                ) AS lifetime_sales

            FROM customers c

            LEFT JOIN loyalty_accounts la
              ON la.customer_id=c.id

            LEFT JOIN orders o
              ON o.customer_id=c.id

            WHERE c.store_id=:store_id

              AND (
                    :search='%%'

                    OR c.full_name
                       ILIKE :search

                    OR COALESCE(
                        c.phone,
                        ''
                    ) ILIKE :search
                  )

            GROUP BY
                c.id,
                la.points_balance

            ORDER BY
                c.is_active DESC,
                c.id DESC

            LIMIT 300
        """),
        {
            "store_id":
                c["store_id"],

            "search":
                q,
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def create_customer(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.manage",
    )

    name=str(
        payload.get(
            "full_name"
        )
        or ""
    ).strip()

    phone=str(
        payload.get(
            "phone"
        )
        or ""
    ).strip() or None

    if not name:
        raise ValueError(
            "Tên khách hàng không được trống."
        )

    if phone:

        exists=conn.execute(
            text("""
                SELECT id
                FROM customers

                WHERE store_id=:store_id
                  AND phone=:phone

                LIMIT 1
            """),
            {
                "store_id":
                    c["store_id"],

                "phone":
                    phone,
            },
        ).scalar_one_or_none()

        if exists:
            raise ValueError(
                "Số điện thoại đã có trong CRM."
            )

    row=conn.execute(
        text("""
            INSERT INTO customers(
                store_id,
                full_name,
                phone,
                email,
                birthday,
                gender,
                note,
                created_by
            )
            VALUES(
                :store_id,
                :full_name,
                :phone,
                :email,
                CAST(
                    :birthday
                    AS DATE
                ),
                :gender,
                :note,
                :created_by
            )
            RETURNING *
        """),
        {
            "store_id":
                c["store_id"],

            "full_name":
                name,

            "phone":
                phone,

            "email":
                str(
                    payload.get(
                        "email"
                    )
                    or ""
                ).strip()
                or None,

            "birthday":
                payload.get(
                    "birthday"
                )
                or None,

            "gender":
                str(
                    payload.get(
                        "gender"
                    )
                    or ""
                ).strip()
                or None,

            "note":
                str(
                    payload.get(
                        "note"
                    )
                    or ""
                ).strip()
                or None,

            "created_by":
                uid,
        },
    ).mappings().one()

    acc=account(
        conn,
        row["id"],
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_CUSTOMER_CREATED",
        entity_type="customer",
        entity_id=row["id"],
        after={
            "full_name":
                row["full_name"],

            "phone":
                row["phone"],
        },
    )

    return {
        **dict(row),

        "points_balance":
            acc[
                "points_balance"
            ],
    }


def update_customer(
    conn,
    *,
    auth,
    branch_id,
    customer_id,
    payload,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.manage",
    )

    old=conn.execute(
        text("""
            SELECT *
            FROM customers

            WHERE id=:id
              AND store_id=:store_id

            FOR UPDATE
        """),
        {
            "id":
                int(customer_id),

            "store_id":
                c["store_id"],
        },
    ).mappings().first()

    if not old:
        raise ValueError(
            "Không tìm thấy khách hàng."
        )

    full_name=str(
        payload.get(
            "full_name",
            old["full_name"],
        )
    ).strip()

    phone=payload.get(
        "phone",
        old["phone"],
    )

    if phone is not None:
        phone=str(
            phone
        ).strip() or None

    if not full_name:
        raise ValueError(
            "Tên khách hàng không được trống."
        )

    if phone:

        duplicate=conn.execute(
            text("""
                SELECT id
                FROM customers

                WHERE store_id=:store_id
                  AND phone=:phone
                  AND id<>:id
            """),
            {
                "store_id":
                    c["store_id"],

                "phone":
                    phone,

                "id":
                    int(customer_id),
            },
        ).scalar_one_or_none()

        if duplicate:
            raise ValueError(
                "Số điện thoại đã thuộc khách khác."
            )

    row=conn.execute(
        text("""
            UPDATE customers

            SET
                full_name=:full_name,
                phone=:phone,
                email=:email,
                birthday=
                    CAST(
                        :birthday
                        AS DATE
                    ),
                gender=:gender,
                note=:note,
                is_active=:is_active,
                updated_at=now()

            WHERE id=:id

            RETURNING *
        """),
        {
            "id":
                int(customer_id),

            "full_name":
                full_name,

            "phone":
                phone,

            "email":
                payload.get(
                    "email",
                    old["email"],
                )
                or None,

            "birthday":
                payload.get(
                    "birthday",
                    old["birthday"],
                )
                or None,

            "gender":
                payload.get(
                    "gender",
                    old["gender"],
                )
                or None,

            "note":
                payload.get(
                    "note",
                    old["note"],
                )
                or None,

            "is_active":
                bool(
                    payload.get(
                        "is_active",
                        old[
                            "is_active"
                        ],
                    )
                ),
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_CUSTOMER_UPDATED",
        entity_type="customer",
        entity_id=customer_id,
        after={
            "full_name":
                row["full_name"],

            "phone":
                row["phone"],

            "is_active":
                row["is_active"],
        },
    )

    return dict(row)


def customer_detail(
    conn,
    *,
    auth,
    branch_id,
    customer_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    customer=conn.execute(
        text("""
            SELECT *
            FROM customers

            WHERE id=:id
              AND store_id=:store_id
        """),
        {
            "id":
                int(customer_id),

            "store_id":
                c["store_id"],
        },
    ).mappings().first()

    if not customer:
        raise ValueError(
            "Không tìm thấy khách hàng."
        )

    acc=account(
        conn,
        customer_id,
    )

    loyalty=conn.execute(
        text("""
            SELECT *
            FROM loyalty_transactions

            WHERE account_id=:account_id

            ORDER BY id DESC
            LIMIT 100
        """),
        {
            "account_id":
                acc["id"],
        },
    ).mappings().all()

    orders=conn.execute(
        text("""
            SELECT
                o.id,
                o.order_no,
                o.status,
                o.subtotal,
                o.discount_total,
                o.grand_total,
                o.created_at,

                ds.session_code,

                t.name AS table_name

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=o.dining_session_id

            LEFT JOIN restaurant_tables t
              ON t.id=ds.table_id

            WHERE o.customer_id=:customer_id

            ORDER BY o.id DESC
            LIMIT 100
        """),
        {
            "customer_id":
                int(customer_id),
        },
    ).mappings().all()

    return {
        "customer":
            dict(customer),

        "loyalty_account":
            acc,

        "loyalty_transactions":
            [
                dict(x)
                for x in loyalty
            ],

        "orders":
            [
                dict(x)
                for x in orders
            ],
    }


# ======================================================================
# LOYALTY SETTINGS / ADJUST
# ======================================================================

def get_loyalty_settings(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    return loyalty_setting(
        conn,
        c["store_id"],
    )


def update_loyalty_settings(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.loyalty",
    )

    earn=D(
        payload.get(
            "earn_amount_per_point"
        )
    )

    value=D(
        payload.get(
            "point_value"
        )
    )

    minimum=int(
        payload.get(
            "min_redeem_points",
            1,
        )
    )

    max_percent=D(
        payload.get(
            "max_redeem_percent",
            50,
        )
    )

    if earn <= 0:
        raise ValueError(
            "Doanh thu/điểm phải > 0."
        )

    if value <= 0:
        raise ValueError(
            "Giá trị điểm phải > 0."
        )

    if minimum < 1:
        raise ValueError(
            "Điểm dùng tối thiểu phải >= 1."
        )

    if (
        max_percent <= 0
        or max_percent > 100
    ):
        raise ValueError(
            "Tỷ lệ dùng điểm phải trong 0-100%."
        )

    row=conn.execute(
        text("""
            UPDATE loyalty_settings

            SET
                earn_amount_per_point=
                    :earn,

                point_value=
                    :point_value,

                min_redeem_points=
                    :minimum,

                max_redeem_percent=
                    :max_percent,

                is_active=
                    :is_active,

                updated_by=
                    :updated_by,

                updated_at=
                    now()

            WHERE store_id=:store_id

            RETURNING *
        """),
        {
            "store_id":
                c["store_id"],

            "earn":
                earn,

            "point_value":
                value,

            "minimum":
                minimum,

            "max_percent":
                max_percent,

            "is_active":
                bool(
                    payload.get(
                        "is_active",
                        True,
                    )
                ),

            "updated_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_LOYALTY_SETTINGS_UPDATED",
        entity_type="loyalty_settings",
        entity_id=c["store_id"],
        after=dict(row),
    )

    return dict(row)


def adjust_points(
    conn,
    *,
    auth,
    branch_id,
    customer_id,
    payload,
):
    uid=actor_id(auth)

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.loyalty",
    )

    delta=int(
        payload.get(
            "points_change",
            0,
        )
    )

    if delta == 0:
        raise ValueError(
            "Số điểm thay đổi không được bằng 0."
        )

    request_id=str(
        payload.get(
            "request_id"
        )
        or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id."
        )

    result=apply_points_change(
        conn,
        customer_id=
            int(customer_id),

        points_change=
            delta,

        transaction_type=
            (
                "ADJUST_EARN"
                if delta > 0
                else "ADJUST_REDEEM"
            ),

        request_id=
            request_id,

        source_type=
            "MANUAL",

        note=
            str(
                payload.get(
                    "reason"
                )
                or "Điều chỉnh điểm"
            ).strip(),

        created_by=
            uid,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_LOYALTY_ADJUSTED",
        entity_type="customer",
        entity_id=customer_id,
        after={
            "points_change":
                delta,

            "request_id":
                request_id,
        },
    )

    return result


# ======================================================================
# ATTACH CUSTOMER
# ======================================================================

def attach_customer(
    conn,
    *,
    auth,
    branch_id,
    session_id,
    customer_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.manage",
    )

    customer=conn.execute(
        text("""
            SELECT id
            FROM customers

            WHERE id=:customer_id
              AND store_id=:store_id
              AND is_active=true
        """),
        {
            "customer_id":
                int(customer_id),

            "store_id":
                c["store_id"],
        },
    ).scalar_one_or_none()

    if not customer:
        raise ValueError(
            "Khách hàng không hợp lệ."
        )

    session=conn.execute(
        text("""
            SELECT *
            FROM dining_sessions

            WHERE id=:session_id
              AND branch_id=:branch_id

            FOR UPDATE
        """),
        {
            "session_id":
                int(session_id),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy phiên bàn."
        )

    paid=conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM payments

                WHERE dining_session_id=
                      :session_id

                  AND status='completed'
            )
        """),
        {
            "session_id":
                int(session_id),
        },
    ).scalar_one()

    if paid:
        raise ValueError(
            "Phiên đã thanh toán, không đổi khách."
        )

    pending_discount=conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1

                FROM orders o

                LEFT JOIN
                loyalty_order_redemptions lr
                  ON lr.order_id=o.id
                 AND lr.status='APPLIED'

                LEFT JOIN
                voucher_redemptions vr
                  ON vr.order_id=o.id
                 AND vr.status='APPLIED'

                WHERE o.dining_session_id=
                      :session_id

                  AND (
                        lr.id IS NOT NULL
                        OR vr.id IS NOT NULL
                      )
            )
        """),
        {
            "session_id":
                int(session_id),
        },
    ).scalar_one()

    if pending_discount:
        raise ValueError(
            "Đang có điểm/voucher áp dụng. "
            "Không đổi khách lúc này."
        )

    conn.execute(
        text("""
            UPDATE dining_sessions
            SET customer_id=:customer_id
            WHERE id=:session_id
        """),
        {
            "customer_id":
                int(customer_id),

            "session_id":
                int(session_id),
        },
    )

    conn.execute(
        text("""
            UPDATE orders
            SET customer_id=:customer_id

            WHERE dining_session_id=
                  :session_id

              AND status<>'paid'
        """),
        {
            "customer_id":
                int(customer_id),

            "session_id":
                int(session_id),
        },
    )

    account(
        conn,
        customer_id,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_CUSTOMER_ATTACHED",
        entity_type="dining_session",
        entity_id=session_id,
        after={
            "customer_id":
                int(customer_id),
        },
    )

    return {
        "session_id":
            int(session_id),

        "customer_id":
            int(customer_id),
    }


# ======================================================================
# POINT REDEMPTION ON ORDER
# ======================================================================

def apply_points_to_order(
    conn,
    *,
    auth,
    branch_id,
    order_id,
    payload,
):
    uid=actor_id(auth)

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.loyalty",
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.discount",
    )

    order=conn.execute(
        text("""
            SELECT
                o.*,

                COALESCE(
                    o.customer_id,
                    ds.customer_id
                ) AS effective_customer_id,

                b.store_id

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN branches b
              ON b.id=o.branch_id

            WHERE o.id=:order_id
              AND o.branch_id=:branch_id

            FOR UPDATE OF o
        """),
        {
            "order_id":
                int(order_id),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy đơn."
        )

    if order["status"] != "draft":
        raise ValueError(
            "Chỉ dùng điểm khi đơn còn draft."
        )

    if D(
        order[
            "discount_total"
        ]
    ) != 0:
        raise ValueError(
            "Đơn đã có giảm giá."
        )

    customer_id=order[
        "effective_customer_id"
    ]

    if not customer_id:
        raise ValueError(
            "Phải gắn khách hàng vào phiên trước."
        )

    existing=conn.execute(
        text("""
            SELECT *
            FROM loyalty_order_redemptions
            WHERE order_id=:order_id
        """),
        {
            "order_id":
                int(order_id),
        },
    ).mappings().first()

    if existing:
        return {
            **dict(existing),

            "idempotent":
                True,
        }

    points=int(
        payload.get(
            "points",
            0,
        )
    )

    setting=loyalty_setting(
        conn,
        order["store_id"],
    )

    if not setting["is_active"]:
        raise ValueError(
            "Tích điểm đang tắt."
        )

    if points < int(
        setting[
            "min_redeem_points"
        ]
    ):
        raise ValueError(
            "Số điểm sử dụng thấp hơn mức tối thiểu."
        )

    acc=account(
        conn,
        customer_id,
        lock=True,
    )

    if points > int(
        acc[
            "points_balance"
        ]
    ):
        raise ValueError(
            "Khách không đủ điểm."
        )

    subtotal=D(
        order[
            "subtotal"
        ]
    )

    point_value=D(
        setting[
            "point_value"
        ]
    )

    max_amount=(
        subtotal
        *D(
            setting[
                "max_redeem_percent"
            ]
        )
        /Decimal("100")
    )

    requested=(
        Decimal(points)
        *point_value
    )

    if requested > max_amount:
        raise ValueError(
            "Số điểm vượt giới hạn giảm tối đa của đơn."
        )

    if requested > subtotal:
        raise ValueError(
            "Giá trị điểm vượt giá trị đơn."
        )

    discount=ops.apply_discount(
        conn,
        actor_user_id=
            uid,

        order_id=
            int(order_id),

        discount_type=
            "FIXED",

        discount_value=
            requested,

        reason=
            f"LOYALTY {points} POINTS",
    )

    row=conn.execute(
        text("""
            INSERT INTO loyalty_order_redemptions(
                branch_id,
                order_id,
                customer_id,
                account_id,
                points,
                discount_amount,
                status,
                created_by
            )
            VALUES(
                :branch_id,
                :order_id,
                :customer_id,
                :account_id,
                :points,
                :discount_amount,
                'APPLIED',
                :created_by
            )
            RETURNING *
        """),
        {
            "branch_id":
                int(branch_id),

            "order_id":
                int(order_id),

            "customer_id":
                int(customer_id),

            "account_id":
                acc["id"],

            "points":
                points,

            "discount_amount":
                requested,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_POINTS_APPLIED_TO_ORDER",
        entity_type="order",
        entity_id=order_id,
        after={
            "customer_id":
                customer_id,

            "points":
                points,

            "discount_amount":
                str(requested),
        },
    )

    return {
        "redemption":
            dict(row),

        "discount":
            discount,

        "idempotent":
            False,
    }


# ======================================================================
# PROMOTIONS
# ======================================================================

def list_promotions(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    rows=conn.execute(
        text("""
            SELECT *
            FROM promotions

            WHERE store_id=:store_id

            ORDER BY
                is_active DESC,
                id DESC
        """),
        {
            "store_id":
                c["store_id"],
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def create_promotion(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.promotion.manage",
    )

    name=str(
        payload.get(
            "name"
        )
        or ""
    ).strip()

    dtype=str(
        payload.get(
            "discount_type"
        )
        or ""
    ).upper()

    value=D(
        payload.get(
            "discount_value"
        )
    )

    if not name:
        raise ValueError(
            "Tên khuyến mãi không được trống."
        )

    if dtype not in (
        "PERCENT",
        "FIXED",
    ):
        raise ValueError(
            "discount_type phải là PERCENT hoặc FIXED."
        )

    if value <= 0:
        raise ValueError(
            "Giá trị giảm phải > 0."
        )

    if (
        dtype == "PERCENT"
        and value > 100
    ):
        raise ValueError(
            "Phần trăm không được vượt 100."
        )

    row=conn.execute(
        text("""
            INSERT INTO promotions(
                store_id,
                code,
                name,
                description,
                discount_type,
                discount_value,
                min_order_amount,
                max_discount,
                starts_at,
                ends_at,
                is_active,
                created_by
            )
            VALUES(
                :store_id,
                :code,
                :name,
                :description,
                :discount_type,
                :discount_value,
                :min_order_amount,
                :max_discount,
                CAST(
                    :starts_at
                    AS TIMESTAMPTZ
                ),
                CAST(
                    :ends_at
                    AS TIMESTAMPTZ
                ),
                true,
                :created_by
            )
            RETURNING *
        """),
        {
            "store_id":
                c["store_id"],

            "code":
                str(
                    payload.get(
                        "code"
                    )
                    or ""
                ).strip()
                or None,

            "name":
                name,

            "description":
                str(
                    payload.get(
                        "description"
                    )
                    or ""
                ).strip()
                or None,

            "discount_type":
                dtype,

            "discount_value":
                value,

            "min_order_amount":
                D(
                    payload.get(
                        "min_order_amount",
                        0,
                    )
                ),

            "max_discount":
                (
                    D(
                        payload[
                            "max_discount"
                        ]
                    )
                    if payload.get(
                        "max_discount"
                    )
                    not in (
                        None,
                        "",
                    )
                    else None
                ),

            "starts_at":
                payload.get(
                    "starts_at"
                )
                or None,

            "ends_at":
                payload.get(
                    "ends_at"
                )
                or None,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_PROMOTION_CREATED",
        entity_type="promotion",
        entity_id=row["id"],
        after={
            "name":
                row["name"],
        },
    )

    return dict(row)


# ======================================================================
# VOUCHERS
# ======================================================================

def list_vouchers(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    rows=conn.execute(
        text("""
            SELECT
                v.*,

                COUNT(vr.id)
                    FILTER(
                        WHERE vr.status='REDEEMED'
                    ) AS used_count

            FROM vouchers v

            LEFT JOIN voucher_redemptions vr
              ON vr.voucher_id=v.id

            WHERE v.store_id=:store_id

            GROUP BY v.id

            ORDER BY
                v.is_active DESC,
                v.id DESC
        """),
        {
            "store_id":
                c["store_id"],
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def create_voucher(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.promotion.manage",
    )

    code=str(
        payload.get(
            "code"
        )
        or ""
    ).strip().upper()

    name=str(
        payload.get(
            "name"
        )
        or code
    ).strip()

    dtype=str(
        payload.get(
            "discount_type"
        )
        or ""
    ).upper()

    value=D(
        payload.get(
            "discount_value"
        )
    )

    if not code:
        raise ValueError(
            "Mã voucher không được trống."
        )

    if dtype not in (
        "PERCENT",
        "FIXED",
    ):
        raise ValueError(
            "discount_type phải là PERCENT hoặc FIXED."
        )

    if value <= 0:
        raise ValueError(
            "Giá trị voucher phải > 0."
        )

    if (
        dtype == "PERCENT"
        and value > 100
    ):
        raise ValueError(
            "Voucher phần trăm không vượt 100%."
        )

    row=conn.execute(
        text("""
            INSERT INTO vouchers(
                store_id,
                promotion_id,
                code,
                name,
                discount_type,
                discount_value,
                min_order_amount,
                max_discount,
                usage_limit,
                per_customer_limit,
                starts_at,
                ends_at,
                is_active,
                created_by
            )
            VALUES(
                :store_id,
                :promotion_id,
                :code,
                :name,
                :discount_type,
                :discount_value,
                :min_order_amount,
                :max_discount,
                :usage_limit,
                :per_customer_limit,
                CAST(
                    :starts_at
                    AS TIMESTAMPTZ
                ),
                CAST(
                    :ends_at
                    AS TIMESTAMPTZ
                ),
                true,
                :created_by
            )
            RETURNING *
        """),
        {
            "store_id":
                c["store_id"],

            "promotion_id":
                payload.get(
                    "promotion_id"
                )
                or None,

            "code":
                code,

            "name":
                name,

            "discount_type":
                dtype,

            "discount_value":
                value,

            "min_order_amount":
                D(
                    payload.get(
                        "min_order_amount",
                        0,
                    )
                ),

            "max_discount":
                (
                    D(
                        payload[
                            "max_discount"
                        ]
                    )
                    if payload.get(
                        "max_discount"
                    )
                    not in (
                        None,
                        "",
                    )
                    else None
                ),

            "usage_limit":
                payload.get(
                    "usage_limit"
                )
                or None,

            "per_customer_limit":
                payload.get(
                    "per_customer_limit"
                )
                or None,

            "starts_at":
                payload.get(
                    "starts_at"
                )
                or None,

            "ends_at":
                payload.get(
                    "ends_at"
                )
                or None,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_VOUCHER_CREATED",
        entity_type="voucher",
        entity_id=row["id"],
        after={
            "code":
                row["code"],
        },
    )

    return dict(row)


def apply_voucher_to_order(
    conn,
    *,
    auth,
    branch_id,
    order_id,
    code,
):
    uid=actor_id(auth)

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.voucher.apply",
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="pos.discount",
    )

    order=conn.execute(
        text("""
            SELECT
                o.*,

                COALESCE(
                    o.customer_id,
                    ds.customer_id
                ) AS effective_customer_id,

                b.store_id

            FROM orders o

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN branches b
              ON b.id=o.branch_id

            WHERE o.id=:order_id
              AND o.branch_id=:branch_id

            FOR UPDATE OF o
        """),
        {
            "order_id":
                int(order_id),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not order:
        raise ValueError(
            "Không tìm thấy đơn."
        )

    if order["status"] != "draft":
        raise ValueError(
            "Chỉ áp voucher khi đơn còn draft."
        )

    if D(
        order[
            "discount_total"
        ]
    ) != 0:
        raise ValueError(
            "Đơn đã có giảm giá."
        )

    existing=conn.execute(
        text("""
            SELECT *
            FROM voucher_redemptions
            WHERE order_id=:order_id
        """),
        {
            "order_id":
                int(order_id),
        },
    ).mappings().first()

    if existing:
        return {
            **dict(existing),

            "idempotent":
                True,
        }

    voucher=conn.execute(
        text("""
            SELECT *
            FROM vouchers

            WHERE store_id=:store_id
              AND upper(code)=upper(:code)
              AND is_active=true

              AND (
                    starts_at IS NULL
                    OR starts_at <= now()
                  )

              AND (
                    ends_at IS NULL
                    OR ends_at >= now()
                  )

            FOR UPDATE
        """),
        {
            "store_id":
                order["store_id"],

            "code":
                str(code).strip(),
        },
    ).mappings().first()

    if not voucher:
        raise ValueError(
            "Voucher không hợp lệ hoặc đã hết hạn."
        )

    subtotal=D(
        order[
            "subtotal"
        ]
    )

    if subtotal < D(
        voucher[
            "min_order_amount"
        ]
    ):
        raise ValueError(
            "Đơn chưa đạt giá trị tối thiểu của voucher."
        )

    used=int(
        conn.execute(
            text("""
                SELECT COUNT(*)
                FROM voucher_redemptions

                WHERE voucher_id=:voucher_id
                  AND status='REDEEMED'
            """),
            {
                "voucher_id":
                    voucher["id"],
            },
        ).scalar_one()
    )

    if (
        voucher["usage_limit"]
        is not None

        and used >= int(
            voucher[
                "usage_limit"
            ]
        )
    ):
        raise ValueError(
            "Voucher đã hết lượt."
        )

    customer_id=order[
        "effective_customer_id"
    ]

    if (
        customer_id
        and voucher[
            "per_customer_limit"
        ]
        is not None
    ):

        customer_used=int(
            conn.execute(
                text("""
                    SELECT COUNT(*)

                    FROM voucher_redemptions

                    WHERE voucher_id=:voucher_id
                      AND customer_id=:customer_id
                      AND status='REDEEMED'
                """),
                {
                    "voucher_id":
                        voucher["id"],

                    "customer_id":
                        customer_id,
                },
            ).scalar_one()
        )

        if customer_used >= int(
            voucher[
                "per_customer_limit"
            ]
        ):
            raise ValueError(
                "Khách đã dùng hết lượt voucher này."
            )

    if (
        voucher[
            "discount_type"
        ]
        == "PERCENT"
    ):
        amount=(
            subtotal
            *D(
                voucher[
                    "discount_value"
                ]
            )
            /Decimal("100")
        )

    else:
        amount=D(
            voucher[
                "discount_value"
            ]
        )

    if voucher[
        "max_discount"
    ] is not None:

        amount=min(
            amount,
            D(
                voucher[
                    "max_discount"
                ]
            ),
        )

    amount=min(
        amount,
        subtotal,
    )

    if amount <= 0:
        raise ValueError(
            "Voucher không tạo ra giá trị giảm."
        )

    discount=ops.apply_discount(
        conn,
        actor_user_id=
            uid,

        order_id=
            int(order_id),

        discount_type=
            "FIXED",

        discount_value=
            amount,

        reason=
            "VOUCHER "
            +voucher[
                "code"
            ],
    )

    redemption=conn.execute(
        text("""
            INSERT INTO voucher_redemptions(
                voucher_id,
                branch_id,
                order_id,
                customer_id,
                discount_amount,
                status,
                created_by
            )
            VALUES(
                :voucher_id,
                :branch_id,
                :order_id,
                :customer_id,
                :discount_amount,
                'APPLIED',
                :created_by
            )
            RETURNING *
        """),
        {
            "voucher_id":
                voucher["id"],

            "branch_id":
                int(branch_id),

            "order_id":
                int(order_id),

            "customer_id":
                customer_id,

            "discount_amount":
                amount,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_VOUCHER_APPLIED",
        entity_type="order",
        entity_id=order_id,
        after={
            "voucher":
                voucher[
                    "code"
                ],

            "discount_amount":
                str(amount),
        },
    )

    return {
        "voucher":
            dict(voucher),

        "redemption":
            dict(redemption),

        "discount":
            discount,

        "idempotent":
            False,
    }


# ======================================================================
# PAYMENT FINALIZATION
# ======================================================================

def finalize_after_payment(
    conn,
    *,
    actor_user_id,
    session_id,
    request_id,
):
    payment=conn.execute(
        text("""
            SELECT
                p.*,

                ds.customer_id,

                b.store_id

            FROM payments p

            JOIN dining_sessions ds
              ON ds.id=p.dining_session_id

            JOIN branches b
              ON b.id=p.branch_id

            WHERE p.dining_session_id=
                  :session_id

              AND p.request_id=
                  :request_id

              AND p.status='completed'

            ORDER BY p.id DESC
            LIMIT 1
        """),
        {
            "session_id":
                int(session_id),

            "request_id":
                request_id,
        },
    ).mappings().first()

    if not payment:
        raise ValueError(
            "Không tìm thấy payment vừa hoàn tất."
        )

    customer_id=payment[
        "customer_id"
    ]

    # finalize điểm đã đặt dùng
    point_redemptions=conn.execute(
        text("""
            SELECT lr.*

            FROM loyalty_order_redemptions lr

            JOIN orders o
              ON o.id=lr.order_id

            WHERE o.dining_session_id=
                  :session_id

              AND lr.status='APPLIED'

            FOR UPDATE OF lr
        """),
        {
            "session_id":
                int(session_id),
        },
    ).mappings().all()

    redeemed_points=0

    for redemption in point_redemptions:

        result=apply_points_change(
            conn,

            customer_id=
                redemption[
                    "customer_id"
                ],

            points_change=
                -int(
                    redemption[
                        "points"
                    ]
                ),

            transaction_type=
                "REDEEM",

            request_id=
                (
                    f"PAY-REDEEM-"
                    f"{payment['id']}-"
                    f"{redemption['id']}"
                ),

            source_type=
                "ORDER",

            source_id=
                redemption[
                    "order_id"
                ],

            note=
                "Dùng điểm khi thanh toán",

            created_by=
                actor_user_id,
        )

        conn.execute(
            text("""
                UPDATE
                loyalty_order_redemptions

                SET
                    status='REDEEMED',
                    payment_id=:payment_id,
                    finalized_at=now()

                WHERE id=:id
            """),
            {
                "payment_id":
                    payment["id"],

                "id":
                    redemption["id"],
            },
        )

        redeemed_points += int(
            redemption[
                "points"
            ]
        )

    # finalize voucher
    voucher_rows=conn.execute(
        text("""
            SELECT vr.id

            FROM voucher_redemptions vr

            JOIN orders o
              ON o.id=vr.order_id

            WHERE o.dining_session_id=
                  :session_id

              AND vr.status='APPLIED'

            FOR UPDATE OF vr
        """),
        {
            "session_id":
                int(session_id),
        },
    ).mappings().all()

    for row in voucher_rows:

        conn.execute(
            text("""
                UPDATE voucher_redemptions

                SET
                    status='REDEEMED',
                    payment_id=:payment_id,
                    redeemed_at=now()

                WHERE id=:id
            """),
            {
                "payment_id":
                    payment["id"],

                "id":
                    row["id"],
            },
        )

    earned_points=0

    if customer_id:

        setting=loyalty_setting(
            conn,
            payment[
                "store_id"
            ],
        )

        if setting[
            "is_active"
        ]:

            amount=D(
                payment[
                    "amount"
                ]
            )

            per_point=D(
                setting[
                    "earn_amount_per_point"
                ]
            )

            earned_points=int(
                (
                    amount
                    /per_point
                ).to_integral_value(
                    rounding=
                        ROUND_FLOOR
                )
            )

            if earned_points > 0:

                apply_points_change(
                    conn,

                    customer_id=
                        customer_id,

                    points_change=
                        earned_points,

                    transaction_type=
                        "EARN",

                    request_id=
                        (
                            f"PAY-EARN-"
                            f"{payment['id']}"
                        ),

                    source_type=
                        "PAYMENT",

                    source_id=
                        payment["id"],

                    note=
                        "Tích điểm thanh toán",

                    created_by=
                        actor_user_id,
                )

    return {
        "payment_id":
            payment["id"],

        "customer_id":
            customer_id,

        "redeemed_points":
            redeemed_points,

        "earned_points":
            earned_points,

        "voucher_count":
            len(
                voucher_rows
            ),
    }


# ======================================================================
# REFUND LOYALTY REVERSAL
# ======================================================================

def reverse_after_refund(
    conn,
    *,
    actor_user_id,
    payment_id,
    refund_request_id,
):
    payment=conn.execute(
        text("""
            SELECT
                p.*,

                ds.customer_id

            FROM payments p

            JOIN dining_sessions ds
              ON ds.id=
                 p.dining_session_id

            WHERE p.id=:payment_id
        """),
        {
            "payment_id":
                int(payment_id),
        },
    ).mappings().first()

    if not payment:
        raise ValueError(
            "Không tìm thấy payment."
        )

    refund=conn.execute(
        text("""
            SELECT *
            FROM pos_refunds

            WHERE payment_id=:payment_id
              AND request_id=
                  :request_id

            ORDER BY id DESC
            LIMIT 1
        """),
        {
            "payment_id":
                int(payment_id),

            "request_id":
                refund_request_id,
        },
    ).mappings().first()

    if not refund:
        raise ValueError(
            "Không tìm thấy refund vừa tạo."
        )

    total_refunded=D(
        conn.execute(
            text("""
                SELECT
                    COALESCE(
                        SUM(amount),
                        0
                    )

                FROM pos_refunds

                WHERE payment_id=
                      :payment_id
            """),
            {
                "payment_id":
                    int(payment_id),
            },
        ).scalar_one()
    )

    payment_amount=D(
        payment[
            "amount"
        ]
    )

    full_refund=(
        payment_amount > 0
        and total_refunded
            >= payment_amount
    )

    restored=0
    reversed_earn=0

    # Full refund: trả lại điểm khách đã dùng.
    if full_refund:

        redemptions=conn.execute(
            text("""
                SELECT *
                FROM loyalty_order_redemptions

                WHERE payment_id=
                      :payment_id

                  AND status='REDEEMED'

                FOR UPDATE
            """),
            {
                "payment_id":
                    int(payment_id),
            },
        ).mappings().all()

        for redemption in redemptions:

            original=conn.execute(
                text("""
                    SELECT *
                    FROM loyalty_transactions

                    WHERE account_id=
                          :account_id

                      AND transaction_type=
                          'REDEEM'

                      AND source_type=
                          'ORDER'

                      AND source_id=
                          :order_id

                    ORDER BY id DESC
                    LIMIT 1
                """),
                {
                    "account_id":
                        redemption[
                            "account_id"
                        ],

                    "order_id":
                        str(
                            redemption[
                                "order_id"
                            ]
                        ),
                },
            ).mappings().first()

            if original:

                apply_points_change(
                    conn,

                    customer_id=
                        redemption[
                            "customer_id"
                        ],

                    points_change=
                        int(
                            redemption[
                                "points"
                            ]
                        ),

                    transaction_type=
                        "RESTORE_REDEEM",

                    request_id=
                        (
                            f"RESTORE-REDEEM-"
                            f"{payment_id}-"
                            f"{redemption['id']}"
                        ),

                    source_type=
                        "REFUND",

                    source_id=
                        refund["id"],

                    related_transaction_id=
                        original["id"],

                    note=
                        "Trả lại điểm do hoàn toàn bộ",

                    created_by=
                        actor_user_id,
                )

                restored += int(
                    redemption[
                        "points"
                    ]
                )

            conn.execute(
                text("""
                    UPDATE
                    loyalty_order_redemptions

                    SET status='REFUNDED'

                    WHERE id=:id
                """),
                {
                    "id":
                        redemption[
                            "id"
                        ],
                },
            )

        conn.execute(
            text("""
                UPDATE voucher_redemptions

                SET status='REFUNDED'

                WHERE payment_id=
                      :payment_id

                  AND status='REDEEMED'
            """),
            {
                "payment_id":
                    int(payment_id),
            },
        )

    # Thu hồi điểm đã cộng.
    if payment[
        "customer_id"
    ]:

        acc=account(
            conn,
            payment[
                "customer_id"
            ],
            lock=True,
        )

        earn=conn.execute(
            text("""
                SELECT *
                FROM loyalty_transactions

                WHERE account_id=
                      :account_id

                  AND transaction_type=
                      'EARN'

                  AND source_type=
                      'PAYMENT'

                  AND source_id=
                      :payment_id

                ORDER BY id
                LIMIT 1
            """),
            {
                "account_id":
                    acc["id"],

                "payment_id":
                    str(
                        payment_id
                    ),
            },
        ).mappings().first()

        if (
            earn
            and payment_amount > 0
        ):

            original_points=int(
                earn[
                    "points_change"
                ]
            )

            ratio=min(
                Decimal("1"),
                (
                    total_refunded
                    /payment_amount
                ),
            )

            target=int(
                (
                    Decimal(
                        original_points
                    )
                    *ratio
                ).to_integral_value(
                    rounding=
                        ROUND_FLOOR
                )
            )

            already=int(
                conn.execute(
                    text("""
                        SELECT
                            COALESCE(
                                -SUM(
                                    points_change
                                ),
                                0
                            )

                        FROM loyalty_transactions

                        WHERE related_transaction_id=
                              :related_id

                          AND transaction_type=
                              'REVERSE_EARN'
                    """),
                    {
                        "related_id":
                            earn["id"],
                    },
                ).scalar_one()
            )

            need=max(
                0,
                target-already,
            )

            if need > 0:

                result=apply_points_change(
                    conn,

                    customer_id=
                        payment[
                            "customer_id"
                        ],

                    points_change=
                        -need,

                    transaction_type=
                        "REVERSE_EARN",

                    request_id=
                        (
                            f"REFUND-EARN-"
                            f"{refund['id']}"
                        ),

                    source_type=
                        "REFUND",

                    source_id=
                        refund["id"],

                    related_transaction_id=
                        earn["id"],

                    note=
                        "Thu hồi điểm do hoàn tiền",

                    created_by=
                        actor_user_id,

                    allow_clamp=
                        True,
                )

                reversed_earn=abs(
                    int(
                        result[
                            "transaction"
                        ][
                            "points_change"
                        ]
                    )
                )

    return {
        "refund_id":
            refund["id"],

        "payment_id":
            int(payment_id),

        "full_refund":
            full_refund,

        "restored_redeemed_points":
            restored,

        "reversed_earned_points":
            reversed_earn,
    }


# ======================================================================
# RESERVATIONS
# ======================================================================

def list_reservations(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(auth)

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    rows=conn.execute(
        text("""
            SELECT
                r.*,

                t.name AS table_name,

                c.full_name
                    AS linked_customer_name

            FROM reservations r

            LEFT JOIN restaurant_tables t
              ON t.id=r.table_id

            LEFT JOIN customers c
              ON c.id=r.customer_id

            WHERE r.branch_id=
                  :branch_id

              AND r.reserved_at
                  >= now()
                     - interval '7 days'

            ORDER BY
                r.reserved_at,
                r.id
        """),
        {
            "branch_id":
                int(branch_id),
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def create_reservation(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=actor_id(auth)

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.reservation.manage",
    )

    name=str(
        payload.get(
            "customer_name"
        )
        or ""
    ).strip()

    phone=str(
        payload.get(
            "phone"
        )
        or ""
    ).strip()

    if not name:
        raise ValueError(
            "Thiếu tên khách đặt bàn."
        )

    if not phone:
        raise ValueError(
            "Thiếu số điện thoại."
        )

    party_size=int(
        payload.get(
            "party_size",
            1,
        )
    )

    if party_size < 1:
        raise ValueError(
            "Số khách phải >= 1."
        )

    code=(
        "RSV-"
        +datetime.now(
            timezone.utc
        ).strftime(
            "%y%m%d%H%M%S"
        )
        +"-"
        +secrets.token_hex(
            2
        ).upper()
    )

    row=conn.execute(
        text("""
            INSERT INTO reservations(
                branch_id,
                customer_id,
                table_id,
                reservation_code,
                customer_name,
                phone,
                reserved_at,
                party_size,
                status,
                note,
                created_by
            )
            VALUES(
                :branch_id,
                :customer_id,
                :table_id,
                :reservation_code,
                :customer_name,
                :phone,
                CAST(
                    :reserved_at
                    AS TIMESTAMPTZ
                ),
                :party_size,
                'PENDING',
                :note,
                :created_by
            )
            RETURNING *
        """),
        {
            "branch_id":
                int(branch_id),

            "customer_id":
                payload.get(
                    "customer_id"
                )
                or None,

            "table_id":
                payload.get(
                    "table_id"
                )
                or None,

            "reservation_code":
                code,

            "customer_name":
                name,

            "phone":
                phone,

            "reserved_at":
                payload.get(
                    "reserved_at"
                ),

            "party_size":
                party_size,

            "note":
                str(
                    payload.get(
                        "note"
                    )
                    or ""
                ).strip()
                or None,

            "created_by":
                uid,
        },
    ).mappings().one()

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_RESERVATION_CREATED",
        entity_type="reservation",
        entity_id=row["id"],
        after={
            "reservation_code":
                row[
                    "reservation_code"
                ],

            "reserved_at":
                str(
                    row[
                        "reserved_at"
                    ]
                ),
        },
    )

    return dict(row)


def reservation_status(
    conn,
    *,
    auth,
    branch_id,
    reservation_id,
    status,
):
    uid=actor_id(auth)

    actor=permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.reservation.manage",
    )

    status=str(
        status
    ).upper()

    if status not in (
        "PENDING",
        "CONFIRMED",
        "ARRIVED",
        "COMPLETED",
        "CANCELLED",
        "NO_SHOW",
    ):
        raise ValueError(
            "Trạng thái đặt bàn không hợp lệ."
        )

    row=conn.execute(
        text("""
            UPDATE reservations

            SET
                status=:status,

                confirmed_by=
                    CASE
                        WHEN :status=
                             'CONFIRMED'
                        THEN :user_id
                        ELSE confirmed_by
                    END,

                arrived_at=
                    CASE
                        WHEN :status=
                             'ARRIVED'
                        THEN now()
                        ELSE arrived_at
                    END,

                cancelled_at=
                    CASE
                        WHEN :status=
                             'CANCELLED'
                        THEN now()
                        ELSE cancelled_at
                    END,

                updated_at=now()

            WHERE id=:id
              AND branch_id=:branch_id

            RETURNING *
        """),
        {
            "status":
                status,

            "user_id":
                uid,

            "id":
                int(
                    reservation_id
                ),

            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy đặt bàn."
        )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_RESERVATION_STATUS_CHANGED",
        entity_type="reservation",
        entity_id=reservation_id,
        after={
            "status":
                status,
        },
    )

    return dict(row)


# ======================================================================
# OVERVIEW
# ======================================================================

def overview(
    conn,
    *,
    auth,
    branch_id,
):
    uid=actor_id(auth)

    c=ctx(
        conn,
        branch_id,
    )

    permit(
        conn,
        user_id=uid,
        branch_id=branch_id,
        permission="crm.view",
    )

    return dict(
        conn.execute(
            text("""
                SELECT

                (
                    SELECT COUNT(*)
                    FROM customers
                    WHERE store_id=:store_id
                      AND is_active=true
                ) AS customers,

                (
                    SELECT
                        COALESCE(
                            SUM(points_balance),
                            0
                        )
                    FROM loyalty_accounts la
                    JOIN customers c
                      ON c.id=
                         la.customer_id
                    WHERE c.store_id=
                          :store_id
                ) AS outstanding_points,

                (
                    SELECT COUNT(*)
                    FROM vouchers
                    WHERE store_id=:store_id
                      AND is_active=true
                ) AS active_vouchers,

                (
                    SELECT COUNT(*)
                    FROM reservations
                    WHERE branch_id=
                          :branch_id
                      AND status IN (
                          'PENDING',
                          'CONFIRMED'
                      )
                      AND reserved_at>=now()
                ) AS upcoming_reservations
            """),
            {
                "store_id":
                    c["store_id"],

                "branch_id":
                    int(branch_id),
            },
        ).mappings().one()
    )
