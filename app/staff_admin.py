import json

from sqlalchemy import text

from app.identity import (
    issue_link_token,
)


def _json(value):
    if value is None:
        return None

    return json.dumps(
        value,
        ensure_ascii=False,
        default=str,
    )


def _actor(conn, actor_user_id: int):
    row = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:id
        """),
        {
            "id": actor_user_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Không tìm thấy tài khoản thực hiện."
        )

    if row["status"] != "active":
        raise PermissionError(
            "Tài khoản thực hiện đang bị khóa."
        )

    return row


def _require_permission(
    conn,
    *,
    actor_user_id: int,
    permission_code: str,
):
    actor = _actor(
        conn,
        actor_user_id,
    )

    allowed = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM user_roles ur
                JOIN roles r
                  ON r.id=ur.role_id
                JOIN role_permissions rp
                  ON rp.role_id=r.id
                JOIN permissions p
                  ON p.id=rp.permission_id
                WHERE ur.user_id=:user_id
                  AND p.code=:permission
            )
        """),
        {
            "user_id":
                actor_user_id,
            "permission":
                permission_code,
        },
    ).scalar_one()

    if not allowed:
        raise PermissionError(
            "Tài khoản không có quyền "
            + permission_code
        )

    return actor


def _audit(
    conn,
    *,
    actor,
    action: str,
    entity_type: str,
    entity_id,
    branch_id=None,
    before=None,
    after=None,
):
    conn.execute(
        text("""
            INSERT INTO audit_logs (
                organization_id,
                branch_id,
                user_id,
                action,
                entity_type,
                entity_id,
                before_data,
                after_data
            )
            VALUES (
                :organization_id,
                :branch_id,
                :user_id,
                :action,
                :entity_type,
                :entity_id,
                CAST(:before_data AS JSON),
                CAST(:after_data AS JSON)
            )
        """),
        {
            "organization_id":
                actor["organization_id"],
            "branch_id":
                branch_id,
            "user_id":
                actor["id"],
            "action":
                action,
            "entity_type":
                entity_type,
            "entity_id":
                str(entity_id),
            "before_data":
                _json(before),
            "after_data":
                _json(after),
        },
    )


def _validate_branch(
    conn,
    branch_id,
):
    if branch_id is None:
        return None

    row = conn.execute(
        text("""
            SELECT
                id,
                name
            FROM branches
            WHERE id=:id
        """),
        {
            "id": branch_id,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            f"Không tìm thấy chi nhánh #{branch_id}."
        )

    return row


def _role(
    conn,
    *,
    organization_id: int,
    role_code: str,
):
    code = role_code.strip().upper()

    row = conn.execute(
        text("""
            SELECT
                id,
                code,
                name
            FROM roles
            WHERE organization_id=:organization_id
              AND code=:code
        """),
        {
            "organization_id":
                organization_id,
            "code":
                code,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Vai trò không hợp lệ: "
            + code
        )

    return row


def create_staff(
    conn,
    *,
    actor_user_id: int,
    full_name: str,
    phone=None,
    role_code: str,
    branch_id=None,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    name = (
        full_name or ""
    ).strip()

    if len(name) < 2:
        raise ValueError(
            "Tên nhân viên không hợp lệ."
        )

    phone = (
        (phone or "").strip()
        or None
    )

    branch = _validate_branch(
        conn,
        branch_id,
    )

    role = _role(
        conn,
        organization_id=
            actor["organization_id"],
        role_code=
            role_code,
    )

    if phone:
        existing = conn.execute(
            text("""
                SELECT id
                FROM users
                WHERE organization_id=:org
                  AND phone=:phone
                LIMIT 1
            """),
            {
                "org":
                    actor["organization_id"],
                "phone":
                    phone,
            },
        ).scalar_one_or_none()

        if existing:
            raise ValueError(
                "Số điện thoại đã thuộc "
                f"THIP User #{existing}."
            )

    user_id = conn.execute(
        text("""
            INSERT INTO users (
                organization_id,
                phone,
                full_name,
                status
            )
            VALUES (
                :organization_id,
                :phone,
                :full_name,
                'active'
            )
            RETURNING id
        """),
        {
            "organization_id":
                actor["organization_id"],
            "phone":
                phone,
            "full_name":
                name,
        },
    ).scalar_one()

    employee_code = (
        f"NV{int(user_id):06d}"
    )

    employee_id = conn.execute(
        text("""
            INSERT INTO employees (
                organization_id,
                user_id,
                employee_code,
                full_name,
                phone,
                status
            )
            VALUES (
                :organization_id,
                :user_id,
                :employee_code,
                :full_name,
                :phone,
                'active'
            )
            RETURNING id
        """),
        {
            "organization_id":
                actor["organization_id"],
            "user_id":
                user_id,
            "employee_code":
                employee_code,
            "full_name":
                name,
            "phone":
                phone,
        },
    ).scalar_one()

    conn.execute(
        text("""
            INSERT INTO user_roles (
                user_id,
                role_id,
                branch_id
            )
            VALUES (
                :user_id,
                :role_id,
                :branch_id
            )

            ON CONFLICT (
                user_id,
                role_id
            )
            DO UPDATE SET
                branch_id=
                    EXCLUDED.branch_id
        """),
        {
            "user_id":
                user_id,
            "role_id":
                role["id"],
            "branch_id":
                branch_id,
        },
    )

    after = {
        "user_id":
            int(user_id),
        "employee_id":
            int(employee_id),
        "employee_code":
            employee_code,
        "full_name":
            name,
        "phone":
            phone,
        "role_code":
            role["code"],
        "branch_id":
            branch_id,
    }

    _audit(
        conn,
        actor=actor,
        action="STAFF_CREATED",
        entity_type="user",
        entity_id=user_id,
        branch_id=branch_id,
        after=after,
    )

    return after


def list_staff(
    conn,
    *,
    actor_user_id: int,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    return conn.execute(
        text("""
            SELECT
                u.id AS user_id,
                e.id AS employee_id,
                e.employee_code,
                u.full_name,
                u.phone,
                u.status,

                COALESCE(
                    STRING_AGG(
                        DISTINCT
                        r.code
                        ||
                        CASE
                            WHEN ur.branch_id IS NULL
                            THEN ''
                            ELSE '@CN'
                                 || ur.branch_id::text
                        END,
                        ', '
                    ),
                    '-'
                ) AS roles,

                EXISTS (
                    SELECT 1
                    FROM telegram_user_links tl
                    WHERE tl.user_id=u.id
                      AND tl.is_active=true
                ) AS telegram_linked

            FROM users u

            LEFT JOIN employees e
              ON e.user_id=u.id

            LEFT JOIN user_roles ur
              ON ur.user_id=u.id

            LEFT JOIN roles r
              ON r.id=ur.role_id

            WHERE u.organization_id=
                :organization_id

            GROUP BY
                u.id,
                e.id,
                e.employee_code,
                u.full_name,
                u.phone,
                u.status

            ORDER BY u.id
        """),
        {
            "organization_id":
                actor["organization_id"],
        },
    ).mappings().all()


def assign_role(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    role_code: str,
    branch_id=None,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    target = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:id
              AND organization_id=:org
            FOR UPDATE
        """),
        {
            "id":
                target_user_id,
            "org":
                actor["organization_id"],
        },
    ).mappings().first()

    if not target:
        raise ValueError(
            "Không tìm thấy nhân viên."
        )

    branch = _validate_branch(
        conn,
        branch_id,
    )

    role = _role(
        conn,
        organization_id=
            actor["organization_id"],
        role_code=
            role_code,
    )

    old_branch = conn.execute(
        text("""
            SELECT branch_id
            FROM user_roles
            WHERE user_id=:user_id
              AND role_id=:role_id
        """),
        {
            "user_id":
                target_user_id,
            "role_id":
                role["id"],
        },
    ).scalar_one_or_none()

    conn.execute(
        text("""
            INSERT INTO user_roles (
                user_id,
                role_id,
                branch_id
            )
            VALUES (
                :user_id,
                :role_id,
                :branch_id
            )

            ON CONFLICT (
                user_id,
                role_id
            )
            DO UPDATE SET
                branch_id=
                    EXCLUDED.branch_id
        """),
        {
            "user_id":
                target_user_id,
            "role_id":
                role["id"],
            "branch_id":
                branch_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        action="ROLE_ASSIGNED",
        entity_type="user",
        entity_id=target_user_id,
        branch_id=branch_id,
        before={
            "role":
                role["code"],
            "branch_id":
                old_branch,
        },
        after={
            "role":
                role["code"],
            "branch_id":
                branch_id,
        },
    )

    return {
        "user_id":
            target_user_id,
        "full_name":
            target["full_name"],
        "role_code":
            role["code"],
        "role_name":
            role["name"],
        "branch_id":
            branch_id,
        "branch_name":
            (
                branch["name"]
                if branch
                else "TOÀN HỆ THỐNG"
            ),
    }


def _active_owner_count(
    conn,
    *,
    organization_id,
):
    return conn.execute(
        text("""
            SELECT COUNT(DISTINCT u.id)
            FROM users u
            JOIN user_roles ur
              ON ur.user_id=u.id
            JOIN roles r
              ON r.id=ur.role_id
            WHERE u.organization_id=:org
              AND u.status='active'
              AND r.code='OWNER'
        """),
        {
            "org":
                organization_id,
        },
    ).scalar_one()


def remove_role(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    role_code: str,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    role = _role(
        conn,
        organization_id=
            actor["organization_id"],
        role_code=
            role_code,
    )

    exists = conn.execute(
        text("""
            SELECT branch_id
            FROM user_roles
            WHERE user_id=:user_id
              AND role_id=:role_id
            FOR UPDATE
        """),
        {
            "user_id":
                target_user_id,
            "role_id":
                role["id"],
        },
    ).scalar_one_or_none()

    if exists is None:
        raise ValueError(
            "Nhân viên không có vai trò này."
        )

    if role["code"] == "OWNER":
        owners = _active_owner_count(
            conn,
            organization_id=
                actor["organization_id"],
        )

        if owners <= 1:
            raise ValueError(
                "Không thể gỡ OWNER cuối cùng."
            )

    conn.execute(
        text("""
            DELETE FROM user_roles
            WHERE user_id=:user_id
              AND role_id=:role_id
        """),
        {
            "user_id":
                target_user_id,
            "role_id":
                role["id"],
        },
    )

    _audit(
        conn,
        actor=actor,
        action="ROLE_REMOVED",
        entity_type="user",
        entity_id=target_user_id,
        before={
            "role":
                role["code"],
            "branch_id":
                exists,
        },
        after={
            "role":
                None,
        },
    )

    return {
        "user_id":
            target_user_id,
        "role_code":
            role["code"],
    }


def set_user_status(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    status: str,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    status = status.strip().lower()

    if status not in {
        "active",
        "inactive",
    }:
        raise ValueError(
            "Status phải là active/inactive."
        )

    target = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:id
              AND organization_id=:org
            FOR UPDATE
        """),
        {
            "id":
                target_user_id,
            "org":
                actor["organization_id"],
        },
    ).mappings().first()

    if not target:
        raise ValueError(
            "Không tìm thấy nhân viên."
        )

    if (
        status == "inactive"
        and target_user_id
            == actor_user_id
    ):
        raise ValueError(
            "Không thể tự khóa tài khoản đang dùng."
        )

    if status == "inactive":

        is_owner = conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM user_roles ur
                    JOIN roles r
                      ON r.id=ur.role_id
                    WHERE ur.user_id=:user_id
                      AND r.code='OWNER'
                )
            """),
            {
                "user_id":
                    target_user_id,
            },
        ).scalar_one()

        if is_owner:
            owners = _active_owner_count(
                conn,
                organization_id=
                    actor["organization_id"],
            )

            if owners <= 1:
                raise ValueError(
                    "Không thể khóa OWNER cuối cùng."
                )

    conn.execute(
        text("""
            UPDATE users
            SET status=:status
            WHERE id=:id
        """),
        {
            "status":
                status,
            "id":
                target_user_id,
        },
    )

    conn.execute(
        text("""
            UPDATE employees
            SET
                status=:status,
                updated_at=now()
            WHERE user_id=:id
        """),
        {
            "status":
                status,
            "id":
                target_user_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        action=(
            "USER_ACTIVATED"
            if status == "active"
            else "USER_DEACTIVATED"
        ),
        entity_type="user",
        entity_id=target_user_id,
        before={
            "status":
                target["status"],
        },
        after={
            "status":
                status,
        },
    )

    return {
        "user_id":
            target_user_id,
        "full_name":
            target["full_name"],
        "status":
            status,
    }


def update_staff_name(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    full_name: str,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    name = (
        full_name or ""
    ).strip()

    if len(name) < 2:
        raise ValueError(
            "Tên không hợp lệ."
        )

    target = conn.execute(
        text("""
            SELECT
                id,
                full_name
            FROM users
            WHERE id=:id
              AND organization_id=:org
            FOR UPDATE
        """),
        {
            "id":
                target_user_id,
            "org":
                actor["organization_id"],
        },
    ).mappings().first()

    if not target:
        raise ValueError(
            "Không tìm thấy nhân viên."
        )

    conn.execute(
        text("""
            UPDATE users
            SET full_name=:name
            WHERE id=:id
        """),
        {
            "name":
                name,
            "id":
                target_user_id,
        },
    )

    conn.execute(
        text("""
            UPDATE employees
            SET
                full_name=:name,
                updated_at=now()
            WHERE user_id=:id
        """),
        {
            "name":
                name,
            "id":
                target_user_id,
        },
    )

    _audit(
        conn,
        actor=actor,
        action="STAFF_RENAMED",
        entity_type="user",
        entity_id=target_user_id,
        before={
            "full_name":
                target["full_name"],
        },
        after={
            "full_name":
                name,
        },
    )

    return {
        "user_id":
            target_user_id,
        "full_name":
            name,
    }


def issue_staff_link_token(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    ttl_minutes: int = 60,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    target = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:id
              AND organization_id=:org
        """),
        {
            "id":
                target_user_id,
            "org":
                actor["organization_id"],
        },
    ).mappings().first()

    if not target:
        raise ValueError(
            "Không tìm thấy nhân viên."
        )

    if target["status"] != "active":
        raise ValueError(
            "Tài khoản đang bị khóa."
        )

    conn.execute(
        text("""
            UPDATE telegram_link_tokens
            SET used_at=now()
            WHERE user_id=:user_id
              AND used_at IS NULL
        """),
        {
            "user_id":
                target_user_id,
        },
    )

    issued = issue_link_token(
        conn,
        user_id=
            target_user_id,
        ttl_minutes=
            ttl_minutes,
    )

    _audit(
        conn,
        actor=actor,
        action="TELEGRAM_LINK_TOKEN_ISSUED",
        entity_type="user",
        entity_id=target_user_id,
        after={
            "ttl_minutes":
                ttl_minutes,
        },
    )

    return issued


def list_roles(
    conn,
    *,
    actor_user_id: int,
):
    actor = _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    return conn.execute(
        text("""
            SELECT
                r.code,
                r.name,
                COUNT(rp.permission_id)
                    AS permission_count
            FROM roles r
            LEFT JOIN role_permissions rp
              ON rp.role_id=r.id
            WHERE r.organization_id=
                :organization_id
            GROUP BY
                r.id,
                r.code,
                r.name
            ORDER BY r.id
        """),
        {
            "organization_id":
                actor["organization_id"],
        },
    ).mappings().all()


def list_branches(
    conn,
    *,
    actor_user_id: int,
):
    _require_permission(
        conn,
        actor_user_id=
            actor_user_id,
        permission_code=
            "identity.manage",
    )

    return conn.execute(
        text("""
            SELECT
                id,
                name
            FROM branches
            ORDER BY id
        """)
    ).mappings().all()
