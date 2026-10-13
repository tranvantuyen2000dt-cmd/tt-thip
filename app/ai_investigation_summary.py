import json
import os

from openai import OpenAI


client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


def summarize_investigation(data: dict) -> str:
    evidence = []

    for ev in data.get("evidence", []):
        evidence.append({
            "type": ev.get("type"),
            "quantity": (
                str(ev.get("quantity"))
                if ev.get("quantity") is not None
                else None
            ),
            "confidence": (
                str(ev.get("confidence"))
                if ev.get("confidence") is not None
                else None
            ),
            "description": ev.get("description"),
        })

    payload = {
        "ingredient_name": data.get("ingredient_name"),
        "unit_code": data.get("unit_code") or "ML",
        "severity": data.get("severity"),
        "actual_usage": data.get("actual_usage"),
        "theoretical_usage": data.get("theoretical_usage"),
        "variance_quantity": data.get("variance_quantity"),
        "backend_conclusion": data.get("conclusion"),
        "evidence": evidence,
    }

    prompt = """
Bạn là THIP Control AI chuyên phân tích chênh lệch nguyên liệu F&B.

QUY TẮC:
- Chỉ sử dụng dữ liệu backend được cung cấp.
- Không tự bịa nguyên nhân.
- Không kết luận nhân viên làm sai, lấy cắp hoặc gây thất thoát.
- Phải phân biệt rõ dữ liệu đã xác nhận và phần chưa đủ bằng chứng.
- Không tự tính lại số liệu backend.\n- Khi nhắc số lượng phải dùng đúng unit_code backend cung cấp, ví dụ ML phải viết là ml.
- Nếu chưa đủ dữ liệu để xác định nguyên nhân, phải nói rõ.
- Viết tiếng Việt ngắn gọn, dễ hiểu cho chủ quán.

Trả theo cấu trúc:

NHẬN ĐỊNH:
...

BẰNG CHỨNG CHÍNH:
- ...
- ...

CẦN KIỂM TRA TIẾP:
- ...
"""

    response = client.responses.create(
        model="gpt-4.1-mini",
        input=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": (
                            prompt
                            + "\n\nDỮ LIỆU BACKEND:\n"
                            + json.dumps(
                                payload,
                                ensure_ascii=False
                            )
                        ),
                    }
                ],
            }
        ],
    )

    return response.output_text.strip()
