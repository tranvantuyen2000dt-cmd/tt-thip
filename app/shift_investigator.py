from sqlalchemy import text

from app.shift_variance import calculate_shift_variance


def investigate_shift_loss(
    conn,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
    ingredient_id: int,
):
    report = calculate_shift_variance(
        conn=conn,
        branch_id=branch_id,
        warehouse_id=warehouse_id,
        shift_id=shift_id,
        business_date=business_date,
    )

    if not report.get("complete"):
        raise ValueError(
            report.get("reason") or "Ca chưa đủ dữ liệu"
        )

    target = next(
        (
            x for x in report["rows"]
            if int(x["ingredient_id"]) == int(ingredient_id)
        ),
        None,
    )

    if not target:
        raise ValueError(
            "Không tìm thấy nguyên liệu trong báo cáo ca"
        )

    start_time = report["start_time"]
    end_time = report["end_time"]

    transactions = conn.execute(
        text("""
            SELECT
                id,
                transaction_type,
                base_quantity,
                reference_type,
                reference_id,
                note,
                created_at,
                created_by
            FROM inventory_transactions
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
              AND created_at > CAST(:start_time AS timestamptz)
              AND created_at <= CAST(:end_time AS timestamptz)
            ORDER BY created_at, id
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    orders = conn.execute(
        text("""
            SELECT
                o.id AS order_id,
                o.order_no,
                o.status AS order_status,
                oi.id AS order_item_id,
                oi.product_id,
                oi.product_name_snapshot,
                oi.quantity,
                oi.status AS item_status,
                oi.created_at
            FROM order_items oi
            JOIN orders o ON o.id=oi.order_id
            WHERE o.branch_id=:branch_id
              AND oi.created_at > CAST(:start_time AS timestamptz)
              AND oi.created_at <= CAST(:end_time AS timestamptz)
              AND oi.status NOT IN ('cancelled', 'void')
            ORDER BY oi.created_at, oi.id
        """),
        {
            "branch_id": branch_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    evidence = []

    for tx in transactions:
        evidence.append({
            "type": "INVENTORY_TRANSACTION",
            "reference_type": tx["reference_type"],
            "reference_id": str(tx["reference_id"] or tx["id"]),
            "quantity": float(tx["base_quantity"]),
            "confidence": 1,
            "description": (
                f"{tx['transaction_type']} kho "
                f"{tx['base_quantity']} lúc {tx['created_at']}"
            ),
            "data": dict(tx),
        })

    for item in orders:
        evidence.append({
            "type": "ORDER_ITEM",
            "reference_type": "order_item",
            "reference_id": str(item["order_item_id"]),
            "quantity": float(item["quantity"]),
            "confidence": 1,
            "description": (
                f"Đơn {item['order_no']}: "
                f"{item['quantity']} x "
                f"{item['product_name_snapshot']} "
                f"lúc {item['created_at']}"
            ),
            "data": dict(item),
        })

    variance = float(target["variance_quantity"])

    if variance > 0:
        conclusion = (
            f"Trong {report['shift_name']}, "
            f"{target['ingredient_name']} tiêu hao thực tế "
            f"{target['actual_usage']} {target['unit_code']}, "
            f"định mức theo món bán "
            f"{target['theoretical_usage']} {target['unit_code']}; "
            f"hao vượt {target['variance_quantity']} "
            f"{target['unit_code']}."
        )
    else:
        conclusion = (
            f"Chưa phát hiện hao vượt định mức đối với "
            f"{target['ingredient_name']} trong ca."
        )

    return {
        "shift_id": shift_id,
        "shift_name": report["shift_name"],
        "business_date": report["business_date"],
        "start_time": start_time,
        "end_time": end_time,
        "ingredient_id": ingredient_id,
        "ingredient_name": target["ingredient_name"],
        "unit_code": target["unit_code"],
        "severity": target["severity"],
        "opening_quantity": target["opening_quantity"],
        "inventory_in": target["inventory_in"],
        "closing_quantity": target["closing_quantity"],
        "actual_usage": target["actual_usage"],
        "theoretical_usage": target["theoretical_usage"],
        "variance_quantity": target["variance_quantity"],
        "variance_percent": target["variance_percent"],
        "conclusion": conclusion,
        "evidence": evidence,
    }
