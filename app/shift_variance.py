from decimal import Decimal
from sqlalchemy import text

from app.consumption_engine import theoretical_consumption_for_range


def D(v):
    return Decimal(str(v or 0))


def calculate_shift_variance(
    conn,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
):
    shift = conn.execute(
        text("""
            SELECT
                id,
                code,
                name
            FROM work_shifts
            WHERE id=:shift_id
              AND branch_id=:branch_id
              AND is_active=true
        """),
        {
            "shift_id": shift_id,
            "branch_id": branch_id,
        },
    ).mappings().first()

    if not shift:
        raise ValueError("Không tìm thấy ca làm việc")

    opening = conn.execute(
        text("""
            SELECT
                sc.id AS shift_count_id,
                sc.counted_at,
                sci.ingredient_id,
                sci.actual_quantity
            FROM shift_inventory_counts sc
            JOIN shift_inventory_count_items sci
              ON sci.shift_count_id=sc.id
            WHERE sc.branch_id=:branch_id
              AND sc.warehouse_id=:warehouse_id
              AND sc.shift_id=:shift_id
              AND sc.business_date=:business_date
              AND sc.count_type='OPENING'
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
        },
    ).mappings().all()

    closing = conn.execute(
        text("""
            SELECT
                sc.id AS shift_count_id,
                sc.counted_at,
                sci.ingredient_id,
                sci.actual_quantity
            FROM shift_inventory_counts sc
            JOIN shift_inventory_count_items sci
              ON sci.shift_count_id=sc.id
            WHERE sc.branch_id=:branch_id
              AND sc.warehouse_id=:warehouse_id
              AND sc.shift_id=:shift_id
              AND sc.business_date=:business_date
              AND sc.count_type='CLOSING'
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
        },
    ).mappings().all()

    if not opening or not closing:
        return {
            "complete": False,
            "shift_id": shift_id,
            "shift_name": shift["name"],
            "business_date": str(business_date),
            "reason": "Ca chưa có đủ kiểm kê đầu ca và cuối ca.",
            "rows": [],
        }

    opening_map = {
        int(x["ingredient_id"]): x
        for x in opening
    }

    closing_map = {
        int(x["ingredient_id"]): x
        for x in closing
    }

    common_ids = sorted(
        set(opening_map) & set(closing_map)
    )

    if not common_ids:
        return {
            "complete": False,
            "shift_id": shift_id,
            "shift_name": shift["name"],
            "business_date": str(business_date),
            "reason": "Không có nguyên liệu chung giữa hai lần kiểm kê.",
            "rows": [],
        }

    # Dùng thời điểm kiểm kê thật làm ranh giới ca.
    start_time = min(
        opening_map[i]["counted_at"]
        for i in common_ids
    )

    end_time = max(
        closing_map[i]["counted_at"]
        for i in common_ids
    )

    theoretical_rows = theoretical_consumption_for_range(
        conn=conn,
        branch_id=branch_id,
        start_time=start_time,
        end_time=end_time,
    )

    theoretical_map = {
        int(x["ingredient_id"]): D(x["quantity"])
        for x in theoretical_rows
    }

    rows = []

    for ingredient_id in common_ids:
        op = opening_map[ingredient_id]
        cl = closing_map[ingredient_id]

        ingredient = conn.execute(
            text("""
                SELECT
                    i.name,
                    u.code AS unit_code
                FROM ingredients i
                JOIN units u ON u.id=i.base_unit_id
                WHERE i.id=:ingredient_id
            """),
            {"ingredient_id": ingredient_id},
        ).mappings().first()

        inventory_in = D(
            conn.execute(
                text("""
                    SELECT COALESCE(SUM(base_quantity), 0)
                    FROM inventory_transactions
                    WHERE warehouse_id=:warehouse_id
                      AND ingredient_id=:ingredient_id
                      AND transaction_type='IN'
                      AND created_at > :start_time
                      AND created_at <= :end_time
                """),
                {
                    "warehouse_id": warehouse_id,
                    "ingredient_id": ingredient_id,
                    "start_time": op["counted_at"],
                    "end_time": cl["counted_at"],
                },
            ).scalar_one()
        )

        opening_qty = D(op["actual_quantity"])
        closing_qty = D(cl["actual_quantity"])

        actual_usage = (
            opening_qty
            + inventory_in
            - closing_qty
        )

        theoretical_usage = theoretical_map.get(
            ingredient_id,
            Decimal("0"),
        )

        variance = actual_usage - theoretical_usage

        if theoretical_usage > 0:
            variance_percent = (
                variance / theoretical_usage
            ) * Decimal("100")
        else:
            variance_percent = None

        abs_percent = (
            abs(variance_percent)
            if variance_percent is not None
            else None
        )

        if variance <= 0:
            severity = "GREEN"
        elif abs_percent is None:
            severity = "ORANGE"
        elif abs_percent <= 3:
            severity = "GREEN"
        elif abs_percent <= 5:
            severity = "YELLOW"
        elif abs_percent <= 10:
            severity = "ORANGE"
        else:
            severity = "RED"

        rows.append({
            "ingredient_id": ingredient_id,
            "ingredient_name": ingredient["name"],
            "unit_code": ingredient["unit_code"],
            "opening_quantity": str(opening_qty),
            "inventory_in": str(inventory_in),
            "closing_quantity": str(closing_qty),
            "actual_usage": str(actual_usage),
            "theoretical_usage": str(theoretical_usage),
            "variance_quantity": str(variance),
            "variance_percent": (
                str(variance_percent)
                if variance_percent is not None
                else None
            ),
            "severity": severity,
        })

    return {
        "complete": True,
        "shift_id": shift_id,
        "shift_code": shift["code"],
        "shift_name": shift["name"],
        "business_date": str(business_date),
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "rows": rows,
    }
