import json
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import text

from app.purchase_service import purchase_preview
from app.purchase_draft import confirm_purchase_draft


def D(v):
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v or 0))


def json_safe(value):
    if isinstance(value, Decimal):
        return str(value)

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, dict):
        return {
            k: json_safe(v)
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [
            json_safe(v)
            for v in value
        ]

    return value


def add_purchase_audit(
    conn,
    *,
    draft_id=None,
    purchase_receipt_id=None,
    event_type,
    actor_id=None,
    old_data=None,
    new_data=None,
    note=None,
):
    return conn.execute(
        text("""
            INSERT INTO purchase_audit_events (
                draft_id,
                purchase_receipt_id,
                event_type,
                actor_id,
                old_data,
                new_data,
                note
            )
            VALUES (
                :draft_id,
                :purchase_receipt_id,
                :event_type,
                :actor_id,
                CAST(:old_data AS JSONB),
                CAST(:new_data AS JSONB),
                :note
            )
            RETURNING id
        """),
        {
            "draft_id": draft_id,
            "purchase_receipt_id":
                purchase_receipt_id,
            "event_type": event_type,
            "actor_id": actor_id,
            "old_data": json.dumps(
                json_safe(old_data)
                if old_data is not None
                else None,
                ensure_ascii=False,
            ),
            "new_data": json.dumps(
                json_safe(new_data)
                if new_data is not None
                else None,
                ensure_ascii=False,
            ),
            "note": note,
        },
    ).scalar_one()


def create_supplier(
    conn,
    *,
    store_id,
    name,
    code=None,
    phone=None,
    email=None,
    address=None,
    tax_code=None,
    note=None,
):
    name = (name or "").strip()

    if not name:
        raise ValueError(
            "Tên nhà cung cấp không được trống."
        )

    return dict(
        conn.execute(
            text("""
                INSERT INTO suppliers (
                    store_id,
                    code,
                    name,
                    phone,
                    email,
                    address,
                    tax_code,
                    note
                )
                VALUES (
                    :store_id,
                    :code,
                    :name,
                    :phone,
                    :email,
                    :address,
                    :tax_code,
                    :note
                )
                RETURNING *
            """),
            {
                "store_id": store_id,
                "code": code,
                "name": name,
                "phone": phone,
                "email": email,
                "address": address,
                "tax_code": tax_code,
                "note": note,
            },
        ).mappings().one()
    )


def list_suppliers(
    conn,
    *,
    store_id=None,
    limit=50,
):
    sql = """
        SELECT *
        FROM suppliers
        WHERE is_active=true
    """

    params = {
        "limit": min(max(int(limit), 1), 100),
    }

    if store_id is not None:
        sql += """
            AND (
                store_id=:store_id
                OR store_id IS NULL
            )
        """
        params["store_id"] = store_id

    sql += """
        ORDER BY name
        LIMIT :limit
    """

    return [
        dict(r)
        for r in conn.execute(
            text(sql),
            params,
        ).mappings()
    ]


def get_draft(
    conn,
    draft_id,
    *,
    for_update=False,
):
    # Chỉ lock purchase_drafts.
    # Query có LEFT JOIN suppliers nên PostgreSQL không cho
    # FOR UPDATE áp dụng lên toàn bộ result set.
    suffix = " FOR UPDATE OF pd" if for_update else ""

    row = conn.execute(
        text(f"""
            SELECT
                pd.*,
                i.name AS ingredient_name,
                u.code AS unit_code,
                s.name AS supplier_master_name
            FROM purchase_drafts pd
            JOIN ingredients i
              ON i.id=pd.ingredient_id
            JOIN units u
              ON u.id=pd.unit_id
            LEFT JOIN suppliers s
              ON s.id=pd.supplier_id
            WHERE pd.id=:id
            {suffix}
        """),
        {
            "id": draft_id,
        },
    ).mappings().first()

    return dict(row) if row else None


def update_pending_draft(
    conn,
    *,
    draft_id,
    quantity=None,
    unit_price=None,
    supplier_id=None,
    supplier_name=None,
    invoice_no=None,
    note=None,
    actor_id=None,
):
    old = get_draft(
        conn,
        draft_id,
        for_update=True,
    )

    if not old:
        raise ValueError(
            "Không tìm thấy draft."
        )

    if old["status"] != "PENDING":
        raise ValueError(
            "Chỉ được sửa phiếu PENDING."
        )

    new_quantity = (
        D(quantity)
        if quantity is not None
        else D(old["quantity"])
    )

    new_price = (
        D(unit_price)
        if unit_price is not None
        else D(old["unit_price"])
    )

    if new_quantity <= 0:
        raise ValueError(
            "Số lượng phải lớn hơn 0."
        )

    if new_price < 0:
        raise ValueError(
            "Đơn giá không được âm."
        )

    new_supplier_id = (
        supplier_id
        if supplier_id is not None
        else old["supplier_id"]
    )

    resolved_supplier_name = (
        supplier_name
        if supplier_name is not None
        else old["supplier_name"]
    )

    if new_supplier_id:
        supplier = conn.execute(
            text("""
                SELECT id, name
                FROM suppliers
                WHERE id=:id
                  AND is_active=true
            """),
            {
                "id": new_supplier_id,
            },
        ).mappings().first()

        if not supplier:
            raise ValueError(
                "Nhà cung cấp không tồn tại."
            )

        resolved_supplier_name = (
            supplier["name"]
        )

    row = conn.execute(
        text("""
            UPDATE purchase_drafts
            SET
                quantity=:quantity,
                unit_price=:unit_price,
                supplier_id=:supplier_id,
                supplier_name=:supplier_name,
                invoice_no=:invoice_no,
                note=:note,
                updated_at=now()
            WHERE id=:id
            RETURNING *
        """),
        {
            "id": draft_id,
            "quantity": new_quantity,
            "unit_price": new_price,
            "supplier_id": new_supplier_id,
            "supplier_name":
                resolved_supplier_name,
            "invoice_no": (
                invoice_no
                if invoice_no is not None
                else old["invoice_no"]
            ),
            "note": (
                note
                if note is not None
                else old["note"]
            ),
        },
    ).mappings().one()

    add_purchase_audit(
        conn,
        draft_id=draft_id,
        event_type="DRAFT_UPDATED",
        actor_id=actor_id,
        old_data=old,
        new_data=dict(row),
    )

    return dict(row)


def draft_preview(
    conn,
    draft_id,
):
    draft = get_draft(
        conn,
        draft_id,
    )

    if not draft:
        raise ValueError(
            "Không tìm thấy draft."
        )

    preview = purchase_preview(
        conn,
        warehouse_id=
            draft["warehouse_id"],
        ingredient_id=
            draft["ingredient_id"],
        quantity=
            draft["quantity"],
        unit_id=
            draft["unit_id"],
        unit_price=
            draft["unit_price"],
    )

    return {
        "draft": draft,
        "preview": preview,
    }


def confirm_draft_v2(
    conn,
    *,
    draft_id,
    actor_id=None,
):
    before = get_draft(
        conn,
        draft_id,
    )

    if not before:
        raise ValueError(
            "Không tìm thấy draft."
        )

    # actor_id có thể là Telegram ID nên chỉ dùng cho audit.
    # Ledger/receipt dùng created_by nội bộ của draft,
    # nhưng chỉ khi user đó thực sự tồn tại.
    internal_actor = before.get("created_by")

    if internal_actor is not None:
        valid_actor = conn.execute(
            text("""
                SELECT 1
                FROM users
                WHERE id=:id
            """),
            {
                "id": internal_actor,
            },
        ).scalar()

        if not valid_actor:
            internal_actor = None

    result = confirm_purchase_draft(
        conn,
        draft_id=draft_id,
        actor_id=internal_actor,
    )

    if result["status"] == "CONFIRMED":

        receipt_id = (
            result["purchase_receipt_id"]
        )

        add_purchase_audit(
            conn,
            draft_id=draft_id,
            purchase_receipt_id=
                receipt_id,
            event_type="CONFIRMED",
            actor_id=actor_id,
            old_data=before,
            new_data=result,
        )

    return result


def cancel_draft_v2(
    conn,
    *,
    draft_id,
    actor_id=None,
):
    old = get_draft(
        conn,
        draft_id,
        for_update=True,
    )

    if not old:
        raise ValueError(
            "Không tìm thấy draft."
        )

    if old["status"] == "CONFIRMED":
        raise ValueError(
            "Phiếu đã CONFIRMED. "
            "Không được hủy trực tiếp."
        )

    if old["status"] == "CANCELLED":
        return old

    row = conn.execute(
        text("""
            UPDATE purchase_drafts
            SET
                status='CANCELLED',
                cancelled_at=now(),
                updated_at=now()
            WHERE id=:id
            RETURNING *
        """),
        {
            "id": draft_id,
        },
    ).mappings().one()

    add_purchase_audit(
        conn,
        draft_id=draft_id,
        event_type="CANCELLED",
        actor_id=actor_id,
        old_data=old,
        new_data=dict(row),
    )

    return dict(row)


def purchase_receipt_detail(
    conn,
    receipt_id,
):
    receipt = conn.execute(
        text("""
            SELECT
                pr.id,
                pr.warehouse_id,
                pr.supplier_name,
                pr.invoice_no,
                pr.note,
                pr.created_by,
                pr.created_at
            FROM purchase_receipts pr
            WHERE pr.id=:id
        """),
        {
            "id": receipt_id,
        },
    ).mappings().first()

    if not receipt:
        return None

    items = [
        dict(r)
        for r in conn.execute(
            text("""
                SELECT
                    pri.id,
                    pri.ingredient_id,
                    i.name AS ingredient_name,
                    pri.quantity,
                    u.code AS unit_code,
                    pri.base_quantity,
                    bu.code AS base_unit,
                    pri.unit_price,
                    pri.total_cost,
                    pri.base_unit_cost
                FROM purchase_receipt_items pri
                JOIN ingredients i
                  ON i.id=pri.ingredient_id
                JOIN units u
                  ON u.id=pri.unit_id
                JOIN units bu
                  ON bu.id=i.base_unit_id
                WHERE pri.purchase_receipt_id=:id
                ORDER BY pri.id
            """),
            {
                "id": receipt_id,
            },
        ).mappings()
    ]

    return {
        "receipt": dict(receipt),
        "items": items,
    }


def purchase_summary(
    conn,
    *,
    warehouse_id,
    start_date,
    end_date,
):
    start_dt = datetime.combine(
        start_date,
        datetime.min.time(),
    )

    end_dt = datetime.combine(
        end_date + timedelta(days=1),
        datetime.min.time(),
    )

    row = conn.execute(
        text("""
            SELECT
                COUNT(DISTINCT pr.id)
                    AS receipt_count,

                COALESCE(
                    SUM(pri.total_cost),
                    0
                ) AS total_cost,

                COALESCE(
                    SUM(pri.base_quantity),
                    0
                ) AS total_base_quantity

            FROM purchase_receipts pr
            JOIN purchase_receipt_items pri
              ON pri.purchase_receipt_id=pr.id

            WHERE pr.warehouse_id=:warehouse_id
              AND pr.created_at >= :start_dt
              AND pr.created_at < :end_dt
        """),
        {
            "warehouse_id": warehouse_id,
            "start_dt": start_dt,
            "end_dt": end_dt,
        },
    ).mappings().one()

    by_ingredient = [
        dict(r)
        for r in conn.execute(
            text("""
                SELECT
                    i.id AS ingredient_id,
                    i.name AS ingredient_name,
                    bu.code AS base_unit,
                    SUM(pri.base_quantity)
                        AS base_quantity,
                    SUM(pri.total_cost)
                        AS total_cost
                FROM purchase_receipts pr
                JOIN purchase_receipt_items pri
                  ON pri.purchase_receipt_id=pr.id
                JOIN ingredients i
                  ON i.id=pri.ingredient_id
                JOIN units bu
                  ON bu.id=i.base_unit_id
                WHERE pr.warehouse_id=:warehouse_id
                  AND pr.created_at >= :start_dt
                  AND pr.created_at < :end_dt
                GROUP BY
                    i.id,
                    i.name,
                    bu.code
                ORDER BY
                    SUM(pri.total_cost) DESC
            """),
            {
                "warehouse_id":
                    warehouse_id,
                "start_dt": start_dt,
                "end_dt": end_dt,
            },
        ).mappings()
    ]

    return {
        "warehouse_id": warehouse_id,
        "start_date": start_date,
        "end_date": end_date,
        "receipt_count":
            row["receipt_count"],
        "total_cost":
            row["total_cost"],
        "total_base_quantity":
            row["total_base_quantity"],
        "by_ingredient":
            by_ingredient,
    }
