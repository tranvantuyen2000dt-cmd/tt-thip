from decimal import Decimal
from sqlalchemy import text

from app.cost_engine import D, ingredient_cost_at
from app.product_cost import active_recipe_cost
from app.shift_variance import calculate_shift_variance


def _build_shift_financial_report_live(
    conn,
    *,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
):
    variance_report = calculate_shift_variance(
        conn=conn,
        branch_id=branch_id,
        warehouse_id=warehouse_id,
        shift_id=shift_id,
        business_date=business_date,
    )

    if not variance_report.get("complete"):
        return {
            "complete": False,
            "reason": variance_report.get(
                "reason",
                "Ca chưa đủ dữ liệu."
            ),
        }

    start_time = variance_report["start_time"]
    end_time = variance_report["end_time"]

    order_rows = conn.execute(
        text("""
            SELECT
                oi.id AS order_item_id,
                oi.product_id,
                oi.product_name_snapshot,
                oi.quantity,
                oi.line_total,
                oi.created_at
            FROM order_items oi
            JOIN orders o
              ON o.id=oi.order_id
            WHERE o.branch_id=:branch_id
              AND oi.status='confirmed'
              AND o.status='confirmed'
              AND oi.created_at > CAST(:start_time AS timestamptz)
              AND oi.created_at <= CAST(:end_time AS timestamptz)
            ORDER BY oi.created_at, oi.id
        """),
        {
            "branch_id": branch_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().all()

    revenue = Decimal("0")
    theoretical_cogs = Decimal("0")
    incomplete_cost_items = []
    sold_items = []

    for row in order_rows:
        qty = D(row["quantity"])
        line_total = D(row["line_total"])
        revenue += line_total

        recipe = active_recipe_cost(
            conn,
            warehouse_id=warehouse_id,
            product_id=int(row["product_id"]),
            at_time=row["created_at"],
        )

        unit_cogs = D(recipe["total_cost"])
        line_cogs = unit_cogs * qty

        if not recipe["complete_cost"]:
            incomplete_cost_items.append({
                "order_item_id": int(row["order_item_id"]),
                "product_id": int(row["product_id"]),
                "product_name": row["product_name_snapshot"],
            })
        else:
            theoretical_cogs += line_cogs

        sold_items.append({
            "order_item_id": int(row["order_item_id"]),
            "product_id": int(row["product_id"]),
            "product_name": row["product_name_snapshot"],
            "quantity": str(qty),
            "revenue": str(line_total),
            "unit_cogs": str(unit_cogs),
            "line_cogs": str(line_cogs),
            "cost_complete": bool(recipe["complete_cost"]),
        })

    loss_value = Decimal("0")
    loss_rows = []

    for row in variance_report["rows"]:
        variance_qty = D(row["variance_quantity"])

        avg_cost = ingredient_cost_at(
            conn,
            warehouse_id=warehouse_id,
            ingredient_id=row["ingredient_id"],
            at_time=end_time,
        )

        # Chỉ hao vượt mới tính là tiền thất thoát.
        excess_loss_qty = max(
            variance_qty,
            Decimal("0")
        )

        value = excess_loss_qty * avg_cost
        loss_value += value

        loss_rows.append({
            "ingredient_id": row["ingredient_id"],
            "ingredient_name": row["ingredient_name"],
            "unit_code": row["unit_code"],
            "variance_quantity": str(variance_qty),
            "average_unit_cost": str(avg_cost),
            "loss_value": str(value),
            "severity": row["severity"],
        })

    gross_profit_before_loss = (
        revenue - theoretical_cogs
    )

    gross_profit_after_loss = (
        gross_profit_before_loss - loss_value
    )

    if revenue > 0:
        gross_margin_percent = (
            gross_profit_after_loss
            / revenue
            * Decimal("100")
        )
    else:
        gross_margin_percent = None

    return {
        "complete": True,
        "branch_id": branch_id,
        "warehouse_id": warehouse_id,
        "shift_id": shift_id,
        "shift_name": variance_report["shift_name"],
        "business_date": variance_report["business_date"],
        "start_time": start_time,
        "end_time": end_time,
        "revenue": str(revenue),
        "theoretical_cogs": str(theoretical_cogs),
        "loss_value": str(loss_value),
        "gross_profit_before_loss": str(
            gross_profit_before_loss
        ),
        "gross_profit_after_loss": str(
            gross_profit_after_loss
        ),
        "gross_margin_percent": (
            str(gross_margin_percent)
            if gross_margin_percent is not None
            else None
        ),
        "cost_complete": (
            len(incomplete_cost_items) == 0
        ),
        "incomplete_cost_items": incomplete_cost_items,
        "sold_items": sold_items,
        "loss_rows": loss_rows,
    }


# THIP_SHIFT_FINANCE_SNAPSHOT_V1

import json


def _snapshot_json_default(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()

    if isinstance(value, Decimal):
        return str(value)

    return str(value)


def _load_shift_financial_snapshot(
    conn,
    *,
    warehouse_id: int,
    shift_id: int,
    business_date,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                report_data,
                generated_at
            FROM shift_financial_snapshots
            WHERE warehouse_id=:warehouse_id
              AND shift_id=:shift_id
              AND business_date=:business_date
            LIMIT 1
        """),
        {
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
        },
    ).mappings().first()

    if not row:
        return None

    data = dict(row["report_data"])

    data["snapshot"] = True
    data["snapshot_id"] = int(row["id"])
    data["snapshot_generated_at"] = (
        row["generated_at"].isoformat()
        if row["generated_at"]
        else None
    )

    return data


def _save_shift_financial_snapshot(
    conn,
    *,
    report,
):
    close_event = conn.execute(
        text("""
            SELECT id
            FROM shift_close_events
            WHERE warehouse_id=:warehouse_id
              AND shift_id=:shift_id
              AND business_date=:business_date
              AND status='CLOSED'
            LIMIT 1
        """),
        {
            "warehouse_id":
                report["warehouse_id"],
            "shift_id":
                report["shift_id"],
            "business_date":
                report["business_date"],
        },
    ).scalar_one_or_none()

    if close_event is None:
        return None

    margin = report.get(
        "gross_margin_percent"
    )

    conn.execute(
        text("""
            INSERT INTO shift_financial_snapshots (
                branch_id,
                warehouse_id,
                shift_id,
                business_date,
                shift_close_event_id,
                revenue,
                theoretical_cogs,
                loss_value,
                gross_profit_before_loss,
                gross_profit_after_loss,
                gross_margin_percent,
                cost_complete,
                report_data
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :shift_id,
                :business_date,
                :shift_close_event_id,
                :revenue,
                :theoretical_cogs,
                :loss_value,
                :gross_profit_before_loss,
                :gross_profit_after_loss,
                :gross_margin_percent,
                :cost_complete,
                CAST(:report_json AS JSONB)
            )

            ON CONFLICT (
                warehouse_id,
                shift_id,
                business_date
            )
            DO NOTHING
        """),
        {
            "branch_id":
                report["branch_id"],
            "warehouse_id":
                report["warehouse_id"],
            "shift_id":
                report["shift_id"],
            "business_date":
                report["business_date"],
            "shift_close_event_id":
                close_event,
            "revenue":
                D(report["revenue"]),
            "theoretical_cogs":
                D(report["theoretical_cogs"]),
            "loss_value":
                D(report["loss_value"]),
            "gross_profit_before_loss":
                D(
                    report[
                        "gross_profit_before_loss"
                    ]
                ),
            "gross_profit_after_loss":
                D(
                    report[
                        "gross_profit_after_loss"
                    ]
                ),
            "gross_margin_percent":
                D(margin)
                if margin is not None
                else None,
            "cost_complete":
                bool(
                    report.get(
                        "cost_complete"
                    )
                ),
            "report_json":
                json.dumps(
                    report,
                    ensure_ascii=False,
                    default=_snapshot_json_default,
                ),
        },
    )

    return _load_shift_financial_snapshot(
        conn,
        warehouse_id=
            report["warehouse_id"],
        shift_id=
            report["shift_id"],
        business_date=
            report["business_date"],
    )


def build_shift_financial_report(
    conn,
    *,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
):
    # Ca đã có snapshot thì tuyệt đối không tính lại
    # theo giá vốn mới.
    snapshot = (
        _load_shift_financial_snapshot(
            conn,
            warehouse_id=warehouse_id,
            shift_id=shift_id,
            business_date=business_date,
        )
    )

    if snapshot:
        return snapshot

    report = (
        _build_shift_financial_report_live(
            conn,
            branch_id=branch_id,
            warehouse_id=warehouse_id,
            shift_id=shift_id,
            business_date=business_date,
        )
    )

    # Chỉ snapshot khi báo cáo đã đủ dữ liệu
    # và ca thực sự CLOSED.
    if report.get("complete"):
        snapshot = (
            _save_shift_financial_snapshot(
                conn,
                report=report,
            )
        )

        if snapshot:
            return snapshot

    report = dict(report)
    report["snapshot"] = False

    return report

