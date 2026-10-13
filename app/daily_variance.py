from datetime import datetime
from decimal import Decimal
from sqlalchemy import text

from app.consumption_engine import theoretical_consumption_for_range


ZERO = Decimal("0")


def D(v):
    return Decimal(str(v or 0))


def daily_inventory_variance(
    conn,
    branch_id: int,
    warehouse_id: int,
    start_time: datetime,
    end_time: datetime,
):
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

    ingredients = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                u.code AS unit_code
            FROM ingredients i
            JOIN units u ON u.id=i.base_unit_id
            WHERE i.store_id = (
                SELECT store_id
                FROM branches
                WHERE id=:branch_id
            )
              AND i.is_active=true
            ORDER BY i.name
        """),
        {"branch_id": branch_id},
    ).mappings().all()

    result = []

    for ing in ingredients:
        ingredient_id = ing["id"]

        # ------------------------------------------
        # 1. TỒN ĐẦU NGÀY
        # Tổng toàn bộ giao dịch trước start_time.
        # inventory_balances hiện tại không đủ để suy ngược
        # nên reconstruct từ transaction ledger.
        # ------------------------------------------
        opening = conn.execute(
            text("""
                SELECT COALESCE(SUM(base_quantity), 0)
                FROM inventory_transactions
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
                  AND created_at < :start_time
            """),
            {
                "warehouse_id": warehouse_id,
                "ingredient_id": ingredient_id,
                "start_time": start_time,
            },
        ).scalar_one()

        opening_stock = D(opening)

        # ------------------------------------------
        # 2. GIAO DỊCH TRONG KỲ
        # base_quantity đã có dấu:
        # IN    = +
        # OUT   = -
        # ADJUST= +/-.
        # ------------------------------------------
        tx = conn.execute(
            text("""
                SELECT
                    COALESCE(SUM(
                        CASE WHEN transaction_type='IN'
                             THEN ABS(base_quantity) ELSE 0 END
                    ),0) AS stock_in,

                    COALESCE(SUM(
                        CASE WHEN transaction_type='OUT'
                             THEN ABS(base_quantity) ELSE 0 END
                    ),0) AS stock_out,

                    COALESCE(SUM(
                        CASE WHEN transaction_type='ADJUST'
                             THEN base_quantity ELSE 0 END
                    ),0) AS adjustments
                FROM inventory_transactions
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
                  AND created_at >= :start_time
                  AND created_at < :end_time
            """),
            {
                "warehouse_id": warehouse_id,
                "ingredient_id": ingredient_id,
                "start_time": start_time,
                "end_time": end_time,
            },
        ).mappings().first()

        stock_in = D(tx["stock_in"])
        stock_out = D(tx["stock_out"])
        adjustments = D(tx["adjustments"])

        # ------------------------------------------
        # 3. KIỂM KÊ CUỐI KỲ GẦN NHẤT
        # ------------------------------------------
        latest_count = conn.execute(
            text("""
                SELECT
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

        actual_closing = None
        count_system_qty = None
        stock_count_variance = None

        if latest_count:
            actual_closing = D(latest_count["actual_quantity"])
            count_system_qty = D(latest_count["system_quantity"])
            stock_count_variance = D(latest_count["variance_quantity"])

        # ------------------------------------------
        # A. CHÊNH LỆCH TỒN KHO THỰC TẾ
        #
        # expected_closing_before_adjustment:
        # opening + IN - OUT
        #
        # Không cộng ADJUST kiểm kê vào đây,
        # vì adjustment chính là hậu quả của chênh lệch.
        # ------------------------------------------
        expected_closing_before_adjustment = (
            opening_stock
            + stock_in
            - stock_out
        )

        inventory_variance = None

        if actual_closing is not None:
            inventory_variance = (
                actual_closing
                - expected_closing_before_adjustment
            )

        # ------------------------------------------
        # B. TIÊU HAO THỰC TẾ vs LÝ THUYẾT
        #
        # Nếu có tồn đầu và tồn cuối thực tế:
        # actual_usage =
        # opening + IN - actual_closing
        #
        # Đây là lượng nguyên liệu thực sự biến mất khỏi kho
        # trong kỳ, không dựa vào phiếu OUT.
        # ------------------------------------------
        theoretical_usage = theoretical_map.get(
            ingredient_id,
            ZERO,
        )

        actual_usage = None
        usage_variance = None
        usage_variance_percent = None

        if actual_closing is not None:
            actual_usage = (
                opening_stock
                + stock_in
                - actual_closing
            )

            usage_variance = (
                actual_usage
                - theoretical_usage
            )

            if theoretical_usage > 0:
                usage_variance_percent = (
                    usage_variance
                    / theoretical_usage
                    * Decimal("100")
                )

        # ------------------------------------------
        # SEVERITY sơ bộ
        # ------------------------------------------
        severity = "GREEN"

        if usage_variance is not None:
            abs_pct = abs(usage_variance_percent or ZERO)

            if theoretical_usage == 0 and actual_usage > 0:
                severity = "ORANGE"
            elif abs_pct >= Decimal("20"):
                severity = "RED"
            elif abs_pct >= Decimal("10"):
                severity = "ORANGE"
            elif abs_pct >= Decimal("5"):
                severity = "YELLOW"

        result.append({
            "ingredient_id": ingredient_id,
            "ingredient_name": ing["name"],
            "unit_code": ing["unit_code"],

            "opening_stock": str(opening_stock),
            "inventory_in": str(stock_in),
            "inventory_out_recorded": str(stock_out),

            "expected_closing_before_adjustment":
                str(expected_closing_before_adjustment),

            "count_system_quantity":
                str(count_system_qty)
                if count_system_qty is not None else None,

            "actual_closing":
                str(actual_closing)
                if actual_closing is not None else None,

            "inventory_variance":
                str(inventory_variance)
                if inventory_variance is not None else None,

            "adjustments_recorded": str(adjustments),

            "theoretical_usage":
                str(theoretical_usage),

            "actual_usage":
                str(actual_usage)
                if actual_usage is not None else None,

            "usage_variance":
                str(usage_variance)
                if usage_variance is not None else None,

            "usage_variance_percent":
                str(usage_variance_percent)
                if usage_variance_percent is not None else None,

            "severity": severity,
        })

    return result
