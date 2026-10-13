from decimal import Decimal
import secrets

from sqlalchemy import text

from app.pos_service import (
    POS_SOURCE,
    _actor,
    _audit,
    _recalculate_order,
    cancel_order,
    pay_session,
)


def D(value):
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _branch_store(
    conn,
    *,
    branch_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                store_id,
                name,
                code
            FROM branches
            WHERE id=:branch_id
              AND status='active'
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy chi nhánh."
        )

    return row


# ======================================================================
# MENU ADMIN
# ======================================================================

def admin_menu(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    categories = conn.execute(
        text("""
            SELECT
                id,
                name,
                sort_order,
                is_active
            FROM categories
            WHERE store_id=:store_id
            ORDER BY
                sort_order,
                id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    products = conn.execute(
        text("""
            SELECT
                id,
                category_id,
                sku,
                name,
                description,
                base_price,
                production_station,
                is_active
            FROM products
            WHERE store_id=:store_id
            ORDER BY
                category_id NULLS LAST,
                id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    variants = conn.execute(
        text("""
            SELECT
                pv.id,
                pv.product_id,
                pv.name,
                pv.sku,
                pv.price_delta,
                pv.is_active
            FROM product_variants pv
            JOIN products p
              ON p.id=pv.product_id
            WHERE p.store_id=:store_id
            ORDER BY
                pv.product_id,
                pv.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    groups = conn.execute(
        text("""
            SELECT
                pog.id,
                pog.product_id,
                pog.name,
                pog.min_select,
                pog.max_select
            FROM product_option_groups pog
            JOIN products p
              ON p.id=pog.product_id
            WHERE p.store_id=:store_id
            ORDER BY
                pog.product_id,
                pog.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    options = conn.execute(
        text("""
            SELECT
                po.id,
                po.option_group_id,
                po.name,
                po.price_delta,
                po.is_active
            FROM product_options po
            JOIN product_option_groups pog
              ON pog.id=po.option_group_id
            JOIN products p
              ON p.id=pog.product_id
            WHERE p.store_id=:store_id
            ORDER BY
                po.option_group_id,
                po.id
        """),
        {
            "store_id":
                branch["store_id"],
        },
    ).mappings().all()

    return {
        "categories":
            [
                dict(x)
                for x in categories
            ],
        "products":
            [
                dict(x)
                for x in products
            ],
        "variants":
            [
                dict(x)
                for x in variants
            ],
        "option_groups":
            [
                dict(x)
                for x in groups
            ],
        "options":
            [
                dict(x)
                for x in options
            ],
    }


def create_category(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    sort_order: int = 0,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên nhóm món không được trống."
        )

    existing = conn.execute(
        text("""
            SELECT id
            FROM categories
            WHERE store_id=:store_id
              AND LOWER(name)=LOWER(:name)
            LIMIT 1
        """),
        {
            "store_id":
                branch["store_id"],
            "name":
                name,
        },
    ).scalar_one_or_none()

    if existing is not None:
        raise ValueError(
            "Nhóm món đã tồn tại."
        )

    category_id = conn.execute(
        text("""
            INSERT INTO categories (
                store_id,
                name,
                sort_order,
                is_active
            )
            VALUES (
                :store_id,
                :name,
                :sort_order,
                true
            )
            RETURNING id
        """),
        {
            "store_id":
                branch["store_id"],
            "name":
                name,
            "sort_order":
                int(sort_order),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_CATEGORY_CREATED",
        entity_type=
            "category",
        entity_id=
            category_id,
        after={
            "name":
                name,
        },
    )

    return {
        "id":
            int(category_id),
        "name":
            name,
    }


def update_category(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    category_id: int,
    name=None,
    sort_order=None,
    is_active=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    row = conn.execute(
        text("""
            SELECT
                id,
                name,
                sort_order,
                is_active
            FROM categories
            WHERE id=:id
              AND store_id=:store_id
            FOR UPDATE
        """),
        {
            "id":
                category_id,
            "store_id":
                branch["store_id"],
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy nhóm món."
        )

    new_name = (
        row["name"]
        if name is None
        else str(name).strip()
    )

    if not new_name:
        raise ValueError(
            "Tên nhóm món không được trống."
        )

    new_sort = (
        row["sort_order"]
        if sort_order is None
        else int(sort_order)
    )

    new_active = (
        row["is_active"]
        if is_active is None
        else bool(is_active)
    )

    conn.execute(
        text("""
            UPDATE categories
            SET
                name=:name,
                sort_order=:sort_order,
                is_active=:is_active
            WHERE id=:id
        """),
        {
            "name":
                new_name,
            "sort_order":
                new_sort,
            "is_active":
                new_active,
            "id":
                category_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_CATEGORY_UPDATED",
        entity_type=
            "category",
        entity_id=
            category_id,
        before=
            dict(row),
        after={
            "name":
                new_name,
            "sort_order":
                new_sort,
            "is_active":
                new_active,
        },
    )

    return {
        "id":
            int(category_id),
        "name":
            new_name,
        "is_active":
            new_active,
    }


def _validate_category(
    conn,
    *,
    store_id: int,
    category_id,
):
    if category_id is None:
        return

    valid = conn.execute(
        text("""
            SELECT id
            FROM categories
            WHERE id=:category_id
              AND store_id=:store_id
        """),
        {
            "category_id":
                category_id,
            "store_id":
                store_id,
        },
    ).scalar_one_or_none()

    if valid is None:
        raise ValueError(
            "Nhóm món không thuộc cửa hàng."
        )


def create_product(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    base_price,
    category_id=None,
    sku=None,
    description=None,
    production_station=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    _validate_category(
        conn,
        store_id=
            branch["store_id"],
        category_id=
            category_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên món không được trống."
        )

    price = D(
        base_price
    )

    if price < 0:
        raise ValueError(
            "Giá bán không được âm."
        )

    sku = (
        str(sku).strip()
        if sku
        else None
    )

    if sku:
        existing = conn.execute(
            text("""
                SELECT id
                FROM products
                WHERE store_id=:store_id
                  AND LOWER(
                        COALESCE(sku,'')
                      )=LOWER(:sku)
                LIMIT 1
            """),
            {
                "store_id":
                    branch["store_id"],
                "sku":
                    sku,
            },
        ).scalar_one_or_none()

        if existing is not None:
            raise ValueError(
                "SKU đã tồn tại."
            )

    station = (
        str(
            production_station
        ).strip().upper()
        if production_station
        else None
    )

    product_id = conn.execute(
        text("""
            INSERT INTO products (
                store_id,
                category_id,
                sku,
                name,
                description,
                base_price,
                production_station,
                is_active
            )
            VALUES (
                :store_id,
                :category_id,
                :sku,
                :name,
                :description,
                :base_price,
                :production_station,
                true
            )
            RETURNING id
        """),
        {
            "store_id":
                branch["store_id"],
            "category_id":
                category_id,
            "sku":
                sku,
            "name":
                name,
            "description":
                description,
            "base_price":
                price,
            "production_station":
                station,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_PRODUCT_CREATED",
        entity_type=
            "product",
        entity_id=
            product_id,
        after={
            "name":
                name,
            "base_price":
                str(price),
            "station":
                station,
        },
    )

    return {
        "id":
            int(product_id),
        "name":
            name,
        "base_price":
            price,
    }


def update_product(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    name=None,
    base_price=None,
    category_id=None,
    production_station=None,
    is_active=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    branch = _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    row = conn.execute(
        text("""
            SELECT
                id,
                category_id,
                name,
                base_price,
                production_station,
                is_active
            FROM products
            WHERE id=:product_id
              AND store_id=:store_id
            FOR UPDATE
        """),
        {
            "product_id":
                product_id,
            "store_id":
                branch["store_id"],
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    new_name = (
        row["name"]
        if name is None
        else str(name).strip()
    )

    if not new_name:
        raise ValueError(
            "Tên món không được trống."
        )

    new_price = (
        D(row["base_price"])
        if base_price is None
        else D(base_price)
    )

    if new_price < 0:
        raise ValueError(
            "Giá bán không được âm."
        )

    new_category = (
        row["category_id"]
        if category_id is None
        else category_id
    )

    _validate_category(
        conn,
        store_id=
            branch["store_id"],
        category_id=
            new_category,
    )

    station = (
        row["production_station"]
        if production_station is None
        else (
            str(
                production_station
            ).strip().upper()
            or None
        )
    )

    active = (
        row["is_active"]
        if is_active is None
        else bool(is_active)
    )

    conn.execute(
        text("""
            UPDATE products
            SET
                category_id=:category_id,
                name=:name,
                base_price=:base_price,
                production_station=
                    :production_station,
                is_active=:is_active
            WHERE id=:product_id
        """),
        {
            "category_id":
                new_category,
            "name":
                new_name,
            "base_price":
                new_price,
            "production_station":
                station,
            "is_active":
                active,
            "product_id":
                product_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_PRODUCT_UPDATED",
        entity_type=
            "product",
        entity_id=
            product_id,
        before=
            dict(row),
        after={
            "name":
                new_name,
            "base_price":
                str(new_price),
            "category_id":
                new_category,
            "production_station":
                station,
            "is_active":
                active,
        },
    )

    return {
        "id":
            int(product_id),
        "name":
            new_name,
        "base_price":
            new_price,
        "is_active":
            active,
    }


def _product_for_branch(
    conn,
    *,
    branch_id: int,
    product_id: int,
):
    row = conn.execute(
        text("""
            SELECT p.id
            FROM products p
            JOIN branches b
              ON b.store_id=p.store_id
            WHERE b.id=:branch_id
              AND p.id=:product_id
        """),
        {
            "branch_id":
                branch_id,
            "product_id":
                product_id,
        },
    ).scalar_one_or_none()

    if row is None:
        raise ValueError(
            "Món không thuộc chi nhánh."
        )


def create_variant(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    name: str,
    price_delta=0,
    sku=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    _product_for_branch(
        conn,
        branch_id=
            branch_id,
        product_id=
            product_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên size/biến thể không được trống."
        )

    variant_id = conn.execute(
        text("""
            INSERT INTO product_variants (
                product_id,
                name,
                sku,
                price_delta,
                is_active
            )
            VALUES (
                :product_id,
                :name,
                :sku,
                :price_delta,
                true
            )
            RETURNING id
        """),
        {
            "product_id":
                product_id,
            "name":
                name,
            "sku":
                (
                    str(sku).strip()
                    if sku
                    else None
                ),
            "price_delta":
                D(price_delta),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_VARIANT_CREATED",
        entity_type=
            "product_variant",
        entity_id=
            variant_id,
        after={
            "product_id":
                product_id,
            "name":
                name,
        },
    )

    return {
        "id":
            int(variant_id),
        "name":
            name,
    }


def create_option_group(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    product_id: int,
    name: str,
    min_select: int = 0,
    max_select: int = 1,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    _product_for_branch(
        conn,
        branch_id=
            branch_id,
        product_id=
            product_id,
    )

    min_select = int(
        min_select
    )

    max_select = int(
        max_select
    )

    if (
        min_select < 0
        or max_select < 1
        or min_select > max_select
    ):
        raise ValueError(
            "Min/Max option không hợp lệ."
        )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên nhóm topping không được trống."
        )

    group_id = conn.execute(
        text("""
            INSERT INTO product_option_groups (
                product_id,
                name,
                min_select,
                max_select
            )
            VALUES (
                :product_id,
                :name,
                :min_select,
                :max_select
            )
            RETURNING id
        """),
        {
            "product_id":
                product_id,
            "name":
                name,
            "min_select":
                min_select,
            "max_select":
                max_select,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_OPTION_GROUP_CREATED",
        entity_type=
            "product_option_group",
        entity_id=
            group_id,
        after={
            "product_id":
                product_id,
            "name":
                name,
        },
    )

    return {
        "id":
            int(group_id),
        "name":
            name,
    }


def create_option(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    option_group_id: int,
    name: str,
    price_delta=0,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.menu.manage",
        branch_id=
            branch_id,
    )

    valid = conn.execute(
        text("""
            SELECT pog.id
            FROM product_option_groups pog
            JOIN products p
              ON p.id=pog.product_id
            JOIN branches b
              ON b.store_id=p.store_id
            WHERE pog.id=:group_id
              AND b.id=:branch_id
        """),
        {
            "group_id":
                option_group_id,
            "branch_id":
                branch_id,
        },
    ).scalar_one_or_none()

    if valid is None:
        raise ValueError(
            "Nhóm topping không hợp lệ."
        )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên topping không được trống."
        )

    option_id = conn.execute(
        text("""
            INSERT INTO product_options (
                option_group_id,
                name,
                price_delta,
                is_active
            )
            VALUES (
                :option_group_id,
                :name,
                :price_delta,
                true
            )
            RETURNING id
        """),
        {
            "option_group_id":
                option_group_id,
            "name":
                name,
            "price_delta":
                D(price_delta),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_OPTION_CREATED",
        entity_type=
            "product_option",
        entity_id=
            option_id,
        after={
            "group_id":
                option_group_id,
            "name":
                name,
        },
    )

    return {
        "id":
            int(option_id),
        "name":
            name,
    }


# ======================================================================
# AREA / TABLE ADMIN
# ======================================================================

def admin_layout(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    areas = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                name,
                sort_order
            FROM areas
            WHERE branch_id=:branch_id
            ORDER BY
                sort_order,
                id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()

    tables = conn.execute(
        text("""
            SELECT
                t.id,
                t.area_id,
                t.name,
                t.code,
                t.qr_token,
                t.capacity,
                t.status,

                a.name
                    AS area_name,

                s.id
                    AS open_session_id

            FROM restaurant_tables t

            LEFT JOIN areas a
              ON a.id=t.area_id

            LEFT JOIN LATERAL (
                SELECT id
                FROM dining_sessions ds
                WHERE ds.table_id=t.id
                  AND ds.status='open'
                ORDER BY ds.opened_at DESC
                LIMIT 1
            ) s
              ON true

            WHERE t.branch_id=:branch_id

            ORDER BY
                a.sort_order NULLS LAST,
                t.id
        """),
        {
            "branch_id":
                branch_id,
        },
    ).mappings().all()

    return {
        "areas":
            [
                dict(x)
                for x in areas
            ],
        "tables":
            [
                dict(x)
                for x in tables
            ],
    }


def create_area(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    sort_order: int = 0,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    name = (
        name or ""
    ).strip()

    if not name:
        raise ValueError(
            "Tên khu vực không được trống."
        )

    area_id = conn.execute(
        text("""
            INSERT INTO areas (
                branch_id,
                name,
                sort_order
            )
            VALUES (
                :branch_id,
                :name,
                :sort_order
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,
            "name":
                name,
            "sort_order":
                int(sort_order),
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_AREA_CREATED",
        entity_type=
            "area",
        entity_id=
            area_id,
        after={
            "name":
                name,
        },
    )

    return {
        "id":
            int(area_id),
        "name":
            name,
    }


def _validate_area(
    conn,
    *,
    branch_id: int,
    area_id,
):
    if area_id is None:
        return

    valid = conn.execute(
        text("""
            SELECT id
            FROM areas
            WHERE id=:area_id
              AND branch_id=:branch_id
        """),
        {
            "area_id":
                area_id,
            "branch_id":
                branch_id,
        },
    ).scalar_one_or_none()

    if valid is None:
        raise ValueError(
            "Khu vực không thuộc chi nhánh."
        )


def create_table(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    name: str,
    code: str,
    area_id=None,
    capacity=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    _branch_store(
        conn,
        branch_id=
            branch_id,
    )

    _validate_area(
        conn,
        branch_id=
            branch_id,
        area_id=
            area_id,
    )

    name = (
        name or ""
    ).strip()

    code = (
        code or ""
    ).strip().upper()

    if not name:
        raise ValueError(
            "Tên bàn không được trống."
        )

    if not code:
        raise ValueError(
            "Mã bàn không được trống."
        )

    if code == "TAKEAWAY":
        raise ValueError(
            "Mã TAKEAWAY được hệ thống giữ riêng."
        )

    existing = conn.execute(
        text("""
            SELECT id
            FROM restaurant_tables
            WHERE branch_id=:branch_id
              AND code=:code
            LIMIT 1
        """),
        {
            "branch_id":
                branch_id,
            "code":
                code,
        },
    ).scalar_one_or_none()

    if existing is not None:
        raise ValueError(
            "Mã bàn đã tồn tại."
        )

    cap = (
        None
        if capacity in (
            None,
            "",
        )
        else int(capacity)
    )

    if (
        cap is not None
        and cap <= 0
    ):
        raise ValueError(
            "Sức chứa phải > 0."
        )

    qr_token = (
        "THIP-"
        + secrets.token_urlsafe(
            24
        )
    )

    table_id = conn.execute(
        text("""
            INSERT INTO restaurant_tables (
                branch_id,
                area_id,
                name,
                code,
                qr_token,
                capacity,
                status
            )
            VALUES (
                :branch_id,
                :area_id,
                :name,
                :code,
                :qr_token,
                :capacity,
                'available'
            )
            RETURNING id
        """),
        {
            "branch_id":
                branch_id,
            "area_id":
                area_id,
            "name":
                name,
            "code":
                code,
            "qr_token":
                qr_token,
            "capacity":
                cap,
        },
    ).scalar_one()

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_TABLE_CREATED",
        entity_type=
            "restaurant_table",
        entity_id=
            table_id,
        after={
            "name":
                name,
            "code":
                code,
            "area_id":
                area_id,
        },
    )

    return {
        "id":
            int(table_id),
        "name":
            name,
        "code":
            code,
        "qr_token":
            qr_token,
    }


def update_table(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    table_id: int,
    name=None,
    area_id=None,
    capacity=None,
    status=None,
):
    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.table.manage",
        branch_id=
            branch_id,
    )

    row = conn.execute(
        text("""
            SELECT
                id,
                area_id,
                name,
                code,
                capacity,
                status
            FROM restaurant_tables
            WHERE id=:table_id
              AND branch_id=:branch_id
            FOR UPDATE
        """),
        {
            "table_id":
                table_id,
            "branch_id":
                branch_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy bàn."
        )

    if row["code"] == "TAKEAWAY":
        raise ValueError(
            "Không chỉnh sửa bàn hệ thống TAKEAWAY."
        )

    new_name = (
        row["name"]
        if name is None
        else str(name).strip()
    )

    if not new_name:
        raise ValueError(
            "Tên bàn không được trống."
        )

    new_area = (
        row["area_id"]
        if area_id is None
        else area_id
    )

    _validate_area(
        conn,
        branch_id=
            branch_id,
        area_id=
            new_area,
    )

    new_capacity = (
        row["capacity"]
        if capacity is None
        else (
            None
            if capacity == ""
            else int(capacity)
        )
    )

    if (
        new_capacity is not None
        and new_capacity <= 0
    ):
        raise ValueError(
            "Sức chứa phải > 0."
        )

    new_status = (
        row["status"]
        if status is None
        else str(status).strip().lower()
    )

    if new_status not in {
        "available",
        "disabled",
        "occupied",
    }:
        raise ValueError(
            "Trạng thái bàn không hợp lệ."
        )

    if new_status == "occupied":
        raise ValueError(
            "Không được đặt occupied thủ công."
        )

    open_session = conn.execute(
        text("""
            SELECT id
            FROM dining_sessions
            WHERE table_id=:table_id
              AND status='open'
            LIMIT 1
        """),
        {
            "table_id":
                table_id,
        },
    ).scalar_one_or_none()

    if (
        open_session is not None
        and new_status == "disabled"
    ):
        raise ValueError(
            "Bàn đang có phiên mở, "
            "không thể tạm khóa."
        )

    conn.execute(
        text("""
            UPDATE restaurant_tables
            SET
                area_id=:area_id,
                name=:name,
                capacity=:capacity,
                status=:status
            WHERE id=:table_id
        """),
        {
            "area_id":
                new_area,
            "name":
                new_name,
            "capacity":
                new_capacity,
            "status":
                new_status,
            "table_id":
                table_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            branch_id,
        action=
            "POS_TABLE_UPDATED",
        entity_type=
            "restaurant_table",
        entity_id=
            table_id,
        before=
            dict(row),
        after={
            "name":
                new_name,
            "area_id":
                new_area,
            "capacity":
                new_capacity,
            "status":
                new_status,
        },
    )

    return {
        "id":
            int(table_id),
        "name":
            new_name,
        "status":
            new_status,
    }


# ======================================================================
# DRAFT CART
# ======================================================================

def update_draft_item_quantity(
    conn,
    *,
    actor_user_id: int,
    order_item_id: int,
    quantity,
):
    qty = D(
        quantity
    )

    if qty <= 0:
        raise ValueError(
            "Số lượng phải > 0."
        )

    row = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.order_id,
                oi.quantity,
                oi.unit_price,
                oi.status,

                o.branch_id,
                o.status
                    AS order_status,
                o.source

            FROM order_items oi

            JOIN orders o
              ON o.id=oi.order_id

            WHERE oi.id=:item_id

            FOR UPDATE OF oi, o
        """),
        {
            "item_id":
                order_item_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    if row["source"] != POS_SOURCE:
        raise ValueError(
            "Không sửa món lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            row["branch_id"],
    )

    if (
        row["order_status"] != "draft"
        or row["status"] != "draft"
    ):
        raise ValueError(
            "Chỉ chỉnh số lượng trước khi xác nhận."
        )

    line_total = (
        D(row["unit_price"])
        * qty
    )

    conn.execute(
        text("""
            UPDATE order_items
            SET
                quantity=:quantity,
                line_total=:line_total
            WHERE id=:item_id
        """),
        {
            "quantity":
                qty,
            "line_total":
                line_total,
            "item_id":
                order_item_id,
        },
    )

    totals = _recalculate_order(
        conn,
        order_id=
            row["order_id"],
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_DRAFT_ITEM_QUANTITY_UPDATED",
        entity_type=
            "order_item",
        entity_id=
            order_item_id,
        before={
            "quantity":
                str(
                    row["quantity"]
                ),
        },
        after={
            "quantity":
                str(qty),
            "line_total":
                str(line_total),
        },
    )

    return {
        "order_item_id":
            int(order_item_id),
        "quantity":
            qty,
        "line_total":
            line_total,
        **totals,
    }


def remove_draft_item(
    conn,
    *,
    actor_user_id: int,
    order_item_id: int,
):
    row = conn.execute(
        text("""
            SELECT
                oi.id,
                oi.order_id,
                oi.status,
                oi.product_name_snapshot,

                o.branch_id,
                o.status
                    AS order_status,
                o.source

            FROM order_items oi

            JOIN orders o
              ON o.id=oi.order_id

            WHERE oi.id=:item_id

            FOR UPDATE OF oi, o
        """),
        {
            "item_id":
                order_item_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy món."
        )

    if row["source"] != POS_SOURCE:
        raise ValueError(
            "Không xóa món lịch sử."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.order",
        branch_id=
            row["branch_id"],
    )

    if (
        row["order_status"] != "draft"
        or row["status"] != "draft"
    ):
        raise ValueError(
            "Chỉ xóa món trước khi xác nhận."
        )

    event_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM order_item_events
            WHERE order_item_id=:item_id
        """),
        {
            "item_id":
                order_item_id,
        },
    ).scalar_one()

    if event_count:
        raise ValueError(
            "Món đã có lịch sử trạng thái, "
            "không được xóa."
        )

    conn.execute(
        text("""
            DELETE FROM order_item_options
            WHERE order_item_id=:item_id
        """),
        {
            "item_id":
                order_item_id,
        },
    )

    conn.execute(
        text("""
            DELETE FROM order_items
            WHERE id=:item_id
        """),
        {
            "item_id":
                order_item_id,
        },
    )

    totals = _recalculate_order(
        conn,
        order_id=
            row["order_id"],
    )

    _audit(
        conn,
        actor=actor,
        branch_id=
            row["branch_id"],
        action=
            "POS_DRAFT_ITEM_REMOVED",
        entity_type=
            "order_item",
        entity_id=
            order_item_id,
        before={
            "product_name":
                row[
                    "product_name_snapshot"
                ],
        },
    )

    return {
        "order_item_id":
            int(order_item_id),
        "removed":
            True,
        **totals,
    }


# ======================================================================
# KITCHEN / BAR
# ======================================================================

def kitchen_board(
    conn,
    *,
    actor_user_id: int,
    branch_id: int,
    station=None,
):
    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.view",
        branch_id=
            branch_id,
    )

    station = (
        str(station).strip().upper()
        if station
        else None
    )

    rows = conn.execute(
        text("""
            SELECT
                oi.id
                    AS order_item_id,

                o.id
                    AS order_id,

                o.order_no,

                ds.id
                    AS session_id,

                t.id
                    AS table_id,

                t.code
                    AS table_code,

                t.name
                    AS table_name,

                oi.product_name_snapshot
                    AS product_name,

                oi.variant_name_snapshot
                    AS variant_name,

                oi.quantity,
                oi.status,
                oi.note,

                p.production_station,

                oi.created_at,

                ROUND(
                    EXTRACT(
                        EPOCH FROM (
                            now()
                            - oi.created_at
                        )
                    ) / 60
                )::integer
                    AS age_minutes

            FROM order_items oi

            JOIN orders o
              ON o.id=oi.order_id

            JOIN dining_sessions ds
              ON ds.id=
                 o.dining_session_id

            JOIN restaurant_tables t
              ON t.id=
                 ds.table_id

            JOIN products p
              ON p.id=
                 oi.product_id

            WHERE o.branch_id=
                    :branch_id

              AND o.source=
                    'POS_V1'

              AND o.status=
                    'confirmed'

              AND oi.status IN (
                    'confirmed',
                    'preparing',
                    'ready'
              )

              AND (
                    CAST(
                        :station
                        AS VARCHAR
                    )
                    IS NULL

                    OR UPPER(
                        COALESCE(
                            p.production_station,
                            ''
                        )
                    )
                    =
                    CAST(
                        :station
                        AS VARCHAR
                    )
              )

            ORDER BY
                CASE oi.status
                    WHEN 'confirmed'
                    THEN 1

                    WHEN 'preparing'
                    THEN 2

                    WHEN 'ready'
                    THEN 3

                    ELSE 9
                END,

                oi.created_at,
                oi.id
        """),
        {
            "branch_id":
                branch_id,
            "station":
                station,
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


# ======================================================================
# SAFETY WRAPPERS
# ======================================================================

def pay_session_safe(
    conn,
    *,
    actor_user_id: int,
    session_id: int,
    method: str,
    amount,
    request_id: str,
    reference=None,
):
    session = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                status,
                source
            FROM dining_sessions
            WHERE id=:session_id
            FOR UPDATE
        """),
        {
            "session_id":
                session_id,
        },
    ).mappings().first()

    if not session:
        raise ValueError(
            "Không tìm thấy session."
        )

    if session["source"] != POS_SOURCE:
        raise ValueError(
            "Không thanh toán session lịch sử."
        )

    _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.pay",
        branch_id=
            session["branch_id"],
    )

    draft_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM orders
            WHERE dining_session_id=
                    :session_id
              AND source='POS_V1'
              AND status='draft'
        """),
        {
            "session_id":
                session_id,
        },
    ).scalar_one()

    if draft_count:
        raise ValueError(
            "Còn đơn chưa xác nhận. "
            "Phải xác nhận/gửi chế biến trước khi thanh toán."
        )

    active_count = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM orders
            WHERE dining_session_id=
                    :session_id
              AND source='POS_V1'
              AND status='confirmed'
        """),
        {
            "session_id":
                session_id,
        },
    ).scalar_one()

    if not active_count:
        raise ValueError(
            "Session không có đơn hợp lệ để thanh toán."
        )

    return pay_session(
        conn,
        actor_user_id=
            actor_user_id,
        session_id=
            session_id,
        method=
            method,
        amount=
            amount,
        request_id=
            request_id,
        reference=
            reference,
    )


def cancel_order_and_close(
    conn,
    *,
    actor_user_id: int,
    order_id: int,
    note=None,
):
    row = conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                dining_session_id,
                status,
                source
            FROM orders
            WHERE id=:order_id
        """),
        {
            "order_id":
                order_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy order."
        )

    actor = _actor(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "pos.cancel",
        branch_id=
            row["branch_id"],
    )

    result = cancel_order(
        conn,
        actor_user_id=
            actor_user_id,
        order_id=
            order_id,
        note=
            note,
    )

    remaining = conn.execute(
        text("""
            SELECT COUNT(*)
            FROM orders
            WHERE dining_session_id=
                    :session_id
              AND status NOT IN (
                    'cancelled',
                    'void'
              )
        """),
        {
            "session_id":
                row[
                    "dining_session_id"
                ],
        },
    ).scalar_one()

    session_closed = False

    if remaining == 0:
        session = conn.execute(
            text("""
                SELECT
                    ds.id,
                    ds.table_id,
                    ds.status,
                    t.code
                        AS table_code

                FROM dining_sessions ds

                JOIN restaurant_tables t
                  ON t.id=
                     ds.table_id

                WHERE ds.id=
                    :session_id

                FOR UPDATE OF ds, t
            """),
            {
                "session_id":
                    row[
                        "dining_session_id"
                    ],
            },
        ).mappings().first()

        if (
            session
            and session["status"] == "open"
        ):
            conn.execute(
                text("""
                    UPDATE dining_sessions
                    SET
                        status='closed',
                        closed_at=now(),
                        closed_by=:user_id
                    WHERE id=:session_id
                """),
                {
                    "user_id":
                        actor["id"],
                    "session_id":
                        session["id"],
                },
            )

            if (
                session["table_code"]
                != "TAKEAWAY"
            ):
                conn.execute(
                    text("""
                        UPDATE restaurant_tables
                        SET status='available'
                        WHERE id=:table_id
                    """),
                    {
                        "table_id":
                            session[
                                "table_id"
                            ],
                    },
                )

            session_closed = True

            _audit(
                conn,
                actor=actor,
                branch_id=
                    row["branch_id"],
                action=
                    "POS_SESSION_CLOSED_AFTER_CANCEL",
                entity_type=
                    "dining_session",
                entity_id=
                    session["id"],
                after={
                    "reason":
                        "NO_ACTIVE_ORDERS",
                },
            )

    return {
        **result,
        "session_closed":
            session_closed,
    }
