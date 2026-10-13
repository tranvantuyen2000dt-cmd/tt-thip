import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import text


ALPHABET = (
    "ABCDEFGHJKLMNPQRSTUVWXYZ"
    "23456789"
)


def _hash_token(token: str) -> str:
    clean = (
        token.strip()
        .upper()
    )

    return hashlib.sha256(
        clean.encode("utf-8")
    ).hexdigest()


def issue_link_token(
    conn,
    *,
    user_id: int,
    ttl_minutes: int = 60,
):
    user = conn.execute(
        text("""
            SELECT
                id,
                organization_id,
                full_name,
                status
            FROM users
            WHERE id=:user_id
        """),
        {
            "user_id": user_id,
        },
    ).mappings().first()

    if not user:
        raise ValueError(
            "Không tìm thấy internal user."
        )

    if user["status"] != "active":
        raise ValueError(
            "Internal user không active."
        )

    token = "".join(
        secrets.choice(ALPHABET)
        for _ in range(10)
    )

    token_hash = _hash_token(
        token
    )

    conn.execute(
        text("""
            INSERT INTO telegram_link_tokens (
                user_id,
                token_hash,
                expires_at
            )
            VALUES (
                :user_id,
                :token_hash,
                now()
                + (:ttl_minutes || ' minutes')::interval
            )
        """),
        {
            "user_id": user_id,
            "token_hash": token_hash,
            "ttl_minutes":
                int(ttl_minutes),
        },
    )

    return {
        "token": token,
        "user_id": int(user["id"]),
        "organization_id":
            int(user["organization_id"]),
        "full_name":
            user["full_name"],
        "ttl_minutes":
            int(ttl_minutes),
    }


def consume_link_token(
    conn,
    *,
    token: str,
    telegram_user_id: int,
    telegram_username=None,
    telegram_first_name=None,
    telegram_last_name=None,
):
    token_hash = _hash_token(
        token
    )

    row = conn.execute(
        text("""
            SELECT
                t.id AS token_id,
                t.user_id,
                u.organization_id,
                u.full_name,
                u.status
            FROM telegram_link_tokens t
            JOIN users u
              ON u.id=t.user_id
            WHERE t.token_hash=:token_hash
              AND t.used_at IS NULL
              AND t.expires_at > now()
            FOR UPDATE OF t
        """),
        {
            "token_hash": token_hash,
        },
    ).mappings().first()

    if not row:
        raise ValueError(
            "Mã liên kết không đúng, "
            "đã dùng hoặc đã hết hạn."
        )

    if row["status"] != "active":
        raise ValueError(
            "Tài khoản THIP không active."
        )

    existing_tg = conn.execute(
        text("""
            SELECT
                user_id
            FROM telegram_user_links
            WHERE telegram_user_id=
                :telegram_user_id
            FOR UPDATE
        """),
        {
            "telegram_user_id":
                telegram_user_id,
        },
    ).scalar_one_or_none()

    if (
        existing_tg is not None
        and int(existing_tg)
            != int(row["user_id"])
    ):
        raise ValueError(
            "Telegram này đã liên kết "
            "với tài khoản THIP khác."
        )

    existing_user = conn.execute(
        text("""
            SELECT
                telegram_user_id
            FROM telegram_user_links
            WHERE user_id=:user_id
            FOR UPDATE
        """),
        {
            "user_id":
                row["user_id"],
        },
    ).scalar_one_or_none()

    if (
        existing_user is not None
        and int(existing_user)
            != int(telegram_user_id)
    ):
        raise ValueError(
            "Tài khoản THIP này đã "
            "liên kết Telegram khác."
        )

    if existing_tg is None:

        conn.execute(
            text("""
                INSERT INTO telegram_user_links (
                    organization_id,
                    user_id,
                    telegram_user_id,
                    telegram_username,
                    telegram_first_name,
                    telegram_last_name,
                    is_active,
                    linked_at,
                    last_seen_at
                )
                VALUES (
                    :organization_id,
                    :user_id,
                    :telegram_user_id,
                    :telegram_username,
                    :telegram_first_name,
                    :telegram_last_name,
                    true,
                    now(),
                    now()
                )
            """),
            {
                "organization_id":
                    row["organization_id"],
                "user_id":
                    row["user_id"],
                "telegram_user_id":
                    telegram_user_id,
                "telegram_username":
                    telegram_username,
                "telegram_first_name":
                    telegram_first_name,
                "telegram_last_name":
                    telegram_last_name,
            },
        )

    else:

        conn.execute(
            text("""
                UPDATE telegram_user_links
                SET
                    telegram_username=
                        :telegram_username,
                    telegram_first_name=
                        :telegram_first_name,
                    telegram_last_name=
                        :telegram_last_name,
                    is_active=true,
                    last_seen_at=now()
                WHERE telegram_user_id=
                    :telegram_user_id
            """),
            {
                "telegram_user_id":
                    telegram_user_id,
                "telegram_username":
                    telegram_username,
                "telegram_first_name":
                    telegram_first_name,
                "telegram_last_name":
                    telegram_last_name,
            },
        )

    conn.execute(
        text("""
            UPDATE telegram_link_tokens
            SET used_at=now()
            WHERE id=:id
        """),
        {
            "id":
                row["token_id"],
        },
    )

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
                'TELEGRAM_LINKED',
                'telegram_user_link',
                :telegram_user_id,
                CAST(
                    :after_data
                    AS JSON
                )
            )
        """),
        {
            "organization_id":
                row["organization_id"],
            "user_id":
                row["user_id"],
            "telegram_user_id":
                str(telegram_user_id),
            "after_data":
                (
                    '{"telegram_user_id":'
                    + str(int(telegram_user_id))
                    + '}'
                ),
        },
    )

    return {
        "user_id":
            int(row["user_id"]),
        "organization_id":
            int(row["organization_id"]),
        "full_name":
            row["full_name"],
        "telegram_user_id":
            int(telegram_user_id),
        "mode":
            "LINKED",
    }


def _has_ever_linked_user(
    conn,
    *,
    organization_id: int,
):
    return bool(
        conn.execute(
            text("""
                SELECT EXISTS (
                    SELECT 1
                    FROM telegram_user_links
                    WHERE organization_id=
                        :organization_id
                )
            """),
            {
                "organization_id":
                    organization_id,
            },
        ).scalar_one()
    )


def resolve_telegram_user(
    conn,
    *,
    telegram_user_id: int,
    organization_id: int = 1,
    bootstrap_user_id: int = 1,
):
    row = conn.execute(
        text("""
            SELECT
                l.user_id,
                l.organization_id,
                u.full_name,
                u.status
            FROM telegram_user_links l
            JOIN users u
              ON u.id=l.user_id
            WHERE l.telegram_user_id=
                :telegram_user_id
              AND l.organization_id=
                :organization_id
              AND l.is_active=true
              AND u.status='active'
            LIMIT 1
        """),
        {
            "telegram_user_id":
                telegram_user_id,
            "organization_id":
                organization_id,
        },
    ).mappings().first()

    if row:

        return {
            "user_id":
                int(row["user_id"]),
            "organization_id":
                int(row["organization_id"]),
            "full_name":
                row["full_name"],
            "telegram_user_id":
                int(telegram_user_id),
            "mode":
                "LINKED",
        }

    # ------------------------------------------------------
    # SAFE BOOTSTRAP:
    # Trước khi có Telegram nào từng được link,
    # giữ hành vi cũ bằng internal user #1.
    #
    # Ngay khi link đầu tiên được tạo,
    # fallback này tự tắt vĩnh viễn.
    # ------------------------------------------------------

    if not _has_ever_linked_user(
        conn,
        organization_id=
            organization_id,
    ):

        fallback = conn.execute(
            text("""
                SELECT
                    id,
                    organization_id,
                    full_name,
                    status
                FROM users
                WHERE id=:user_id
                  AND organization_id=
                      :organization_id
                  AND status='active'
            """),
            {
                "user_id":
                    bootstrap_user_id,
                "organization_id":
                    organization_id,
            },
        ).mappings().first()

        if fallback:

            return {
                "user_id":
                    int(fallback["id"]),
                "organization_id":
                    int(
                        fallback[
                            "organization_id"
                        ]
                    ),
                "full_name":
                    fallback[
                        "full_name"
                    ],
                "telegram_user_id":
                    int(
                        telegram_user_id
                    ),
                "mode":
                    "BOOTSTRAP_COMPAT",
            }

    return None


def user_has_permission(
    conn,
    *,
    user_id: int,
    permission_code: str,
    branch_id=None,
):
    return bool(
        conn.execute(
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
                    JOIN users u
                      ON u.id=ur.user_id
                    WHERE ur.user_id=
                        :user_id
                      AND u.status='active'
                      AND p.code=
                        :permission_code
                      AND (
                            ur.branch_id IS NULL
                            OR ur.branch_id=
                                :branch_id
                      )
                )
            """),
            {
                "user_id":
                    user_id,
                "permission_code":
                    permission_code,
                "branch_id":
                    branch_id,
            },
        ).scalar_one()
    )


def require_telegram_permission(
    conn,
    *,
    telegram_user_id: int,
    permission_code: str,
    organization_id: int = 1,
    branch_id=None,
):
    identity = resolve_telegram_user(
        conn,
        telegram_user_id=
            telegram_user_id,
        organization_id=
            organization_id,
    )

    if not identity:
        raise PermissionError(
            "Telegram chưa được liên kết "
            "với tài khoản THIP."
        )

    allowed = user_has_permission(
        conn,
        user_id=
            identity["user_id"],
        permission_code=
            permission_code,
        branch_id=
            branch_id,
    )

    if not allowed:
        raise PermissionError(
            "Tài khoản không có quyền: "
            + permission_code
        )

    return identity


def touch_telegram_link(
    conn,
    *,
    telegram_user_id: int,
    telegram_username=None,
    telegram_first_name=None,
    telegram_last_name=None,
):
    conn.execute(
        text("""
            UPDATE telegram_user_links
            SET
                telegram_username=
                    COALESCE(
                        :telegram_username,
                        telegram_username
                    ),
                telegram_first_name=
                    COALESCE(
                        :telegram_first_name,
                        telegram_first_name
                    ),
                telegram_last_name=
                    COALESCE(
                        :telegram_last_name,
                        telegram_last_name
                    ),
                last_seen_at=now()
            WHERE telegram_user_id=
                :telegram_user_id
              AND is_active=true
        """),
        {
            "telegram_user_id":
                telegram_user_id,
            "telegram_username":
                telegram_username,
            "telegram_first_name":
                telegram_first_name,
            "telegram_last_name":
                telegram_last_name,
        },
    )


def list_user_roles(
    conn,
    *,
    user_id: int,
):
    return conn.execute(
        text("""
            SELECT
                r.code,
                r.name,
                ur.branch_id
            FROM user_roles ur
            JOIN roles r
              ON r.id=ur.role_id
            WHERE ur.user_id=:user_id
            ORDER BY r.code
        """),
        {
            "user_id": user_id,
        },
    ).mappings().all()
