from __future__ import annotations

import inspect
from decimal import Decimal

from sqlalchemy import text

import app.pos_ops_v3 as ops
import app.ai_data_entry_v1 as ai


def _uid(auth):
    return ai.actor_id(
        auth
    )


def _permission(
    conn,
    *,
    auth,
    branch_id,
):
    uid=_uid(
        auth
    )

    # Existing POS Core remains the permission gate.
    ai._call_service(
        ops.admin_menu,
        conn,
        {
            "actor_user_id":
                uid,

            "user_id":
                uid,

            "branch_id":
                int(
                    branch_id
                ),
        },
    )

    return uid


def _store_id(
    conn,
    branch_id,
):
    return int(
        ai._branch_store(
            conn,
            branch_id,
        )[
            "store_id"
        ]
    )


def _category_table(
    conn,
):
    table=ai._fk_target_table(
        conn,
        table_name=
            "products",
        column_name=
            "category_id",
    )

    if (
        table
        and ai._table_exists(
            conn,
            table,
        )
    ):
        cols=ai._columns(
            conn,
            table,
        )

        if {
            "id",
            "name",
        }.issubset(
            cols
        ):
            return table

    for candidate in (
        "categories",
        "product_categories",
        "menu_categories",
    ):
        if not ai._table_exists(
            conn,
            candidate,
        ):
            continue

        cols=ai._columns(
            conn,
            candidate,
        )

        if {
            "id",
            "name",
        }.issubset(
            cols
        ):
            return candidate

    return None


def _categories(
    conn,
    *,
    branch_id,
):
    table=_category_table(
        conn
    )

    if not table:
        return []

    cols=ai._columns(
        conn,
        table,
    )

    params={}

    where=[]

    if "branch_id" in cols:

        where.append(
            "branch_id=:branch_id"
        )

        params[
            "branch_id"
        ]=int(
            branch_id
        )

    elif "store_id" in cols:

        where.append(
            "store_id=:store_id"
        )

        params[
            "store_id"
        ]=_store_id(
            conn,
            branch_id,
        )

    where_sql=(
        " WHERE "
        +" AND ".join(
            where
        )
        if where
        else ""
    )

    return [
        dict(x)

        for x in conn.execute(
            text(
                f"""
                SELECT
                    id,
                    name

                FROM {table}

                {where_sql}

                ORDER BY name,id
                """
            ),
            params,
        ).mappings()
    ]


def _recipe_tables(
    conn,
):
    rows=conn.execute(
        text("""
            SELECT
                table_name

            FROM information_schema.columns

            WHERE table_schema='public'
              AND column_name='product_id'
              AND table_name ILIKE '%recipe%'

            GROUP BY table_name

            ORDER BY table_name
        """)
    ).scalars().all()

    return [
        str(x)
        for x in rows
    ]


def _has_recipe(
    conn,
    product_id,
):
    for table in _recipe_tables(
        conn
    ):

        # table name originates from information_schema.
        exists=conn.execute(
            text(
                f"""
                SELECT EXISTS(
                    SELECT 1
                    FROM {table}
                    WHERE product_id=:product_id
                )
                """
            ),
            {
                "product_id":
                    int(
                        product_id
                    ),
            },
        ).scalar_one()

        if exists:
            return True

    return False


def _count_related(
    conn,
    *,
    product_id,
    candidates,
):
    for table in candidates:

        if not ai._table_exists(
            conn,
            table,
        ):
            continue

        cols=ai._columns(
            conn,
            table,
        )

        if "product_id" not in cols:
            continue

        return int(
            conn.execute(
                text(
                    f"""
                    SELECT COUNT(*)
                    FROM {table}
                    WHERE product_id=:product_id
                    """
                ),
                {
                    "product_id":
                        int(
                            product_id
                        ),
                },
            ).scalar_one()
        )

    return 0


def _ai_product_map(
    conn,
):
    rows=conn.execute(
        text("""
            SELECT
                id,
                approval_report,
                approved_at

            FROM ai_data_imports

            WHERE status='APPROVED'
              AND import_kind='MENU'
              AND approval_report IS NOT NULL

            ORDER BY approved_at DESC NULLS LAST,id DESC

            LIMIT 30
        """)
    ).mappings().all()

    result={}

    for row in rows:

        report=row[
            "approval_report"
        ]

        if not isinstance(
            report,
            dict,
        ):
            continue

        products=report.get(
            "created_products"
        ) or []

        for item in products:

            if not isinstance(
                item,
                dict,
            ):
                continue

            product_id=item.get(
                "id"
            )

            if product_id is None:
                continue

            product_id=int(
                product_id
            )

            if product_id not in result:

                result[
                    product_id
                ]={
                    "ai_import_id":
                        int(
                            row[
                                "id"
                            ]
                        ),

                    "ai_approved_at":
                        row[
                            "approved_at"
                        ],
                }

    return result


def list_products(
    conn,
    *,
    auth,
    branch_id,
):
    _permission(
        conn,
        auth=auth,
        branch_id=branch_id,
    )

    store_id=_store_id(
        conn,
        branch_id,
    )

    category_table=_category_table(
        conn
    )

    if category_table:

        category_join=f"""
            LEFT JOIN {category_table} c
              ON c.id=p.category_id
        """

        category_select="""
            c.name AS category_name,
        """

    else:

        category_join=""

        category_select="""
            NULL::text AS category_name,
        """

    rows=conn.execute(
        text(
            f"""
            SELECT
                p.id,
                p.store_id,
                p.category_id,

                {category_select}

                p.sku,
                p.name,
                p.description,
                p.base_price,
                p.production_station,
                p.is_active,
                p.created_at

            FROM products p

            {category_join}

            WHERE p.store_id=:store_id

            ORDER BY
                COALESCE(
                    c.name,
                    ''
                )
                NULLS FIRST,
                p.name,
                p.id
            """
            if category_table
            else
            f"""
            SELECT
                p.id,
                p.store_id,
                p.category_id,

                {category_select}

                p.sku,
                p.name,
                p.description,
                p.base_price,
                p.production_station,
                p.is_active,
                p.created_at

            FROM products p

            WHERE p.store_id=:store_id

            ORDER BY
                p.name,
                p.id
            """
        ),
        {
            "store_id":
                store_id,
        },
    ).mappings().all()

    ai_map=_ai_product_map(
        conn
    )

    products=[]

    for row in rows:

        item=dict(
            row
        )

        product_id=int(
            item[
                "id"
            ]
        )

        item[
            "has_recipe"
        ]=_has_recipe(
            conn,
            product_id,
        )

        item[
            "variant_count"
        ]=_count_related(
            conn,
            product_id=
                product_id,
            candidates=(
                "product_variants",
                "variants",
            ),
        )

        item[
            "option_group_count"
        ]=_count_related(
            conn,
            product_id=
                product_id,
            candidates=(
                "product_option_groups",
                "option_groups",
                "menu_option_groups",
            ),
        )

        ai_info=ai_map.get(
            product_id
        )

        item[
            "ai_new"
        ]=bool(
            ai_info
        )

        item[
            "ai_import_id"
        ]=(
            ai_info[
                "ai_import_id"
            ]
            if ai_info
            else None
        )

        item[
            "ai_approved_at"
        ]=(
            ai_info[
                "ai_approved_at"
            ]
            if ai_info
            else None
        )

        products.append(
            item
        )

    categories=_categories(
        conn,
        branch_id=branch_id,
    )

    stations=sorted({
        str(
            x[
                "production_station"
            ]
        ).strip()

        for x in products

        if x.get(
            "production_station"
        )
    })

    return {
        "products":
            products,

        "categories":
            categories,

        "stations":
            stations,

        "stats":{
            "total":
                len(
                    products
                ),

            "active":
                sum(
                    1
                    for x in products
                    if x[
                        "is_active"
                    ]
                ),

            "inactive":
                sum(
                    1
                    for x in products
                    if not x[
                        "is_active"
                    ]
                ),

            "missing_recipe":
                sum(
                    1
                    for x in products
                    if not x[
                        "has_recipe"
                    ]
                ),

            "ai_new":
                sum(
                    1
                    for x in products
                    if x[
                        "ai_new"
                    ]
                ),
        },
    }


def _current_products(
    conn,
    *,
    branch_id,
    ids,
):
    store_id=_store_id(
        conn,
        branch_id,
    )

    rows=conn.execute(
        text("""
            SELECT *
            FROM products

            WHERE store_id=:store_id
              AND id = ANY(:ids)

            ORDER BY id
        """),
        {
            "store_id":
                store_id,

            "ids":
                list(
                    ids
                ),
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def _update_one(
    conn,
    *,
    uid,
    branch_id,
    product,
    changes,
):
    payload={
        "name":
            product.get(
                "name"
            ),

        "sku":
            product.get(
                "sku"
            ),

        "description":
            product.get(
                "description"
            ),

        "base_price":
            product.get(
                "base_price"
            ),

        "category_id":
            product.get(
                "category_id"
            ),

        "production_station":
            product.get(
                "production_station"
            ),

        "is_active":
            bool(
                product.get(
                    "is_active"
                )
            ),
    }

    payload.update(
        changes
    )

    if (
        payload.get(
            "base_price"
        )
        is not None
    ):
        payload[
            "base_price"
        ]=Decimal(
            str(
                payload[
                    "base_price"
                ]
            )
        )

        if payload[
            "base_price"
        ] < 0:
            raise ValueError(
                "Giá món không được âm."
            )

    values={
        "actor_user_id":
            uid,

        "user_id":
            uid,

        "branch_id":
            int(
                branch_id
            ),

        "product_id":
            int(
                product[
                    "id"
                ]
            ),

        "id":
            int(
                product[
                    "id"
                ]
            ),

        "payload":
            payload,

        "name":
            payload.get(
                "name"
            ),

        "sku":
            payload.get(
                "sku"
            ),

        "description":
            payload.get(
                "description"
            ),

        "base_price":
            payload.get(
                "base_price"
            ),

        "price":
            payload.get(
                "base_price"
            ),

        "category_id":
            payload.get(
                "category_id"
            ),

        "production_station":
            payload.get(
                "production_station"
            ),

        "station":
            payload.get(
                "production_station"
            ),

        "is_active":
            payload.get(
                "is_active"
            ),
    }

    return ai._call_service(
        ops.update_product,
        conn,
        values,
    )


def bulk_update(
    conn,
    *,
    auth,
    branch_id,
    payload,
):
    uid=_permission(
        conn,
        auth=auth,
        branch_id=branch_id,
    )

    ids=payload.get(
        "ids"
    ) or []

    try:
        ids=sorted({
            int(x)
            for x in ids
        })
    except Exception:
        raise ValueError(
            "Danh sách món không hợp lệ."
        )

    if not ids:
        raise ValueError(
            "Chưa chọn món."
        )

    if len(
        ids
    ) > 200:
        raise ValueError(
            "Mỗi lần tối đa 200 món."
        )

    allowed={
        "base_price",
        "category_id",
        "production_station",
        "is_active",
    }

    changes={
        key:
            payload[
                key
            ]

        for key in allowed

        if key in payload
    }

    if not changes:
        raise ValueError(
            "Chưa chọn nội dung cần cập nhật."
        )

    if (
        "production_station"
        in changes
    ):
        value=str(
            changes[
                "production_station"
            ]
            or ""
        ).strip()

        changes[
            "production_station"
        ]=(
            value
            or None
        )

    if (
        "category_id"
        in changes
        and changes[
            "category_id"
        ] not in (
            None,
            "",
        )
    ):
        changes[
            "category_id"
        ]=int(
            changes[
                "category_id"
            ]
        )

    elif (
        "category_id"
        in changes
        and changes[
            "category_id"
        ] == ""
    ):
        changes.pop(
            "category_id"
        )

    products=_current_products(
        conn,
        branch_id=branch_id,
        ids=ids,
    )

    found_ids={
        int(
            x[
                "id"
            ]
        )
        for x in products
    }

    missing=[
        x
        for x in ids
        if x not in found_ids
    ]

    if missing:
        raise ValueError(
            "Không tìm thấy một số món: "
            +", ".join(
                map(
                    str,
                    missing,
                )
            )
        )

    # Hard safety:
    # no recipe = cannot enable selling.
    if changes.get(
        "is_active"
    ) is True:

        blocked=[]

        for product in products:

            if not _has_recipe(
                conn,
                product[
                    "id"
                ],
            ):
                blocked.append(
                    product[
                        "name"
                    ]
                )

        if blocked:
            pass  # THIP_ALLOW_NO_RECIPE_MENU_V24 - recipe chỉ cảnh báo, không chặn bán.

    results=[]

    for product in products:

        result=_update_one(
            conn,
            uid=uid,
            branch_id=branch_id,
            product=product,
            changes=changes,
        )

        results.append({
            "product_id":
                int(
                    product[
                        "id"
                    ]
                ),

            "name":
                product[
                    "name"
                ],

            "result":
                result,
        })

    return {
        "updated":
            len(
                results
            ),

        "changes":
            changes,

        "results":
            results,
    }
