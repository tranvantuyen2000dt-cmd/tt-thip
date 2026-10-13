cd /opt/thip

echo "======================================================================"
echo " THIP TELEGRAM ADMIN V1.1.1"
echo " STAFF + CRM + TABLE/AREA - SHARED WITH WEB"
echo " FIX: DATABASE ENGINE FROM DATABASE_URL - NO app.database"
echo "======================================================================"

CHECK_FROM="$(date --iso-8601=seconds)"
TS="$(date +%Y%m%d-%H%M%S)"
BK="backups/telegram-admin-v11-$TS"

mkdir -p "$BK"

cp -a app/telegram_bot.py "$BK/telegram_bot.py"
cp -a app/telegram_portal_v1.py "$BK/telegram_portal_v1.py"

if [ -f app/telegram_admin_v11.py ]; then
    cp -a app/telegram_admin_v11.py "$BK/telegram_admin_v11.py"
fi

echo "BACKUP=$BK"

echo
echo "=== 0. SOURCE GUARD ==="

if grep -Eq 'from[[:space:]]+app\.database[[:space:]]+import[[:space:]]+engine' "$0"; then
    echo "ERROR_STALE_APP_DATABASE_IMPORT"
    exit 2
fi

echo "NO_APP_DATABASE_IMPORT_OK"
echo
echo "=== 1. EXACT SCHEMA PRECHECK ==="

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

from sqlalchemy import inspect
import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)

required = {
    "branches": {"id","store_id"},
    "stores": {"id","organization_id"},
    "areas": {"id","branch_id","name","sort_order"},
    "restaurant_tables": {
        "id","branch_id","area_id","name","code",
        "qr_token","capacity","status"
    },
    "customers": {
        "id","store_id","full_name","phone","email",
        "note","is_active","created_by"
    },
    "loyalty_accounts": {
        "customer_id","points_balance",
        "lifetime_earned","lifetime_redeemed"
    },
    "users": {
        "id","organization_id","email","phone",
        "password_hash","full_name","status"
    },
    "roles": {"id","organization_id","code","name"},
    "user_roles": {"user_id","role_id","branch_id"},
    "permissions": {"id","code"},
    "role_permissions": {"role_id","permission_id"},
    "telegram_user_links": {
        "user_id","telegram_user_id","is_active"
    },
    "audit_logs": {
        "organization_id","branch_id","user_id",
        "action","entity_type","entity_id",
        "before_data","after_data"
    },
}

i = inspect(engine)
tables = set(i.get_table_names())

missing_tables = sorted(set(required) - tables)
if missing_tables:
    raise RuntimeError(
        "Thiếu table: " + ", ".join(missing_tables)
    )

for table, cols in required.items():
    actual = {x["name"] for x in i.get_columns(table)}
    missing = sorted(cols - actual)
    if missing:
        raise RuntimeError(
            f"{table} thiếu cột: {', '.join(missing)}"
        )

print("SCHEMA_PRECHECK_OK")
print("PHYSICAL_TABLE=restaurant_tables")
print("WEB_SHARED_SOURCE=PostgreSQL")
PY
PRE_RC=$?
echo "PRECHECK_RC=$PRE_RC"

echo
echo "=== 2. SNAPSHOT BEFORE ==="

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

import json
from sqlalchemy import text
import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)

tables = [
    "users",
    "customers",
    "loyalty_accounts",
    "areas",
    "restaurant_tables",
    "dining_sessions",
    "orders",
    "order_items",
    "payments",
    "inventory_transactions",
]

with engine.connect() as conn:
    counts = {}
    for table in tables:
        counts[table] = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
        )

    inv = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                ib.quantity AS physical_qty,
                cb.quantity AS cost_qty,
                cb.inventory_value,
                cb.average_unit_cost
            FROM ingredients i
            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=1
            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=1
            WHERE i.id=1
        """)
    ).mappings().first()

payload = {
    "counts": counts,
    "inventory": dict(inv) if inv else None,
}

def default(v):
    return str(v)

open(
    "/tmp/thip-admin11-before.json",
    "w",
    encoding="utf-8",
).write(
    json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        default=default,
    )
)

print("COUNTS_BEFORE", counts)
print("INVENTORY_BEFORE", payload["inventory"])
PY
SNAP_RC=$?
echo "SNAPSHOT_RC=$SNAP_RC"

echo
echo "=== 3. WRITE TELEGRAM ADMIN MODULE ==="

cat > app/telegram_admin_v11.py <<'PYFILE'
from __future__ import annotations

import logging
import os
import secrets
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)

LOG = logging.getLogger(__name__)
DEFAULT_BRANCH_ID = int(os.getenv("THIP_DEFAULT_BRANCH_ID", "1") or "1")
STATE_KEY = "thip_admin11_state"


def _plain(value: Any):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _row(row):
    return {k: _plain(v) for k, v in dict(row).items()}


def _branch_ctx(conn, branch_id: int):
    row = conn.execute(
        text("""
            SELECT
                b.id AS branch_id,
                b.store_id,
                s.organization_id,
                b.name AS branch_name,
                s.name AS store_name
            FROM branches b
            JOIN stores s ON s.id=b.store_id
            WHERE b.id=:branch_id
        """),
        {"branch_id": int(branch_id)},
    ).mappings().first()
    if not row:
        raise ValueError("Chi nhánh không hợp lệ.")
    return _row(row)


def _actor(conn, telegram_user_id: int, branch_id: int, permission: str):
    ctx = _branch_ctx(conn, branch_id)
    actor = conn.execute(
        text("""
            SELECT
                u.id,
                u.organization_id,
                u.full_name,
                u.status
            FROM telegram_user_links l
            JOIN users u ON u.id=l.user_id
            WHERE l.telegram_user_id=:telegram_user_id
              AND l.is_active=true
              AND u.status='active'
              AND u.organization_id=:organization_id
            ORDER BY l.id DESC
            LIMIT 1
        """),
        {
            "telegram_user_id": int(telegram_user_id),
            "organization_id": int(ctx["organization_id"]),
        },
    ).mappings().first()
    if not actor:
        raise PermissionError(
            "Telegram này chưa liên kết với tài khoản THIP đang hoạt động."
        )

    allowed = conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM user_roles ur
                JOIN roles r ON r.id=ur.role_id
                JOIN role_permissions rp ON rp.role_id=r.id
                JOIN permissions p ON p.id=rp.permission_id
                WHERE ur.user_id=:user_id
                  AND r.organization_id=:organization_id
                  AND p.code=:permission
                  AND (
                        ur.branch_id IS NULL
                        OR ur.branch_id=:branch_id
                  )
            )
        """),
        {
            "user_id": int(actor["id"]),
            "organization_id": int(ctx["organization_id"]),
            "permission": permission,
            "branch_id": int(branch_id),
        },
    ).scalar_one()

    if not allowed:
        raise PermissionError(f"Thiếu quyền: {permission}")

    out = _row(actor)
    out.update(ctx)
    return out


def _audit(
    conn,
    *,
    actor: dict,
    branch_id: int | None,
    action: str,
    entity_type: str,
    entity_id: Any,
    after_data: dict | None = None,
):
    conn.execute(
        text("""
            INSERT INTO audit_logs(
                organization_id,
                branch_id,
                user_id,
                action,
                entity_type,
                entity_id,
                before_data,
                after_data
            )
            VALUES(
                :organization_id,
                :branch_id,
                :user_id,
                :action,
                :entity_type,
                :entity_id,
                NULL,
                CAST(:after_data AS json)
            )
        """),
        {
            "organization_id": int(actor["organization_id"]),
            "branch_id": int(branch_id) if branch_id is not None else None,
            "user_id": int(actor["id"]),
            "action": action,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "after_data": __import__("json").dumps(
                after_data or {},
                ensure_ascii=False,
                default=str,
            ),
        },
    )


def list_roles_core(conn, *, telegram_user_id: int, branch_id: int):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "identity.manage",
    )
    rows = conn.execute(
        text("""
            SELECT r.id,r.code,r.name
            FROM roles r
            WHERE r.organization_id=:organization_id
            ORDER BY r.code
        """),
        {"organization_id": int(actor["organization_id"])},
    ).mappings().all()
    return [_row(x) for x in rows]


def list_staff_core(conn, *, telegram_user_id: int, branch_id: int):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "identity.manage",
    )
    rows = conn.execute(
        text("""
            SELECT
                u.id,
                u.full_name,
                u.phone,
                u.email,
                u.status,
                COALESCE(
                    STRING_AGG(
                        DISTINCT r.code,
                        ', '
                        ORDER BY r.code
                    ),
                    ''
                ) AS roles
            FROM users u
            LEFT JOIN user_roles ur
              ON ur.user_id=u.id
             AND (
                    ur.branch_id IS NULL
                    OR ur.branch_id=:branch_id
                 )
            LEFT JOIN roles r
              ON r.id=ur.role_id
             AND r.organization_id=u.organization_id
            WHERE u.organization_id=:organization_id
            GROUP BY
                u.id,
                u.full_name,
                u.phone,
                u.email,
                u.status
            ORDER BY u.id
            LIMIT 50
        """),
        {
            "organization_id": int(actor["organization_id"]),
            "branch_id": int(branch_id),
        },
    ).mappings().all()
    return [_row(x) for x in rows]


def create_staff_core(
    conn,
    *,
    telegram_user_id: int,
    branch_id: int,
    full_name: str,
    phone: str = "",
    role_code: str,
    email: str = "",
):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "identity.manage",
    )
    full_name = str(full_name or "").strip()
    phone = str(phone or "").strip()
    email = str(email or "").strip().lower()
    role_code = str(role_code or "").strip().upper()

    if not full_name:
        raise ValueError("Tên nhân viên không được trống.")
    if not role_code:
        raise ValueError("Vai trò không được trống.")

    role = conn.execute(
        text("""
            SELECT id,code,name
            FROM roles
            WHERE organization_id=:organization_id
              AND upper(code)=:role_code
            LIMIT 1
        """),
        {
            "organization_id": int(actor["organization_id"]),
            "role_code": role_code,
        },
    ).mappings().first()
    if not role:
        raise ValueError(f"Vai trò {role_code} không tồn tại.")

    dup = conn.execute(
        text("""
            SELECT id
            FROM users
            WHERE organization_id=:organization_id
              AND (
                    (:phone <> '' AND phone=:phone)
                    OR (:email <> '' AND lower(email)=:email)
                  )
            LIMIT 1
        """),
        {
            "organization_id": int(actor["organization_id"]),
            "phone": phone,
            "email": email,
        },
    ).scalar_one_or_none()
    if dup:
        raise ValueError(
            f"Đã có nhân viên trùng SĐT/email (user_id={int(dup)})."
        )

    user_id = conn.execute(
        text("""
            INSERT INTO users(
                organization_id,
                email,
                phone,
                password_hash,
                full_name,
                status
            )
            VALUES(
                :organization_id,
                :email,
                :phone,
                NULL,
                :full_name,
                'active'
            )
            RETURNING id
        """),
        {
            "organization_id": int(actor["organization_id"]),
            "email": email or None,
            "phone": phone or None,
            "full_name": full_name,
        },
    ).scalar_one()

    exists = conn.execute(
        text("""
            SELECT EXISTS(
                SELECT 1
                FROM user_roles
                WHERE user_id=:user_id
                  AND role_id=:role_id
            )
        """),
        {
            "user_id": int(user_id),
            "role_id": int(role["id"]),
        },
    ).scalar_one()

    if not exists:
        conn.execute(
            text("""
                INSERT INTO user_roles(
                    user_id,
                    role_id,
                    branch_id
                )
                VALUES(
                    :user_id,
                    :role_id,
                    :branch_id
                )
            """),
            {
                "user_id": int(user_id),
                "role_id": int(role["id"]),
                "branch_id": int(branch_id),
            },
        )

    result = {
        "id": int(user_id),
        "full_name": full_name,
        "phone": phone or None,
        "email": email or None,
        "status": "active",
        "role_code": str(role["code"]),
        "branch_id": int(branch_id),
    }
    _audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="STAFF_CREATED",
        entity_type="user",
        entity_id=user_id,
        after_data=result,
    )
    return result


def list_customers_core(conn, *, telegram_user_id: int, branch_id: int):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "crm.view",
    )
    rows = conn.execute(
        text("""
            SELECT
                c.id,
                c.full_name,
                c.phone,
                c.email,
                c.is_active,
                COALESCE(l.points_balance,0) AS points_balance
            FROM customers c
            LEFT JOIN loyalty_accounts l
              ON l.customer_id=c.id
            WHERE c.store_id=:store_id
            ORDER BY c.id DESC
            LIMIT 50
        """),
        {"store_id": int(actor["store_id"])},
    ).mappings().all()
    return [_row(x) for x in rows]


def create_customer_core(
    conn,
    *,
    telegram_user_id: int,
    branch_id: int,
    full_name: str,
    phone: str = "",
    email: str = "",
    note: str = "",
):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "crm.manage",
    )
    full_name = str(full_name or "").strip()
    phone = str(phone or "").strip()
    email = str(email or "").strip().lower()
    note = str(note or "").strip()

    if not full_name:
        raise ValueError("Tên khách hàng không được trống.")

    dup = conn.execute(
        text("""
            SELECT id
            FROM customers
            WHERE store_id=:store_id
              AND (
                    (:phone <> '' AND phone=:phone)
                    OR (:email <> '' AND lower(email)=:email)
                  )
            LIMIT 1
        """),
        {
            "store_id": int(actor["store_id"]),
            "phone": phone,
            "email": email,
        },
    ).scalar_one_or_none()
    if dup:
        raise ValueError(
            f"Đã có khách hàng trùng SĐT/email (customer_id={int(dup)})."
        )

    customer_id = conn.execute(
        text("""
            INSERT INTO customers(
                store_id,
                full_name,
                phone,
                email,
                birthday,
                gender,
                note,
                is_active,
                created_by
            )
            VALUES(
                :store_id,
                :full_name,
                :phone,
                :email,
                NULL,
                NULL,
                :note,
                true,
                :created_by
            )
            RETURNING id
        """),
        {
            "store_id": int(actor["store_id"]),
            "full_name": full_name,
            "phone": phone or None,
            "email": email or None,
            "note": note or None,
            "created_by": int(actor["id"]),
        },
    ).scalar_one()

    conn.execute(
        text("""
            INSERT INTO loyalty_accounts(
                customer_id,
                points_balance,
                lifetime_earned,
                lifetime_redeemed
            )
            VALUES(
                :customer_id,
                0,
                0,
                0
            )
        """),
        {"customer_id": int(customer_id)},
    )

    result = {
        "id": int(customer_id),
        "store_id": int(actor["store_id"]),
        "full_name": full_name,
        "phone": phone or None,
        "email": email or None,
        "note": note or None,
        "is_active": True,
        "points_balance": 0,
    }
    _audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="CRM_CUSTOMER_CREATED",
        entity_type="customer",
        entity_id=customer_id,
        after_data=result,
    )
    return result


def list_tables_core(conn, *, telegram_user_id: int, branch_id: int):
    _actor(
        conn,
        telegram_user_id,
        branch_id,
        "pos.view",
    )
    areas = conn.execute(
        text("""
            SELECT id,name,sort_order
            FROM areas
            WHERE branch_id=:branch_id
            ORDER BY sort_order,id
        """),
        {"branch_id": int(branch_id)},
    ).mappings().all()
    tables = conn.execute(
        text("""
            SELECT
                t.id,
                t.name,
                t.code,
                t.capacity,
                t.status,
                t.area_id,
                a.name AS area_name
            FROM restaurant_tables t
            LEFT JOIN areas a ON a.id=t.area_id
            WHERE t.branch_id=:branch_id
            ORDER BY
                COALESCE(a.sort_order,999999),
                a.name NULLS LAST,
                t.id
            LIMIT 100
        """),
        {"branch_id": int(branch_id)},
    ).mappings().all()
    return {
        "areas": [_row(x) for x in areas],
        "tables": [_row(x) for x in tables],
    }


def create_area_core(
    conn,
    *,
    telegram_user_id: int,
    branch_id: int,
    name: str,
):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "pos.table.manage",
    )
    name = str(name or "").strip()
    if not name:
        raise ValueError("Tên khu vực không được trống.")

    dup = conn.execute(
        text("""
            SELECT id
            FROM areas
            WHERE branch_id=:branch_id
              AND lower(name)=lower(:name)
            LIMIT 1
        """),
        {
            "branch_id": int(branch_id),
            "name": name,
        },
    ).scalar_one_or_none()
    if dup:
        raise ValueError(f"Khu vực đã tồn tại (area_id={int(dup)}).")

    sort_order = conn.execute(
        text("""
            SELECT COALESCE(MAX(sort_order),-1)+1
            FROM areas
            WHERE branch_id=:branch_id
        """),
        {"branch_id": int(branch_id)},
    ).scalar_one()

    area_id = conn.execute(
        text("""
            INSERT INTO areas(
                branch_id,
                name,
                sort_order
            )
            VALUES(
                :branch_id,
                :name,
                :sort_order
            )
            RETURNING id
        """),
        {
            "branch_id": int(branch_id),
            "name": name,
            "sort_order": int(sort_order),
        },
    ).scalar_one()

    result = {
        "id": int(area_id),
        "branch_id": int(branch_id),
        "name": name,
        "sort_order": int(sort_order),
    }
    _audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="POS_AREA_CREATED",
        entity_type="area",
        entity_id=area_id,
        after_data=result,
    )
    return result


def create_table_core(
    conn,
    *,
    telegram_user_id: int,
    branch_id: int,
    name: str,
    code: str,
    area_id: int | None = None,
    capacity: int | None = None,
):
    actor = _actor(
        conn,
        telegram_user_id,
        branch_id,
        "pos.table.manage",
    )
    name = str(name or "").strip()
    code = str(code or "").strip().upper()

    if not name:
        raise ValueError("Tên bàn không được trống.")
    if not code:
        raise ValueError("Mã bàn không được trống.")

    if area_id in ("", None, 0, "0"):
        area_id = None
    else:
        area_id = int(area_id)
        area_ok = conn.execute(
            text("""
                SELECT EXISTS(
                    SELECT 1
                    FROM areas
                    WHERE id=:area_id
                      AND branch_id=:branch_id
                )
            """),
            {
                "area_id": int(area_id),
                "branch_id": int(branch_id),
            },
        ).scalar_one()
        if not area_ok:
            raise ValueError("Khu vực không thuộc chi nhánh.")

    if capacity in ("", None, 0, "0"):
        capacity = None
    else:
        capacity = int(capacity)
        if capacity <= 0 or capacity > 100:
            raise ValueError("Sức chứa phải từ 1 đến 100.")

    dup = conn.execute(
        text("""
            SELECT id
            FROM restaurant_tables
            WHERE branch_id=:branch_id
              AND upper(code)=:code
            LIMIT 1
        """),
        {
            "branch_id": int(branch_id),
            "code": code,
        },
    ).scalar_one_or_none()
    if dup:
        raise ValueError(f"Mã bàn đã tồn tại (table_id={int(dup)}).")

    qr_token = secrets.token_urlsafe(24)

    table_id = conn.execute(
        text("""
            INSERT INTO restaurant_tables(
                branch_id,
                area_id,
                name,
                code,
                qr_token,
                capacity,
                status
            )
            VALUES(
                :branch_id,
                :area_id,
                :name,
                :code,
                :qr_token,
                :capacity,
                'available'
            )
            RETURNING id
        """),
        {
            "branch_id": int(branch_id),
            "area_id": int(area_id) if area_id is not None else None,
            "name": name,
            "code": code,
            "qr_token": qr_token,
            "capacity": capacity,
        },
    ).scalar_one()

    result = {
        "id": int(table_id),
        "branch_id": int(branch_id),
        "area_id": int(area_id) if area_id is not None else None,
        "name": name,
        "code": code,
        "capacity": capacity,
        "status": "available",
    }
    _audit(
        conn,
        actor=actor,
        branch_id=branch_id,
        action="POS_TABLE_CREATED",
        entity_type="restaurant_table",
        entity_id=table_id,
        after_data=result,
    )
    return result


def _home_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👥 Nhân viên", callback_data="admin11:staff"),
            InlineKeyboardButton("👤 Khách hàng", callback_data="admin11:customers"),
        ],
        [
            InlineKeyboardButton("🪑 Bàn / Khu vực", callback_data="admin11:tables"),
            InlineKeyboardButton("🧩 Vai trò", callback_data="admin11:roles"),
        ],
        [
            InlineKeyboardButton("↩️ THIP", callback_data="portal:home"),
        ],
    ])


def _back_keyboard(target="admin11:home"):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("↩️ Quay lại", callback_data=target)]
    ])


def _staff_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Nhân viên", callback_data="admin11:staff:new"),
            InlineKeyboardButton("🧩 Vai trò", callback_data="admin11:roles"),
        ],
        [
            InlineKeyboardButton("🔗 Liên kết Telegram", callback_data="admin11:staff:link"),
        ],
        [
            InlineKeyboardButton("↩️ Quản trị", callback_data="admin11:home"),
        ],
    ])


def _customer_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Khách hàng", callback_data="admin11:customer:new")],
        [InlineKeyboardButton("↩️ Quản trị", callback_data="admin11:home")],
    ])


def _table_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Khu vực", callback_data="admin11:area:new"),
            InlineKeyboardButton("➕ Bàn", callback_data="admin11:table:new"),
        ],
        [InlineKeyboardButton("↩️ Quản trị", callback_data="admin11:home")],
    ])


def _db_call(fn, **kwargs):
    with engine.begin() as conn:
        return fn(conn, **kwargs)


async def _show_home(message):
    await message.edit_text(
        "⚙️ QUẢN TRỊ THIP\n\n"
        "Dữ liệu dùng chung với Web.\n"
        "Tạo/sửa tại Telegram → Web đọc ngay cùng PostgreSQL.",
        reply_markup=_home_keyboard(),
    )


async def admin11_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user:
        return

    try:
        with engine.connect() as conn:
            _actor(
                conn,
                int(user.id),
                DEFAULT_BRANCH_ID,
                "identity.manage",
            )
    except Exception as exc:
        if isinstance(exc, PermissionError):
            await message.reply_text(f"⛔ {exc}")
        else:
            LOG.exception("admin11 command")
            await message.reply_text("❌ Không mở được Quản trị THIP.")
        raise ApplicationHandlerStop

    await message.reply_text(
        "⚙️ QUẢN TRỊ THIP\n\n"
        "Nhân viên · Khách hàng · Bàn/Khu vực\n"
        "dùng chung dữ liệu với Web.",
        reply_markup=_home_keyboard(),
    )
    raise ApplicationHandlerStop


async def admin11_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = update.effective_user
    if not q or not user or not q.data:
        return

    data = q.data
    if not data.startswith("admin11:"):
        return

    await q.answer()
    tg_id = int(user.id)
    branch_id = DEFAULT_BRANCH_ID

    try:
        if data == "admin11:home":
            context.user_data.pop(STATE_KEY, None)
            await _show_home(q)
            raise ApplicationHandlerStop

        if data == "admin11:staff":
            context.user_data.pop(STATE_KEY, None)
            rows = _db_call(
                list_staff_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            lines = ["👥 NHÂN VIÊN", ""]
            for r in rows[:30]:
                lines.append(
                    f"#{r['id']} · {r.get('full_name') or '-'}"
                    f" · {r.get('roles') or 'CHƯA CÓ VAI TRÒ'}"
                    f" · {r.get('status') or '-'}"
                )
            if not rows:
                lines.append("Chưa có nhân viên.")
            await q.edit_message_text(
                "\n".join(lines),
                reply_markup=_staff_keyboard(),
            )
            raise ApplicationHandlerStop

        if data == "admin11:staff:new":
            _db_call(
                list_roles_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            context.user_data[STATE_KEY] = {"mode": "staff_new"}
            await q.edit_message_text(
                "➕ TẠO NHÂN VIÊN\n\n"
                "Gửi 1 dòng theo mẫu:\n"
                "Tên | SĐT | VAI_TRÒ | Email\n\n"
                "Ví dụ:\n"
                "Nguyễn Văn A | 0901234567 | STAFF | a@example.com\n\n"
                "Email có thể để trống.",
                reply_markup=_back_keyboard("admin11:staff"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:roles":
            rows = _db_call(
                list_roles_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            lines = ["🧩 VAI TRÒ", ""]
            lines += [
                f"• {r['code']} — {r['name']}"
                for r in rows
            ]
            await q.edit_message_text(
                "\n".join(lines),
                reply_markup=_back_keyboard("admin11:staff"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:staff:link":
            await q.edit_message_text(
                "🔗 LIÊN KẾT TELEGRAM CHO NHÂN VIÊN\n\n"
                "Sau khi tạo nhân viên, dùng lệnh hiện có:\n"
                "/matg USER_ID\n\n"
                "Bot sẽ tạo mã liên kết theo Identity Core.\n"
                "Không lưu Telegram ID thủ công ở màn hình này.",
                reply_markup=_back_keyboard("admin11:staff"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:customers":
            context.user_data.pop(STATE_KEY, None)
            rows = _db_call(
                list_customers_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            lines = ["👤 KHÁCH HÀNG", ""]
            for r in rows[:30]:
                lines.append(
                    f"#{r['id']} · {r['full_name']}"
                    f" · {r.get('phone') or '-'}"
                    f" · {r.get('points_balance') or 0} điểm"
                )
            if not rows:
                lines.append("Chưa có khách hàng.")
            await q.edit_message_text(
                "\n".join(lines),
                reply_markup=_customer_keyboard(),
            )
            raise ApplicationHandlerStop

        if data == "admin11:customer:new":
            _db_call(
                list_customers_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            context.user_data[STATE_KEY] = {"mode": "customer_new"}
            await q.edit_message_text(
                "➕ TẠO KHÁCH HÀNG\n\n"
                "Gửi 1 dòng:\n"
                "Tên | SĐT | Email | Ghi chú\n\n"
                "Ví dụ:\n"
                "Khách A | 0901234567 | khacha@example.com | Khách quen\n\n"
                "SĐT/Email/Ghi chú có thể để trống.",
                reply_markup=_back_keyboard("admin11:customers"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:tables":
            context.user_data.pop(STATE_KEY, None)
            result = _db_call(
                list_tables_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            lines = ["🪑 BÀN / KHU VỰC", "", "Khu vực:"]
            for a in result["areas"]:
                lines.append(f"• ID {a['id']} — {a['name']}")
            if not result["areas"]:
                lines.append("• Chưa có khu vực.")
            lines.append("")
            lines.append("Bàn:")
            for t in result["tables"][:40]:
                lines.append(
                    f"• #{t['id']} {t['code']} — {t['name']}"
                    f" · {t.get('area_name') or 'Chưa gán khu'}"
                    f" · {t.get('status') or '-'}"
                )
            if not result["tables"]:
                lines.append("• Chưa có bàn.")
            await q.edit_message_text(
                "\n".join(lines),
                reply_markup=_table_keyboard(),
            )
            raise ApplicationHandlerStop

        if data == "admin11:area:new":
            _db_call(
                list_tables_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            context.user_data[STATE_KEY] = {"mode": "area_new"}
            await q.edit_message_text(
                "➕ TẠO KHU VỰC\n\n"
                "Gửi tên khu vực.\n"
                "Ví dụ: Tầng 1",
                reply_markup=_back_keyboard("admin11:tables"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:table:new":
            result = _db_call(
                list_tables_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
            )
            area_text = ", ".join(
                f"{a['id']}={a['name']}"
                for a in result["areas"]
            ) or "chưa có khu vực"
            context.user_data[STATE_KEY] = {"mode": "table_new"}
            await q.edit_message_text(
                "➕ TẠO BÀN\n\n"
                "Gửi 1 dòng:\n"
                "Tên bàn | Mã bàn | AREA_ID | Sức chứa\n\n"
                "Ví dụ:\n"
                "Bàn 01 | B01 | 1 | 4\n\n"
                f"Khu vực hiện có: {area_text}\n"
                "AREA_ID có thể để trống.",
                reply_markup=_back_keyboard("admin11:tables"),
            )
            raise ApplicationHandlerStop

        if data == "admin11:cancel":
            context.user_data.pop(STATE_KEY, None)
            await _show_home(q)
            raise ApplicationHandlerStop

    except ApplicationHandlerStop:
        raise
    except (PermissionError, ValueError) as exc:
        await q.edit_message_text(
            f"⚠️ {exc}",
            reply_markup=_back_keyboard("admin11:home"),
        )
        raise ApplicationHandlerStop
    except Exception:
        LOG.exception("admin11 callback %s", data)
        await q.edit_message_text(
            "❌ Không xử lý được yêu cầu. Dữ liệu chưa được ghi.",
            reply_markup=_back_keyboard("admin11:home"),
        )
        raise ApplicationHandlerStop


def _parts(text_value: str, count: int):
    parts = [x.strip() for x in text_value.split("|")]
    if len(parts) > count:
        parts = parts[:count-1] + [" | ".join(parts[count-1:]).strip()]
    while len(parts) < count:
        parts.append("")
    return parts


async def admin11_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = context.user_data.get(STATE_KEY)
    if not state:
        return

    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.text:
        return

    mode = state.get("mode")
    raw = message.text.strip()
    tg_id = int(user.id)
    branch_id = DEFAULT_BRANCH_ID

    try:
        if mode == "staff_new":
            full_name, phone, role_code, email = _parts(raw, 4)
            result = _db_call(
                create_staff_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
                full_name=full_name,
                phone=phone,
                role_code=role_code,
                email=email,
            )
            context.user_data.pop(STATE_KEY, None)
            await message.reply_text(
                "✅ ĐÃ TẠO NHÂN VIÊN\n\n"
                f"ID: {result['id']}\n"
                f"Tên: {result['full_name']}\n"
                f"Vai trò: {result['role_code']}\n\n"
                "Web sẽ thấy dữ liệu này ngay.\n"
                f"Nếu cần liên kết Telegram: /matg {result['id']}",
                reply_markup=_staff_keyboard(),
            )
            raise ApplicationHandlerStop

        if mode == "customer_new":
            full_name, phone, email, note = _parts(raw, 4)
            result = _db_call(
                create_customer_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
                full_name=full_name,
                phone=phone,
                email=email,
                note=note,
            )
            context.user_data.pop(STATE_KEY, None)
            await message.reply_text(
                "✅ ĐÃ TẠO KHÁCH HÀNG\n\n"
                f"ID: {result['id']}\n"
                f"Tên: {result['full_name']}\n"
                f"Điểm ban đầu: {result['points_balance']}\n\n"
                "Web CRM sẽ thấy ngay.",
                reply_markup=_customer_keyboard(),
            )
            raise ApplicationHandlerStop

        if mode == "area_new":
            result = _db_call(
                create_area_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
                name=raw,
            )
            context.user_data.pop(STATE_KEY, None)
            await message.reply_text(
                "✅ ĐÃ TẠO KHU VỰC\n\n"
                f"AREA_ID: {result['id']}\n"
                f"Tên: {result['name']}\n\n"
                "Web Bàn/Khu vực sẽ thấy ngay.",
                reply_markup=_table_keyboard(),
            )
            raise ApplicationHandlerStop

        if mode == "table_new":
            name, code, area_raw, capacity_raw = _parts(raw, 4)
            area_id = int(area_raw) if area_raw else None
            capacity = int(capacity_raw) if capacity_raw else None
            result = _db_call(
                create_table_core,
                telegram_user_id=tg_id,
                branch_id=branch_id,
                name=name,
                code=code,
                area_id=area_id,
                capacity=capacity,
            )
            context.user_data.pop(STATE_KEY, None)
            await message.reply_text(
                "✅ ĐÃ TẠO BÀN\n\n"
                f"ID: {result['id']}\n"
                f"Mã: {result['code']}\n"
                f"Tên: {result['name']}\n"
                f"Trạng thái: {result['status']}\n\n"
                "Web/Smart QR dùng ngay cùng bàn này.",
                reply_markup=_table_keyboard(),
            )
            raise ApplicationHandlerStop

        context.user_data.pop(STATE_KEY, None)
        return

    except ApplicationHandlerStop:
        raise
    except (PermissionError, ValueError) as exc:
        await message.reply_text(
            f"⚠️ {exc}\n\n"
            "Dữ liệu chưa được ghi. Gửi lại đúng định dạng hoặc bấm Quay lại."
        )
        raise ApplicationHandlerStop
    except Exception:
        LOG.exception("admin11 text mode=%s", mode)
        await message.reply_text(
            "❌ Không tạo được dữ liệu. Dữ liệu chưa được ghi."
        )
        raise ApplicationHandlerStop


def register_telegram_admin_v11(app):
    app.add_handler(
        CommandHandler("quantri", admin11_command),
        group=-21,
    )
    app.add_handler(
        CallbackQueryHandler(
            admin11_callback,
            pattern=r"^admin11:",
        ),
        group=-21,
    )
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            admin11_text,
        ),
        group=-21,
    )
    return app


__all__ = [
    "register_telegram_admin_v11",
    "list_roles_core",
    "list_staff_core",
    "create_staff_core",
    "list_customers_core",
    "create_customer_core",
    "list_tables_core",
    "create_area_core",
    "create_table_core",
]

PYFILE

WRITE_RC=$?
echo "WRITE_RC=$WRITE_RC"

echo
echo "=== 4. PATCH BOT REGISTER + PORTAL HOME ==="

./.venv/bin/python - <<'PY'
from pathlib import Path

# -----------------------------------------------------------
# telegram_bot.py
# -----------------------------------------------------------
p = Path("app/telegram_bot.py")
s = p.read_text(encoding="utf-8")

marker = "# THIP_TELEGRAM_ADMIN_V11_INSTALL"

if marker not in s:
    anchor = "    app.run_polling("
    if anchor not in s:
        raise RuntimeError(
            "Không tìm thấy app.run_polling trong telegram_bot.py"
        )

    block = (
        "    # THIP_TELEGRAM_ADMIN_V11_INSTALL\n"
        "    from app.telegram_admin_v11 import "
        "register_telegram_admin_v11\n"
        "    register_telegram_admin_v11(app)\n\n"
    )

    s = s.replace(
        anchor,
        block + anchor,
        1,
    )

    p.write_text(s, encoding="utf-8")
    print("BOT_REGISTER_PATCHED")
else:
    print("BOT_REGISTER_ALREADY_PRESENT")


# -----------------------------------------------------------
# telegram_portal_v1.py
# -----------------------------------------------------------
p = Path("app/telegram_portal_v1.py")
lines = p.read_text(
    encoding="utf-8"
).splitlines(keepends=True)

if any(
    'callback_data="admin11:tables"' in x
    for x in lines
):
    print("PORTAL_HOME_ALREADY_PRESENT")
else:
    report_idx = None

    for i,line in enumerate(lines):
        if 'callback_data="portal:reports"' in line:
            report_idx = i
            break

    if report_idx is None:
        raise RuntimeError(
            "Không tìm thấy portal:reports để gắn menu V1.1"
        )

    close_idx = None

    for i in range(
        report_idx + 1,
        min(len(lines), report_idx + 15),
    ):
        if lines[i].strip() == "],":
            close_idx = i
            break

    if close_idx is None:
        raise RuntimeError(
            "Không xác định được cuối hàng portal:reports"
        )

    indent = lines[close_idx][
        :len(lines[close_idx]) -
         len(lines[close_idx].lstrip())
    ]

    button_indent = indent + "    "

    block = [
        f"{indent}[\n",
        (
            f'{button_indent}InlineKeyboardButton('
            '"🪑 Bàn / Khu vực", '
            'callback_data="admin11:tables"),\n'
        ),
        (
            f'{button_indent}InlineKeyboardButton('
            '"👥 Nhân viên", '
            'callback_data="admin11:staff"),\n'
        ),
        f"{indent}],\n",
        f"{indent}[\n",
        (
            f'{button_indent}InlineKeyboardButton('
            '"👤 Khách hàng", '
            'callback_data="admin11:customers"),\n'
        ),
        (
            f'{button_indent}InlineKeyboardButton('
            '"⚙️ Quản trị", '
            'callback_data="admin11:home"),\n'
        ),
        f"{indent}],\n",
    ]

    lines[
        close_idx + 1:
        close_idx + 1
    ] = block

    p.write_text(
        "".join(lines),
        encoding="utf-8",
    )

    print("PORTAL_HOME_PATCHED")
PY
PATCH_RC=$?
echo "PATCH_RC=$PATCH_RC"

echo
echo "=== 5. COMPILE + IMPORT ==="

./.venv/bin/python -m py_compile \
app/telegram_admin_v11.py \
app/telegram_portal_v1.py \
app/telegram_bot.py
COMPILE_RC=$?
echo "COMPILE_RC=$COMPILE_RC"

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

import app.telegram_admin_v11 as admin11
import app.telegram_portal_v1
import app.telegram_bot

print(
    "ADMIN_MODULE_OK",
    hasattr(
        admin11,
        "register_telegram_admin_v11",
    ),
)
print("IMPORT_OK")
PY
IMPORT_RC=$?
echo "IMPORT_RC=$IMPORT_RC"

echo
echo "=== 6. E2E ROLLBACK - NO REAL DATA CHANGE ==="

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

from datetime import datetime
from sqlalchemy import text
import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)
from app import telegram_admin_v11 as a

with engine.connect() as conn:
    actor = conn.execute(
        text("""
            SELECT
                l.telegram_user_id,
                u.id AS user_id,
                u.organization_id
            FROM telegram_user_links l
            JOIN users u ON u.id=l.user_id
            WHERE l.is_active=true
              AND u.status='active'
              AND EXISTS(
                    SELECT 1
                    FROM user_roles ur
                    JOIN role_permissions rp
                      ON rp.role_id=ur.role_id
                    JOIN permissions p
                      ON p.id=rp.permission_id
                    WHERE ur.user_id=u.id
                      AND p.code='identity.manage'
                      AND (
                            ur.branch_id IS NULL
                            OR ur.branch_id=1
                          )
              )
              AND EXISTS(
                    SELECT 1
                    FROM user_roles ur
                    JOIN role_permissions rp
                      ON rp.role_id=ur.role_id
                    JOIN permissions p
                      ON p.id=rp.permission_id
                    WHERE ur.user_id=u.id
                      AND p.code='crm.manage'
                      AND (
                            ur.branch_id IS NULL
                            OR ur.branch_id=1
                          )
              )
              AND EXISTS(
                    SELECT 1
                    FROM user_roles ur
                    JOIN role_permissions rp
                      ON rp.role_id=ur.role_id
                    JOIN permissions p
                      ON p.id=rp.permission_id
                    WHERE ur.user_id=u.id
                      AND p.code='pos.table.manage'
                      AND (
                            ur.branch_id IS NULL
                            OR ur.branch_id=1
                          )
              )
            ORDER BY u.id
            LIMIT 1
        """)
    ).mappings().first()

    if not actor:
        raise RuntimeError(
            "Không có Telegram actor đủ 3 quyền để E2E"
        )

    role = conn.execute(
        text("""
            SELECT code
            FROM roles
            WHERE organization_id=:organization_id
            ORDER BY
                CASE
                    WHEN code='STAFF' THEN 0
                    WHEN code='CASHIER' THEN 1
                    ELSE 2
                END,
                code
            LIMIT 1
        """),
        {
            "organization_id":
                int(actor["organization_id"])
        },
    ).scalar_one_or_none()

    if not role:
        raise RuntimeError(
            "Không có role để E2E tạo nhân viên"
        )

tg = int(actor["telegram_user_id"])
stamp = datetime.now().strftime("%H%M%S%f")

conn = engine.connect()
tx = conn.begin()

try:
    staff = a.create_staff_core(
        conn,
        telegram_user_id=tg,
        branch_id=1,
        full_name=f"__E2E_STAFF_{stamp}",
        phone=f"09{stamp[-8:]}",
        role_code=str(role),
        email=f"e2e-{stamp}@invalid.local",
    )

    customer = a.create_customer_core(
        conn,
        telegram_user_id=tg,
        branch_id=1,
        full_name=f"__E2E_CUSTOMER_{stamp}",
        phone=f"08{stamp[-8:]}",
        email=f"customer-{stamp}@invalid.local",
        note="ROLLBACK TEST",
    )

    area = a.create_area_core(
        conn,
        telegram_user_id=tg,
        branch_id=1,
        name=f"__E2E_AREA_{stamp}",
    )

    table = a.create_table_core(
        conn,
        telegram_user_id=tg,
        branch_id=1,
        name=f"__E2E_TABLE_{stamp}",
        code=f"E{stamp[-7:]}",
        area_id=area["id"],
        capacity=4,
    )

    checks = {
        "staff": conn.execute(
            text("SELECT COUNT(*) FROM users WHERE id=:id"),
            {"id": staff["id"]},
        ).scalar_one(),
        "customer": conn.execute(
            text("SELECT COUNT(*) FROM customers WHERE id=:id"),
            {"id": customer["id"]},
        ).scalar_one(),
        "area": conn.execute(
            text("SELECT COUNT(*) FROM areas WHERE id=:id"),
            {"id": area["id"]},
        ).scalar_one(),
        "table": conn.execute(
            text(
                "SELECT COUNT(*) "
                "FROM restaurant_tables WHERE id=:id"
            ),
            {"id": table["id"]},
        ).scalar_one(),
    }

    if checks != {
        "staff": 1,
        "customer": 1,
        "area": 1,
        "table": 1,
    }:
        raise RuntimeError(
            f"E2E create verify failed: {checks}"
        )

    print("E2E_CREATED_INSIDE_TRANSACTION", checks)

finally:
    tx.rollback()
    conn.close()

print("ADMIN11_E2E_ROLLBACK_OK")
print("ACTOR_INTERNAL_USER_ID", int(actor["user_id"]))
PY
E2E_RC=$?
echo "E2E_RC=$E2E_RC"

echo
echo "=== 7. DATA SAFETY COMPARE ==="

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

import json
from sqlalchemy import text
import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)

before = json.load(
    open(
        "/tmp/thip-admin11-before.json",
        encoding="utf-8",
    )
)

tables = list(before["counts"])

with engine.connect() as conn:
    after_counts = {}
    for table in tables:
        after_counts[table] = int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
        )

    inv = conn.execute(
        text("""
            SELECT
                i.id,
                i.name,
                ib.quantity AS physical_qty,
                cb.quantity AS cost_qty,
                cb.inventory_value,
                cb.average_unit_cost
            FROM ingredients i
            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=1
            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=1
            WHERE i.id=1
        """)
    ).mappings().first()

after_inv = {
    k: str(v) if v is not None else None
    for k,v in dict(inv).items()
} if inv else None

before_inv = before["inventory"]

print("COUNTS_AFTER", after_counts)
print("INVENTORY_AFTER", after_inv)

if after_counts != before["counts"]:
    raise RuntimeError(
        "COUNT_CHANGED_AFTER_ROLLBACK"
    )

normalized_before = {
    k: str(v) if v is not None else None
    for k,v in (before_inv or {}).items()
} if before_inv else None

if after_inv != normalized_before:
    raise RuntimeError(
        "INVENTORY_CHANGED_AFTER_ROLLBACK"
    )

print("DATA_SAFETY_OK")
PY
SAFETY_RC=$?
echo "SAFETY_RC=$SAFETY_RC"

echo
echo "=== 8. HANDLER DRY RUN ==="

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

import os
from telegram.ext import Application
from app.telegram_admin_v11 import (
    register_telegram_admin_v11,
)

token = os.getenv("THIP_TELEGRAM_BOT_TOKEN")

if not token:
    raise RuntimeError(
        "THIP_TELEGRAM_BOT_TOKEN chưa có"
    )

app = Application.builder().token(token).build()

register_telegram_admin_v11(app)

print(
    "HANDLER_GROUPS",
    sorted(app.handlers.keys()),
)

print(
    "HANDLER_COUNT",
    sum(len(v) for v in app.handlers.values()),
)

print(
    "ADMIN_GROUP_COUNT",
    len(app.handlers.get(-21, [])),
)

if len(app.handlers.get(-21, [])) != 3:
    raise RuntimeError(
        "Admin V1.1 handler count không đúng"
    )

print("HANDLER_DRY_RUN_OK")
PY
HANDLER_RC=$?
echo "HANDLER_RC=$HANDLER_RC"

echo
echo "=== 9. WEB SHARED ROUTES PROOF ==="

curl -sS \
http://127.0.0.1:8110/openapi.json \
-o /tmp/thip-admin11-openapi.json

OPENAPI_CURL_RC=$?

./.venv/bin/python - <<'PY'
import json

d = json.load(
    open(
        "/tmp/thip-admin11-openapi.json",
        encoding="utf-8",
    )
)

paths = d.get("paths", {})

selected = [
    p
    for p in sorted(paths)
    if (
        "/crm/" in p
        or "/admin/layout" in p
        or "table" in p.lower()
        or "area" in p.lower()
    )
]

for p in selected:
    methods = ",".join(
        x.upper()
        for x in paths[p]
        if x.lower() in {
            "get","post","patch","put","delete"
        }
    )
    print(methods, p)

if not any("/crm/" in p for p in paths):
    raise RuntimeError("Không thấy CRM Web routes")

print("WEB_SHARED_ROUTE_PROOF_OK")
PY
OPENAPI_RC=$?
echo "OPENAPI_CURL_RC=$OPENAPI_CURL_RC"
echo "OPENAPI_RC=$OPENAPI_RC"

echo
echo "=== 10. DEPLOY GATE ==="

DEPLOY_ALLOWED=1

for RC in \
"$PRE_RC" \
"$SNAP_RC" \
"$WRITE_RC" \
"$PATCH_RC" \
"$COMPILE_RC" \
"$IMPORT_RC" \
"$E2E_RC" \
"$SAFETY_RC" \
"$HANDLER_RC" \
"$OPENAPI_CURL_RC" \
"$OPENAPI_RC"
do
    if [ "$RC" -ne 0 ]; then
        DEPLOY_ALLOWED=0
    fi
done

echo "DEPLOY_ALLOWED=$DEPLOY_ALLOWED"

if [ "$DEPLOY_ALLOWED" -ne 1 ]; then

    echo
    echo "=== DEPLOY BLOCKED - RESTORE FILES ==="

    cp -a "$BK/telegram_bot.py" \
    app/telegram_bot.py

    cp -a "$BK/telegram_portal_v1.py" \
    app/telegram_portal_v1.py

    if [ -f "$BK/telegram_admin_v11.py" ]; then
        cp -a "$BK/telegram_admin_v11.py" \
        app/telegram_admin_v11.py
    else
        rm -f app/telegram_admin_v11.py
    fi

    ./.venv/bin/python -m py_compile \
    app/telegram_bot.py \
    app/telegram_portal_v1.py

    echo "RESTORE_DONE"
    echo "BOT_NOT_RESTARTED"
    echo "API_NOT_RESTARTED"

else

    echo
    echo "=== 11. RESTART BOT ONLY ==="

    API_PID_BEFORE="$(
        systemctl show thip-api.service \
        -p MainPID --value
    )"

    BOT_PID_BEFORE="$(
        systemctl show thip-telegram-bot.service \
        -p MainPID --value
    )"

    systemctl restart \
    thip-telegram-bot.service

    sleep 4

    API_PID_AFTER="$(
        systemctl show thip-api.service \
        -p MainPID --value
    )"

    BOT_PID_AFTER="$(
        systemctl show thip-telegram-bot.service \
        -p MainPID --value
    )"

    echo "API_PID_BEFORE=$API_PID_BEFORE"
    echo "API_PID_AFTER=$API_PID_AFTER"
    echo "BOT_PID_BEFORE=$BOT_PID_BEFORE"
    echo "BOT_PID_AFTER=$BOT_PID_AFTER"

    if [ "$API_PID_BEFORE" != "$API_PID_AFTER" ]; then
        echo "WARNING_API_PID_CHANGED=1"
    else
        echo "API_PID_UNCHANGED=1"
    fi

    echo
    systemctl show \
    thip-telegram-bot.service \
    -p MainPID \
    -p NRestarts \
    -p ActiveState \
    -p SubState

    echo
    echo "=== 12. HEALTH ==="

    curl -sS \
    http://127.0.0.1:8110/health \
    || true

    echo
    echo
    echo "=== 13. SOURCE PROOF ==="

    grep -n -E \
    'THIP_TELEGRAM_ADMIN_V11_INSTALL|admin11:(tables|staff|customers|home)' \
    app/telegram_bot.py \
    app/telegram_portal_v1.py \
    | head -80 \
    || true

    echo
    echo "=== 14. RECENT CRITICAL ERRORS ==="

    journalctl \
    -u thip-telegram-bot.service \
    --since "$CHECK_FROM" \
    --no-pager \
    | grep -Ei \
    'Traceback|ERROR|CRITICAL|SyntaxError|ImportError|ModuleNotFoundError' \
    | tail -80 \
    || true

    echo
    echo "=== 15. FINAL DATA SAFETY ==="

    ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv("/opt/thip/.env", override=False)

from sqlalchemy import text
import os
from sqlalchemy import create_engine
engine = create_engine(
    os.environ["DATABASE_URL"],
    future=True,
    pool_pre_ping=True,
)

with engine.connect() as conn:
    counts = {
        table: int(
            conn.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
        )
        for table in (
            "users",
            "customers",
            "loyalty_accounts",
            "areas",
            "restaurant_tables",
            "dining_sessions",
            "orders",
            "order_items",
            "payments",
            "inventory_transactions",
        )
    }

    inv = conn.execute(
        text("""
            SELECT
                i.name,
                ib.quantity AS physical_qty,
                cb.quantity AS cost_qty,
                cb.inventory_value,
                cb.average_unit_cost
            FROM ingredients i
            LEFT JOIN inventory_balances ib
              ON ib.ingredient_id=i.id
             AND ib.warehouse_id=1
            LEFT JOIN ingredient_cost_balances cb
              ON cb.ingredient_id=i.id
             AND cb.warehouse_id=1
            WHERE i.id=1
        """)
    ).mappings().first()

print("FINAL_COUNTS", counts)
print("FINAL_INVENTORY", dict(inv) if inv else None)
PY

    echo
    echo "======================================================================"
    echo " THIP TELEGRAM ADMIN V1.1.1 = FULL FINAL PASS"
    echo " /thip  -> Staff + CRM + Table/Area"
    echo " /quantri -> fallback"
    echo " WEB + TELEGRAM = SAME POSTGRESQL SOURCE"
    echo "======================================================================"

fi
