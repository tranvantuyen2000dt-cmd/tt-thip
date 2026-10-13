from datetime import datetime
from decimal import Decimal
from sqlalchemy import text

from app.daily_variance import daily_inventory_variance


def D(v):
    return Decimal(str(v or 0))


def investigate_loss(
    conn,
    branch_id: int,
    warehouse_id: int,
    ingredient_id: int,
    start_time: datetime,
    end_time: datetime,
    persist: bool = True,
):
    variance_rows = daily_inventory_variance(
        conn=conn,
        branch_id=branch_id,
        warehouse_id=warehouse_id,
        start_time=start_time,
        end_time=end_time,
    )

    target = next(
        (x for x in variance_rows if x["ingredient_id"] == ingredient_id),
        None
    )

    if not target:
        raise ValueError("Không tìm thấy nguyên liệu trong báo cáo")

    ingredient = conn.execute(
        text("""
            SELECT name
            FROM ingredients
            WHERE id=:id
        """),
        {"id": ingredient_id},
    ).scalar_one()

    evidence = []

    # 1. Các phiếu xuất kho trong kỳ
    outs = conn.execute(
        text("""
            SELECT
                id,
                base_quantity,
                reference_type,
                reference_id,
                created_at,
                created_by
            FROM inventory_transactions
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
              AND transaction_type='OUT'
              AND created_at >= :start_time
              AND created_at < :end_time
            ORDER BY created_at
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in outs:
        evidence.append({
            "type": "STOCK_OUT",
            "reference_type": "inventory_transaction",
            "reference_id": str(x["id"]),
            "quantity": abs(D(x["base_quantity"])),
            "confidence": Decimal("1"),
            "description": (
                f"Xuất kho {abs(D(x['base_quantity']))} đơn vị cơ sở "
                f"lúc {x['created_at']}"
            ),
            "data": dict(x),
        })

    # 1B. Các phiếu nhập kho trong kỳ
    ins = conn.execute(
        text("""
            SELECT
                id,
                base_quantity,
                reference_type,
                reference_id,
                created_at,
                created_by
            FROM inventory_transactions
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
              AND transaction_type='IN'
              AND created_at >= :start_time
              AND created_at < :end_time
            ORDER BY created_at
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in ins:
        evidence.append({
            "type": "STOCK_IN",
            "reference_type": "inventory_transaction",
            "reference_id": str(x["id"]),
            "quantity": abs(D(x["base_quantity"])),
            "confidence": Decimal("1"),
            "description": (
                f"Nhập kho {abs(D(x['base_quantity']))} đơn vị cơ sở "
                f"lúc {x['created_at']}"
            ),
            "data": dict(x),
        })

    # 2. Kiểm kê thực tế
    counts = conn.execute(
        text("""
            SELECT
                sci.id,
                sci.system_quantity,
                sci.actual_quantity,
                sci.variance_quantity,
                sci.confirmed_at
            FROM stock_count_items sci
            JOIN stock_counts sc ON sc.id=sci.stock_count_id
            WHERE sc.warehouse_id=:warehouse_id
              AND sci.ingredient_id=:ingredient_id
              AND sci.confirmed_at >= :start_time
              AND sci.confirmed_at < :end_time
            ORDER BY sci.confirmed_at
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in counts:
        evidence.append({
            "type": "STOCK_COUNT",
            "reference_type": "stock_count_item",
            "reference_id": str(x["id"]),
            "quantity": abs(D(x["variance_quantity"])),
            "confidence": Decimal("1"),
            "description": (
                f"Kiểm kê: hệ thống {D(x['system_quantity'])}, "
                f"thực tế {D(x['actual_quantity'])}, "
                f"lệch {D(x['variance_quantity'])}"
            ),
            "data": dict(x),
        })

    # 3. Order bị hủy / void có sử dụng nguyên liệu này.
    cancelled = conn.execute(
        text("""
            SELECT
                oi.id AS order_item_id,
                oi.product_id,
                oi.product_name_snapshot,
                oi.quantity,
                oi.status,
                oi.created_at
            FROM order_items oi
            JOIN orders o ON o.id=oi.order_id
            JOIN recipes r ON r.product_id=oi.product_id
            JOIN recipe_versions rv ON rv.recipe_id=r.id
            JOIN recipe_items ri ON ri.recipe_version_id=rv.id
            WHERE o.branch_id=:branch_id
              AND ri.ingredient_id=:ingredient_id
              AND oi.created_at >= :start_time
              AND oi.created_at < :end_time
              AND oi.status IN ('cancelled','void')
              AND rv.effective_from <= oi.created_at
              AND (
                    rv.effective_to IS NULL
                    OR rv.effective_to > oi.created_at
                  )
            ORDER BY oi.created_at
        """),
        {
            "branch_id": branch_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in cancelled:
        evidence.append({
            "type": "CANCELLED_ITEM",
            "reference_type": "order_item",
            "reference_id": str(x["order_item_id"]),
            "quantity": None,
            "confidence": Decimal("0.60"),
            "description": (
                f"Món {x['product_name_snapshot']} số lượng {x['quantity']} "
                f"đã bị {x['status']}."
            ),
            "data": dict(x),
        })

    # 4. Sự kiện hủy sau khi đã vào chế biến.
    post_prepare_cancel = conn.execute(
        text("""
            SELECT
                e.id,
                e.order_item_id,
                e.from_status,
                e.to_status,
                e.created_at,
                oi.product_name_snapshot,
                oi.quantity
            FROM order_item_events e
            JOIN order_items oi ON oi.id=e.order_item_id
            JOIN orders o ON o.id=oi.order_id
            WHERE o.branch_id=:branch_id
              AND e.created_at >= :start_time
              AND e.created_at < :end_time
              AND e.to_status IN ('cancelled','void')
              AND e.from_status IN ('preparing','ready','served')
            ORDER BY e.created_at
        """),
        {
            "branch_id": branch_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in post_prepare_cancel:
        evidence.append({
            "type": "CANCEL_AFTER_PREPARE",
            "reference_type": "order_item_event",
            "reference_id": str(x["id"]),
            "quantity": None,
            "confidence": Decimal("0.85"),
            "description": (
                f"{x['product_name_snapshot']} bị hủy sau trạng thái "
                f"{x['from_status']}."
            ),
            "data": dict(x),
        })

    # 5. Mẻ sản xuất/sơ chế có nguyên liệu này làm input
    batches = conn.execute(
        text("""
            SELECT
                pb.id,
                pb.batch_code,
                pb.started_at,
                pb.completed_at,
                pbi.quantity,
                pbi.base_quantity
            FROM production_batch_inputs pbi
            JOIN production_batches pb
              ON pb.id=pbi.production_batch_id
            WHERE pb.warehouse_id=:warehouse_id
              AND pbi.ingredient_id=:ingredient_id
              AND pb.completed_at >= :start_time
              AND pb.completed_at < :end_time
            ORDER BY pb.completed_at
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    for x in batches:
        evidence.append({
            "type": "PRODUCTION_BATCH",
            "reference_type": "production_batch",
            "reference_id": str(x["id"]),
            "quantity": abs(D(x["base_quantity"])),
            "confidence": Decimal("1"),
            "description": (
                f"Mẻ {x['batch_code']} sử dụng "
                f"{abs(D(x['base_quantity']))} đơn vị cơ sở."
            ),
            "data": dict(x),
        })

    actual_usage = D(target["actual_usage"])
    theoretical = D(target["theoretical_usage"])
    variance = D(target["usage_variance"])
    severity = target["severity"]

    # Không khẳng định nguyên nhân. Chỉ tổng hợp bằng chứng.
    if theoretical == 0 and actual_usage > 0:
        conclusion = (
            f"Có {actual_usage} đơn vị nguyên liệu tiêu hao thực tế nhưng "
            f"chưa có tiêu hao lý thuyết từ đơn bán hàng trong kỳ."
        )
    elif variance > 0:
        conclusion = (
            f"Tiêu hao thực tế cao hơn định mức {variance} đơn vị."
        )
    elif variance < 0:
        conclusion = (
            f"Tiêu hao thực tế thấp hơn định mức {abs(variance)} đơn vị."
        )
    else:
        conclusion = "Tiêu hao thực tế khớp định mức."

    investigation_id = None

    if persist:
        investigation_id = conn.execute(
            text("""
                INSERT INTO loss_investigations (
                    branch_id,
                    warehouse_id,
                    ingredient_id,
                    period_start,
                    period_end,
                    severity,
                    actual_usage,
                    theoretical_usage,
                    variance_quantity,
                    summary
                )
                VALUES (
                    :branch_id,
                    :warehouse_id,
                    :ingredient_id,
                    :period_start,
                    :period_end,
                    :severity,
                    :actual_usage,
                    :theoretical_usage,
                    :variance,
                    :summary
                )
                RETURNING id
            """),
            {
                "branch_id": branch_id,
                "warehouse_id": warehouse_id,
                "ingredient_id": ingredient_id,
                "period_start": start_time,
                "period_end": end_time,
                "severity": severity,
                "actual_usage": actual_usage,
                "theoretical_usage": theoretical,
                "variance": variance,
                "summary": conclusion,
            },
        ).scalar_one()

        for ev in evidence:
            conn.execute(
                text("""
                    INSERT INTO loss_investigation_evidence (
                        investigation_id,
                        evidence_type,
                        reference_type,
                        reference_id,
                        quantity,
                        confidence,
                        description,
                        data
                    )
                    VALUES (
                        :investigation_id,
                        :evidence_type,
                        :reference_type,
                        :reference_id,
                        :quantity,
                        :confidence,
                        :description,
                        CAST(:data AS JSON)
                    )
                """),
                {
                    "investigation_id": investigation_id,
                    "evidence_type": ev["type"],
                    "reference_type": ev["reference_type"],
                    "reference_id": ev["reference_id"],
                    "quantity": ev["quantity"],
                    "confidence": ev["confidence"],
                    "description": ev["description"],
                    "data": __import__("json").dumps(
                        ev["data"],
                        default=str,
                        ensure_ascii=False
                    ),
                },
            )

    return {
        "investigation_id": investigation_id,
        "ingredient_id": ingredient_id,
        "ingredient_name": ingredient,
        "unit_code": target.get("unit_code") or "ML",
        "severity": severity,
        "actual_usage": str(actual_usage),
        "theoretical_usage": str(theoretical),
        "variance_quantity": str(variance),
        "conclusion": conclusion,
        "evidence": evidence,
    }
