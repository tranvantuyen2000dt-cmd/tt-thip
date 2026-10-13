from sqlalchemy import text
from fastapi import HTTPException


def create_capture_session(
    conn,
    branch_id: int,
    warehouse_id: int,
    capture_type: str,
    source: str,
    user_id: int | None = None,
    telegram_chat_id: str | None = None,
    telegram_message_id: str | None = None,
):
    capture_type = capture_type.lower()

    if capture_type not in {"in", "out", "stock_count"}:
        raise HTTPException(400, "capture_type phải là in, out hoặc stock_count")

    warehouse = conn.execute(
        text("""
            SELECT id
            FROM warehouses
            WHERE id=:warehouse_id
              AND branch_id=:branch_id
              AND is_active=true
        """),
        {
            "warehouse_id": warehouse_id,
            "branch_id": branch_id,
        },
    ).scalar_one_or_none()

    if not warehouse:
        raise HTTPException(404, "Không tìm thấy kho thuộc chi nhánh này")

    session_id = conn.execute(
        text("""
            INSERT INTO inventory_capture_sessions (
                branch_id,
                warehouse_id,
                capture_type,
                source,
                telegram_chat_id,
                telegram_message_id,
                status,
                created_by
            )
            VALUES (
                :branch_id,
                :warehouse_id,
                :capture_type,
                :source,
                :telegram_chat_id,
                :telegram_message_id,
                'processing',
                :user_id
            )
            RETURNING id
        """),
        {
            "branch_id": branch_id,
            "warehouse_id": warehouse_id,
            "capture_type": capture_type,
            "source": source,
            "telegram_chat_id": telegram_chat_id,
            "telegram_message_id": telegram_message_id,
            "user_id": user_id,
        },
    ).scalar_one()

    return session_id


def create_ai_detection(
    conn,
    capture_session_id: int,
    ingredient_id: int | None,
    detected_name: str | None,
    detected_quantity,
    detected_unit_id: int | None,
    confidence,
    raw_ai_data=None,
):
    session_exists = conn.execute(
        text("""
            SELECT id
            FROM inventory_capture_sessions
            WHERE id=:session_id
        """),
        {"session_id": capture_session_id},
    ).scalar_one_or_none()

    if not session_exists:
        raise HTTPException(404, "Không tìm thấy capture session")

    detection_id = conn.execute(
        text("""
            INSERT INTO inventory_ai_detections (
                capture_session_id,
                ingredient_id,
                detected_name,
                detected_quantity,
                detected_unit_id,
                confidence,
                raw_ai_data,
                status
            )
            VALUES (
                :capture_session_id,
                :ingredient_id,
                :detected_name,
                :detected_quantity,
                :detected_unit_id,
                :confidence,
                CAST(:raw_ai_data AS JSON),
                'pending'
            )
            RETURNING id
        """),
        {
            "capture_session_id": capture_session_id,
            "ingredient_id": ingredient_id,
            "detected_name": detected_name,
            "detected_quantity": detected_quantity,
            "detected_unit_id": detected_unit_id,
            "confidence": confidence,
            "raw_ai_data": raw_ai_data or "{}",
        },
    ).scalar_one()

    return detection_id


def list_pending_detections(conn, warehouse_id: int):
    rows = conn.execute(
        text("""
            SELECT
                d.id,
                d.detected_name,
                d.detected_quantity,
                d.confidence,
                d.status,
                i.id AS ingredient_id,
                i.name AS ingredient_name,
                u.id AS unit_id,
                u.code AS unit_code,
                s.capture_type,
                s.source,
                s.created_at
            FROM inventory_ai_detections d
            JOIN inventory_capture_sessions s
              ON s.id=d.capture_session_id
            LEFT JOIN ingredients i
              ON i.id=d.ingredient_id
            LEFT JOIN units u
              ON u.id=d.detected_unit_id
            WHERE s.warehouse_id=:warehouse_id
              AND d.status='pending'
            ORDER BY d.id DESC
        """),
        {"warehouse_id": warehouse_id},
    ).mappings().all()

    return [dict(r) for r in rows]
