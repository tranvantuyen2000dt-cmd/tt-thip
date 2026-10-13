import hashlib
import hmac
import json
import os
import secrets

from datetime import datetime, timezone, timedelta

from sqlalchemy import text

from app.identity import (
    user_has_permission,
)


PBKDF2_ITERATIONS = 260000
SESSION_HOURS = 12


def _audit(
    conn,
    *,
    user_id,
    action,
    entity_type,
    entity_id,
    after=None,
):
    user = conn.execute(
        text("""
            SELECT
                id,
                organization_id
            FROM users
            WHERE id=:id
        """),
        {
            "id": user_id,
        },
    ).mappings().first()

    if not user:
        return

    conn.execute(
        text("""
            INSERT INTO audit_logs (
                organization_id,
                user_id,
                action,
                entity_type,
                entity_id,
                after_data
            )
            VALUES (
                :organization_id,
                :user_id,
                :action,
                :entity_type,
                :entity_id,
                CAST(:after_data AS JSON)
            )
        """),
        {
            "organization_id":
                user["organization_id"],
            "user_id":
                user_id,
            "action":
                action,
            "entity_type":
                entity_type,
            "entity_id":
                str(entity_id),
            "after_data":
                (
                    json.dumps(
                        after,
                        ensure_ascii=False,
                        default=str,
                    )
                    if after is not None
                    else None
                ),
        },
    )


def _hash_pin(pin: str):
    salt = secrets.token_bytes(16)

    digest = hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )

    return (
        "PBKDF2_SHA256"
        f"${PBKDF2_ITERATIONS}"
        f"${salt.hex()}"
        f"${digest.hex()}"
    )


def _verify_pin(
    pin: str,
    encoded: str,
):
    try:
        algorithm, iterations, salt_hex, hash_hex = (
            encoded.split("$", 3)
        )

        if algorithm != "PBKDF2_SHA256":
            return False

        digest = hashlib.pbkdf2_hmac(
            "sha256",
            pin.encode("utf-8"),
            bytes.fromhex(
                salt_hex
            ),
            int(iterations),
        )

        return hmac.compare_digest(
            digest.hex(),
            hash_hex,
        )

    except Exception:
        return False


def validate_pin(
    pin: str,
):
    pin = (
        pin or ""
    ).strip()

    if not pin.isdigit():
        raise ValueError(
            "PIN Web chỉ gồm chữ số."
        )

    if not (
        6 <= len(pin) <= 12
    ):
        raise ValueError(
            "PIN Web phải từ 6 đến 12 số."
        )

    return pin


def set_web_pin(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
    pin: str,
):
    pin = validate_pin(
        pin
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
            FOR UPDATE
        """),
        {
            "id":
                target_user_id,
        },
    ).mappings().first()

    if not target:
        raise ValueError(
            "Không tìm thấy tài khoản."
        )

    if target["status"] != "active":
        raise PermissionError(
            "Tài khoản đang bị khóa."
        )

    if (
        int(actor_user_id)
        != int(target_user_id)
    ):
        allowed = user_has_permission(
            conn,
            user_id=
                actor_user_id,
            permission_code=
                "identity.manage",
            branch_id=None,
        )

        if not allowed:
            raise PermissionError(
                "Không có quyền đặt PIN "
                "cho tài khoản khác."
            )

    encoded = _hash_pin(
        pin
    )

    conn.execute(
        text("""
            INSERT INTO web_credentials (
                user_id,
                pin_hash,
                failed_attempts,
                locked_until,
                updated_by,
                updated_at
            )
            VALUES (
                :user_id,
                :pin_hash,
                0,
                NULL,
                :updated_by,
                now()
            )

            ON CONFLICT (user_id)
            DO UPDATE SET
                pin_hash=
                    EXCLUDED.pin_hash,
                failed_attempts=0,
                locked_until=NULL,
                updated_by=
                    EXCLUDED.updated_by,
                updated_at=now()
        """),
        {
            "user_id":
                target_user_id,
            "pin_hash":
                encoded,
            "updated_by":
                actor_user_id,
        },
    )

    # Đổi PIN => đăng xuất mọi Web session cũ.
    conn.execute(
        text("""
            UPDATE web_login_sessions
            SET revoked_at=now()
            WHERE user_id=:user_id
              AND revoked_at IS NULL
        """),
        {
            "user_id":
                target_user_id,
        },
    )

    _audit(
        conn,
        user_id=
            actor_user_id,
        action=
            "WEB_PIN_SET",
        entity_type=
            "user",
        entity_id=
            target_user_id,
        after={
            "sessions_revoked":
                True,
        },
    )

    return {
        "user_id":
            int(target_user_id),
        "full_name":
            target["full_name"],
    }


def revoke_all_sessions(
    conn,
    *,
    actor_user_id: int,
    target_user_id: int,
):
    if (
        int(actor_user_id)
        != int(target_user_id)
    ):
        allowed = user_has_permission(
            conn,
            user_id=
                actor_user_id,
            permission_code=
                "identity.manage",
            branch_id=None,
        )

        if not allowed:
            raise PermissionError(
                "Không có quyền đăng xuất "
                "tài khoản khác."
            )

    result = conn.execute(
        text("""
            UPDATE web_login_sessions
            SET revoked_at=now()
            WHERE user_id=:user_id
              AND revoked_at IS NULL
        """),
        {
            "user_id":
                target_user_id,
        },
    )

    _audit(
        conn,
        user_id=
            actor_user_id,
        action=
            "WEB_SESSIONS_REVOKED",
        entity_type=
            "user",
        entity_id=
            target_user_id,
    )

    return {
        "revoked":
            result.rowcount,
    }


def _login_user_row(
    conn,
    *,
    identifier: str,
):
    identifier = (
        identifier or ""
    ).strip()

    if not identifier:
        return None

    rows = conn.execute(
        text("""
            SELECT DISTINCT
                u.id,
                u.organization_id,
                u.full_name,
                u.phone,
                u.email,
                u.status,
                e.employee_code
            FROM users u

            LEFT JOIN employees e
              ON e.user_id=u.id

            WHERE u.organization_id=1
              AND (
                    LOWER(
                        COALESCE(
                            e.employee_code,
                            ''
                        )
                    )
                    =
                    LOWER(:identifier)

                    OR u.phone=:identifier

                    OR LOWER(
                        COALESCE(
                            u.email,
                            ''
                        )
                    )
                    =
                    LOWER(:identifier)
              )

            ORDER BY u.id
            LIMIT 2
        """),
        {
            "identifier":
                identifier,
        },
    ).mappings().all()

    if len(rows) != 1:
        return None

    return rows[0]


def login_user(
    conn,
    *,
    identifier: str,
    pin: str,
    user_agent=None,
    ip_address=None,
):
    user = _login_user_row(
        conn,
        identifier=
            identifier,
    )

    if not user:
        raise PermissionError(
            "Sai tài khoản hoặc PIN."
        )

    if user["status"] != "active":
        raise PermissionError(
            "Tài khoản đang bị khóa."
        )

    has_role = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM user_roles
                WHERE user_id=:user_id
            )
        """),
        {
            "user_id":
                user["id"],
        },
    ).scalar_one()

    if not has_role:
        raise PermissionError(
            "Tài khoản chưa được phân quyền."
        )

    credential = conn.execute(
        text("""
            SELECT
                user_id,
                pin_hash,
                failed_attempts,
                locked_until
            FROM web_credentials
            WHERE user_id=:user_id
            FOR UPDATE
        """),
        {
            "user_id":
                user["id"],
        },
    ).mappings().first()

    if not credential:
        raise PermissionError(
            "Tài khoản chưa thiết lập PIN Web."
        )

    locked_until = credential[
        "locked_until"
    ]

    locked = (
        locked_until is not None
        and locked_until
            > datetime.now(
                timezone.utc
            )
    )

    if locked:
        raise PermissionError(
            "Đăng nhập tạm khóa do nhập sai PIN "
            "nhiều lần. Thử lại sau."
        )

    valid = _verify_pin(
        pin,
        credential["pin_hash"],
    )

    if not valid:
        attempts = int(
            credential[
                "failed_attempts"
            ]
            or 0
        ) + 1

        if attempts >= 5:
            conn.execute(
                text("""
                    UPDATE web_credentials
                    SET
                        failed_attempts=0,
                        locked_until=
                            now()
                            + interval '10 minutes'
                    WHERE user_id=:user_id
                """),
                {
                    "user_id":
                        user["id"],
                },
            )

        else:
            conn.execute(
                text("""
                    UPDATE web_credentials
                    SET failed_attempts=
                        :attempts
                    WHERE user_id=:user_id
                """),
                {
                    "attempts":
                        attempts,
                    "user_id":
                        user["id"],
                },
            )

        raise PermissionError(
            "Sai tài khoản hoặc PIN."
        )

    conn.execute(
        text("""
            UPDATE web_credentials
            SET
                failed_attempts=0,
                locked_until=NULL
            WHERE user_id=:user_id
        """),
        {
            "user_id":
                user["id"],
        },
    )

    raw_token = secrets.token_urlsafe(
        48
    )

    token_hash = hashlib.sha256(
        raw_token.encode("utf-8")
    ).hexdigest()

    session_id = conn.execute(
        text("""
            INSERT INTO web_login_sessions (
                user_id,
                token_hash,
                expires_at,
                user_agent,
                ip_address
            )
            VALUES (
                :user_id,
                :token_hash,
                now()
                + (:hours || ' hours')::interval,
                :user_agent,
                :ip_address
            )
            RETURNING id
        """),
        {
            "user_id":
                user["id"],
            "token_hash":
                token_hash,
            "hours":
                SESSION_HOURS,
            "user_agent":
                (
                    str(user_agent)[:500]
                    if user_agent
                    else None
                ),
            "ip_address":
                (
                    str(ip_address)[:100]
                    if ip_address
                    else None
                ),
        },
    ).scalar_one()

    _audit(
        conn,
        user_id=
            user["id"],
        action=
            "WEB_LOGIN",
        entity_type=
            "web_login_session",
        entity_id=
            session_id,
    )

    return {
        "token":
            raw_token,
        "session_id":
            int(session_id),
        "user_id":
            int(user["id"]),
        "full_name":
            user["full_name"],
        "employee_code":
            user["employee_code"],
        "expires_hours":
            SESSION_HOURS,
    }


def authenticate_session(
    conn,
    *,
    token: str,
):
    token = (
        token or ""
    ).strip()

    if not token:
        return None

    token_hash = hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()

    row = conn.execute(
        text("""
            SELECT
                s.id AS session_id,
                s.user_id,
                s.expires_at,

                u.organization_id,
                u.full_name,
                u.phone,
                u.email,
                u.status,

                e.employee_code

            FROM web_login_sessions s

            JOIN users u
              ON u.id=s.user_id

            LEFT JOIN employees e
              ON e.user_id=u.id

            WHERE s.token_hash=:token_hash
              AND s.revoked_at IS NULL
              AND s.expires_at > now()
              AND u.status='active'

            LIMIT 1
        """),
        {
            "token_hash":
                token_hash,
        },
    ).mappings().first()

    if not row:
        return None

    conn.execute(
        text("""
            UPDATE web_login_sessions
            SET last_seen_at=now()
            WHERE id=:id
        """),
        {
            "id":
                row["session_id"],
        },
    )

    return dict(row)


def revoke_token(
    conn,
    *,
    token: str,
):
    token = (
        token or ""
    ).strip()

    if not token:
        return

    token_hash = hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()

    conn.execute(
        text("""
            UPDATE web_login_sessions
            SET revoked_at=now()
            WHERE token_hash=:token_hash
              AND revoked_at IS NULL
        """),
        {
            "token_hash":
                token_hash,
        },
    )


def user_access_profile(
    conn,
    *,
    user_id: int,
):
    roles = conn.execute(
        text("""
            SELECT
                r.code,
                r.name,
                ur.branch_id
            FROM user_roles ur

            JOIN roles r
              ON r.id=ur.role_id

            WHERE ur.user_id=:user_id

            ORDER BY
                r.code,
                ur.branch_id
        """),
        {
            "user_id":
                user_id,
        },
    ).mappings().all()

    permissions = conn.execute(
        text("""
            SELECT DISTINCT
                p.code
            FROM user_roles ur

            JOIN role_permissions rp
              ON rp.role_id=
                 ur.role_id

            JOIN permissions p
              ON p.id=
                 rp.permission_id

            WHERE ur.user_id=:user_id

            ORDER BY p.code
        """),
        {
            "user_id":
                user_id,
        },
    ).scalars().all()

    branches = conn.execute(
        text("""
            SELECT DISTINCT
                b.id,
                b.code,
                b.name

            FROM branches b

            WHERE EXISTS (
                SELECT 1
                FROM user_roles ur

                WHERE ur.user_id=:user_id

                  AND (
                        ur.branch_id IS NULL
                        OR ur.branch_id=b.id
                  )
            )

            ORDER BY b.id
        """),
        {
            "user_id":
                user_id,
        },
    ).mappings().all()

    return {
        "roles":
            [
                dict(x)
                for x in roles
            ],
        "permissions":
            list(permissions),
        "branches":
            [
                dict(x)
                for x in branches
            ],
    }


def require_branch_access(
    conn,
    *,
    user_id: int,
    branch_id: int,
):
    allowed = conn.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM user_roles
                WHERE user_id=:user_id
                  AND (
                        branch_id IS NULL
                        OR branch_id=:branch_id
                  )
            )
        """),
        {
            "user_id":
                user_id,
            "branch_id":
                branch_id,
        },
    ).scalar_one()

    if not allowed:
        raise PermissionError(
            "Không có quyền truy cập chi nhánh này."
        )

    return True


def require_permission(
    conn,
    *,
    user_id: int,
    permission_code: str,
    branch_id: int,
):
    require_branch_access(
        conn,
        user_id=
            user_id,
        branch_id=
            branch_id,
    )

    if not user_has_permission(
        conn,
        user_id=
            user_id,
        permission_code=
            permission_code,
        branch_id=
            branch_id,
    ):
        raise PermissionError(
            "Không có quyền "
            + permission_code
        )

    return True
