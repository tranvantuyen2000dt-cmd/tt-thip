import base64
import json
import os
from pathlib import Path

from openai import OpenAI
from sqlalchemy import text

client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


def _image_to_data_url(path: str) -> str:
    p = Path(path)
    mime = "image/jpeg"
    if p.suffix.lower() == ".png":
        mime = "image/png"

    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _inventory_catalog(conn, store_id: int):
    rows = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                i.sku,
                u.id AS base_unit_id,
                u.code AS base_unit_code
            FROM ingredients i
            JOIN units u ON u.id=i.base_unit_id
            WHERE i.store_id=:store_id
              AND i.is_active=true
            ORDER BY i.name
        """),
        {"store_id": store_id},
    ).mappings().all()

    aliases = conn.execute(
        text("""
            SELECT
                ia.ingredient_id,
                ia.alias
            FROM ingredient_aliases ia
            JOIN ingredients i ON i.id=ia.ingredient_id
            WHERE i.store_id=:store_id
        """),
        {"store_id": store_id},
    ).mappings().all()

    alias_map = {}
    for row in aliases:
        alias_map.setdefault(row["ingredient_id"], []).append(row["alias"])

    out = []
    for r in rows:
        out.append({
            "ingredient_id": r["id"],
            "name": r["name"],
            "sku": r["sku"],
            "base_unit_id": r["base_unit_id"],
            "base_unit_code": r["base_unit_code"],
            "aliases": alias_map.get(r["id"], []),
        })

    return out


def analyze_inventory_image(conn, image_id: int):
    row = conn.execute(
        text("""
            SELECT
                img.id AS image_id,
                img.file_path,
                s.id AS capture_session_id,
                s.branch_id,
                s.warehouse_id,
                s.capture_type,
                b.store_id
            FROM inventory_capture_images img
            JOIN inventory_capture_sessions s
              ON s.id=img.capture_session_id
            JOIN branches b
              ON b.id=s.branch_id
            WHERE img.id=:image_id
        """),
        {"image_id": image_id},
    ).mappings().first()

    if not row:
        raise ValueError("Không tìm thấy ảnh")

    catalog = _inventory_catalog(conn, row["store_id"])

    prompt = """
Bạn là AI kiểm kê kho F&B.

Nhiệm vụ:
1. Quan sát ảnh.
2. Chỉ chọn nguyên liệu nếu có bằng chứng đủ rõ rằng vật thể trong ảnh khớp với danh mục được cung cấp.
3. Tuyệt đối không cố gán một vật thể không liên quan vào nguyên liệu.
4. Nếu ảnh là thiết bị điện, đồ gia dụng, vật không phải nguyên liệu hoặc không có item phù hợp, trả matched=false.
5. Nếu thấy sản phẩm nhưng không chắc số lượng, quantity=null.
6. confidence từ 0 đến 1.

Trả JSON duy nhất theo mẫu:
{
  "matched": true,
  "ingredient_id": 1,
  "detected_name": "...",
  "quantity": 2,
  "unit_code": "CHAI",
  "product_confidence": 0.98,
  "quantity_confidence": 0.82,
  "reason": "..."
}

Quy tắc số lượng:
- Chỉ đếm những đơn vị nhìn thấy rõ trong ảnh.
- Nếu vật thể bị che khuất, xếp chồng hoặc không thể đếm chắc chắn thì quantity=null.
- Không suy đoán số lượng dựa trên kích thước hộp/thùng.
- quantity_confidence phản ánh riêng độ chắc chắn về số lượng.

Hoặc:
{
  "matched": false,
  "ingredient_id": null,
  "detected_name": "...",
  "quantity": null,
  "unit_code": null,
  "product_confidence": 0.99,
  "quantity_confidence": 0,
  "reason": "Không thuộc danh mục nguyên liệu"
}
"""

    response = client.responses.create(
        model="gpt-4.1-mini",
        input=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": prompt + "\n\nDANH MỤC KHO:\n" + json.dumps(
                            catalog,
                            ensure_ascii=False
                        ),
                    },
                    {
                        "type": "input_image",
                        "image_url": _image_to_data_url(row["file_path"]),
                    },
                ],
            }
        ],
    )

    raw = response.output_text.strip()

    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.startswith("json"):
            raw = raw[4:].strip()

    data = json.loads(raw)

    return {
        "capture_session_id": row["capture_session_id"],
        "image_id": row["image_id"],
        "capture_type": row["capture_type"],
        "result": data,
    }
