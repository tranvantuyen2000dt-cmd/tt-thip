from sqlalchemy import text

from app.purchase_service import (
    purchase_preview,
    receive_purchase_safe,
)


def create_purchase_draft(
    conn,
    *,
    warehouse_id: int,
    ingredient_id: int,
    quantity,
    unit_id: int,
    unit_price,
    supplier_name=None,
    invoice_no=None,
    note=None,
    created_by=None,
):
    preview = purchase_preview(
        conn,
        warehouse_id=warehouse_id,
        ingredient_id=ingredient_id,
        quantity=quantity,
        unit_id=unit_id,
        unit_price=unit_price,
    )

    row = conn.execute(
        text("""
            INSERT INTO purchase_drafts (
                warehouse_id,
                ingredient_id,
                quantity,
                unit_id,
                unit_price,
                supplier_name,
                invoice_no,
                note,
                status,
                created_by
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :quantity,
                :unit_id,
                :unit_price,
                :supplier_name,
                :invoice_no,
                :note,
                'PENDING',
                :created_by
            )
            RETURNING *
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "quantity": quantity,
            "unit_id": unit_id,
            "unit_price": unit_price,
            "supplier_name": supplier_name,
            "invoice_no": invoice_no,
            "note": note,
            "created_by": created_by,
        },
    ).mappings().one()

    return {
        "draft": dict(row),
        "preview": preview,
    }


def get_purchase_draft(
    conn,
    draft_id: int,
):
    return conn.execute(
        text("""
            SELECT
                pd.*,
                i.name AS ingredient_name,
                u.code AS unit_code,
                bu.code AS base_unit
            FROM purchase_drafts pd
            JOIN ingredients i
              ON i.id=pd.ingredient_id
            JOIN units u
              ON u.id=pd.unit_id
            JOIN units bu
              ON bu.id=i.base_unit_id
            WHERE pd.id=:id
        """),
        {
            "id": draft_id,
        },
    ).mappings().first()


def cancel_purchase_draft(
    conn,
    *,
    draft_id: int,
    actor_id=None,
):
    row = conn.execute(
        text("""
            SELECT *
            FROM purchase_drafts
            WHERE id=:id
            FOR UPDATE
        """),
        {
            "id": draft_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy phiếu nhập chờ."
        )

    if row["status"] == "CONFIRMED":
        return {
            "status": "ALREADY_CONFIRMED",
            "draft": dict(row),
        }

    if row["status"] == "CANCELLED":
        return {
            "status": "ALREADY_CANCELLED",
            "draft": dict(row),
        }

    result = conn.execute(
        text("""
            UPDATE purchase_drafts
            SET
                status='CANCELLED',
                cancelled_at=now()
            WHERE id=:id
            RETURNING *
        """),
        {
            "id": draft_id,
        },
    ).mappings().one()

    return {
        "status": "CANCELLED",
        "draft": dict(result),
    }


def confirm_purchase_draft(
    conn,
    *,
    draft_id: int,
    actor_id=None,
):
    # FOR UPDATE bảo vệ 2 callback chạy đồng thời.
    draft = conn.execute(
        text("""
            SELECT *
            FROM purchase_drafts
            WHERE id=:id
            FOR UPDATE
        """),
        {
            "id": draft_id,
        },
    ).mappings().first()

    if not draft:
        raise ValueError(
            "Không tìm thấy phiếu nhập chờ."
        )

    if draft["status"] == "CONFIRMED":
        return {
            "status": "ALREADY_CONFIRMED",
            "draft_id": draft_id,
            "purchase_receipt_id":
                draft["purchase_receipt_id"],
        }

    if draft["status"] == "CANCELLED":
        return {
            "status": "CANCELLED",
            "draft_id": draft_id,
        }

    result = receive_purchase_safe(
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
        supplier_name=
            draft["supplier_name"],
        invoice_no=
            draft["invoice_no"],
        note=
            draft["note"],
        created_by=
            actor_id or draft["created_by"],
    )

    receipt_id = (
        result["result"]["receipt_id"]
    )

    conn.execute(
        text("""
            UPDATE purchase_drafts
            SET
                status='CONFIRMED',
                confirmed_by=:actor_id,
                confirmed_at=now(),
                purchase_receipt_id=:receipt_id
            WHERE id=:id
        """),
        {
            "id": draft_id,
            "actor_id": actor_id,
            "receipt_id": receipt_id,
        },
    )

    return {
        "status": "CONFIRMED",
        "draft_id": draft_id,
        "purchase_receipt_id":
            receipt_id,
        "preview": result["preview"],
        "result": result["result"],
    }
