from datetime import datetime
from decimal import Decimal
from sqlalchemy import text
from fastapi import HTTPException


def D(v):
    return Decimal(str(v or 0))


def current_shift(conn, branch_id: int, at_time: datetime):
    local_time = at_time.timetz().replace(tzinfo=None)

    shift = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                code,
                name,
                start_time,
                end_time
            FROM work_shifts
            WHERE branch_id=:branch_id
              AND is_active=true
              AND start_time <= :local_time
              AND end_time > :local_time
            ORDER BY start_time
            LIMIT 1
        """),
        {
            "branch_id": branch_id,
            "local_time": local_time,
        },
    ).mappings().first()

    return dict(shift) if shift else None


def save_shift_count(
    conn,
    branch_id: int,
    warehouse_id: int,
    ingredient_id: int,
    actual_quantity,
    count_type: str,
    counted_at: datetime,
    user_id: int | None = None,
    note: str | None = None,
):
    count_type = count_type.upper()

    if count_type not in ("OPENING", "CLOSING"):
        raise HTTPException(
            400,
            "count_type phải là OPENING hoặc CLOSING",
        )

    shift = current_shift(
        conn=conn,
        branch_id=branch_id,
        at_time=counted_at,
    )

    if not shift:
        raise HTTPException(
            409,
            "Không tìm thấy ca làm việc tại thời điểm kiểm kê",
        )

    business_date = counted_at.date()

    # Một ca đã chốt thì snapshot không được âm thầm sửa lại.
    closed = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM shift_close_events
                WHERE warehouse_id=:warehouse_id
                  AND shift_id=:shift_id
                  AND business_date=:business_date
                  AND status='CLOSED'
            )
        """),
        {
            "warehouse_id": warehouse_id,
            "shift_id": shift["id"],
            "business_date": business_date,
        },
    ).scalar_one()

    if closed:
        raise HTTPException(
            409,
            "Ca này đã chốt. Không thể ghi đè kiểm kê."
        )

    balance = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
        },
    ).scalar_one_or_none()

    system_quantity = D(balance)
    actual_quantity = D(actual_quantity)
    variance_quantity = actual_quantity - system_quantity

    shift_count_id = conn.execute(
        text("""
            INSERT INTO shift_inventory_counts (
                branch_id,
                warehouse_id,
                shift_id,
                business_date,
                count_type,
                counted_at,
                created_by,
                note
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :shift_id,
                :business_date,
                :count_type,
                :counted_at,
                :user_id,
                :note
            )
            ON CONFLICT (
                warehouse_id,
                shift_id,
                business_date,
                count_type
            )
            DO UPDATE SET
                counted_at=EXCLUDED.counted_at,
                created_by=EXCLUDED.created_by,
                note=EXCLUDED.note
            RETURNING id
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift["id"],
            "business_date": business_date,
            "count_type": count_type,
            "counted_at": counted_at,
            "user_id": user_id,
            "note": note,
        },
    ).scalar_one()

    conn.execute(
        text("""
            INSERT INTO shift_inventory_count_items (
                shift_count_id,
                ingredient_id,
                system_quantity,
                actual_quantity,
                variance_quantity
            )
            VALUES (
                :shift_count_id,
                :ingredient_id,
                :system_quantity,
                :actual_quantity,
                :variance_quantity
            )
            ON CONFLICT (
                shift_count_id,
                ingredient_id
            )
            DO UPDATE SET
                system_quantity=EXCLUDED.system_quantity,
                actual_quantity=EXCLUDED.actual_quantity,
                variance_quantity=EXCLUDED.variance_quantity
        """),
        {
            "shift_count_id": shift_count_id,
            "ingredient_id": ingredient_id,
            "system_quantity": system_quantity,
            "actual_quantity": actual_quantity,
            "variance_quantity": variance_quantity,
        },
    )

    return {
        "shift_count_id": shift_count_id,
        "shift_id": shift["id"],
        "shift_code": shift["code"],
        "shift_name": shift["name"],
        "business_date": str(business_date),
        "count_type": count_type,
        "counted_at": counted_at.isoformat(),
        "ingredient_id": ingredient_id,
        "system_quantity": str(system_quantity),
        "actual_quantity": str(actual_quantity),
        "variance_quantity": str(variance_quantity),
    }
