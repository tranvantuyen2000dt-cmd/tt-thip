from __future__ import annotations

import json
import re
import uuid

from decimal import Decimal

from sqlalchemy import text

import app.ai_data_entry_v1 as ai
import app.warehouse_backoffice as wh
import app.pos_ops_v3 as ops


def D(v):
    return Decimal(
        str(v)
    )


def _uid(auth):
    return ai.actor_id(
        auth
    )


def _norm(v):
    return str(
        v or ""
    ).strip().casefold()


def _units(conn):

    return [
        dict(x)

        for x in conn.execute(
            text("""
                SELECT
                    id,
                    code,
                    name,
                    unit_type

                FROM units

                ORDER BY id
            """)
        ).mappings()
    ]


def _find_unit(
    units,
    label,
):

    key=_norm(
        label
    )

    if not key:
        return None

    for row in units:

        if key in {
            _norm(
                row.get(
                    "code"
                )
            ),
            _norm(
                row.get(
                    "name"
                )
            ),
        }:

            return row

    return None


def _packaging_exists(
    conn,
    *,
    ingredient_id,
    unit_id,
):

    return bool(
        conn.execute(
            text("""
                SELECT EXISTS(
                    SELECT 1

                    FROM ingredient_packagings

                    WHERE ingredient_id=
                          :ingredient_id

                      AND package_unit_id=
                          :unit_id

                      AND is_active=true
                )
            """),
            {
                "ingredient_id":
                    int(
                        ingredient_id
                    ),

                "unit_id":
                    int(
                        unit_id
                    ),
            },
        ).scalar_one()
    )


def _import(
    conn,
    *,
    branch_id,
    import_id,
):

    row=conn.execute(
        text("""
            SELECT *
            FROM ai_data_imports

            WHERE id=:id
              AND branch_id=:branch_id
        """),
        {
            "id":
                int(
                    import_id
                ),

            "branch_id":
                int(
                    branch_id
                ),
        },
    ).mappings().first()

    if not row:

        raise ValueError(
            "Không tìm thấy AI import."
        )

    data=row[
        "normalized_data"
    ]

    if not isinstance(
        data,
        dict,
    ):

        raise ValueError(
            "Import chưa có dữ liệu AI chuẩn hóa."
        )

    if str(
        data.get(
            "kind"
        )
        or ""
    ).upper() != "RECIPE":

        raise ValueError(
            "Import này không phải công thức."
        )

    return (
        dict(
            row
        ),
        data,
    )


def plan(
    conn,
    *,
    auth,
    branch_id,
    import_id,
):

    ai.permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.view",
    )

    row,data=_import(
        conn,
        branch_id=branch_id,
        import_id=import_id,
    )

    units=_units(
        conn
    )

    missing_ingredients={}

    missing_variants={}

    unknown_units={}

    blockers=[]

    recipe_rows=[]


    for recipe_index,recipe in enumerate(
        data.get(
            "recipes"
        ) or [],
        start=1,
    ):

        product_name=str(
            recipe.get(
                "product_name"
            )
            or ""
        ).strip()

        variant_name=str(
            recipe.get(
                "variant_name"
            )
            or ""
        ).strip()

        recipe_blockers=[]


        product=None

        if product_name:

            product=ai._resolve_product(
                conn,
                branch_id=branch_id,
                name=product_name,
            )


        if not product:

            msg=(
                "Không tìm thấy món: "
                +(
                    product_name
                    or "(không tên)"
                )
            )

            recipe_blockers.append(
                msg
            )

            blockers.append({
                "recipe_index":
                    recipe_index,

                "product_name":
                    product_name
                    or None,

                "reason":
                    msg,
            })


        variant=None

        if (
            product
            and variant_name
        ):

            variant=ai._resolve_variant(
                conn,
                product_id=
                    product[
                        "id"
                    ],
                name=
                    variant_name,
            )


            if not variant:

                key=(
                    int(
                        product[
                            "id"
                        ]
                    ),
                    _norm(
                        variant_name
                    ),
                )

                missing_variants[
                    key
                ]={
                    "product_id":
                        int(
                            product[
                                "id"
                            ]
                        ),

                    "product_name":
                        product_name,

                    "variant_name":
                        variant_name,

                    "price_delta":
                        None,
                }


                msg=(
                    product_name
                    +": chưa có size/biến thể '"
                    +variant_name
                    +"'"
                )

                recipe_blockers.append(
                    msg
                )

                blockers.append({
                    "recipe_index":
                        recipe_index,

                    "product_name":
                        product_name,

                    "reason":
                        msg,
                })


        for item_index,item in enumerate(
            recipe.get(
                "items"
            ) or [],
            start=1,
        ):

            ingredient_name=str(
                item.get(
                    "ingredient_name"
                )
                or ""
            ).strip()


            unit_label=str(
                item.get(
                    "unit"
                )
                or ""
            ).strip()


            quantity=item.get(
                "quantity"
            )


            if not ingredient_name:

                msg=(
                    f"Dòng {item_index}: "
                    "thiếu tên nguyên liệu"
                )

                recipe_blockers.append(
                    msg
                )

                blockers.append({
                    "recipe_index":
                        recipe_index,

                    "product_name":
                        product_name,

                    "reason":
                        msg,
                })

                continue


            if quantity is None:

                msg=(
                    ingredient_name
                    +": thiếu định lượng"
                )

                recipe_blockers.append(
                    msg
                )

                blockers.append({
                    "recipe_index":
                        recipe_index,

                    "product_name":
                        product_name,

                    "reason":
                        msg,
                })

            else:

                try:

                    q=D(
                        quantity
                    )

                    if q <= 0:

                        raise ValueError()

                except Exception:

                    msg=(
                        ingredient_name
                        +": định lượng không hợp lệ"
                    )

                    recipe_blockers.append(
                        msg
                    )

                    blockers.append({
                        "recipe_index":
                            recipe_index,

                        "product_name":
                            product_name,

                        "reason":
                            msg,
                    })


            unit=None

            if not unit_label:

                msg=(
                    ingredient_name
                    +": thiếu đơn vị"
                )

                recipe_blockers.append(
                    msg
                )

                blockers.append({
                    "recipe_index":
                        recipe_index,

                    "product_name":
                        product_name,

                    "reason":
                        msg,
                })

            else:

                unit=_find_unit(
                    units,
                    unit_label,
                )


                if not unit:

                    unknown_units[
                        _norm(
                            unit_label
                        )
                    ]={
                        "label":
                            unit_label,

                        "occurrences":
                            0,
                    }

                    unknown_units[
                        _norm(
                            unit_label
                        )
                    ][
                        "occurrences"
                    ]+=1


                    msg=(
                        "Chưa có đơn vị THIP: "
                        +unit_label
                    )

                    recipe_blockers.append(
                        msg
                    )

                    blockers.append({
                        "recipe_index":
                            recipe_index,

                        "product_name":
                            product_name,

                        "reason":
                            msg,
                    })


            ingredient=ai._resolve_ingredient(
                conn,
                branch_id=branch_id,
                name=ingredient_name,
            )


            if not ingredient:

                key=_norm(
                    ingredient_name
                )

                current=missing_ingredients.setdefault(
                    key,
                    {
                        "name":
                            ingredient_name,

                        "observed_units":[],

                        "suggested_unit_id":
                            None,
                    },
                )


                if (
                    unit_label
                    and unit_label
                    not in current[
                        "observed_units"
                    ]
                ):

                    current[
                        "observed_units"
                    ].append(
                        unit_label
                    )


                msg=(
                    "Chưa có nguyên liệu trong THIP: "
                    +ingredient_name
                )

                recipe_blockers.append(
                    msg
                )

                blockers.append({
                    "recipe_index":
                        recipe_index,

                    "product_name":
                        product_name,

                    "reason":
                        msg,
                })


            elif unit:

                base_unit_id=int(
                    ingredient[
                        "base_unit_id"
                    ]
                )


                if int(
                    unit[
                        "id"
                    ]
                ) != base_unit_id:

                    if not _packaging_exists(
                        conn,
                        ingredient_id=
                            ingredient[
                                "id"
                            ],
                        unit_id=
                            unit[
                                "id"
                            ],
                    ):

                        msg=(
                            ingredient_name
                            +": chưa có quy đổi đơn vị "
                            +unit_label
                        )

                        recipe_blockers.append(
                            msg
                        )

                        blockers.append({
                            "recipe_index":
                                recipe_index,

                            "product_name":
                                product_name,

                            "reason":
                                msg,
                        })


        recipe_rows.append({
            "index":
                recipe_index,

            "product_name":
                product_name
                or None,

            "product_id":
                (
                    int(
                        product[
                            "id"
                        ]
                    )
                    if product
                    else None
                ),

            "variant_name":
                variant_name
                or None,

            "variant_id":
                (
                    int(
                        variant[
                            "id"
                        ]
                    )
                    if variant
                    else None
                ),

            "ready":
                not recipe_blockers,

            "blockers":
                recipe_blockers,
        })


    # Suggested base unit only when all observed,
    # non-empty units resolve to exactly one unit.
    for item in missing_ingredients.values():

        resolved=[]

        unresolved=False


        for label in item[
            "observed_units"
        ]:

            unit=_find_unit(
                units,
                label,
            )

            if unit:

                resolved.append(
                    int(
                        unit[
                            "id"
                        ]
                    )
                )

            else:

                unresolved=True


        unique=set(
            resolved
        )


        if (
            len(
                unique
            ) == 1
            and not unresolved
        ):

            item[
                "suggested_unit_id"
            ]=next(
                iter(
                    unique
                )
            )


    return {
        "import_id":
            int(
                row[
                    "id"
                ]
            ),

        "status":
            row[
                "status"
            ],

        "units":
            units,

        "missing_ingredients":
            list(
                missing_ingredients.values()
            ),

        "missing_variants":
            list(
                missing_variants.values()
            ),

        "unknown_units":
            list(
                unknown_units.values()
            ),

        "recipes":
            recipe_rows,

        "blocking_count":
            len(
                blockers
            ),

        "ready":
            len(
                blockers
            ) == 0,

        "blockers":
            blockers,
    }


def create_unit(
    conn,
    *,
    auth,
    branch_id,
    payload,
):

    ai.permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    uid=_uid(
        auth
    )


    # Exact permission used by Warehouse ingredient master.
    ctx=wh.require_permission(
        conn,
        user_id=uid,
        branch_id=int(
            branch_id
        ),
        permission=
            "inventory.master.manage",
    )


    code=str(
        payload.get(
            "code"
        )
        or ""
    ).strip().upper()


    name=str(
        payload.get(
            "name"
        )
        or ""
    ).strip()


    unit_type=str(
        payload.get(
            "unit_type"
        )
        or ""
    ).strip().lower()


    if not re.fullmatch(
        r"[A-Z0-9_]{1,20}",
        code,
    ):

        raise ValueError(
            "Mã đơn vị chỉ dùng A-Z, 0-9, _."
        )


    if not name:

        raise ValueError(
            "Tên đơn vị không được trống."
        )


    if unit_type not in {
        "volume",
        "mass",
        "count",
        "package",
    }:

        raise ValueError(
            "Loại đơn vị phải là "
            "volume / mass / count / package."
        )


    old=conn.execute(
        text("""
            SELECT *
            FROM units

            WHERE LOWER(code)=LOWER(:code)
               OR LOWER(name)=LOWER(:name)

            ORDER BY id
            LIMIT 1
        """),
        {
            "code":
                code,

            "name":
                name,
        },
    ).mappings().first()


    if old:

        return {
            "created":
                False,

            "unit":
                dict(
                    old
                ),
        }


    row=conn.execute(
        text("""
            INSERT INTO units(
                code,
                name,
                unit_type
            )
            VALUES(
                :code,
                :name,
                :unit_type
            )
            RETURNING *
        """),
        {
            "code":
                code,

            "name":
                name,

            "unit_type":
                unit_type,
        },
    ).mappings().one()


    if callable(
        getattr(
            wh,
            "_audit",
            None,
        )
    ):

        wh._audit(
            conn,
            user_id=
                uid,
            branch_id=
                int(
                    branch_id
                ),
            action=
                "WAREHOUSE_UNIT_CREATED",
            entity_type=
                "unit",
            entity_id=
                row[
                    "id"
                ],
            after=
                dict(
                    row
                ),
        )


    return {
        "created":
            True,

        "unit":
            dict(
                row
            ),
    }


def apply_master_data(
    conn,
    *,
    auth,
    branch_id,
    import_id,
    payload,
):

    ai.permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    uid=_uid(
        auth
    )


    before=plan(
        conn,
        auth=auth,
        branch_id=branch_id,
        import_id=import_id,
    )


    allowed_ingredients={
        _norm(
            x[
                "name"
            ]
        )
        for x in before[
            "missing_ingredients"
        ]
    }


    allowed_variants={
        (
            int(
                x[
                    "product_id"
                ]
            ),
            _norm(
                x[
                    "variant_name"
                ]
            ),
        )
        for x in before[
            "missing_variants"
        ]
    }


    created_ingredients=[]

    existing_ingredients=[]

    created_variants=[]

    existing_variants=[]


    for spec in (
        payload.get(
            "ingredients"
        )
        or []
    ):

        name=str(
            spec.get(
                "name"
            )
            or ""
        ).strip()


        if _norm(
            name
        ) not in allowed_ingredients:

            raise ValueError(
                "Nguyên liệu không thuộc "
                "danh sách thiếu của import: "
                +name
            )


        base_unit_id=int(
            spec.get(
                "base_unit_id"
            )
            or 0
        )


        if not conn.execute(
            text("""
                SELECT EXISTS(
                    SELECT 1
                    FROM units
                    WHERE id=:id
                )
            """),
            {
                "id":
                    base_unit_id
            },
        ).scalar_one():

            raise ValueError(
                "Đơn vị gốc không hợp lệ cho "
                +name
            )


        existing=ai._resolve_ingredient(
            conn,
            branch_id=branch_id,
            name=name,
        )


        if existing:

            existing_ingredients.append({
                "id":
                    int(
                        existing[
                            "id"
                        ]
                    ),

                "name":
                    name,
            })

            continue


        result=wh.create_ingredient(
            conn,
            auth=auth,
            branch_id=
                int(
                    branch_id
                ),
            payload={
                "name":
                    name,

                "base_unit_id":
                    base_unit_id,

                "sku":
                    spec.get(
                        "sku"
                    ),

                "ingredient_type":
                    spec.get(
                        "ingredient_type"
                    )
                    or "raw",
            },
        )


        created_ingredients.append({
            "id":
                int(
                    result[
                        "id"
                    ]
                ),

            "name":
                result[
                    "name"
                ],

            "base_unit_id":
                int(
                    result[
                        "base_unit_id"
                    ]
                ),
        })


    for spec in (
        payload.get(
            "variants"
        )
        or []
    ):

        product_id=int(
            spec.get(
                "product_id"
            )
            or 0
        )


        name=str(
            spec.get(
                "name"
            )
            or ""
        ).strip()


        key=(
            product_id,
            _norm(
                name
            ),
        )


        if key not in allowed_variants:

            raise ValueError(
                "Size không thuộc danh sách thiếu."
            )


        if spec.get(
            "price_delta"
        ) in (
            None,
            "",
        ):

            raise ValueError(
                "Cần nhập chênh lệch giá cho size "
                +name
            )


        price_delta=D(
            spec[
                "price_delta"
            ]
        )


        existing=ai._resolve_variant(
            conn,
            product_id=
                product_id,
            name=
                name,
        )


        if existing:

            existing_variants.append({
                "id":
                    int(
                        existing[
                            "id"
                        ]
                    ),

                "product_id":
                    product_id,

                "name":
                    name,
            })

            continue


        result=ops.create_variant(
            conn,
            actor_user_id=
                uid,
            branch_id=
                int(
                    branch_id
                ),
            product_id=
                product_id,
            name=
                name,
            price_delta=
                price_delta,
        )


        created_variants.append({
            "id":
                int(
                    result[
                        "id"
                    ]
                ),

            "product_id":
                product_id,

            "name":
                result[
                    "name"
                ],

            "price_delta":
                str(
                    price_delta
                ),
        })


    ai._event(
        conn,
        import_id=
            int(
                import_id
            ),
        event_type=
            "RECIPE_MASTER_DATA_PREPARED",
        payload={
            "created_ingredients":
                created_ingredients,

            "created_variants":
                created_variants,
        },
        created_by=
            uid,
    )


    after=plan(
        conn,
        auth=auth,
        branch_id=branch_id,
        import_id=import_id,
    )


    return {
        "created_ingredients":
            created_ingredients,

        "existing_ingredients":
            existing_ingredients,

        "created_variants":
            created_variants,

        "existing_variants":
            existing_variants,

        "plan":
            after,
    }
