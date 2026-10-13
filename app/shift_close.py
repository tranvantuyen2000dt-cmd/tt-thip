from sqlalchemy import text


def close_shift(
    conn,
    *,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
    closed_by: int | None = None,
):
    """
    Ghi nhận việc chốt ca theo kiểu idempotent.

    Gọi lại nhiều lần không tạo nhiều bản ghi.
    Không tự cấn tồn kho.
    """

    incident_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM loss_incidents
            WHERE branch_id=:branch_id
              AND warehouse_id=:warehouse_id
              AND shift_id=:shift_id
              AND business_date=:business_date
              AND status IN (
                    'OPEN',
                    'REVIEWED',
                    'EXPLAINED'
              )
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
        },
    ).scalar_one()

    row = conn.execute(
        text("""
            INSERT INTO shift_close_events (
                branch_id,
                warehouse_id,
                shift_id,
                business_date,
                status,
                incident_count,
                closed_by,
                closed_at
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :shift_id,
                :business_date,
                'CLOSED',
                :incident_count,
                :closed_by,
                now()
            )

            ON CONFLICT (
                warehouse_id,
                shift_id,
                business_date
            )
            DO UPDATE SET
                incident_count=EXCLUDED.incident_count

            RETURNING
                id,
                status,
                incident_count,
                closed_at
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
            "incident_count": incident_count,
            "closed_by": closed_by,
        },
    ).mappings().one()

    conn.execute(
        text("""
            UPDATE shift_inventory_counts
            SET
                locked_at=COALESCE(
                    locked_at,
                    now()
                ),
                locked_by=COALESCE(
                    locked_by,
                    :closed_by
                ),
                lock_reason=COALESCE(
                    lock_reason,
                    'SHIFT_CLOSED'
                )
            WHERE warehouse_id=:warehouse_id
              AND shift_id=:shift_id
              AND business_date=:business_date
        """),
        {
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
            "closed_by": closed_by,
        },
    )

    # THIP_SHIFT_SNAPSHOT_ON_CLOSE_V1
    # Nếu báo cáo tài chính đã đủ dữ liệu,
    # build_shift_financial_report sẽ tạo snapshot
    # ngay khi ca vừa CLOSED.
    from app.shift_finance import (
        build_shift_financial_report,
    )

    finance = build_shift_financial_report(
        conn,
        branch_id=branch_id,
        warehouse_id=warehouse_id,
        shift_id=shift_id,
        business_date=business_date,
    )

    result = dict(row)

    result["financial_snapshot"] = bool(
        finance.get("snapshot")
    )

    return result


def is_shift_closed(
    conn,
    *,
    warehouse_id: int,
    shift_id: int,
    business_date,
):
    return bool(
        conn.execute(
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
                "shift_id": shift_id,
                "business_date": business_date,
            },
        ).scalar_one()
    )
