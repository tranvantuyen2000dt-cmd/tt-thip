from datetime import datetime
from sqlalchemy import text


def find_loss_window(
    conn,
    warehouse_id: int,
    ingredient_id: int,
    start_time: datetime,
    end_time: datetime,
):
    # Lần kiểm kê gần nhất trong kỳ.
    current_count = conn.execute(
        text("""
            SELECT
                sci.id,
                sci.system_quantity,
                sci.actual_quantity,
                sci.variance_quantity,
                sci.confirmed_at
            FROM stock_count_items sci
            JOIN stock_counts sc
              ON sc.id=sci.stock_count_id
            WHERE sc.warehouse_id=:warehouse_id
              AND sci.ingredient_id=:ingredient_id
              AND sci.confirmed_at >= :start_time
              AND sci.confirmed_at < :end_time
            ORDER BY sci.confirmed_at DESC
            LIMIT 1
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "start_time": start_time,
            "end_time": end_time,
        },
    ).mappings().first()

    if not current_count:
        return {
            "confirmed_start": None,
            "confirmed_end": None,
            "priority_start": None,
            "priority_end": None,
            "confidence": "NONE",
            "reason": (
                "Chưa có kiểm kê thực tế trong kỳ nên chưa thể "
                "khoanh vùng thời gian phát sinh chênh lệch."
            ),
        }

    count_time = current_count["confirmed_at"]

    # Kiểm kê trước đó của cùng nguyên liệu.
    previous_count = conn.execute(
        text("""
            SELECT sci.confirmed_at
            FROM stock_count_items sci
            JOIN stock_counts sc
              ON sc.id=sci.stock_count_id
            WHERE sc.warehouse_id=:warehouse_id
              AND sci.ingredient_id=:ingredient_id
              AND sci.confirmed_at < :count_time
            ORDER BY sci.confirmed_at DESC
            LIMIT 1
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "count_time": count_time,
        },
    ).scalar_one_or_none()

    # Nếu chưa từng kiểm kê trước đó thì chỉ có thể nói:
    # chênh lệch phát sinh trong khoảng từ đầu kỳ đến lần kiểm kê này.
    confirmed_start = previous_count or start_time
    confirmed_end = count_time

    # Giao dịch kho gần nhất trước lần kiểm kê.
    last_movement = conn.execute(
        text("""
            SELECT
                id,
                transaction_type,
                base_quantity,
                created_at
            FROM inventory_transactions
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
              AND created_at >= :confirmed_start
              AND created_at <= :count_time
              AND transaction_type IN (
                  'IN',
                  'OUT',
                  'PRODUCTION_IN',
                  'PRODUCTION_OUT'
              )
            ORDER BY created_at DESC
            LIMIT 1
        """),
        {
            "warehouse_id": warehouse_id,
            "ingredient_id": ingredient_id,
            "confirmed_start": confirmed_start,
            "count_time": count_time,
        },
    ).mappings().first()

    priority_start = (
        last_movement["created_at"]
        if last_movement
        else confirmed_start
    )

    priority_end = count_time

    # Chỉ có 1 kiểm kê trong ngày thì không được nói chắc
    # chênh lệch xảy ra sau giao dịch gần nhất.
    confidence = "LOW"

    if previous_count:
        confidence = "MEDIUM"

    return {
        "confirmed_start": confirmed_start,
        "confirmed_end": confirmed_end,
        "priority_start": priority_start,
        "priority_end": priority_end,
        "confidence": confidence,
        "reason": (
            "Khoảng xác nhận được dựa trên hai mốc kiểm kê. "
            if previous_count
            else
            "Chưa có kiểm kê trước đó; khoảng xác nhận hiện tính từ đầu kỳ. "
        ) + (
            "Khoảng ưu tiên bắt đầu từ giao dịch kho gần nhất trước "
            "lần kiểm kê, nhưng không đủ bằng chứng để khẳng định "
            "chênh lệch chỉ phát sinh trong khoảng ưu tiên này."
        ),
        "count_variance": str(current_count["variance_quantity"]),
        "last_movement": dict(last_movement) if last_movement else None,
    }
