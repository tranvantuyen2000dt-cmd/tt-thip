from sqlalchemy import text


STATUS_LABELS = {
    "OPEN": "Đang mở",
    "REVIEWED": "Đã kiểm tra",
    "EXPLAINED": "Đã xác nhận nguyên nhân",
    "DISMISSED": "Đã bỏ cảnh báo",
}

REASON_LABELS = {
    "PHA_THU": "Pha thử",
    "DO_HONG": "Đổ / hư",
    "SAI_DINH_LUONG": "Sai định lượng",
    "XUAT_NGOAI_DON": "Xuất ngoài đơn",
    "SAI_KIEM_KE": "Sai kiểm kê",
    "KHAC": "Khác",
}


def list_incidents(
    conn,
    *,
    branch_id: int,
    business_date=None,
    status=None,
    limit: int = 20,
):
    sql = """
        SELECT
            li.id,
            li.business_date,
            ws.name AS shift_name,
            i.name AS ingredient_name,
            u.code AS unit_code,

            li.actual_usage,
            li.theoretical_usage,
            li.variance_quantity,
            li.variance_percent,

            li.severity,
            li.status,
            li.resolution_code,
            li.resolution_note,
            li.created_at,
            li.updated_at

        FROM loss_incidents li

        LEFT JOIN work_shifts ws
          ON ws.id=li.shift_id

        JOIN ingredients i
          ON i.id=li.ingredient_id

        JOIN units u
          ON u.id=i.base_unit_id

        WHERE li.branch_id=:branch_id
    """

    params = {
        "branch_id": branch_id,
        "limit": limit,
    }

    if business_date is not None:
        sql += """
            AND li.business_date=:business_date
        """
        params["business_date"] = business_date

    if status is not None:
        sql += """
            AND li.status=:status
        """
        params["status"] = status

    sql += """
        ORDER BY
            li.business_date DESC,
            CASE li.severity
                WHEN 'RED' THEN 1
                WHEN 'ORANGE' THEN 2
                WHEN 'YELLOW' THEN 3
                ELSE 4
            END,
            li.id DESC
        LIMIT :limit
    """

    rows = conn.execute(
        text(sql),
        params,
    ).mappings().all()

    return [dict(x) for x in rows]


def incident_summary(rows):
    total = len(rows)

    counts = {
        "RED": 0,
        "ORANGE": 0,
        "YELLOW": 0,
        "GREEN": 0,
    }

    open_count = 0

    for row in rows:
        sev = row["severity"]

        if sev in counts:
            counts[sev] += 1

        if row["status"] in (
            "OPEN",
            "REVIEWED",
            "EXPLAINED",
        ):
            open_count += 1

    return {
        "total": total,
        "open": open_count,
        **counts,
    }
