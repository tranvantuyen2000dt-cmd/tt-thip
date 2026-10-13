from decimal import Decimal

from sqlalchemy import text


ZERO = Decimal("0")
TOL = Decimal("0.0001")


def D(value):
    if isinstance(value, Decimal):
        return value

    return Decimal(str(value or 0))


def post_inventory_transaction_cost(
    conn,
    *,
    transaction_id: int,
):
    """
    Post giá vốn cho một inventory transaction đã ghi tồn kho.

    Purchase receipt KHÔNG đi qua hàm này vì purchase engine
    đã tự tính weighted-average và ghi cost history riêng.

    Chính sách:
    - OUT: giảm value theo average cost hiện hành.
    - ADJUST âm: giảm value theo average cost hiện hành.
    - IN không phải purchase: tăng value theo average cost hiện hành.
    - ADJUST dương: tăng value theo average cost hiện hành.
    - Không có giá vốn hiện hành => chặn tăng kho, không tự bịa giá.
    """

    tx = conn.execute(
        text("""
            SELECT
                id,
                warehouse_id,
                ingredient_id,
                transaction_type,
                base_quantity,
                reference_type,
                reference_id,
                created_by
            FROM inventory_transactions
            WHERE id=:id
            FOR UPDATE
        """),
        {
            "id": transaction_id,
        },
    ).mappings().first()

    if not tx:
        raise ValueError(
            f"Không tìm thấy inventory transaction #{transaction_id}"
        )

    existing = conn.execute(
        text("""
            SELECT
                id,
                event_type
            FROM ingredient_cost_history
            WHERE transaction_id=:transaction_id
            LIMIT 1
        """),
        {
            "transaction_id":
                transaction_id,
        },
    ).mappings().first()

    if existing:
        return {
            "status": "ALREADY_POSTED",
            "transaction_id":
                transaction_id,
            "cost_history_id":
                existing["id"],
            "event_type":
                existing["event_type"],
        }

    tx_type = str(
        tx["transaction_type"]
    ).upper()

    if tx_type not in {
        "IN",
        "OUT",
        "ADJUST",
    }:
        return {
            "status": "SKIPPED",
            "transaction_id":
                transaction_id,
            "reason":
                f"Không post cost cho {tx_type}",
        }

    # Purchase engine tự quản lý weighted-average.
    if (
        tx_type == "IN"
        and tx["reference_type"]
            == "PURCHASE_RECEIPT"
    ):
        return {
            "status":
                "PURCHASE_MANAGED_SEPARATELY",
            "transaction_id":
                transaction_id,
        }

    delta = D(
        tx["base_quantity"]
    )

    # THIP hiện lưu:
    # IN  => base_quantity dương
    # OUT => base_quantity âm
    # ADJUST => signed variance
    if tx_type == "IN" and delta <= 0:
        raise ValueError(
            "IN phải có base_quantity dương."
        )

    if tx_type == "OUT" and delta >= 0:
        raise ValueError(
            "OUT phải có base_quantity âm."
        )

    if tx_type == "ADJUST" and delta == 0:
        return {
            "status": "NO_CHANGE",
            "transaction_id":
                transaction_id,
        }

    physical_after = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id":
                tx["warehouse_id"],
            "ingredient_id":
                tx["ingredient_id"],
        },
    ).scalar_one_or_none()

    if physical_after is None:
        raise ValueError(
            "Không tìm thấy inventory balance."
        )

    physical_after = D(
        physical_after
    )

    cost = conn.execute(
        text("""
            SELECT
                quantity,
                inventory_value,
                average_unit_cost
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
            FOR UPDATE
        """),
        {
            "warehouse_id":
                tx["warehouse_id"],
            "ingredient_id":
                tx["ingredient_id"],
        },
    ).mappings().first()

    if not cost:
        raise ValueError(
            "Nguyên liệu chưa được khởi tạo giá vốn."
        )

    old_qty = D(
        cost["quantity"]
    )

    old_value = D(
        cost["inventory_value"]
    )

    old_avg = D(
        cost["average_unit_cost"]
    )

    # Vì inventory transaction đã vừa được ghi,
    # physical_after - delta phải chính là tồn trước giao dịch.
    expected_physical_before = (
        physical_after - delta
    )

    if abs(
        old_qty
        - expected_physical_before
    ) > TOL:
        raise ValueError(
            "Cost ledger đang lệch tồn kho trước giao dịch. "
            f"cost_qty={old_qty}, "
            f"physical_before={expected_physical_before}. "
            "Đã chặn giao dịch để tránh lệch tiếp."
        )

    new_qty = old_qty + delta

    if new_qty < -TOL:
        raise ValueError(
            "Giao dịch làm cost quantity âm."
        )

    # ----------------------------------------------------------
    # TĂNG KHO
    # ----------------------------------------------------------
    if delta > 0:

        # Không tự bịa giá khi chưa có giá vốn.
        if (
            old_qty <= ZERO
            or old_avg <= ZERO
        ):
            raise ValueError(
                "Không có giá vốn hiện hành để định giá "
                "giao dịch tăng kho. "
                "Hãy khởi tạo giá vốn hoặc nhập qua Purchase."
            )

        value_delta = (
            delta * old_avg
        )

        new_value = (
            old_value + value_delta
        )

        new_avg = old_avg

        if tx_type == "IN":
            event_type = (
                "IN_AT_AVERAGE_COST"
            )
        else:
            event_type = (
                "ADJUST_POS_AT_AVG"
            )

    # ----------------------------------------------------------
    # GIẢM KHO
    # ----------------------------------------------------------
    else:

        if old_qty <= ZERO:
            raise ValueError(
                "Cost quantity hiện tại bằng 0."
            )

        # Nếu xuất hết kho thì clear value để không còn
        # số lẻ do precision.
        if new_qty <= TOL:

            new_qty = ZERO
            value_delta = -old_value
            new_value = ZERO
            new_avg = ZERO

        else:

            value_delta = (
                delta * old_avg
            )

            new_value = (
                old_value
                + value_delta
            )

            if (
                new_value < ZERO
                and abs(new_value)
                    <= Decimal("0.01")
            ):
                new_value = ZERO

            if new_value < ZERO:
                raise ValueError(
                    "Inventory value bị âm."
                )

            new_avg = old_avg

        if tx_type == "OUT":
            event_type = (
                "OUT_AT_AVERAGE_COST"
            )
        else:
            event_type = (
                "ADJUST_NEG_AT_AVG"
            )

    conn.execute(
        text("""
            UPDATE ingredient_cost_balances
            SET
                quantity=:quantity,
                inventory_value=:inventory_value,
                average_unit_cost=:average_unit_cost,
                updated_at=now()
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id":
                tx["warehouse_id"],
            "ingredient_id":
                tx["ingredient_id"],
            "quantity":
                new_qty,
            "inventory_value":
                new_value,
            "average_unit_cost":
                new_avg,
        },
    )

    cost_history_id = conn.execute(
        text("""
            INSERT INTO ingredient_cost_history (
                warehouse_id,
                ingredient_id,
                transaction_id,
                event_type,
                base_quantity,
                unit_cost,
                total_cost,
                quantity_before,
                quantity_after,
                value_before,
                value_after,
                average_cost_before,
                average_cost_after,
                reference_type,
                reference_id,
                created_by
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :transaction_id,
                :event_type,
                :base_quantity,
                :unit_cost,
                :total_cost,
                :quantity_before,
                :quantity_after,
                :value_before,
                :value_after,
                :average_cost_before,
                :average_cost_after,
                :reference_type,
                :reference_id,
                :created_by
            )
            RETURNING id
        """),
        {
            "warehouse_id":
                tx["warehouse_id"],
            "ingredient_id":
                tx["ingredient_id"],
            "transaction_id":
                transaction_id,
            "event_type":
                event_type,
            "base_quantity":
                delta,
            "unit_cost":
                old_avg,
            # Signed cost movement:
            # tăng kho = dương, giảm kho = âm.
            "total_cost":
                value_delta,
            "quantity_before":
                old_qty,
            "quantity_after":
                new_qty,
            "value_before":
                old_value,
            "value_after":
                new_value,
            "average_cost_before":
                old_avg,
            "average_cost_after":
                new_avg,
            "reference_type":
                tx["reference_type"],
            "reference_id":
                tx["reference_id"],
            "created_by":
                tx["created_by"],
        },
    ).scalar_one()

    return {
        "status": "POSTED",
        "transaction_id":
            transaction_id,
        "cost_history_id":
            cost_history_id,
        "event_type":
            event_type,
        "base_quantity":
            str(delta),
        "value_delta":
            str(value_delta),
        "quantity_before":
            str(old_qty),
        "quantity_after":
            str(new_qty),
        "value_before":
            str(old_value),
        "value_after":
            str(new_value),
        "average_cost_before":
            str(old_avg),
        "average_cost_after":
            str(new_avg),
    }
