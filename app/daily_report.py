from datetime import datetime
from zoneinfo import ZoneInfo
from sqlalchemy import text

from app.daily_variance import daily_inventory_variance


SEVERITY_ICON = {
    "GREEN": "🟢",
    "YELLOW": "🟡",
    "ORANGE": "🟠",
    "RED": "🔴",
}


def fmt_qty(v, unit):
    if v is None:
        return "-"
    n = float(v)
    return f"{n:,.0f} {unit}"


def build_daily_loss_report(
    conn,
    branch_id: int,
    warehouse_id: int,
    start_time: datetime,
    end_time: datetime,
):
    branch = conn.execute(
        text("""
            SELECT b.name, s.name AS store_name
            FROM branches b
            JOIN stores s ON s.id=b.store_id
            WHERE b.id=:branch_id
        """),
        {"branch_id": branch_id},
    ).mappings().first()

    rows = daily_inventory_variance(
        conn=conn,
        branch_id=branch_id,
        warehouse_id=warehouse_id,
        start_time=start_time,
        end_time=end_time,
    )

    anomaly_rows = [
        r for r in rows
        if r["severity"] in {"YELLOW", "ORANGE", "RED"}
    ]

    parts = [
        "🤖 THIP DAILY CONTROL",
        f"🏪 {branch['store_name']} - {branch['name']}" if branch else "",
        f"📅 {start_time:%d/%m/%Y}",
        "",
    ]

    if not rows:
        parts.append("ℹ️ Không có dữ liệu nguyên liệu.")
        return {
            "text": "\n".join(parts),
            "has_anomaly": False,
            "rows": rows,
        }

    parts.append(
        f"📦 Nguyên liệu kiểm tra: {len(rows)}"
    )
    parts.append(
        f"⚠️ Có cảnh báo: {len(anomaly_rows)}"
    )
    parts.append("")

    for r in rows:
        icon = SEVERITY_ICON.get(r["severity"], "⚪")
        unit = r["unit_code"]

        parts.append(
            f"{icon} {r['ingredient_name']}"
        )
        parts.append(
            f"• Tồn đầu: {fmt_qty(r['opening_stock'], unit)}"
        )
        parts.append(
            f"• Nhập: {fmt_qty(r['inventory_in'], unit)}"
        )
        parts.append(
            f"• Tồn thực tế: {fmt_qty(r['actual_closing'], unit)}"
        )
        parts.append(
            f"• Tiêu hao thực tế: {fmt_qty(r['actual_usage'], unit)}"
        )
        parts.append(
            f"• Theo công thức bán hàng: {fmt_qty(r['theoretical_usage'], unit)}"
        )

        if r["usage_variance"] is not None:
            parts.append(
                f"• Chênh tiêu hao: {fmt_qty(r['usage_variance'], unit)}"
            )

        if r["inventory_variance"] is not None:
            parts.append(
                f"• Chênh kiểm kê: {fmt_qty(r['inventory_variance'], unit)}"
            )

        if r["severity"] == "RED":
            parts.append("🚨 Mức cảnh báo cao - cần kiểm tra.")
        elif r["severity"] == "ORANGE":
            parts.append("⚠️ Có nghiệp vụ/tiêu hao chưa được giải thích.")
        elif r["severity"] == "YELLOW":
            parts.append("🔎 Nên theo dõi thêm.")

        parts.append("")

    return {
        "text": "\n".join(parts).strip(),
        "has_anomaly": bool(anomaly_rows),
        "rows": rows,
    }
