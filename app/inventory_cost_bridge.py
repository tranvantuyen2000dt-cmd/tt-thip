from decimal import Decimal

from sqlalchemy import text

from app.inventory import (
    confirm_inventory_detection
    as _confirm_inventory_detection,
)

from app.stock_count import (
    apply_stock_adjustment
    as _apply_stock_adjustment,
)

from app.cost_posting import (
    post_inventory_transaction_cost,
)


def confirm_inventory_detection(
    conn,
    detection_id: int,
    ingredient_id: int,
    quantity,
    unit_id: int,
    user_id: int,
):
    """
    Atomic:
    inventory write + cost write
    trong cùng transaction của caller.
    """

    result = (
        _confirm_inventory_detection(
            conn=conn,
            detection_id=detection_id,
            ingredient_id=ingredient_id,
            quantity=quantity,
            unit_id=unit_id,
            user_id=user_id,
        )
    )

    tx = conn.execute(
        text("""
            SELECT id
            FROM inventory_transactions
            WHERE reference_type='AI_CAPTURE'
              AND reference_id=:reference_id
            ORDER BY id DESC
            LIMIT 1
        """),
        {
            "reference_id":
                str(detection_id),
        },
    ).scalar_one_or_none()

    if tx is None:
        raise ValueError(
            "Inventory đã xác nhận nhưng "
            "không tìm thấy AI_CAPTURE transaction."
        )

    cost_result = (
        post_inventory_transaction_cost(
            conn,
            transaction_id=int(tx),
        )
    )

    result = dict(result)

    result["cost_posting"] = (
        cost_result
    )

    return result


def apply_stock_adjustment(
    conn,
    stock_count_item_id: int,
    user_id: int,
):
    """
    Atomic:
    stock adjustment + cost adjustment.
    """

    result = (
        _apply_stock_adjustment(
            conn=conn,
            stock_count_item_id=
                stock_count_item_id,
            user_id=user_id,
        )
    )

    variance = Decimal(
        str(
            result.get(
                "variance",
                "0",
            )
        )
    )

    # variance = 0 => stock_count.py không tạo transaction.
    if variance == 0:

        result = dict(result)

        result["cost_posting"] = {
            "status": "NO_CHANGE",
        }

        return result

    tx = conn.execute(
        text("""
            SELECT id
            FROM inventory_transactions
            WHERE reference_type='STOCK_COUNT'
              AND reference_id=:reference_id
            ORDER BY id DESC
            LIMIT 1
        """),
        {
            "reference_id":
                str(
                    stock_count_item_id
                ),
        },
    ).scalar_one_or_none()

    if tx is None:
        raise ValueError(
            "Đã cấn tồn nhưng không tìm thấy "
            "STOCK_COUNT transaction."
        )

    cost_result = (
        post_inventory_transaction_cost(
            conn,
            transaction_id=int(tx),
        )
    )

    result = dict(result)

    result["cost_posting"] = (
        cost_result
    )

    return result
