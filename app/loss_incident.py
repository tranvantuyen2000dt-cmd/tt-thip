import json
from sqlalchemy import text


def upsert_loss_incident(
    conn,
    *,
    branch_id: int,
    warehouse_id: int,
    shift_id: int,
    business_date,
    row: dict,
    ai_summary: str | None = None,
    evidence: list | None = None,
    created_by: int | None = None,
):
    """
    Tạo/cập nhật hồ sơ hao hụt của:
    warehouse + shift + business_date + ingredient.

    Không tạo hồ sơ trùng khi người dùng xác nhận/chốt ca lại.
    Không tự thay đổi trạng thái xử lý của hồ sơ cũ.
    """

    evidence = evidence or []

    result = conn.execute(
        text("""
            INSERT INTO loss_incidents (
                branch_id,
                warehouse_id,
                shift_id,
                business_date,
                ingredient_id,

                opening_quantity,
                inventory_in,
                closing_quantity,

                actual_usage,
                theoretical_usage,
                variance_quantity,
                variance_percent,

                severity,
                status,

                ai_summary,
                evidence_json,

                created_by,
                created_at,
                updated_at
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :shift_id,
                :business_date,
                :ingredient_id,

                :opening_quantity,
                :inventory_in,
                :closing_quantity,

                :actual_usage,
                :theoretical_usage,
                :variance_quantity,
                :variance_percent,

                :severity,
                'OPEN',

                :ai_summary,
                CAST(:evidence_json AS JSONB),

                :created_by,
                now(),
                now()
            )

            ON CONFLICT (
                warehouse_id,
                shift_id,
                business_date,
                ingredient_id
            )
            DO UPDATE SET
                opening_quantity=EXCLUDED.opening_quantity,
                inventory_in=EXCLUDED.inventory_in,
                closing_quantity=EXCLUDED.closing_quantity,

                actual_usage=EXCLUDED.actual_usage,
                theoretical_usage=EXCLUDED.theoretical_usage,
                variance_quantity=EXCLUDED.variance_quantity,
                variance_percent=EXCLUDED.variance_percent,

                severity=EXCLUDED.severity,

                ai_summary=COALESCE(
                    EXCLUDED.ai_summary,
                    loss_incidents.ai_summary
                ),

                evidence_json=CASE
                    WHEN EXCLUDED.evidence_json <> '[]'::jsonb
                    THEN EXCLUDED.evidence_json
                    ELSE loss_incidents.evidence_json
                END,

                updated_at=now()

            RETURNING
                id,
                branch_id,
                warehouse_id,
                shift_id,
                business_date,
                ingredient_id,
                actual_usage,
                theoretical_usage,
                variance_quantity,
                variance_percent,
                severity,
                status,
                ai_summary,
                evidence_json,
                resolution_code,
                resolution_note,
                created_at,
                updated_at
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "shift_id": shift_id,
            "business_date": business_date,
            "ingredient_id": row["ingredient_id"],

            "opening_quantity": row.get("opening_quantity"),
            "inventory_in": row.get("inventory_in"),
            "closing_quantity": row.get("closing_quantity"),

            "actual_usage": row.get("actual_usage", 0),
            "theoretical_usage": row.get(
                "theoretical_usage",
                0,
            ),
            "variance_quantity": row.get(
                "variance_quantity",
                0,
            ),
            "variance_percent": row.get(
                "variance_percent"
            ),

            "severity": row["severity"],
            "ai_summary": ai_summary,
            "evidence_json": json.dumps(
                evidence,
                ensure_ascii=False,
                default=str,
            ),
            "created_by": created_by,
        },
    ).mappings().one()

    return dict(result)
