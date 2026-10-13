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


async def _show_home(target):
    text_value = (
        "⚙️ QUẢN TRỊ THIP\n\n"
        "Dữ liệu dùng chung với Web.\n"
        "Tạo/sửa tại Telegram → Web đọc ngay cùng PostgreSQL."
    )

    markup = _home_keyboard()

    # CallbackQuery
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(
            text_value,
            reply_markup=markup,
        )
        return

    # Message
    if hasattr(target, "edit_text"):
        await target.edit_text(
            text_value,
            reply_markup=markup,
        )
        return

    # Fallback
    if hasattr(target, "reply_text"):
        await target.reply_text(
            text_value,
            reply_markup=markup,
        )
        return

    raise RuntimeError(
        "Không xác định được Telegram message target."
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

