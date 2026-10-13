from __future__ import annotations

import inspect
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text

from app.cost_posting import post_inventory_transaction_cost

from app.pos_service import (
    _actor as _pos_actor,
    _audit as _pos_audit,
)



ZERO = Decimal("0")


def D(value) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def plain(value):
    if isinstance(value, Decimal):
        return str(value)

    if isinstance(value, (datetime, date)):
        return value.isoformat()

    if isinstance(value, dict):
        return {
            str(k): plain(v)
            for k, v in value.items()
        }

    if isinstance(value, (list, tuple)):
        return [plain(x) for x in value]

    return value


def _actor_user_id(auth) -> int:
    if isinstance(auth, dict):
        for key in (
            "user_id",
            "id",
            "internal_user_id",
        ):
            value = auth.get(key)
            if value is not None:
                return int(value)

    for key in (
        "user_id",
        "id",
        "internal_user_id",
    ):
        value = getattr(auth, key, None)
        if value is not None:
            return int(value)

    raise HTTPException(
        401,
        "Không xác định được tài khoản Web."
    )


def _ctx(conn, branch_id: int):
    row = conn.execute(
        text("""
            SELECT
                b.id AS branch_id,
                b.store_id,
                s.organization_id,
                w.id AS warehouse_id
            FROM branches b
            JOIN stores s
              ON s.id=b.store_id
            LEFT JOIN warehouses w
              ON w.branch_id=b.id
            WHERE b.id=:branch_id
            ORDER BY w.id
            LIMIT 1
        """),
        {
            "branch_id": branch_id,
        },
    ).mappings().first()

    if not row:
        raise HTTPException(
            404,
            "Không tìm thấy chi nhánh."
        )

    if row["warehouse_id"] is None:
        raise HTTPException(
            409,
            "Chi nhánh chưa cấu hình kho."
        )

    return dict(row)


def require_permission(
    conn,
    *,
    user_id: int,
    branch_id: int,
    permission: str,
):
    actor = _pos_actor(
        conn,
        actor_user_id=int(user_id),
        permission_code=permission,
        branch_id=int(branch_id),
    )

    ctx = _ctx(
        conn,
        int(branch_id),
    )

    ctx["_actor"] = actor

    return ctx


def _audit(
    conn,
    *,
    user_id: int,
    branch_id: int,
    action: str,
    entity_type: str,
    entity_id,
    before=None,
    after=None,
):
    actor = _pos_actor(
        conn,
        actor_user_id=int(user_id),
        permission_code="warehouse.view",
        branch_id=int(branch_id),
    )

    kwargs = {
        "actor": actor,
        "branch_id": int(branch_id),
        "action": action,
        "entity_type": entity_type,
        "entity_id": entity_id,
    }

    import inspect

    params = inspect.signature(
        _pos_audit
    ).parameters

    if "before" in params:
        kwargs["before"] = before

    if "after" in params:
        kwargs["after"] = after

    return _pos_audit(
        conn,
        **kwargs,
    )


def overview(
    conn,
    *,
    auth,
    branch_id: int,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="warehouse.view",
    )

    rows = conn.execute(
        text("""
            SELECT
                i.id,
                i.sku,
                i.name,
                i.ingredient_type,
                i.is_active,
                i.base_unit_id,
                u.code AS base_unit,
                COALESCE(
                    ib.quantity,
                    0
                ) AS quantity,
                COALESCE(
                    cb.quantity,
                    0
                ) AS cost_quantity,
                COALESCE(
                    cb.inventory_value,
                    0
                ) AS inventory_value,
                COALESCE(
                    cb.average_unit_cost,
                    0
                ) AS average_unit_cost,
                COALESCE(
                    st.low_stock_quantity,
                    0
                ) AS low_stock_quantity,
                st.target_stock_quantity
            FROM ingredients i
            JOIN units u
              ON u.id=i.base_unit_id
            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=:warehouse_id
            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=:warehouse_id
            LEFT JOIN ingredient_stock_settings st
              ON st.ingredient_id=i.id
             AND st.warehouse_id=:warehouse_id
            WHERE i.store_id=:store_id
            ORDER BY i.is_active DESC,i.name,i.id
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    ingredients = []

    for source in rows:
        row = dict(source)

        qty = D(row["quantity"])
        low = D(row["low_stock_quantity"])

        if qty <= 0:
            stock_status = "OUT"
        elif low > 0 and qty <= low:
            stock_status = "LOW"
        else:
            stock_status = "OK"

        row["stock_status"] = stock_status
        ingredients.append(
            plain(row)
        )

    total_value = conn.execute(
        text("""
            SELECT COALESCE(
                SUM(inventory_value),
                0
            )
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
        },
    ).scalar_one()

    recent = conn.execute(
        text("""
            SELECT
                it.id,
                it.ingredient_id,
                i.name AS ingredient_name,
                it.transaction_type,
                it.base_quantity,
                u.code AS unit_code,
                it.reference_type,
                it.reference_id,
                it.note,
                it.created_by,
                it.created_at
            FROM inventory_transactions it
            JOIN ingredients i
              ON i.id=it.ingredient_id
            JOIN units u
              ON u.id=it.unit_id
            WHERE it.warehouse_id=:warehouse_id
            ORDER BY it.id DESC
            LIMIT 40
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
        },
    ).mappings().all()

    return plain({
        "context": ctx,
        "summary": {
            "ingredient_count":
                len(ingredients),
            "low_stock_count":
                sum(
                    1
                    for x in ingredients
                    if x["stock_status"]
                    in ("LOW","OUT")
                ),
            "inventory_value":
                total_value,
        },
        "ingredients":
            ingredients,
        "recent_transactions":
            [dict(x) for x in recent],
    })


def master_data(
    conn,
    *,
    auth,
    branch_id: int,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="warehouse.view",
    )

    units = conn.execute(
        text("""
            SELECT id,code
            FROM units
            ORDER BY id
        """)
    ).mappings().all()

    ingredients = conn.execute(
        text("""
            SELECT
                i.id,
                i.sku,
                i.name,
                i.base_unit_id,
                u.code AS base_unit,
                i.ingredient_type,
                i.is_active
            FROM ingredients i
            JOIN units u
              ON u.id=i.base_unit_id
            WHERE i.store_id=:store_id
            ORDER BY i.name,i.id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    packagings = conn.execute(
        text("""
            SELECT
                ip.id,
                ip.ingredient_id,
                i.name AS ingredient_name,
                ip.name,
                ip.package_unit_id,
                u.code AS package_unit,
                ip.base_quantity,
                ip.barcode,
                ip.is_active
            FROM ingredient_packagings ip
            JOIN ingredients i
              ON i.id=ip.ingredient_id
            JOIN units u
              ON u.id=ip.package_unit_id
            WHERE i.store_id=:store_id
            ORDER BY i.name,ip.id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    products = conn.execute(
        text("""
            SELECT
                id,
                sku,
                name,
                base_price,
                production_station,
                is_active
            FROM products
            WHERE store_id=:store_id
            ORDER BY name,id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    variants = conn.execute(
        text("""
            SELECT
                pv.id,
                pv.product_id,
                pv.name,
                pv.price_delta,
                pv.is_active
            FROM product_variants pv
            JOIN products p
              ON p.id=pv.product_id
            WHERE p.store_id=:store_id
            ORDER BY pv.product_id,pv.id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    return plain({
        "context": ctx,
        "units": [dict(x) for x in units],
        "ingredients":
            [dict(x) for x in ingredients],
        "packagings":
            [dict(x) for x in packagings],
        "products":
            [dict(x) for x in products],
        "variants":
            [dict(x) for x in variants],
    })


def create_ingredient(
    conn,
    *,
    auth,
    branch_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="inventory.master.manage",
    )

    name = str(
        payload.get("name") or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên nguyên liệu không được trống."
        )

    base_unit_id = int(
        payload.get("base_unit_id") or 0
    )

    unit_exists = conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM units
                WHERE id=:id
            )
        """),
        {"id": base_unit_id},
    ).scalar_one()

    if not unit_exists:
        raise ValueError(
            "Đơn vị gốc không hợp lệ."
        )

    sku = str(
        payload.get("sku") or ""
    ).strip() or None

    ingredient_type = str(
        payload.get("ingredient_type")
        or "raw"
    ).strip()[:40]

    duplicate = conn.execute(
        text("""
            SELECT id
            FROM ingredients
            WHERE store_id=:store_id
              AND lower(name)=lower(:name)
            LIMIT 1
        """),
        {
            "store_id":
                ctx["store_id"],
            "name":
                name,
        },
    ).scalar_one_or_none()

    if duplicate:
        raise ValueError(
            "Nguyên liệu này đã tồn tại."
        )

    row = conn.execute(
        text("""
            INSERT INTO ingredients (
                store_id,
                sku,
                name,
                base_unit_id,
                ingredient_type,
                is_active
            )
            VALUES (
                :store_id,
                :sku,
                :name,
                :base_unit_id,
                :ingredient_type,
                true
            )
            RETURNING *
        """),
        {
            "store_id":
                ctx["store_id"],
            "sku":
                sku,
            "name":
                name,
            "base_unit_id":
                base_unit_id,
            "ingredient_type":
                ingredient_type,
        },
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_INGREDIENT_CREATED",
        entity_type="ingredient",
        entity_id=row["id"],
        after=dict(row),
    )

    return plain(dict(row))


def update_ingredient(
    conn,
    *,
    auth,
    branch_id: int,
    ingredient_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="inventory.master.manage",
    )

    before = conn.execute(
        text("""
            SELECT *
            FROM ingredients
            WHERE id=:id
              AND store_id=:store_id
            FOR UPDATE
        """),
        {
            "id": ingredient_id,
            "store_id":
                ctx["store_id"],
        },
    ).mappings().first()

    if not before:
        raise ValueError(
            "Không tìm thấy nguyên liệu."
        )

    name = str(
        payload.get(
            "name",
            before["name"],
        )
    ).strip()

    sku = payload.get(
        "sku",
        before["sku"],
    )

    if sku is not None:
        sku = str(sku).strip() or None

    ingredient_type = str(
        payload.get(
            "ingredient_type",
            before["ingredient_type"],
        )
    ).strip()

    base_unit_id = int(
        payload.get(
            "base_unit_id",
            before["base_unit_id"],
        )
    )

    is_active = bool(
        payload.get(
            "is_active",
            before["is_active"],
        )
    )

    after = conn.execute(
        text("""
            UPDATE ingredients
            SET
                sku=:sku,
                name=:name,
                base_unit_id=:base_unit_id,
                ingredient_type=:ingredient_type,
                is_active=:is_active
            WHERE id=:id
            RETURNING *
        """),
        {
            "id":
                ingredient_id,
            "sku":
                sku,
            "name":
                name,
            "base_unit_id":
                base_unit_id,
            "ingredient_type":
                ingredient_type,
            "is_active":
                is_active,
        },
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_INGREDIENT_UPDATED",
        entity_type="ingredient",
        entity_id=ingredient_id,
        before=dict(before),
        after=dict(after),
    )

    return plain(dict(after))


def create_packaging(
    conn,
    *,
    auth,
    branch_id: int,
    ingredient_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="inventory.master.manage",
    )

    ingredient = conn.execute(
        text("""
            SELECT id
            FROM ingredients
            WHERE id=:id
              AND store_id=:store_id
        """),
        {
            "id":
                ingredient_id,
            "store_id":
                ctx["store_id"],
        },
    ).scalar_one_or_none()

    if not ingredient:
        raise ValueError(
            "Nguyên liệu không hợp lệ."
        )

    name = str(
        payload.get("name") or ""
    ).strip()

    package_unit_id = int(
        payload.get("package_unit_id") or 0
    )

    base_quantity = D(
        payload.get("base_quantity")
    )

    if not name:
        raise ValueError(
            "Tên quy đổi không được trống."
        )

    if base_quantity <= 0:
        raise ValueError(
            "Quy đổi phải lớn hơn 0."
        )

    unit_exists = conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM units
                WHERE id=:id
            )
        """),
        {
            "id":
                package_unit_id,
        },
    ).scalar_one()

    if not unit_exists:
        raise ValueError(
            "Đơn vị đóng gói không hợp lệ."
        )

    row = conn.execute(
        text("""
            INSERT INTO ingredient_packagings (
                ingredient_id,
                name,
                package_unit_id,
                base_quantity,
                barcode,
                is_active
            )
            VALUES (
                :ingredient_id,
                :name,
                :package_unit_id,
                :base_quantity,
                :barcode,
                true
            )
            RETURNING *
        """),
        {
            "ingredient_id":
                ingredient_id,
            "name":
                name,
            "package_unit_id":
                package_unit_id,
            "base_quantity":
                base_quantity,
            "barcode":
                str(
                    payload.get("barcode")
                    or ""
                ).strip() or None,
        },
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_PACKAGING_CREATED",
        entity_type="ingredient_packaging",
        entity_id=row["id"],
        after=dict(row),
    )

    return plain(dict(row))


def set_stock_setting(
    conn,
    *,
    auth,
    branch_id: int,
    ingredient_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="inventory.master.manage",
    )

    low = D(
        payload.get(
            "low_stock_quantity",
            0,
        )
    )

    target_raw = payload.get(
        "target_stock_quantity"
    )

    target = (
        D(target_raw)
        if target_raw not in (
            None,
            "",
        )
        else None
    )

    if low < 0:
        raise ValueError(
            "Mức cảnh báo không được âm."
        )

    if (
        target is not None
        and target < 0
    ):
        raise ValueError(
            "Tồn mục tiêu không được âm."
        )

    row = conn.execute(
        text("""
            INSERT INTO ingredient_stock_settings (
                warehouse_id,
                ingredient_id,
                low_stock_quantity,
                target_stock_quantity,
                updated_by,
                updated_at
            )
            VALUES (
                :warehouse_id,
                :ingredient_id,
                :low_stock_quantity,
                :target_stock_quantity,
                :user_id,
                now()
            )
            ON CONFLICT (
                warehouse_id,
                ingredient_id
            )
            DO UPDATE SET
                low_stock_quantity=
                    EXCLUDED.low_stock_quantity,
                target_stock_quantity=
                    EXCLUDED.target_stock_quantity,
                updated_by=
                    EXCLUDED.updated_by,
                updated_at=now()
            RETURNING *
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
            "ingredient_id":
                ingredient_id,
            "low_stock_quantity":
                low,
            "target_stock_quantity":
                target,
            "user_id":
                user_id,
        },
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_STOCK_SETTING_UPDATED",
        entity_type="ingredient_stock_setting",
        entity_id=ingredient_id,
        after=dict(row),
    )

    return plain(dict(row))


def list_suppliers(
    conn,
    *,
    auth,
    branch_id: int,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.view",
    )

    rows = conn.execute(
        text("""
            SELECT *
            FROM suppliers
            WHERE store_id=:store_id
            ORDER BY
                status='active' DESC,
                name,
                id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    return plain(
        [dict(x) for x in rows]
    )


def create_supplier(
    conn,
    *,
    auth,
    branch_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.supplier.manage",
    )

    name = str(
        payload.get("name") or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên nhà cung cấp không được trống."
        )

    code = str(
        payload.get("code") or ""
    ).strip() or None

    row = conn.execute(
        text("""
            INSERT INTO suppliers (
                organization_id,
                store_id,
                code,
                name,
                phone,
                tax_code,
                address,
                status,
                created_by
            )
            VALUES (
                :organization_id,
                :store_id,
                :code,
                :name,
                :phone,
                :tax_code,
                :address,
                'active',
                :created_by
            )
            RETURNING *
        """),
        {
            "organization_id":
                ctx["organization_id"],
            "store_id":
                ctx["store_id"],
            "code":
                code,
            "name":
                name,
            "phone":
                str(
                    payload.get("phone")
                    or ""
                ).strip() or None,
            "tax_code":
                str(
                    payload.get("tax_code")
                    or ""
                ).strip() or None,
            "address":
                str(
                    payload.get("address")
                    or ""
                ).strip() or None,
            "created_by":
                user_id,
        },
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_SUPPLIER_CREATED",
        entity_type="supplier",
        entity_id=row["id"],
        after=dict(row),
    )

    return plain(dict(row))


def update_supplier(
    conn,
    *,
    auth,
    branch_id: int,
    supplier_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.supplier.manage",
    )

    before = conn.execute(
        text("""
            SELECT *
            FROM suppliers
            WHERE id=:id
              AND store_id=:store_id
            FOR UPDATE
        """),
        {
            "id":
                supplier_id,
            "store_id":
                ctx["store_id"],
        },
    ).mappings().first()

    if not before:
        raise ValueError(
            "Không tìm thấy nhà cung cấp."
        )

    values = {
        "id":
            supplier_id,
        "name":
            str(
                payload.get(
                    "name",
                    before["name"],
                )
            ).strip(),
        "code":
            str(
                payload.get(
                    "code",
                    before["code"] or "",
                )
            ).strip() or None,
        "phone":
            str(
                payload.get(
                    "phone",
                    before["phone"] or "",
                )
            ).strip() or None,
        "tax_code":
            str(
                payload.get(
                    "tax_code",
                    before["tax_code"] or "",
                )
            ).strip() or None,
        "address":
            str(
                payload.get(
                    "address",
                    before["address"] or "",
                )
            ).strip() or None,
        "status":
            str(
                payload.get(
                    "status",
                    before["status"],
                )
            ).strip(),
    }

    after = conn.execute(
        text("""
            UPDATE suppliers
            SET
                code=:code,
                name=:name,
                phone=:phone,
                tax_code=:tax_code,
                address=:address,
                status=:status,
                updated_at=now()
            WHERE id=:id
            RETURNING *
        """),
        values,
    ).mappings().one()

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_SUPPLIER_UPDATED",
        entity_type="supplier",
        entity_id=supplier_id,
        before=dict(before),
        after=dict(after),
    )

    return plain(dict(after))


def _call_purchase_function(
    func,
    conn,
    *,
    values: dict,
):
    sig = inspect.signature(func)

    kwargs = {}

    params = list(
        sig.parameters.values()
    )

    for param in params:
        if param.name in (
            "conn",
            "connection",
            "db",
        ):
            continue

        if param.name in values:
            kwargs[param.name] = (
                values[param.name]
            )
            continue

        if (
            param.default
            is inspect._empty
            and param.kind
            not in (
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            )
        ):
            raise ValueError(
                "Purchase engine có tham số "
                f"bắt buộc chưa map: "
                f"{param.name}"
            )

    return func(
        conn,
        **kwargs,
    )


def list_purchases(
    conn,
    *,
    auth,
    branch_id: int,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.view",
    )

    drafts = conn.execute(
        text("""
            SELECT *
            FROM purchase_drafts
            WHERE warehouse_id=:warehouse_id
            ORDER BY id DESC
            LIMIT 60
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
        },
    ).mappings().all()

    receipts = conn.execute(
        text("""
            SELECT
                pr.id AS receipt_id,
                pr.supplier_name,
                pr.invoice_no,
                pr.received_at,
                pr.note,
                pr.created_by,
                pri.id AS item_id,
                pri.ingredient_id,
                i.name AS ingredient_name,
                pri.quantity,
                u.code AS unit_code,
                pri.base_quantity,
                pri.unit_price,
                pri.total_cost,
                pri.base_unit_cost
            FROM purchase_receipts pr
            JOIN purchase_receipt_items pri
              ON pri.purchase_receipt_id=pr.id
            JOIN ingredients i
              ON i.id=pri.ingredient_id
            JOIN units u
              ON u.id=pri.unit_id
            WHERE pr.warehouse_id=:warehouse_id
            ORDER BY pr.id DESC,pri.id
            LIMIT 80
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
        },
    ).mappings().all()

    return plain({
        "drafts":
            [dict(x) for x in drafts],
        "receipts":
            [dict(x) for x in receipts],
    })


def create_purchase(
    conn,
    *,
    auth,
    branch_id: int,
    payload: dict,
):
    from app.purchase_draft import (
        create_purchase_draft,
    )

    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.create",
    )

    ingredient_id = int(
        payload.get("ingredient_id") or 0
    )

    quantity = D(
        payload.get("quantity")
    )

    unit_id = int(
        payload.get("unit_id") or 0
    )

    unit_price = D(
        payload.get("unit_price")
    )

    if quantity <= 0:
        raise ValueError(
            "Số lượng nhập phải lớn hơn 0."
        )

    if unit_price < 0:
        raise ValueError(
            "Đơn giá không được âm."
        )

    ingredient = conn.execute(
        text("""
            SELECT id
            FROM ingredients
            WHERE id=:ingredient_id
              AND store_id=:store_id
              AND is_active=true
        """),
        {
            "ingredient_id":
                ingredient_id,
            "store_id":
                ctx["store_id"],
        },
    ).scalar_one_or_none()

    if not ingredient:
        raise ValueError(
            "Nguyên liệu không hợp lệ."
        )

    supplier_name = None

    supplier_id = payload.get(
        "supplier_id"
    )

    if supplier_id:
        supplier_name = conn.execute(
            text("""
                SELECT name
                FROM suppliers
                WHERE id=:id
                  AND store_id=:store_id
                  AND status='active'
            """),
            {
                "id":
                    int(supplier_id),
                "store_id":
                    ctx["store_id"],
            },
        ).scalar_one_or_none()

        if not supplier_name:
            raise ValueError(
                "Nhà cung cấp không hợp lệ."
            )

    values = {
        "warehouse_id":
            int(ctx["warehouse_id"]),
        "ingredient_id":
            ingredient_id,
        "quantity":
            quantity,
        "unit_id":
            unit_id,
        "unit_price":
            unit_price,
        "supplier_name":
            supplier_name,
        "invoice_no":
            str(
                payload.get("invoice_no")
                or ""
            ).strip() or None,
        "note":
            str(
                payload.get("note")
                or ""
            ).strip() or None,
        "created_by":
            user_id,
        "actor_id":
            user_id,
        "user_id":
            user_id,
    }

    result = _call_purchase_function(
        create_purchase_draft,
        conn,
        values=values,
    )

    # WAREHOUSE_PURCHASE_RESULT_NORMALIZER_V11
    draft_id = None

    if isinstance(result, dict):

        draft_id = (
            result.get("draft_id")
            or result.get("id")
            or (
                result.get("draft", {})
                or {}
            ).get("id")
        )

    if draft_id is None:

        draft_id = conn.execute(
            text("""
                SELECT id
                FROM purchase_drafts
                WHERE warehouse_id=:warehouse_id
                AND created_by=:created_by
                ORDER BY id DESC
                LIMIT 1
            """),
            {
                "warehouse_id":
                    int(ctx["warehouse_id"]),
                "created_by":
                    int(user_id),
            },
        ).scalar_one_or_none()

    if isinstance(result, dict):

        result = dict(result)

        result.setdefault(
            "draft_id",
            draft_id,
        )

        if not isinstance(
            result.get("draft"),
            dict,
        ):
            result["draft"] = {}

        result["draft"].setdefault(
            "id",
            draft_id,
        )

    else:

        result = {
            "status": "CREATED",
            "draft_id": draft_id,
            "draft": {
                "id": draft_id,
            },
            "raw": plain(result),
        }

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_PURCHASE_DRAFT_CREATED",
        entity_type="purchase_draft",
        entity_id=(
            result.get("draft", {}).get("id")
            if isinstance(result, dict)
            else None
        ),
        after=result,
    )

    return plain(result)


def confirm_purchase(
    conn,
    *,
    auth,
    branch_id: int,
    draft_id: int,
):
    from app.purchase_draft import (
        confirm_purchase_draft,
    )

    user_id = _actor_user_id(auth)

    require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.confirm",
    )

    result = _call_purchase_function(
        confirm_purchase_draft,
        conn,
        values={
            "draft_id": draft_id,
            "actor_id": user_id,
            "created_by": user_id,
            "user_id": user_id,
        },
    )

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_PURCHASE_CONFIRMED",
        entity_type="purchase_draft",
        entity_id=draft_id,
        after=result,
    )

    return plain(result)


def cancel_purchase(
    conn,
    *,
    auth,
    branch_id: int,
    draft_id: int,
):
    from app.purchase_draft import (
        cancel_purchase_draft,
    )

    user_id = _actor_user_id(auth)

    require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="purchase.cancel",
    )

    result = _call_purchase_function(
        cancel_purchase_draft,
        conn,
        values={
            "draft_id": draft_id,
            "actor_id": user_id,
            "created_by": user_id,
            "user_id": user_id,
        },
    )

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_PURCHASE_CANCELLED",
        entity_type="purchase_draft",
        entity_id=draft_id,
        after=result,
    )

    return plain(result)


def list_recipes(
    conn,
    *,
    auth,
    branch_id: int,
):
    from app.product_cost import (
        active_recipe_cost,
    )

    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="warehouse.view",
    )

    products = conn.execute(
        text("""
            SELECT
                p.id,
                p.name,
                p.sku,
                p.base_price,
                p.is_active
            FROM products p
            WHERE p.store_id=:store_id
            ORDER BY p.name,p.id
        """),
        {
            "store_id":
                ctx["store_id"],
        },
    ).mappings().all()

    output = []

    for product in products:
        recipe = conn.execute(
            text("""
                SELECT
                    r.id AS recipe_id,
                    r.name AS recipe_name,
                    r.variant_id,
                    rv.id AS recipe_version_id,
                    rv.version_no,
                    rv.effective_from,
                    rv.effective_to,
                    rv.reason
                FROM recipes r
                LEFT JOIN LATERAL (
                    SELECT *
                    FROM recipe_versions x
                    WHERE x.recipe_id=r.id
                      AND x.effective_from <= now()
                      AND (
                           x.effective_to IS NULL
                           OR x.effective_to > now()
                      )
                    ORDER BY
                        x.effective_from DESC,
                        x.version_no DESC
                    LIMIT 1
                ) rv ON true
                WHERE r.product_id=:product_id
                  AND r.is_active=true
                  AND r.variant_id IS NULL
                ORDER BY r.id
                LIMIT 1
            """),
            {
                "product_id":
                    product["id"],
            },
        ).mappings().first()

        items = []

        if (
            recipe
            and recipe["recipe_version_id"]
        ):
            items = conn.execute(
                text("""
                    SELECT
                        ri.id,
                        ri.ingredient_id,
                        i.name AS ingredient_name,
                        ri.quantity,
                        ri.unit_id,
                        u.code AS unit_code,
                        ri.waste_percent
                    FROM recipe_items ri
                    JOIN ingredients i
                      ON i.id=ri.ingredient_id
                    JOIN units u
                      ON u.id=ri.unit_id
                    WHERE ri.recipe_version_id=:version_id
                    ORDER BY ri.id
                """),
                {
                    "version_id":
                        recipe[
                            "recipe_version_id"
                        ],
                },
            ).mappings().all()

        try:
            cost = active_recipe_cost(
                conn,
                warehouse_id=
                    int(ctx["warehouse_id"]),
                product_id=
                    int(product["id"]),
                at_time=
                    datetime.now(timezone.utc),
            )
            cost = plain(cost)
        except Exception:
            cost = None

        output.append({
            "product":
                plain(dict(product)),
            "recipe":
                plain(dict(recipe))
                if recipe
                else None,
            "items":
                plain(
                    [dict(x) for x in items]
                ),
            "cost":
                cost,
        })

    return output


def publish_recipe(
    conn,
    *,
    auth,
    branch_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="recipe.manage",
    )

    product_id = int(
        payload.get("product_id") or 0
    )

    variant_id = payload.get(
        "variant_id"
    )

    if variant_id in ("", None, 0, "0"):
        variant_id = None
    else:
        variant_id = int(variant_id)

    product = conn.execute(
        text("""
            SELECT id,name
            FROM products
            WHERE id=:id
              AND store_id=:store_id
        """),
        {
            "id":
                product_id,
            "store_id":
                ctx["store_id"],
        },
    ).mappings().first()

    if not product:
        raise ValueError(
            "Món không hợp lệ."
        )

    if variant_id is not None:
        variant_ok = conn.execute(
            text("""
                SELECT EXISTS(
                    SELECT 1
                    FROM product_variants
                    WHERE id=:variant_id
                      AND product_id=:product_id
                )
            """),
            {
                "variant_id":
                    variant_id,
                "product_id":
                    product_id,
            },
        ).scalar_one()

        if not variant_ok:
            raise ValueError(
                "Biến thể không thuộc món."
            )

    items = payload.get("items") or []

    if not isinstance(items, list) or not items:
        raise ValueError(
            "Công thức phải có ít nhất 1 nguyên liệu."
        )

    validated = []

    for raw in items:
        ingredient_id = int(
            raw.get("ingredient_id") or 0
        )

        unit_id = int(
            raw.get("unit_id") or 0
        )

        quantity = D(
            raw.get("quantity")
        )

        waste = D(
            raw.get(
                "waste_percent",
                0,
            )
        )

        if quantity <= 0:
            raise ValueError(
                "Định lượng phải lớn hơn 0."
            )

        if waste < 0 or waste >= 100:
            raise ValueError(
                "Hao hụt công thức phải từ 0 đến dưới 100%."
            )

        ing = conn.execute(
            text("""
                SELECT
                    id,
                    base_unit_id
                FROM ingredients
                WHERE id=:id
                  AND store_id=:store_id
                  AND is_active=true
            """),
            {
                "id":
                    ingredient_id,
                "store_id":
                    ctx["store_id"],
            },
        ).mappings().first()

        if not ing:
            raise ValueError(
                f"Nguyên liệu #{ingredient_id} không hợp lệ."
            )

        if unit_id != int(
            ing["base_unit_id"]
        ):
            conversion = conn.execute(
                text("""
                    SELECT EXISTS(
                        SELECT 1
                        FROM ingredient_packagings
                        WHERE ingredient_id=:ingredient_id
                          AND package_unit_id=:unit_id
                          AND is_active=true
                    )
                """),
                {
                    "ingredient_id":
                        ingredient_id,
                    "unit_id":
                        unit_id,
                },
            ).scalar_one()

            if not conversion:
                raise ValueError(
                    "Chưa có quy đổi đơn vị cho "
                    f"nguyên liệu #{ingredient_id}."
                )

        validated.append({
            "ingredient_id":
                ingredient_id,
            "unit_id":
                unit_id,
            "quantity":
                quantity,
            "waste_percent":
                waste,
        })

    recipe = conn.execute(
        text("""
            SELECT *
            FROM recipes
            WHERE product_id=:product_id
              AND variant_id
                  IS NOT DISTINCT FROM
                  CAST(:variant_id AS BIGINT)
              AND is_active=true
            ORDER BY id
            LIMIT 1
            FOR UPDATE
        """),
        {
            "product_id":
                product_id,
            "variant_id":
                variant_id,
        },
    ).mappings().first()

    if not recipe:
        recipe = conn.execute(
            text("""
                INSERT INTO recipes (
                    product_id,
                    variant_id,
                    name,
                    is_active
                )
                VALUES (
                    :product_id,
                    :variant_id,
                    :name,
                    true
                )
                RETURNING *
            """),
            {
                "product_id":
                    product_id,
                "variant_id":
                    variant_id,
                "name":
                    str(
                        payload.get(
                            "recipe_name"
                        )
                        or (
                            "Công thức "
                            + product["name"]
                        )
                    ).strip(),
            },
        ).mappings().one()

    now_at = conn.execute(
        text("SELECT now()")
    ).scalar_one()

    current = conn.execute(
        text("""
            SELECT *
            FROM recipe_versions
            WHERE recipe_id=:recipe_id
              AND effective_from <= :now_at
              AND (
                   effective_to IS NULL
                   OR effective_to > :now_at
              )
            ORDER BY
                effective_from DESC,
                version_no DESC
            LIMIT 1
            FOR UPDATE
        """),
        {
            "recipe_id":
                recipe["id"],
            "now_at":
                now_at,
        },
    ).mappings().first()

    next_version = conn.execute(
        text("""
            SELECT
                COALESCE(
                    MAX(version_no),
                    0
                ) + 1
            FROM recipe_versions
            WHERE recipe_id=:recipe_id
        """),
        {
            "recipe_id":
                recipe["id"],
        },
    ).scalar_one()

    conn.execute(
        text("""
            UPDATE recipe_versions
            SET effective_to=:now_at
            WHERE recipe_id=:recipe_id
              AND effective_from <= :now_at
              AND (
                   effective_to IS NULL
                   OR effective_to > :now_at
              )
        """),
        {
            "recipe_id":
                recipe["id"],
            "now_at":
                now_at,
        },
    )

    version_id = conn.execute(
        text("""
            INSERT INTO recipe_versions (
                recipe_id,
                version_no,
                effective_from,
                effective_to,
                reason,
                created_by
            )
            VALUES (
                :recipe_id,
                :version_no,
                :effective_from,
                NULL,
                :reason,
                :created_by
            )
            RETURNING id
        """),
        {
            "recipe_id":
                recipe["id"],
            "version_no":
                int(next_version),
            "effective_from":
                now_at,
            "reason":
                str(
                    payload.get("reason")
                    or "Cập nhật từ Web Kho"
                ).strip(),
            "created_by":
                user_id,
        },
    ).scalar_one()

    for item in validated:
        conn.execute(
            text("""
                INSERT INTO recipe_items (
                    recipe_version_id,
                    ingredient_id,
                    quantity,
                    unit_id,
                    waste_percent
                )
                VALUES (
                    :recipe_version_id,
                    :ingredient_id,
                    :quantity,
                    :unit_id,
                    :waste_percent
                )
            """),
            {
                "recipe_version_id":
                    version_id,
                **item,
            },
        )

    result = {
        "recipe_id":
            int(recipe["id"]),
        "recipe_version_id":
            int(version_id),
        "version_no":
            int(next_version),
        "effective_from":
            now_at,
        "items":
            validated,
    }

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_RECIPE_PUBLISHED",
        entity_type="recipe_version",
        entity_id=version_id,
        before=dict(current)
        if current
        else None,
        after=result,
    )

    return plain(result)


def adjust_stock(
    conn,
    *,
    auth,
    branch_id: int,
    payload: dict,
):
    user_id = _actor_user_id(auth)

    ctx = require_permission(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        permission="inventory.adjust",
    )

    request_id = str(
        payload.get("request_id") or ""
    ).strip()

    if not request_id:
        raise ValueError(
            "Thiếu request_id."
        )

    existing = conn.execute(
        text("""
            SELECT *
            FROM warehouse_adjust_requests
            WHERE branch_id=:branch_id
              AND request_id=:request_id
        """),
        {
            "branch_id":
                branch_id,
            "request_id":
                request_id,
        },
    ).mappings().first()

    if existing:
        return plain({
            "status":
                "ALREADY_APPLIED",
            "adjustment":
                dict(existing),
        })

    ingredient_id = int(
        payload.get("ingredient_id") or 0
    )

    actual_quantity = D(
        payload.get("actual_quantity")
    )

    if actual_quantity < 0:
        raise ValueError(
            "Tồn thực tế không được âm."
        )

    ingredient = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                i.base_unit_id,
                u.code AS base_unit
            FROM ingredients i
            JOIN units u
              ON u.id=i.base_unit_id
            WHERE i.id=:ingredient_id
              AND i.store_id=:store_id
              AND i.is_active=true
        """),
        {
            "ingredient_id":
                ingredient_id,
            "store_id":
                ctx["store_id"],
        },
    ).mappings().first()

    if not ingredient:
        raise ValueError(
            "Nguyên liệu không hợp lệ."
        )

    balance = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
            FOR UPDATE
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
            "ingredient_id":
                ingredient_id,
        },
    ).scalar_one_or_none()

    system_quantity = D(balance)

    variance = (
        actual_quantity
        - system_quantity
    )

    if variance > 0:
        cost = conn.execute(
            text("""
                SELECT
                    quantity,
                    average_unit_cost
                FROM ingredient_cost_balances
                WHERE warehouse_id=:warehouse_id
                  AND ingredient_id=:ingredient_id
                FOR UPDATE
            """),
            {
                "warehouse_id":
                    ctx["warehouse_id"],
                "ingredient_id":
                    ingredient_id,
            },
        ).mappings().first()

        if (
            not cost
            or D(
                cost["average_unit_cost"]
            ) <= 0
        ):
            raise ValueError(
                "Không thể tăng tồn khi nguyên liệu "
                "chưa có giá vốn."
            )

    tx_id = None

    if variance != 0:
        tx_id = conn.execute(
            text("""
                INSERT INTO inventory_transactions (
                    warehouse_id,
                    ingredient_id,
                    transaction_type,
                    quantity,
                    unit_id,
                    base_quantity,
                    reference_type,
                    reference_id,
                    note,
                    created_by
                )
                VALUES (
                    :warehouse_id,
                    :ingredient_id,
                    'ADJUST',
                    :variance,
                    :unit_id,
                    :variance,
                    'WEB_STOCK_COUNT',
                    :request_id,
                    :note,
                    :created_by
                )
                RETURNING id
            """),
            {
                "warehouse_id":
                    ctx["warehouse_id"],
                "ingredient_id":
                    ingredient_id,
                "variance":
                    variance,
                "unit_id":
                    ingredient[
                        "base_unit_id"
                    ],
                "request_id":
                    request_id,
                "note":
                    str(
                        payload.get("reason")
                        or "Kiểm kê Web Kho"
                    ).strip(),
                "created_by":
                    user_id,
            },
        ).scalar_one()

        conn.execute(
            text("""
                INSERT INTO inventory_balances (
                    warehouse_id,
                    ingredient_id,
                    quantity,
                    updated_at
                )
                VALUES (
                    :warehouse_id,
                    :ingredient_id,
                    :actual_quantity,
                    now()
                )
                ON CONFLICT (
                    warehouse_id,
                    ingredient_id
                )
                DO UPDATE SET
                    quantity=
                        EXCLUDED.quantity,
                    updated_at=now()
            """),
            {
                "warehouse_id":
                    ctx["warehouse_id"],
                "ingredient_id":
                    ingredient_id,
                "actual_quantity":
                    actual_quantity,
            },
        )

        post_inventory_transaction_cost(
            conn,
            transaction_id=int(tx_id),
        )

    request_row = conn.execute(
        text("""
            INSERT INTO warehouse_adjust_requests (
                branch_id,
                warehouse_id,
                ingredient_id,
                request_id,
                system_quantity,
                actual_quantity,
                variance_quantity,
                inventory_transaction_id,
                reason,
                created_by
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :ingredient_id,
                :request_id,
                :system_quantity,
                :actual_quantity,
                :variance_quantity,
                :transaction_id,
                :reason,
                :created_by
            )
            RETURNING *
        """),
        {
            "branch_id":
                branch_id,
            "warehouse_id":
                ctx["warehouse_id"],
            "ingredient_id":
                ingredient_id,
            "request_id":
                request_id,
            "system_quantity":
                system_quantity,
            "actual_quantity":
                actual_quantity,
            "variance_quantity":
                variance,
            "transaction_id":
                tx_id,
            "reason":
                str(
                    payload.get("reason")
                    or "Kiểm kê Web Kho"
                ).strip(),
            "created_by":
                user_id,
        },
    ).mappings().one()

    physical = conn.execute(
        text("""
            SELECT quantity
            FROM inventory_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
            "ingredient_id":
                ingredient_id,
        },
    ).scalar_one()

    cost_qty = conn.execute(
        text("""
            SELECT quantity
            FROM ingredient_cost_balances
            WHERE warehouse_id=:warehouse_id
              AND ingredient_id=:ingredient_id
        """),
        {
            "warehouse_id":
                ctx["warehouse_id"],
            "ingredient_id":
                ingredient_id,
        },
    ).scalar_one_or_none()

    if (
        cost_qty is not None
        and D(physical) != D(cost_qty)
    ):
        raise ValueError(
            "SAFETY BLOCK: lượng tồn và Cost Ledger "
            "không đồng bộ sau cấn tồn."
        )

    result = {
        "status":
            "APPLIED",
        "ingredient":
            dict(ingredient),
        "adjustment":
            dict(request_row),
        "physical_quantity":
            physical,
        "cost_quantity":
            cost_qty,
    }

    _audit(
        conn,
        user_id=user_id,
        branch_id=branch_id,
        action="WAREHOUSE_STOCK_ADJUSTED",
        entity_type="warehouse_adjust_request",
        entity_id=request_row["id"],
        before={
            "quantity":
                system_quantity,
        },
        after=result,
    )

    return plain(result)
