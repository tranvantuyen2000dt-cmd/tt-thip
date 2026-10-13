from __future__ import annotations

import base64
import inspect
import io
import json
import os
import re
import secrets
import shutil
import uuid

from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz
import openpyxl

from PIL import Image

from openai import OpenAI

from sqlalchemy import text

import app.pos_ops_v3 as ops

try:
    import app.warehouse_backoffice as wh
except Exception:
    wh=None

from app.pos_service import (
    _actor,
    _audit,
)


UPLOAD_ROOT=Path(
    "/opt/thip/data/ai-imports"
)

MAX_FILE_BYTES=15*1024*1024

SUPPORTED_EXTENSIONS={
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".pdf",
    ".xlsx",
    ".xlsm",
    ".txt",
    ".csv",
}

KINDS={
    "AUTO",
    "MENU",
    "RECIPE",
    "PURCHASE",
}


SYSTEM_PROMPT=r"""
Bạn là THIP AI Data Entry.

Nhiệm vụ:
Đọc dữ liệu nhà hàng/quán cafe từ text, ảnh, PDF hoặc bảng tính
và chuyển thành JSON có cấu trúc để CON NGƯỜI duyệt trước khi
ghi vào hệ thống.

QUY TẮC TUYỆT ĐỐI:

1. Không bịa số lượng, giá, đơn vị, định lượng hoặc tên hàng.
2. Nếu không chắc, để null và thêm cảnh báo trong warnings.
3. Không tự quyết định xác nhận nhập kho.
4. Không tự đổi giá món đang tồn tại.
5. Không tự ghi đè công thức hiện tại.
6. Recipe mới chỉ là đề xuất version mới.
7. Purchase chỉ là đề xuất phiếu nhập NHÁP.
8. Giữ tiếng Việt có dấu.
9. Giá tiền là số, không có dấu phân cách.
10. Quantity là số.
11. Chỉ trả về JSON, không markdown.

JSON ROOT BẮT BUỘC:

{
  "kind": "MENU|RECIPE|PURCHASE",
  "confidence": 0.0,
  "warnings": [],
  "menu": {
    "categories": []
  },
  "recipes": [],
  "purchase": {
    "supplier_name": null,
    "invoice_no": null,
    "note": null,
    "lines": []
  }
}

MENU CATEGORY:

{
  "name": "...",
  "products": [
    {
      "name": "...",
      "price": 35000,
      "sku": null,
      "production_station": null,
      "variants": [
        {
          "name": "L",
          "price_delta": 5000
        }
      ],
      "option_groups": [
        {
          "name": "Topping",
          "required": false,
          "min_select": 0,
          "max_select": 3,
          "options": [
            {
              "name": "Trân châu",
              "price_delta": 5000
            }
          ]
        }
      ]
    }
  ]
}

RECIPE:

{
  "product_name": "Trà Đào",
  "variant_name": null,
  "yield_quantity": 1,
  "note": null,
  "items": [
    {
      "ingredient_name": "Syrup Đào Golden Farm",
      "quantity": 25,
      "unit": "ML"
    }
  ]
}

PURCHASE:

{
  "supplier_name": "...",
  "invoice_no": "...",
  "note": null,
  "lines": [
    {
      "ingredient_name": "...",
      "quantity": 10,
      "unit": "CHAI",
      "unit_price": 52000
    }
  ]
}

Nếu tài liệu là menu nhưng không có công thức:
kind = MENU.

Nếu tài liệu là phiếu nhập/hóa đơn nhà cung cấp:
kind = PURCHASE.

Nếu tài liệu chủ yếu là định lượng món:
kind = RECIPE.
"""


def D(value):
    if value is None:
        return Decimal("0")

    if isinstance(
        value,
        Decimal,
    ):
        return value

    return Decimal(
        str(value)
    )


def actor_id(auth):
    if isinstance(
        auth,
        dict,
    ):
        for key in (
            "user_id",
            "id",
        ):
            if auth.get(
                key
            ) is not None:
                return int(
                    auth[key]
                )

    for key in (
        "user_id",
        "id",
    ):
        value=getattr(
            auth,
            key,
            None,
        )

        if value is not None:
            return int(value)

    raise ValueError(
        "Không xác định được user."
    )


def permit(
    conn,
    *,
    auth,
    branch_id,
    permission,
):
    uid=actor_id(
        auth
    )

    return _actor(
        conn,
        actor_user_id=uid,
        permission_code=permission,
        branch_id=int(
            branch_id
        ),
    )


def audit(
    conn,
    *,
    actor,
    branch_id,
    action,
    entity_type,
    entity_id,
    after=None,
):
    return _audit(
        conn,
        actor=actor,
        branch_id=int(
            branch_id
        ),
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        after=after,
    )


def config():
    model=(
        os.getenv(
            "THIP_AI_MODEL"
        )
        or "gpt-5.6-terra"
    ).strip()

    key=(
        os.getenv(
            "OPENAI_API_KEY"
        )
        or ""
    ).strip()

    return {
        "provider":
            "OPENAI",

        "model":
            model,

        "configured":
            bool(key),

        "max_file_mb":
            MAX_FILE_BYTES//1024//1024,

        "supported_extensions":
            sorted(
                SUPPORTED_EXTENSIONS
            ),
    }


def _event(
    conn,
    *,
    import_id,
    event_type,
    payload=None,
    created_by=None,
):
    conn.execute(
        text("""
            INSERT INTO ai_data_import_events(
                import_id,
                event_type,
                payload,
                created_by
            )
            VALUES(
                :import_id,
                :event_type,
                CAST(
                    :payload
                    AS JSONB
                ),
                :created_by
            )
        """),
        {
            "import_id":
                int(import_id),

            "event_type":
                event_type,

            "payload":
                json.dumps(
                    payload or {},
                    ensure_ascii=False,
                    default=str,
                ),

            "created_by":
                created_by,
        },
    )


def _branch_store(
    conn,
    branch_id,
):
    row=conn.execute(
        text("""
            SELECT
                b.id AS branch_id,
                b.store_id,
                s.organization_id

            FROM branches b

            JOIN stores s
              ON s.id=b.store_id

            WHERE b.id=:branch_id
        """),
        {
            "branch_id":
                int(branch_id),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy chi nhánh."
        )

    return dict(row)


def _columns(
    conn,
    table_name,
):
    return {
        x
        for x in conn.execute(
            text("""
                SELECT column_name

                FROM information_schema.columns

                WHERE table_schema='public'
                  AND table_name=:table
            """),
            {
                "table":
                    table_name,
            },
        ).scalars()
    }


def _table_exists(
    conn,
    table_name,
):
    return bool(
        conn.execute(
            text("""
                SELECT to_regclass(
                    :name
                )
            """),
            {
                "name":
                    "public."
                    +table_name,
            },
        ).scalar_one()
    )


def _category_table(
    conn,
):
    for name in (
        "categories",
        "product_categories",
        "menu_categories",
    ):
        if not _table_exists(
            conn,
            name,
        ):
            continue

        cols=_columns(
            conn,
            name,
        )

        if {
            "id",
            "name",
            "branch_id",
        }.issubset(
            cols
        ):
            return name

    return None


def _fk_target_table(
    conn,
    *,
    table_name,
    column_name,
):
    return conn.execute(
        text("""
            SELECT ccu.table_name

            FROM information_schema.table_constraints tc

            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name=
                 kcu.constraint_name

             AND tc.constraint_schema=
                 kcu.constraint_schema

            JOIN information_schema.constraint_column_usage ccu
              ON ccu.constraint_name=
                 tc.constraint_name

             AND ccu.constraint_schema=
                 tc.constraint_schema

            WHERE tc.constraint_type=
                  'FOREIGN KEY'

              AND tc.table_schema=
                  'public'

              AND tc.table_name=
                  :table_name

              AND kcu.column_name=
                  :column_name

            LIMIT 1
        """),
        {
            "table_name":
                table_name,

            "column_name":
                column_name,
        },
    ).scalar_one_or_none()


def _snapshot_names(
    conn,
    branch_id,
):
    result={
        "existing_products":[],
        "existing_ingredients":[],
        "existing_categories":[],
        "existing_units":[],
    }

    if _table_exists(
        conn,
        "products",
    ):
        result[
            "existing_products"
        ]=[
            dict(x)
            for x in conn.execute(
                text("""
                    SELECT
                        id,
                        name

                    FROM products

                    WHERE branch_id=
                          :branch_id

                    ORDER BY name

                    LIMIT 500
                """),
                {
                    "branch_id":
                        int(branch_id),
                },
            ).mappings()
        ]

    if _table_exists(
        conn,
        "ingredients",
    ):
        cols=_columns(
            conn,
            "ingredients",
        )

        branch=_branch_store(
            conn,
            branch_id,
        )

        where=""

        params={}

        if "store_id" in cols:
            where=(
                " WHERE store_id=:store_id "
            )
            params[
                "store_id"
            ]=branch[
                "store_id"
            ]

        elif "branch_id" in cols:
            where=(
                " WHERE branch_id=:branch_id "
            )
            params[
                "branch_id"
            ]=int(
                branch_id
            )

        result[
            "existing_ingredients"
        ]=[
            dict(x)
            for x in conn.execute(
                text(
                    """
                    SELECT
                        id,
                        name

                    FROM ingredients
                    """
                    +where+
                    """
                    ORDER BY name
                    LIMIT 500
                    """
                ),
                params,
            ).mappings()
        ]

    cat_table=_category_table(
        conn
    )

    if cat_table:
        result[
            "existing_categories"
        ]=[
            dict(x)
            for x in conn.execute(
                text(
                    f"""
                    SELECT
                        id,
                        name

                    FROM {cat_table}

                    WHERE branch_id=
                          :branch_id

                    ORDER BY name

                    LIMIT 300
                    """
                ),
                {
                    "branch_id":
                        int(branch_id),
                },
            ).mappings()
        ]

    unit_table=_fk_target_table(
        conn,
        table_name=
            "purchase_drafts",
        column_name=
            "unit_id",
    )

    if (
        unit_table
        and _table_exists(
            conn,
            unit_table,
        )
    ):
        cols=_columns(
            conn,
            unit_table,
        )

        fields=[
            "id",
        ]

        for field in (
            "code",
            "name",
            "symbol",
        ):
            if field in cols:
                fields.append(
                    field
                )

        result[
            "existing_units"
        ]=[
            dict(x)
            for x in conn.execute(
                text(
                    f"""
                    SELECT
                        {','.join(fields)}

                    FROM {unit_table}

                    ORDER BY id

                    LIMIT 300
                    """
                )
            ).mappings()
        ]

    return result


def _safe_filename(
    name,
):
    name=Path(
        str(
            name
            or "upload"
        )
    ).name

    name=re.sub(
        r"[^A-Za-z0-9._-]+",
        "_",
        name,
    )

    return name[:180]


def save_upload(
    *,
    file_name,
    content,
):
    if len(
        content
    ) > MAX_FILE_BYTES:
        raise ValueError(
            "File vượt quá 15MB."
        )

    safe=_safe_filename(
        file_name
    )

    ext=Path(
        safe
    ).suffix.lower()

    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(
            "Định dạng file chưa hỗ trợ."
        )

    file_id=uuid.uuid4().hex

    folder=(
        UPLOAD_ROOT
        /file_id[:2]
    )

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    path=(
        folder
        /(
            file_id
            +ext
        )
    )

    path.write_bytes(
        content
    )

    os.chmod(
        path,
        0o640,
    )

    return str(
        path
    )


def create_import(
    conn,
    *,
    auth,
    branch_id,
    kind,
    text_input=None,
    file_name=None,
    file_path=None,
    request_id=None,
):
    actor=permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.analyze",
    )

    uid=actor_id(
        auth
    )

    kind=str(
        kind
        or "AUTO"
    ).upper()

    if kind not in KINDS:
        raise ValueError(
            "Loại AI import không hợp lệ."
        )

    text_input=str(
        text_input
        or ""
    ).strip()

    if (
        not text_input
        and not file_path
    ):
        raise ValueError(
            "Cần nhập nội dung hoặc tải file."
        )

    source_type=(
        "TEXT"
        if not file_path
        else Path(
            file_path
        ).suffix.lstrip(
            "."
        ).upper()
    )

    request_id=(
        str(
            request_id
            or ""
        ).strip()
        or uuid.uuid4().hex
    )

    old=conn.execute(
        text("""
            SELECT *
            FROM ai_data_imports

            WHERE branch_id=:branch_id
              AND request_id=:request_id
        """),
        {
            "branch_id":
                int(branch_id),

            "request_id":
                request_id,
        },
    ).mappings().first()

    if old:
        return dict(
            old
        )

    row=conn.execute(
        text("""
            INSERT INTO ai_data_imports(
                branch_id,
                import_kind,
                source_type,
                request_id,
                file_name,
                file_path,
                raw_text,
                status,
                created_by
            )
            VALUES(
                :branch_id,
                :kind,
                :source_type,
                :request_id,
                :file_name,
                :file_path,
                :raw_text,
                'UPLOADED',
                :created_by
            )
            RETURNING *
        """),
        {
            "branch_id":
                int(branch_id),

            "kind":
                kind,

            "source_type":
                source_type,

            "request_id":
                request_id,

            "file_name":
                file_name,

            "file_path":
                file_path,

            "raw_text":
                text_input
                or None,

            "created_by":
                uid,
        },
    ).mappings().one()

    _event(
        conn,
        import_id=
            row["id"],
        event_type=
            "UPLOADED",
        payload={
            "kind":
                kind,

            "source_type":
                source_type,

            "file_name":
                file_name,
        },
        created_by=
            uid,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "AI_DATA_IMPORT_CREATED",
        entity_type=
            "ai_data_import",
        entity_id=
            row["id"],
        after={
            "kind":
                kind,

            "source_type":
                source_type,
        },
    )

    return dict(
        row
    )


def list_imports(
    conn,
    *,
    auth,
    branch_id,
):
    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.view",
    )

    rows=conn.execute(
        text("""
            SELECT
                id,
                branch_id,
                import_kind,
                source_type,
                file_name,
                status,
                ai_model,
                confidence,
                warnings,
                error_message,
                created_by,
                approved_by,
                created_at,
                analyzed_at,
                approved_at,
                rejected_at

            FROM ai_data_imports

            WHERE branch_id=
                  :branch_id

            ORDER BY id DESC

            LIMIT 200
        """),
        {
            "branch_id":
                int(branch_id),
        },
    ).mappings().all()

    return [
        dict(x)
        for x in rows
    ]


def get_import(
    conn,
    *,
    auth,
    branch_id,
    import_id,
):
    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.view",
    )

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

    result=dict(
        row
    )

    result[
        "recipe_approval_supported"
    ]=recipe_approval_supported()

    return result


def _excel_text(
    path,
):
    wb=openpyxl.load_workbook(
        path,
        read_only=True,
        data_only=True,
    )

    out=[]

    for ws in wb.worksheets[:5]:

        out.append(
            f"\n### SHEET: {ws.title}\n"
        )

        count=0

        for row in ws.iter_rows(
            values_only=True,
        ):
            count+=1

            if count > 400:
                break

            values=[]

            for value in row[:40]:
                if value is None:
                    values.append(
                        ""
                    )
                else:
                    values.append(
                        str(
                            value
                        )
                    )

            if any(
                x.strip()
                for x in values
            ):
                out.append(
                    "\t".join(
                        values
                    )
                )

    return "\n".join(
        out
    )[:120000]


def _pdf_content(
    path,
):
    doc=fitz.open(
        path
    )

    texts=[]

    for page in doc[:12]:
        try:
            texts.append(
                page.get_text(
                    "text"
                )
            )
        except Exception:
            pass

    text_data="\n".join(
        texts
    ).strip()

    if len(
        text_data
    ) >= 300:
        return {
            "text":
                text_data[:140000],

            "images":[],
        }

    images=[]

    for page in doc[
        :min(
            6,
            len(
                doc
            ),
        )
    ]:
        pix=page.get_pixmap(
            matrix=fitz.Matrix(
                1.5,
                1.5,
            ),
            alpha=False,
        )

        data=pix.tobytes(
            "jpeg"
        )

        images.append(
            "data:image/jpeg;base64,"
            +base64.b64encode(
                data
            ).decode(
                "ascii"
            )
        )

    return {
        "text":
            text_data,

        "images":
            images,
    }


def _image_url(
    path,
):
    with Image.open(
        path
    ) as img:

        img=img.convert(
            "RGB"
        )

        img.thumbnail(
            (
                1800,
                1800,
            )
        )

        buf=io.BytesIO()

        img.save(
            buf,
            format="JPEG",
            quality=88,
            optimize=True,
        )

    return (
        "data:image/jpeg;base64,"
        +base64.b64encode(
            buf.getvalue()
        ).decode(
            "ascii"
        )
    )


def source_content(
    row,
):
    raw=str(
        row.get(
            "raw_text"
        )
        or ""
    ).strip()

    path=row.get(
        "file_path"
    )

    text_parts=[]

    images=[]

    if raw:
        text_parts.append(
            raw
        )

    if path:
        ext=Path(
            path
        ).suffix.lower()

        if ext in {
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
        }:
            images.append(
                _image_url(
                    path
                )
            )

        elif ext==".pdf":

            pdf=_pdf_content(
                path
            )

            if pdf[
                "text"
            ]:
                text_parts.append(
                    pdf[
                        "text"
                    ]
                )

            images.extend(
                pdf[
                    "images"
                ]
            )

        elif ext in {
            ".xlsx",
            ".xlsm",
        }:
            text_parts.append(
                _excel_text(
                    path
                )
            )

        elif ext in {
            ".txt",
            ".csv",
        }:
            text_parts.append(
                Path(
                    path
                ).read_text(
                    encoding="utf-8",
                    errors="ignore",
                )[:140000]
            )

        else:
            raise ValueError(
                "File chưa được hỗ trợ."
            )

    return {
        "text":
            "\n\n".join(
                text_parts
            )[:150000],

        "images":
            images[:6],
    }


def _extract_json(
    value,
):
    value=str(
        value
        or ""
    ).strip()

    if value.startswith(
        "```"
    ):
        value=re.sub(
            r"^```(?:json)?\s*",
            "",
            value,
            flags=re.I,
        )

        value=re.sub(
            r"\s*```$",
            "",
            value,
        )

    start=value.find(
        "{"
    )

    end=value.rfind(
        "}"
    )

    if (
        start < 0
        or end < start
    ):
        raise ValueError(
            "AI không trả về JSON hợp lệ."
        )

    return json.loads(
        value[
            start:end+1
        ]
    )


def normalize_result(
    data,
):
    if not isinstance(
        data,
        dict,
    ):
        raise ValueError(
            "Kết quả AI phải là object JSON."
        )

    kind=str(
        data.get(
            "kind"
        )
        or ""
    ).upper()

    if kind not in {
        "MENU",
        "RECIPE",
        "PURCHASE",
    }:
        raise ValueError(
            "AI chưa xác định được loại dữ liệu."
        )

    confidence=data.get(
        "confidence"
    )

    try:
        confidence=float(
            confidence
        )
    except Exception:
        confidence=0.0

    confidence=max(
        0.0,
        min(
            1.0,
            confidence,
        ),
    )

    warnings=data.get(
        "warnings"
    )

    if not isinstance(
        warnings,
        list,
    ):
        warnings=[]

    menu=data.get(
        "menu"
    )

    if not isinstance(
        menu,
        dict,
    ):
        menu={
            "categories":[]
        }

    if not isinstance(
        menu.get(
            "categories"
        ),
        list,
    ):
        menu[
            "categories"
        ]=[]

    recipes=data.get(
        "recipes"
    )

    if not isinstance(
        recipes,
        list,
    ):
        recipes=[]

    purchase=data.get(
        "purchase"
    )

    if not isinstance(
        purchase,
        dict,
    ):
        purchase={}

    if not isinstance(
        purchase.get(
            "lines"
        ),
        list,
    ):
        purchase[
            "lines"
        ]=[]

    return {
        "kind":
            kind,

        "confidence":
            confidence,

        "warnings":
            warnings,

        "menu":
            menu,

        "recipes":
            recipes,

        "purchase":
            {
                "supplier_name":
                    purchase.get(
                        "supplier_name"
                    ),

                "invoice_no":
                    purchase.get(
                        "invoice_no"
                    ),

                "note":
                    purchase.get(
                        "note"
                    ),

                "lines":
                    purchase.get(
                        "lines"
                    )
                    or [],
            },
    }


def analyze_import(
    conn,
    *,
    auth,
    branch_id,
    import_id,
):
    actor=permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.analyze",
    )

    uid=actor_id(
        auth
    )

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

    cfg=config()

    if not cfg[
        "configured"
    ]:
        conn.execute(
            text("""
                UPDATE ai_data_imports

                SET
                    status='ERROR',
                    error_message=
                        'OPENAI_API_KEY chưa được cấu hình.',
                    updated_at=now()

                WHERE id=:id
            """),
            {
                "id":
                    row["id"],
            },
        )

        _event(
            conn,
            import_id=
                row["id"],
            event_type=
                "AI_CONFIG_MISSING",
            created_by=
                uid,
        )

        return {
            "ok":
                False,

            "error":
                "OPENAI_API_KEY chưa được cấu hình.",
        }

    source=source_content(
        dict(
            row
        )
    )

    snapshot=_snapshot_names(
        conn,
        branch_id,
    )

    selected_kind=str(
        row[
            "import_kind"
        ]
        or "AUTO"
    ).upper()

    context_text=(
        "LOẠI NGƯỜI DÙNG CHỌN: "
        +selected_kind
        +"\n\n"
        +"DỮ LIỆU ĐÃ CÓ TRONG THIP "
        +"(dùng để map tên, không bịa):\n"
        +json.dumps(
            snapshot,
            ensure_ascii=False,
            default=str,
        )
        +"\n\n"
        +"NỘI DUNG TEXT:\n"
        +(
            source[
                "text"
            ]
            or "(không có text)"
        )
    )

    content=[
        {
            "type":
                "input_text",

            "text":
                context_text,
        }
    ]

    for image_url in source[
        "images"
    ]:
        content.append(
            {
                "type":
                    "input_image",

                "image_url":
                    image_url,
            }
        )

    try:

        client=OpenAI(
            api_key=os.environ[
                "OPENAI_API_KEY"
            ],
            timeout=90.0,
        )

        response=client.responses.create(
            model=cfg[
                "model"
            ],

            instructions=
                SYSTEM_PROMPT,

            input=[
                {
                    "role":
                        "user",

                    "content":
                        content,
                }
            ],
        )

        raw=response.output_text

        parsed=_extract_json(
            raw
        )

        normalized=normalize_result(
            parsed
        )

        conn.execute(
            text("""
                UPDATE ai_data_imports

                SET
                    status='ANALYZED',

                    import_kind=
                        :kind,

                    ai_model=
                        :ai_model,

                    confidence=
                        :confidence,

                    normalized_data=
                        CAST(
                            :normalized_data
                            AS JSONB
                        ),

                    ai_raw_response=
                        :raw_response,

                    warnings=
                        CAST(
                            :warnings
                            AS JSONB
                        ),

                    error_message=NULL,

                    analyzed_at=now(),

                    updated_at=now()

                WHERE id=:id
            """),
            {
                "id":
                    row["id"],

                "kind":
                    normalized[
                        "kind"
                    ],

                "ai_model":
                    cfg[
                        "model"
                    ],

                "confidence":
                    normalized[
                        "confidence"
                    ],

                "normalized_data":
                    json.dumps(
                        normalized,
                        ensure_ascii=False,
                        default=str,
                    ),

                "raw_response":
                    raw,

                "warnings":
                    json.dumps(
                        normalized[
                            "warnings"
                        ],
                        ensure_ascii=False,
                    ),
            },
        )

        _event(
            conn,
            import_id=
                row["id"],

            event_type=
                "ANALYZED",

            payload={
                "model":
                    cfg[
                        "model"
                    ],

                "kind":
                    normalized[
                        "kind"
                    ],

                "confidence":
                    normalized[
                        "confidence"
                    ],
            },

            created_by=
                uid,
        )

        audit(
            conn,
            actor=actor,
            branch_id=branch_id,
            action=
                "AI_DATA_IMPORT_ANALYZED",
            entity_type=
                "ai_data_import",
            entity_id=
                row["id"],
            after={
                "kind":
                    normalized[
                        "kind"
                    ],

                "confidence":
                    normalized[
                        "confidence"
                    ],
            },
        )

        return {
            "ok":
                True,

            "data":
                normalized,
        }

    except Exception as exc:

        conn.execute(
            text("""
                UPDATE ai_data_imports

                SET
                    status='ERROR',

                    error_message=
                        LEFT(
                            :error,
                            4000
                        ),

                    updated_at=now()

                WHERE id=:id
            """),
            {
                "id":
                    row["id"],

                "error":
                    str(
                        exc
                    ),
            },
        )

        _event(
            conn,
            import_id=
                row["id"],

            event_type=
                "ANALYZE_ERROR",

            payload={
                "error":
                    str(
                        exc
                    ),
            },

            created_by=
                uid,
        )

        return {
            "ok":
                False,

            "error":
                str(
                    exc
                ),
        }


def update_normalized(
    conn,
    *,
    auth,
    branch_id,
    import_id,
    normalized_data,
):
    actor=permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.analyze",
    )

    uid=actor_id(
        auth
    )

    normalized=normalize_result(
        normalized_data
    )

    row=conn.execute(
        text("""
            UPDATE ai_data_imports

            SET
                import_kind=:kind,

                normalized_data=
                    CAST(
                        :data
                        AS JSONB
                    ),

                warnings=
                    CAST(
                        :warnings
                        AS JSONB
                    ),

                status='ANALYZED',

                updated_at=now()

            WHERE id=:id
              AND branch_id=:branch_id

              AND status NOT IN (
                  'APPROVED',
                  'REJECTED'
              )

            RETURNING *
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

            "kind":
                normalized[
                    "kind"
                ],

            "data":
                json.dumps(
                    normalized,
                    ensure_ascii=False,
                ),

            "warnings":
                json.dumps(
                    normalized[
                        "warnings"
                    ],
                    ensure_ascii=False,
                ),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không thể sửa bản nháp này."
        )

    _event(
        conn,
        import_id=
            import_id,

        event_type=
            "NORMALIZED_EDITED",

        created_by=
            uid,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "AI_DATA_IMPORT_EDITED",
        entity_type=
            "ai_data_import",
        entity_id=
            import_id,
        after={
            "kind":
                normalized[
                    "kind"
                ],
        },
    )

    return dict(
        row
    )


def _id_from_result(
    value,
):
    if value is None:
        return None

    if isinstance(
        value,
        int,
    ):
        return value

    if isinstance(
        value,
        dict,
    ):
        if value.get(
            "id"
        ) is not None:
            return int(
                value[
                    "id"
                ]
            )

        for key in (
            "data",
            "category",
            "product",
            "variant",
            "option_group",
            "option",
            "recipe",
            "draft",
        ):
            if key in value:
                found=_id_from_result(
                    value[
                        key
                    ]
                )

                if found is not None:
                    return found

    return None


def _call_service(
    func,
    conn,
    values,
):
    sig=inspect.signature(
        func
    )

    kwargs={}

    for param in sig.parameters.values():

        if param.name in {
            "conn",
            "connection",
            "db",
        }:
            continue

        if param.name in values:
            kwargs[
                param.name
            ]=values[
                param.name
            ]

            continue

        if (
            param.default
            is inspect._empty

            and param.kind
            not in {
                inspect.Parameter.VAR_POSITIONAL,
                inspect.Parameter.VAR_KEYWORD,
            }
        ):
            raise RuntimeError(
                "Không map được tham số bắt buộc: "
                +func.__name__
                +"."
                +param.name
            )

    return func(
        conn,
        **kwargs,
    )


def _existing_named(
    conn,
    *,
    table,
    branch_id,
    name,
):
    if not table:
        return None

    cols=_columns(
        conn,
        table,
    )

    if not {
        "id",
        "name",
    }.issubset(
        cols
    ):
        return None

    where=[
        "LOWER(name)=LOWER(:name)"
    ]

    params={
        "name":
            str(
                name
            ).strip(),
    }

    if "branch_id" in cols:
        where.append(
            "branch_id=:branch_id"
        )

        params[
            "branch_id"
        ]=int(
            branch_id
        )

    row=conn.execute(
        text(
            f"""
            SELECT *
            FROM {table}
            WHERE {' AND '.join(where)}
            ORDER BY id
            LIMIT 1
            """
        ),
        params,
    ).mappings().first()

    return (
        dict(
            row
        )
        if row
        else None
    )


def approve_menu_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    categories=(
        data.get(
            "menu"
        )
        or {}
    ).get(
        "categories"
    ) or []

    if not categories:
        raise ValueError(
            "AI draft không có menu để duyệt."
        )

    cat_table=_category_table(
        conn
    )

    report={
        "created_categories":[],
        "existing_categories":[],
        "created_products":[],
        "existing_products":[],
        "created_variants":[],
        "created_option_groups":[],
        "created_options":[],
        "warnings":[],
    }

    for category in categories:

        category_name=str(
            category.get(
                "name"
            )
            or ""
        ).strip()

        if not category_name:
            report[
                "warnings"
            ].append(
                "Bỏ qua category không có tên."
            )
            continue

        existing_cat=_existing_named(
            conn,
            table=cat_table,
            branch_id=branch_id,
            name=category_name,
        )

        if existing_cat:

            category_id=int(
                existing_cat[
                    "id"
                ]
            )

            report[
                "existing_categories"
            ].append(
                {
                    "id":
                        category_id,

                    "name":
                        category_name,
                }
            )

        else:

            result=_call_service(
                ops.create_category,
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

                    "name":
                        category_name,
                },
            )

            category_id=_id_from_result(
                result
            )

            if category_id is None:

                existing_cat=_existing_named(
                    conn,
                    table=cat_table,
                    branch_id=branch_id,
                    name=category_name,
                )

                if existing_cat:
                    category_id=int(
                        existing_cat[
                            "id"
                        ]
                    )

            if category_id is None:
                raise RuntimeError(
                    "Core tạo category nhưng "
                    "không lấy được category_id."
                )

            report[
                "created_categories"
            ].append(
                {
                    "id":
                        category_id,

                    "name":
                        category_name,
                }
            )

        for product in (
            category.get(
                "products"
            )
            or []
        ):

            name=str(
                product.get(
                    "name"
                )
                or ""
            ).strip()

            price=product.get(
                "price"
            )

            if not name:
                report[
                    "warnings"
                ].append(
                    "Bỏ qua món không có tên."
                )
                continue

            if price is None:
                raise ValueError(
                    f"Món '{name}' chưa có giá."
                )

            existing_product=_existing_named(
                conn,
                table="products",
                branch_id=branch_id,
                name=name,
            )

            if existing_product:

                product_id=int(
                    existing_product[
                        "id"
                    ]
                )

                report[
                    "existing_products"
                ].append(
                    {
                        "id":
                            product_id,

                        "name":
                            name,

                        "note":
                            "Không tự đổi giá món đang tồn tại.",
                    }
                )

            else:

                result=_call_service(
                    ops.create_product,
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

                        "name":
                            name,

                        "base_price":
                            D(
                                price
                            ),

                        "price":
                            D(
                                price
                            ),

                        "category_id":
                            category_id,

                        "sku":
                            product.get(
                                "sku"
                            ),

                        "production_station":
                            product.get(
                                "production_station"
                            ),

                        "station":
                            product.get(
                                "production_station"
                            ),
                    },
                )

                product_id=_id_from_result(
                    result
                )

                if product_id is None:

                    check=_existing_named(
                        conn,
                        table="products",
                        branch_id=branch_id,
                        name=name,
                    )

                    if check:
                        product_id=int(
                            check[
                                "id"
                            ]
                        )

                if product_id is None:
                    raise RuntimeError(
                        "Core tạo product nhưng "
                        "không lấy được product_id."
                    )

                report[
                    "created_products"
                ].append(
                    {
                        "id":
                            product_id,

                        "name":
                            name,

                        "price":
                            str(
                                price
                            ),

                        "note":
                            "Product giữ trạng thái mặc định của Core; "
                            "không AI tự kích hoạt.",
                    }
                )

            variant_func=getattr(
                ops,
                "create_variant",
                None,
            )

            if callable(
                variant_func
            ):

                for variant in (
                    product.get(
                        "variants"
                    )
                    or []
                ):

                    vname=str(
                        variant.get(
                            "name"
                        )
                        or ""
                    ).strip()

                    if not vname:
                        continue

                    try:

                        result=_call_service(
                            variant_func,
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

                                "product_id":
                                    product_id,

                                "name":
                                    vname,

                                "price_delta":
                                    D(
                                        variant.get(
                                            "price_delta"
                                        )
                                        or 0
                                    ),

                                "extra_price":
                                    D(
                                        variant.get(
                                            "price_delta"
                                        )
                                        or 0
                                    ),
                            },
                        )

                        report[
                            "created_variants"
                        ].append(
                            {
                                "product_id":
                                    product_id,

                                "name":
                                    vname,

                                "id":
                                    _id_from_result(
                                        result
                                    ),
                            }
                        )

                    except Exception as exc:

                        report[
                            "warnings"
                        ].append(
                            "Variant "
                            +vname
                            +": "
                            +str(
                                exc
                            )
                        )

            group_func=getattr(
                ops,
                "create_option_group",
                None,
            )

            option_func=getattr(
                ops,
                "create_option",
                None,
            )

            if (
                callable(
                    group_func
                )
                and callable(
                    option_func
                )
            ):

                for group in (
                    product.get(
                        "option_groups"
                    )
                    or []
                ):

                    gname=str(
                        group.get(
                            "name"
                        )
                        or ""
                    ).strip()

                    if not gname:
                        continue

                    try:

                        gres=_call_service(
                            group_func,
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

                                "product_id":
                                    product_id,

                                "name":
                                    gname,

                                "required":
                                    bool(
                                        group.get(
                                            "required",
                                            False,
                                        )
                                    ),

                                "min_select":
                                    int(
                                        group.get(
                                            "min_select",
                                            0,
                                        )
                                        or 0
                                    ),

                                "max_select":
                                    int(
                                        group.get(
                                            "max_select",
                                            1,
                                        )
                                        or 1
                                    ),
                            },
                        )

                        group_id=_id_from_result(
                            gres
                        )

                        if group_id is None:
                            raise RuntimeError(
                                "Không lấy được option_group_id."
                            )

                        report[
                            "created_option_groups"
                        ].append(
                            {
                                "id":
                                    group_id,

                                "name":
                                    gname,

                                "product_id":
                                    product_id,
                            }
                        )

                        for option in (
                            group.get(
                                "options"
                            )
                            or []
                        ):

                            oname=str(
                                option.get(
                                    "name"
                                )
                                or ""
                            ).strip()

                            if not oname:
                                continue

                            ores=_call_service(
                                option_func,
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

                                    "option_group_id":
                                        group_id,

                                    "group_id":
                                        group_id,

                                    "name":
                                        oname,

                                    "price_delta":
                                        D(
                                            option.get(
                                                "price_delta"
                                            )
                                            or 0
                                        ),

                                    "extra_price":
                                        D(
                                            option.get(
                                                "price_delta"
                                            )
                                            or 0
                                        ),
                                },
                            )

                            report[
                                "created_options"
                            ].append(
                                {
                                    "id":
                                        _id_from_result(
                                            ores
                                        ),

                                    "name":
                                        oname,

                                    "group_id":
                                        group_id,
                                }
                            )

                    except Exception as exc:

                        report[
                            "warnings"
                        ].append(
                            "Option group "
                            +gname
                            +": "
                            +str(
                                exc
                            )
                        )

    return report


def _resolve_ingredient(
    conn,
    *,
    branch_id,
    name,
):
    branch=_branch_store(
        conn,
        branch_id,
    )

    cols=_columns(
        conn,
        "ingredients",
    )

    where=[
        "LOWER(name)=LOWER(:name)"
    ]

    params={
        "name":
            str(
                name
            ).strip(),
    }

    if "store_id" in cols:
        where.append(
            "store_id=:store_id"
        )

        params[
            "store_id"
        ]=branch[
            "store_id"
        ]

    elif "branch_id" in cols:
        where.append(
            "branch_id=:branch_id"
        )

        params[
            "branch_id"
        ]=int(
            branch_id
        )

    return conn.execute(
        text(
            """
            SELECT *
            FROM ingredients
            WHERE
            """
            +" AND ".join(
                where
            )
            +"""
            ORDER BY id
            LIMIT 1
            """
        ),
        params,
    ).mappings().first()


def _unit_table(
    conn,
):
    return _fk_target_table(
        conn,
        table_name=
            "purchase_drafts",
        column_name=
            "unit_id",
    )


def _resolve_unit(
    conn,
    *,
    ingredient,
    unit_name,
):
    unit_table=_unit_table(
        conn
    )

    if not unit_table:
        raise ValueError(
            "Không xác định được bảng đơn vị."
        )

    cols=_columns(
        conn,
        unit_table,
    )

    unit_name=str(
        unit_name
        or ""
    ).strip()

    if not unit_name:

        if (
            ingredient
            and ingredient.get(
                "base_unit_id"
            )
        ):
            return int(
                ingredient[
                    "base_unit_id"
                ]
            )

        raise ValueError(
            "Thiếu đơn vị."
        )

    fields=[]

    for col in (
        "code",
        "name",
        "symbol",
    ):
        if col in cols:
            fields.append(
                col
            )

    if not fields:
        raise ValueError(
            "Bảng đơn vị không có code/name/symbol."
        )

    where=" OR ".join(
        [
            f"LOWER(COALESCE({col}::text,''))=LOWER(:value)"
            for col in fields
        ]
    )

    unit_id=conn.execute(
        text(
            f"""
            SELECT id
            FROM {unit_table}

            WHERE {where}

            ORDER BY id
            LIMIT 1
            """
        ),
        {
            "value":
                unit_name,
        },
    ).scalar_one_or_none()

    if unit_id is None:
        raise ValueError(
            "Không tìm thấy đơn vị '"
            +unit_name
            +"'."
        )

    return int(
        unit_id
    )


def _resolve_warehouse(
    conn,
    branch_id,
):
    if _table_exists(
        conn,
        "warehouses",
    ):
        cols=_columns(
            conn,
            "warehouses",
        )

        branch=_branch_store(
            conn,
            branch_id,
        )

        if "branch_id" in cols:

            wid=conn.execute(
                text("""
                    SELECT id
                    FROM warehouses

                    WHERE branch_id=
                          :branch_id

                    ORDER BY id
                    LIMIT 1
                """),
                {
                    "branch_id":
                        int(
                            branch_id
                        ),
                },
            ).scalar_one_or_none()

            if wid is not None:
                return int(
                    wid
                )

        if "store_id" in cols:

            wid=conn.execute(
                text("""
                    SELECT id
                    FROM warehouses

                    WHERE store_id=
                          :store_id

                    ORDER BY id
                    LIMIT 1
                """),
                {
                    "store_id":
                        branch[
                            "store_id"
                        ],
                },
            ).scalar_one_or_none()

            if wid is not None:
                return int(
                    wid
                )

    ids=[
        int(x)
        for x in conn.execute(
            text("""
                SELECT DISTINCT warehouse_id
                FROM inventory_balances
                ORDER BY warehouse_id
            """)
        ).scalars()
    ]

    if len(
        ids
    ) == 1:
        return ids[0]

    raise ValueError(
        "Không xác định được kho của chi nhánh."
    )


def approve_purchase_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    if wh is None:
        raise RuntimeError(
            "Không import được warehouse_backoffice."
        )

    uid=actor_id(
        auth
    )

    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    create_func=getattr(
        wh,
        "create_purchase_draft",
        None,
    )

    if not callable(
        create_func
    ):
        raise RuntimeError(
            "Purchase Core chưa có create_purchase_draft."
        )

    purchase=data.get(
        "purchase"
    ) or {}

    lines=purchase.get(
        "lines"
    ) or []

    if not lines:
        raise ValueError(
            "Không có dòng nhập hàng."
        )

    warehouse_id=_resolve_warehouse(
        conn,
        branch_id,
    )

    prepared=[]

    errors=[]

    for index,line in enumerate(
        lines,
        start=1,
    ):

        name=str(
            line.get(
                "ingredient_name"
            )
            or ""
        ).strip()

        qty=line.get(
            "quantity"
        )

        price=line.get(
            "unit_price"
        )

        if not name:
            errors.append(
                f"Dòng {index}: thiếu tên nguyên liệu."
            )
            continue

        if qty is None:
            errors.append(
                f"{name}: thiếu số lượng."
            )
            continue

        if price is None:
            errors.append(
                f"{name}: thiếu đơn giá."
            )
            continue

        ingredient=_resolve_ingredient(
            conn,
            branch_id=branch_id,
            name=name,
        )

        if not ingredient:
            errors.append(
                f"Chưa có nguyên liệu: {name}."
            )
            continue

        try:

            unit_id=_resolve_unit(
                conn,
                ingredient=dict(
                    ingredient
                ),
                unit_name=
                    line.get(
                        "unit"
                    ),
            )

        except Exception as exc:

            errors.append(
                f"{name}: {exc}"
            )

            continue

        prepared.append(
            {
                "name":
                    name,

                "ingredient_id":
                    int(
                        ingredient[
                            "id"
                        ]
                    ),

                "quantity":
                    D(
                        qty
                    ),

                "unit_id":
                    unit_id,

                "unit_price":
                    D(
                        price
                    ),
            }
        )

    if errors:
        raise ValueError(
            "Chưa thể tạo phiếu nhập nháp:\n- "
            +"\n- ".join(
                errors
            )
        )

    results=[]

    for line in prepared:

        result=create_func(
            conn,

            warehouse_id=
                warehouse_id,

            ingredient_id=
                line[
                    "ingredient_id"
                ],

            quantity=
                line[
                    "quantity"
                ],

            unit_id=
                line[
                    "unit_id"
                ],

            unit_price=
                line[
                    "unit_price"
                ],

            supplier_name=
                purchase.get(
                    "supplier_name"
                ),

            invoice_no=
                purchase.get(
                    "invoice_no"
                ),

            note=(
                purchase.get(
                    "note"
                )
                or "Tạo từ THIP AI Data Entry"
            ),

            created_by=
                uid,
        )

        results.append(
            {
                "ingredient":
                    line[
                        "name"
                    ],

                "result":
                    result,
            }
        )

    return {
        "warehouse_id":
            warehouse_id,

        "drafts_created":
            len(
                results
            ),

        "confirmed":
            False,

        "note":
            "AI chỉ tạo Purchase Draft. "
            "Chưa thay đổi tồn kho.",

        "results":
            results,
    }


def recipe_adapter():
    if wh is None:
        return None

    candidates=[
        "create_recipe_version",
        "save_recipe_version",
        "create_recipe",
        "save_recipe",
        "upsert_recipe",
        "replace_recipe",
    ]

    for name in candidates:

        func=getattr(
            wh,
            name,
            None,
        )

        if not callable(
            func
        ):
            continue

        params=set(
            inspect.signature(
                func
            ).parameters
        )

        has_product=bool(
            {
                "product_id",
                "menu_product_id",
            }
            &params
        )

        collection=(
            {
                "items",
                "ingredients",
                "lines",
                "components",
            }
            &params
        )

        if (
            has_product
            and collection
        ):
            return func

    return None


def recipe_approval_supported():
    return bool(
        recipe_adapter()
    )


def _resolve_product(
    conn,
    *,
    branch_id,
    name,
):
    return conn.execute(
        text("""
            SELECT *
            FROM products

            WHERE branch_id=:branch_id
              AND LOWER(name)=LOWER(:name)

            ORDER BY id
            LIMIT 1
        """),
        {
            "branch_id":
                int(
                    branch_id
                ),

            "name":
                str(
                    name
                ).strip(),
        },
    ).mappings().first()


def _resolve_variant(
    conn,
    *,
    product_id,
    name,
):
    if not name:
        return None

    if not _table_exists(
        conn,
        "product_variants",
    ):
        return None

    row=conn.execute(
        text("""
            SELECT *
            FROM product_variants

            WHERE product_id=
                  :product_id

              AND LOWER(name)=
                  LOWER(:name)

            ORDER BY id
            LIMIT 1
        """),
        {
            "product_id":
                int(
                    product_id
                ),

            "name":
                str(
                    name
                ).strip(),
        },
    ).mappings().first()

    return (
        dict(
            row
        )
        if row
        else None
    )


def approve_recipe_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    uid=actor_id(
        auth
    )

    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    func=recipe_adapter()

    if not func:
        raise ValueError(
            "AI đã đọc được công thức nhưng "
            "Recipe Core hiện chưa expose adapter "
            "versioning có cấu trúc items. "
            "Bản nháp được giữ nguyên, không ghi DB."
        )

    recipes=data.get(
        "recipes"
    ) or []

    if not recipes:
        raise ValueError(
            "Không có công thức để duyệt."
        )

    results=[]

    for recipe in recipes:

        product_name=str(
            recipe.get(
                "product_name"
            )
            or ""
        ).strip()

        product=_resolve_product(
            conn,
            branch_id=branch_id,
            name=product_name,
        )

        if not product:
            raise ValueError(
                "Không tìm thấy món: "
                +product_name
            )

        variant=_resolve_variant(
            conn,
            product_id=
                product[
                    "id"
                ],
            name=
                recipe.get(
                    "variant_name"
                ),
        )

        items=[]

        for item in (
            recipe.get(
                "items"
            )
            or []
        ):

            ingredient_name=str(
                item.get(
                    "ingredient_name"
                )
                or ""
            ).strip()

            ingredient=_resolve_ingredient(
                conn,
                branch_id=branch_id,
                name=ingredient_name,
            )

            if not ingredient:
                raise ValueError(
                    "Không tìm thấy nguyên liệu: "
                    +ingredient_name
                )

            if item.get(
                "quantity"
            ) is None:
                raise ValueError(
                    "Thiếu định lượng: "
                    +ingredient_name
                )

            unit_id=_resolve_unit(
                conn,
                ingredient=dict(
                    ingredient
                ),
                unit_name=
                    item.get(
                        "unit"
                    ),
            )

            items.append(
                {
                    "ingredient_id":
                        int(
                            ingredient[
                                "id"
                            ]
                        ),

                    "ingredient_name":
                        ingredient_name,

                    "quantity":
                        D(
                            item[
                                "quantity"
                            ]
                        ),

                    "unit_id":
                        unit_id,

                    "unit":
                        item.get(
                            "unit"
                        ),
                }
            )

        values={
            "actor_user_id":
                uid,

            "user_id":
                uid,

            "created_by":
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

            "menu_product_id":
                int(
                    product[
                        "id"
                    ]
                ),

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

            "items":
                items,

            "ingredients":
                items,

            "lines":
                items,

            "components":
                items,

            "yield_quantity":
                D(
                    recipe.get(
                        "yield_quantity"
                    )
                    or 1
                ),

            "yield_qty":
                D(
                    recipe.get(
                        "yield_quantity"
                    )
                    or 1
                ),

            "note":
                recipe.get(
                    "note"
                )
                or "Tạo từ THIP AI Data Entry",
        }

        result=_call_service(
            func,
            conn,
            values,
        )

        results.append(
            {
                "product":
                    product_name,

                "variant":
                    recipe.get(
                        "variant_name"
                    ),

                "result":
                    result,
            }
        )

    return {
        "recipe_adapter":
            func.__name__,

        "versions_created":
            len(
                results
            ),

        "results":
            results,
    }


def approve_import(
    conn,
    *,
    auth,
    branch_id,
    import_id,
):
    actor=permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    uid=actor_id(
        auth
    )

    row=conn.execute(
        text("""
            SELECT *
            FROM ai_data_imports

            WHERE id=:id
              AND branch_id=:branch_id

            FOR UPDATE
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

    if row[
        "status"
    ] == "APPROVED":

        return {
            "idempotent":
                True,

            "report":
                row[
                    "approval_report"
                ],
        }

    if row[
        "status"
    ] not in {
        "ANALYZED",
        "ERROR",
    }:
        raise ValueError(
            "Bản nháp chưa sẵn sàng để duyệt."
        )

    data=row[
        "normalized_data"
    ]

    if not isinstance(
        data,
        dict,
    ):
        raise ValueError(
            "Chưa có dữ liệu chuẩn hóa."
        )

    kind=str(
        data.get(
            "kind"
        )
        or row[
            "import_kind"
        ]
    ).upper()

    if kind=="MENU":

        report=approve_menu_data(
            conn,
            auth=auth,
            branch_id=branch_id,
            data=data,
        )

    elif kind=="PURCHASE":

        report=approve_purchase_data(
            conn,
            auth=auth,
            branch_id=branch_id,
            data=data,
        )

    elif kind=="RECIPE":

        report=approve_recipe_data(
            conn,
            auth=auth,
            branch_id=branch_id,
            data=data,
        )

    else:

        raise ValueError(
            "Loại dữ liệu chưa hỗ trợ duyệt."
        )

    conn.execute(
        text("""
            UPDATE ai_data_imports

            SET
                status='APPROVED',

                approval_report=
                    CAST(
                        :report
                        AS JSONB
                    ),

                approved_by=
                    :approved_by,

                approved_at=
                    now(),

                updated_at=
                    now()

            WHERE id=:id
        """),
        {
            "id":
                row["id"],

            "approved_by":
                uid,

            "report":
                json.dumps(
                    report,
                    ensure_ascii=False,
                    default=str,
                ),
        },
    )

    _event(
        conn,
        import_id=
            row["id"],
        event_type=
            "APPROVED",
        payload=
            report,
        created_by=
            uid,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "AI_DATA_IMPORT_APPROVED",
        entity_type=
            "ai_data_import",
        entity_id=
            row["id"],
        after={
            "kind":
                kind,

            "report":
                report,
        },
    )

    return {
        "idempotent":
            False,

        "kind":
            kind,

        "report":
            report,
    }


def reject_import(
    conn,
    *,
    auth,
    branch_id,
    import_id,
    reason=None,
):
    actor=permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )

    uid=actor_id(
        auth
    )

    row=conn.execute(
        text("""
            UPDATE ai_data_imports

            SET
                status='REJECTED',

                error_message=
                    :reason,

                rejected_at=
                    now(),

                updated_at=
                    now()

            WHERE id=:id
              AND branch_id=:branch_id

              AND status<>
                  'APPROVED'

            RETURNING *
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

            "reason":
                str(
                    reason
                    or "Người dùng từ chối."
                ),
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không thể từ chối bản này."
        )

    _event(
        conn,
        import_id=
            row["id"],
        event_type=
            "REJECTED",
        payload={
            "reason":
                reason,
        },
        created_by=
            uid,
    )

    audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action=
            "AI_DATA_IMPORT_REJECTED",
        entity_type=
            "ai_data_import",
        entity_id=
            row["id"],
        after={
            "reason":
                reason,
        },
    )

    return dict(
        row
    )


# ======================================================================
# THIP_AI_PRODUCT_SCOPE_FIX_V12
# products schema is not assumed to contain branch_id.
# Scope by branch_id when present, otherwise store_id when present.
# ======================================================================

def _existing_named(
    conn,
    *,
    table,
    branch_id,
    name,
):
    if not table:
        return None

    cols=_columns(
        conn,
        table,
    )

    if not {
        "id",
        "name",
    }.issubset(
        cols
    ):
        return None


    where=[
        "LOWER(name)=LOWER(:name)"
    ]

    params={
        "name":
            str(
                name
            ).strip(),
    }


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

        branch=_branch_store(
            conn,
            branch_id,
        )

        where.append(
            "store_id=:store_id"
        )

        params[
            "store_id"
        ]=int(
            branch[
                "store_id"
            ]
        )


    row=conn.execute(
        text(
            f"""
            SELECT *
            FROM {table}

            WHERE {' AND '.join(where)}

            ORDER BY id
            LIMIT 1
            """
        ),
        params,
    ).mappings().first()


    return (
        dict(row)
        if row
        else None
    )


def _resolve_product(
    conn,
    *,
    branch_id,
    name,
):
    return _existing_named(
        conn,

        table="products",

        branch_id=
            branch_id,

        name=name,
    )


# ======================================================================
# THIP_AI_PURCHASE_CORE_ADAPTER_V13
#
# Exact Warehouse Core:
#
# create_purchase(
#   conn,
#   *,
#   auth,
#   branch_id: int,
#   payload: dict,
# )
#
# Payload:
# ingredient_id
# quantity
# unit_id
# unit_price
# supplier_id
# invoice_no
# note
#
# IMPORTANT:
# Never call confirm_purchase() here.
# ======================================================================


def _resolve_supplier_id_ai(
    conn,
    *,
    branch_id,
    supplier_name,
):
    name=str(
        supplier_name
        or ""
    ).strip()

    if not name:
        return None

    branch=_branch_store(
        conn,
        branch_id,
    )

    return conn.execute(
        text("""
            SELECT id

            FROM suppliers

            WHERE store_id=:store_id
              AND status='active'
              AND LOWER(name)=LOWER(:name)

            ORDER BY id
            LIMIT 1
        """),
        {
            "store_id":
                int(
                    branch[
                        "store_id"
                    ]
                ),

            "name":
                name,
        },
    ).scalar_one_or_none()


def approve_purchase_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    if wh is None:
        raise RuntimeError(
            "Không import được warehouse_backoffice."
        )


    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )


    create_func=getattr(
        wh,
        "create_purchase",
        None,
    )


    if not callable(
        create_func
    ):
        raise RuntimeError(
            "Warehouse Core không có create_purchase."
        )


    purchase=(
        data.get(
            "purchase"
        )
        or {}
    )


    lines=(
        purchase.get(
            "lines"
        )
        or []
    )


    if not lines:
        raise ValueError(
            "Không có dòng nhập hàng."
        )


    supplier_name=str(
        purchase.get(
            "supplier_name"
        )
        or ""
    ).strip()


    supplier_id=_resolve_supplier_id_ai(
        conn,

        branch_id=
            branch_id,

        supplier_name=
            supplier_name,
    )


    warnings=[]


    if (
        supplier_name
        and supplier_id is None
    ):
        warnings.append(
            "AI đọc được nhà cung cấp '"
            +supplier_name
            +"' nhưng THIP chưa có NCC active "
            +"trùng tên. Phiếu nháp sẽ chưa gắn NCC."
        )


    prepared=[]

    errors=[]


    # --------------------------------------------------------------
    # Validate ALL lines first.
    # Do not create half of an invoice then fail later.
    # --------------------------------------------------------------

    for index,line in enumerate(
        lines,
        start=1,
    ):

        ingredient_name=str(
            line.get(
                "ingredient_name"
            )
            or ""
        ).strip()


        quantity=line.get(
            "quantity"
        )


        unit_price=line.get(
            "unit_price"
        )


        unit_name=line.get(
            "unit"
        )


        if not ingredient_name:

            errors.append(
                f"Dòng {index}: thiếu tên nguyên liệu."
            )

            continue


        if quantity is None:

            errors.append(
                f"{ingredient_name}: thiếu số lượng."
            )

            continue


        if unit_price is None:

            errors.append(
                f"{ingredient_name}: thiếu đơn giá."
            )

            continue


        try:

            quantity_value=D(
                quantity
            )

        except Exception:

            errors.append(
                f"{ingredient_name}: số lượng không hợp lệ."
            )

            continue


        try:

            unit_price_value=D(
                unit_price
            )

        except Exception:

            errors.append(
                f"{ingredient_name}: đơn giá không hợp lệ."
            )

            continue


        if quantity_value <= 0:

            errors.append(
                f"{ingredient_name}: số lượng phải lớn hơn 0."
            )

            continue


        if unit_price_value < 0:

            errors.append(
                f"{ingredient_name}: đơn giá không được âm."
            )

            continue


        ingredient=_resolve_ingredient(
            conn,

            branch_id=
                branch_id,

            name=
                ingredient_name,
        )


        if not ingredient:

            errors.append(
                "Chưa có nguyên liệu trong THIP: "
                +ingredient_name
            )

            continue


        try:

            unit_id=_resolve_unit(
                conn,

                ingredient=
                    dict(
                        ingredient
                    ),

                unit_name=
                    unit_name,
            )

        except Exception as exc:

            errors.append(
                ingredient_name
                +": "
                +str(
                    exc
                )
            )

            continue


        prepared.append(
            {
                "ingredient_id":
                    int(
                        ingredient[
                            "id"
                        ]
                    ),

                "ingredient_name":
                    ingredient_name,

                "quantity":
                    quantity_value,

                "unit_id":
                    int(
                        unit_id
                    ),

                "unit":
                    unit_name,

                "unit_price":
                    unit_price_value,
            }
        )


    if errors:

        raise ValueError(
            "Chưa thể tạo phiếu nhập nháp:\n- "
            +"\n- ".join(
                errors
            )
        )


    # --------------------------------------------------------------
    # Create PENDING drafts through existing Warehouse Core.
    # --------------------------------------------------------------

    results=[]


    for line in prepared:

        payload={
            "ingredient_id":
                line[
                    "ingredient_id"
                ],

            "quantity":
                line[
                    "quantity"
                ],

            "unit_id":
                line[
                    "unit_id"
                ],

            "unit_price":
                line[
                    "unit_price"
                ],

            "supplier_id":
                (
                    int(
                        supplier_id
                    )
                    if supplier_id
                    else None
                ),

            "invoice_no":
                str(
                    purchase.get(
                        "invoice_no"
                    )
                    or ""
                ).strip()
                or None,

            "note":
                (
                    str(
                        purchase.get(
                            "note"
                        )
                        or ""
                    ).strip()
                    or
                    "Tạo từ THIP AI Data Entry"
                ),
        }


        result=create_func(
            conn,

            auth=auth,

            branch_id=
                int(
                    branch_id
                ),

            payload=
                payload,
        )


        draft_id=None


        if isinstance(
            result,
            dict,
        ):

            draft_id=(
                result.get(
                    "draft_id"
                )

                or result.get(
                    "id"
                )

                or (
                    result.get(
                        "draft"
                    )
                    or {}
                ).get(
                    "id"
                )
            )


        if draft_id is None:

            raise RuntimeError(
                "Warehouse Core đã tạo phiếu nhưng "
                "không trả về draft_id."
            )


        status=conn.execute(
            text("""
                SELECT status

                FROM purchase_drafts

                WHERE id=:id
            """),
            {
                "id":
                    int(
                        draft_id
                    ),
            },
        ).scalar_one()


        if status != "PENDING":

            raise RuntimeError(
                "AI Purchase chỉ được tạo "
                "phiếu trạng thái PENDING."
            )


        results.append(
            {
                "draft_id":
                    int(
                        draft_id
                    ),

                "ingredient_id":
                    line[
                        "ingredient_id"
                    ],

                "ingredient_name":
                    line[
                        "ingredient_name"
                    ],

                "quantity":
                    str(
                        line[
                            "quantity"
                        ]
                    ),

                "unit":
                    line[
                        "unit"
                    ],

                "unit_price":
                    str(
                        line[
                            "unit_price"
                        ]
                    ),

                "status":
                    status,
            }
        )


    return {
        "drafts_created":
            len(
                results
            ),

        "supplier_name":
            supplier_name
            or None,

        "supplier_id":
            (
                int(
                    supplier_id
                )
                if supplier_id
                else None
            ),

        "confirmed":
            False,

        "inventory_changed":
            False,

        "warnings":
            warnings,

        "note":
            "AI chỉ tạo purchase_drafts PENDING. "
            "Không gọi confirm_purchase.",

        "results":
            results,
    }


# ======================================================================
# THIP_AI_SNAPSHOT_SCOPE_FIX_V15
#
# products belongs to store_id in current THIP schema.
# Never assume branch_id exists.
# ======================================================================

def _snapshot_names(
    conn,
    branch_id,
):
    branch=_branch_store(
        conn,
        branch_id,
    )


    result={
        "existing_products":[],
        "existing_ingredients":[],
        "existing_categories":[],
        "existing_units":[],
    }


    # ------------------------------------------------------------------
    # PRODUCTS
    # ------------------------------------------------------------------

    if _table_exists(
        conn,
        "products",
    ):

        cols=_columns(
            conn,
            "products",
        )


        where=[]

        params={}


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
            ]=int(
                branch[
                    "store_id"
                ]
            )


        where_sql=(
            " WHERE "
            +" AND ".join(
                where
            )
            if where
            else ""
        )


        result[
            "existing_products"
        ]=[
            dict(x)

            for x in conn.execute(
                text(
                    """
                    SELECT
                        id,
                        name

                    FROM products
                    """
                    +where_sql+
                    """
                    ORDER BY name
                    LIMIT 500
                    """
                ),
                params,
            ).mappings()
        ]


    # ------------------------------------------------------------------
    # INGREDIENTS
    # ------------------------------------------------------------------

    if _table_exists(
        conn,
        "ingredients",
    ):

        cols=_columns(
            conn,
            "ingredients",
        )


        where=[]

        params={}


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
            ]=int(
                branch[
                    "store_id"
                ]
            )


        where_sql=(
            " WHERE "
            +" AND ".join(
                where
            )
            if where
            else ""
        )


        result[
            "existing_ingredients"
        ]=[
            dict(x)

            for x in conn.execute(
                text(
                    """
                    SELECT
                        id,
                        name

                    FROM ingredients
                    """
                    +where_sql+
                    """
                    ORDER BY name
                    LIMIT 500
                    """
                ),
                params,
            ).mappings()
        ]


    # ------------------------------------------------------------------
    # CATEGORIES
    # ------------------------------------------------------------------

    cat_table=_category_table(
        conn
    )


    if cat_table:

        cols=_columns(
            conn,
            cat_table,
        )


        where=[]

        params={}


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
            ]=int(
                branch[
                    "store_id"
                ]
            )


        where_sql=(
            " WHERE "
            +" AND ".join(
                where
            )
            if where
            else ""
        )


        result[
            "existing_categories"
        ]=[
            dict(x)

            for x in conn.execute(
                text(
                    f"""
                    SELECT
                        id,
                        name

                    FROM {cat_table}
                    {where_sql}

                    ORDER BY name
                    LIMIT 300
                    """
                ),
                params,
            ).mappings()
        ]


    # ------------------------------------------------------------------
    # UNITS
    # ------------------------------------------------------------------

    unit_table=_fk_target_table(
        conn,

        table_name=
            "purchase_drafts",

        column_name=
            "unit_id",
    )


    if (
        unit_table
        and _table_exists(
            conn,
            unit_table,
        )
    ):

        cols=_columns(
            conn,
            unit_table,
        )


        fields=[
            "id"
        ]


        for field in (
            "code",
            "name",
            "symbol",
        ):

            if field in cols:

                fields.append(
                    field
                )


        result[
            "existing_units"
        ]=[
            dict(x)

            for x in conn.execute(
                text(
                    f"""
                    SELECT
                        {','.join(fields)}

                    FROM {unit_table}

                    ORDER BY id
                    LIMIT 300
                    """
                )
            ).mappings()
        ]


    return result


# ======================================================================
# THIP_AI_SAFE_MENU_APPROVAL_V16
#
# AI may fail to read some prices from a menu image.
#
# Policy:
# - Never invent a price.
# - Valid priced products may be approved.
# - Missing/invalid-price products are skipped and reported.
# - Do not create empty categories that contain only skipped products.
# ======================================================================

import copy as _thip_ai_copy


_thip_ai_approve_menu_original_v16 = approve_menu_data


def approve_menu_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    source=_thip_ai_copy.deepcopy(
        data
    )


    menu=source.get(
        "menu"
    ) or {}


    categories=menu.get(
        "categories"
    ) or []


    clean_categories=[]

    skipped=[]


    for category in categories:

        category_name=str(
            category.get(
                "name"
            )
            or ""
        ).strip()


        products=category.get(
            "products"
        ) or []


        clean_products=[]


        for product in products:

            name=str(
                product.get(
                    "name"
                )
                or ""
            ).strip()


            price=product.get(
                "price"
            )


            if not name:

                skipped.append({
                    "category":
                        category_name
                        or None,

                    "name":
                        None,

                    "reason":
                        "Thiếu tên món",
                })

                continue


            if (
                price is None
                or (
                    isinstance(
                        price,
                        str,
                    )
                    and not price.strip()
                )
            ):

                skipped.append({
                    "category":
                        category_name
                        or None,

                    "name":
                        name,

                    "reason":
                        "AI không đọc được giá",
                })

                continue


            try:

                price_value=D(
                    price
                )

            except Exception:

                skipped.append({
                    "category":
                        category_name
                        or None,

                    "name":
                        name,

                    "value":
                        str(
                            price
                        ),

                    "reason":
                        "Giá không hợp lệ",
                })

                continue


            if price_value < 0:

                skipped.append({
                    "category":
                        category_name
                        or None,

                    "name":
                        name,

                    "value":
                        str(
                            price
                        ),

                    "reason":
                        "Giá âm",
                })

                continue


            clean_product=dict(
                product
            )

            clean_product[
                "price"
            ]=price_value


            clean_products.append(
                clean_product
            )


        # Do not create empty categories
        # that only contained unreadable products.
        if clean_products:

            clean_category=dict(
                category
            )

            clean_category[
                "products"
            ]=clean_products


            clean_categories.append(
                clean_category
            )


    valid_product_count=sum(
        len(
            x.get(
                "products"
            )
            or []
        )

        for x in clean_categories
    )


    if valid_product_count <= 0:

        raise ValueError(
            "AI chưa đọc được giá hợp lệ "
            "cho món nào. "
            "Hãy chỉnh giá trong bản nháp "
            "trước khi duyệt."
        )


    source.setdefault(
        "menu",
        {}
    )


    source[
        "menu"
    ][
        "categories"
    ]=clean_categories


    report=_thip_ai_approve_menu_original_v16(
        conn,

        auth=auth,

        branch_id=branch_id,

        data=source,
    )


    if not isinstance(
        report,
        dict,
    ):
        report={
            "result":
                report
        }


    warnings=report.setdefault(
        "warnings",
        []
    )


    for item in skipped:

        text=(
            "Bỏ qua"
            +" ["
            +str(
                item.get(
                    "category"
                )
                or "Không nhóm"
            )
            +"] "
            +str(
                item.get(
                    "name"
                )
                or "(không tên)"
            )
            +": "
            +str(
                item.get(
                    "reason"
                )
            )
        )


        warnings.append(
            text
        )


    report[
        "skipped_products"
    ]=skipped


    report[
        "valid_products_processed"
    ]=valid_product_count


    report[
        "skipped_product_count"
    ]=len(
        skipped
    )


    return report


# ======================================================================
# THIP_AI_RECIPE_PUBLISH_ADAPTER_V17
#
# Exact Warehouse Core:
#
# publish_recipe(
#     conn,
#     *,
#     auth,
#     branch_id: int,
#     payload: dict,
# )
#
# payload:
# {
#   product_id,
#   variant_id?,
#   recipe_name?,
#   reason?,
#   items: [
#     {
#       ingredient_id,
#       unit_id,
#       quantity,
#       waste_percent
#     }
#   ]
# }
#
# Policy:
# - Never invent quantity/unit/ingredient.
# - Publish only complete recipes.
# - Invalid/incomplete recipes are skipped and reported.
# - Never alter inventory here.
# ======================================================================


def recipe_adapter():

    if wh is None:
        return None

    func=getattr(
        wh,
        "publish_recipe",
        None,
    )

    return (
        func
        if callable(func)
        else None
    )


def recipe_approval_supported():

    return bool(
        recipe_adapter()
    )


def approve_recipe_data(
    conn,
    *,
    auth,
    branch_id,
    data,
):
    permit(
        conn,
        auth=auth,
        branch_id=branch_id,
        permission=
            "ai.data_entry.approve",
    )


    publish=recipe_adapter()


    if not publish:

        raise ValueError(
            "Recipe Core chưa có publish_recipe."
        )


    recipes=data.get(
        "recipes"
    ) or []


    if not isinstance(
        recipes,
        list,
    ) or not recipes:

        raise ValueError(
            "Không có công thức để duyệt."
        )


    published=[]

    skipped=[]


    for index,recipe in enumerate(
        recipes,
        start=1,
    ):

        errors=[]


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


        if not product_name:

            skipped.append({
                "index":
                    index,

                "product_name":
                    None,

                "reasons":[
                    "Thiếu tên món"
                ],
            })

            continue


        product=_resolve_product(
            conn,
            branch_id=branch_id,
            name=product_name,
        )


        if not product:

            skipped.append({
                "index":
                    index,

                "product_name":
                    product_name,

                "reasons":[
                    "Không tìm thấy món trong Menu THIP"
                ],
            })

            continue


        variant_id=None


        if variant_name:

            variant=_resolve_variant(
                conn,
                product_id=
                    product[
                        "id"
                    ],
                name=
                    variant_name,
            )


            if not variant:

                errors.append(
                    "Không tìm thấy size/biến thể '"
                    +variant_name
                    +"'"
                )

            else:

                variant_id=int(
                    variant[
                        "id"
                    ]
                )


        raw_items=recipe.get(
            "items"
        ) or []


        if not isinstance(
            raw_items,
            list,
        ) or not raw_items:

            errors.append(
                "Công thức không có nguyên liệu"
            )


        prepared=[]


        for item_index,item in enumerate(
            raw_items,
            start=1,
        ):

            ingredient_name=str(
                item.get(
                    "ingredient_name"
                )
                or ""
            ).strip()


            unit_name=str(
                item.get(
                    "unit"
                )
                or ""
            ).strip()


            quantity=item.get(
                "quantity"
            )


            if not ingredient_name:

                errors.append(
                    f"Dòng {item_index}: thiếu tên nguyên liệu"
                )

                continue


            if quantity is None:

                errors.append(
                    ingredient_name
                    +": thiếu định lượng"
                )

                continue


            try:

                quantity_value=D(
                    quantity
                )

            except Exception:

                errors.append(
                    ingredient_name
                    +": định lượng không hợp lệ"
                )

                continue


            if quantity_value <= 0:

                errors.append(
                    ingredient_name
                    +": định lượng phải lớn hơn 0"
                )

                continue


            # Unit is mandatory for AI import.
            # Do not assume base unit when AI could not read it.
            if not unit_name:

                errors.append(
                    ingredient_name
                    +": thiếu đơn vị"
                )

                continue


            ingredient=_resolve_ingredient(
                conn,
                branch_id=branch_id,
                name=ingredient_name,
            )


            if not ingredient:

                errors.append(
                    "Chưa có nguyên liệu trong THIP: "
                    +ingredient_name
                )

                continue


            if (
                "is_active"
                in ingredient
                and not ingredient[
                    "is_active"
                ]
            ):

                errors.append(
                    "Nguyên liệu đang tắt: "
                    +ingredient_name
                )

                continue


            try:

                unit_id=_resolve_unit(
                    conn,
                    ingredient=
                        dict(
                            ingredient
                        ),
                    unit_name=
                        unit_name,
                )

            except Exception as exc:

                errors.append(
                    ingredient_name
                    +": "
                    +str(
                        exc
                    )
                )

                continue


            waste_raw=item.get(
                "waste_percent",
                0,
            )


            try:

                waste=D(
                    waste_raw
                    if waste_raw is not None
                    else 0
                )

            except Exception:

                errors.append(
                    ingredient_name
                    +": hao hụt không hợp lệ"
                )

                continue


            if (
                waste < 0
                or waste >= 100
            ):

                errors.append(
                    ingredient_name
                    +": hao hụt phải từ 0 đến dưới 100%"
                )

                continue


            prepared.append({
                "ingredient_id":
                    int(
                        ingredient[
                            "id"
                        ]
                    ),

                "ingredient_name":
                    ingredient_name,

                "unit_id":
                    int(
                        unit_id
                    ),

                "unit":
                    unit_name,

                "quantity":
                    quantity_value,

                "waste_percent":
                    waste,
            })


        # Any bad ingredient invalidates the whole recipe.
        # Never publish a truncated recipe.
        if errors:

            skipped.append({
                "index":
                    index,

                "product_id":
                    int(
                        product[
                            "id"
                        ]
                    ),

                "product_name":
                    product_name,

                "variant_name":
                    variant_name
                    or None,

                "reasons":
                    errors,
            })

            continue


        payload={
            "product_id":
                int(
                    product[
                        "id"
                    ]
                ),

            "variant_id":
                variant_id,

            "recipe_name":
                (
                    str(
                        recipe.get(
                            "recipe_name"
                        )
                        or ""
                    ).strip()
                    or
                    "Công thức "
                    +product_name
                ),

            "reason":
                "Xuất bản từ THIP AI Data Entry",

            "items":[
                {
                    "ingredient_id":
                        x[
                            "ingredient_id"
                        ],

                    "unit_id":
                        x[
                            "unit_id"
                        ],

                    "quantity":
                        x[
                            "quantity"
                        ],

                    "waste_percent":
                        x[
                            "waste_percent"
                        ],
                }

                for x in prepared
            ],
        }


        try:

            result=publish(
                conn,
                auth=auth,
                branch_id=
                    int(
                        branch_id
                    ),
                payload=
                    payload,
            )


        except ValueError as exc:

            skipped.append({
                "index":
                    index,

                "product_id":
                    int(
                        product[
                            "id"
                        ]
                    ),

                "product_name":
                    product_name,

                "variant_name":
                    variant_name
                    or None,

                "reasons":[
                    str(
                        exc
                    )
                ],
            })

            continue


        published.append({
            "product_id":
                int(
                    product[
                        "id"
                    ]
                ),

            "product_name":
                product_name,

            "variant_id":
                variant_id,

            "variant_name":
                variant_name
                or None,

            "recipe_id":
                int(
                    result[
                        "recipe_id"
                    ]
                ),

            "recipe_version_id":
                int(
                    result[
                        "recipe_version_id"
                    ]
                ),

            "version_no":
                int(
                    result[
                        "version_no"
                    ]
                ),

            "item_count":
                len(
                    prepared
                ),

            "items":[
                {
                    "ingredient_id":
                        x[
                            "ingredient_id"
                        ],

                    "ingredient_name":
                        x[
                            "ingredient_name"
                        ],

                    "quantity":
                        str(
                            x[
                                "quantity"
                            ]
                        ),

                    "unit":
                        x[
                            "unit"
                        ],

                    "unit_id":
                        x[
                            "unit_id"
                        ],
                }

                for x in prepared
            ],
        })


    if not published:

        preview=[]

        for item in skipped[:12]:

            preview.append(
                str(
                    item.get(
                        "product_name"
                    )
                    or "Không rõ món"
                )
                +": "
                +"; ".join(
                    item.get(
                        "reasons"
                    )
                    or []
                )
            )


        raise ValueError(
            "Chưa có công thức nào đủ điều kiện để xuất bản.\n- "
            +"\n- ".join(
                preview
            )
        )


    return {
        "published_recipes":
            published,

        "published_count":
            len(
                published
            ),

        "skipped_recipes":
            skipped,

        "skipped_count":
            len(
                skipped
            ),

        "inventory_changed":
            False,

        "note":
            "Chỉ công thức đầy đủ mới được publish. "
            "Không thay đổi tồn kho.",
    }
