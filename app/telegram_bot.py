import os
import json
import uuid
import hashlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)
from sqlalchemy import create_engine, text
from app.web_auth import (
    set_web_pin,
    revoke_all_sessions,
)
from app.pos_service import (
    list_tables as pos_list_tables,
    list_menu as pos_list_menu,
    get_order_detail as pos_get_order_detail,
)
from app.staff_admin import (
    create_staff,
    list_staff,
    assign_role,
    remove_role,
    set_user_status,
    update_staff_name,
    issue_staff_link_token,
    list_roles,
    list_branches,
)
from app.identity import (
    consume_link_token,
    resolve_telegram_user,
    require_telegram_permission,
    touch_telegram_link,
    list_user_roles,
)
from app.vision_inventory import analyze_inventory_image
from app.inventory_cost_bridge import confirm_inventory_detection
from app.stock_count import confirm_stock_count
from app.inventory_cost_bridge import apply_stock_adjustment
from app.shift_inventory import save_shift_count
from app.shift_variance import calculate_shift_variance
from app.shift_finance import build_shift_financial_report
from app.shift_close import close_shift
from app.incident_report import list_incidents, incident_summary
from app.shift_investigator import investigate_shift_loss
from app.loss_incident import upsert_loss_incident
from app.daily_report import build_daily_loss_report
from app.loss_investigator import investigate_loss
from app.ai_investigation_summary import summarize_investigation
from app.investigation_formatter import fmt_qty, build_investigation_timeline, build_evidence_text
from app.loss_window import find_loss_window

load_dotenv("/opt/thip/.env")

TOKEN = os.environ["THIP_TELEGRAM_BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]

DEFAULT_BRANCH_ID = int(os.getenv("THIP_DEFAULT_BRANCH_ID", "1"))
DEFAULT_WAREHOUSE_ID = int(os.getenv("THIP_DEFAULT_WAREHOUSE_ID", "1"))

IMAGE_DIR = Path("/opt/thip/data/inventory-images")
IMAGE_DIR.mkdir(parents=True, exist_ok=True)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)


# THIP_TELEGRAM_IDENTITY_V11

class TelegramAccessDenied(Exception):
    pass


def telegram_internal_actor(
    update,
    permission_code: str,
    conn=None,
):
    tg_user = update.effective_user

    if not tg_user:
        raise TelegramAccessDenied(
            "Không xác định được Telegram user."
        )

    def resolve(db):

        try:
            identity = require_telegram_permission(
                db,
                telegram_user_id=int(tg_user.id),
                permission_code=permission_code,
                organization_id=1,
                branch_id=DEFAULT_BRANCH_ID,
            )

        except PermissionError as exc:
            raise TelegramAccessDenied(
                str(exc)
            ) from exc

        touch_telegram_link(
            db,
            telegram_user_id=int(tg_user.id),
            telegram_username=tg_user.username,
            telegram_first_name=tg_user.first_name,
            telegram_last_name=tg_user.last_name,
        )

        return int(
            identity["user_id"]
        )

    if conn is not None:
        return resolve(conn)

    with engine.begin() as db:
        return resolve(db)


async def whoami_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    tg_user = update.effective_user

    if not message or not tg_user:
        return

    with engine.begin() as conn:

        identity = resolve_telegram_user(
            conn,
            telegram_user_id=int(tg_user.id),
            organization_id=1,
        )

        if not identity:
            await message.reply_text(
                "🔐 TELEGRAM CHƯA LIÊN KẾT\n\n"
                f"Telegram ID: {tg_user.id}\n\n"
                "Dùng /linkme <mã> để liên kết."
            )
            return

        roles = list_user_roles(
            conn,
            user_id=identity["user_id"],
        )

    role_text = (
        ", ".join(
            r["name"]
            for r in roles
        )
        if roles
        else "Chưa có vai trò"
    )

    await message.reply_text(
        "👤 THIP IDENTITY\n\n"
        f"Telegram ID: {tg_user.id}\n"
        f"THIP User ID: {identity['user_id']}\n"
        f"Tên: {identity.get('full_name') or '-'}\n"
        f"Vai trò: {role_text}\n"
        f"Mode: {identity['mode']}"
    )


async def linkme_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    tg_user = update.effective_user

    if not message or not tg_user:
        return

    args = context.args or []

    if len(args) != 1:
        await message.reply_text(
            "Dùng: /linkme <mã-liên-kết>"
        )
        return

    try:
        with engine.begin() as conn:

            identity = consume_link_token(
                conn,
                token=args[0].strip(),
                telegram_user_id=int(tg_user.id),
                telegram_username=tg_user.username,
                telegram_first_name=tg_user.first_name,
                telegram_last_name=tg_user.last_name,
            )

            roles = list_user_roles(
                conn,
                user_id=identity["user_id"],
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG LIÊN KẾT ĐƯỢC\n\n"
            + str(exc)
        )
        return

    role_text = (
        ", ".join(
            r["name"]
            for r in roles
        )
        if roles
        else "-"
    )

    await message.reply_text(
        "✅ ĐÃ LIÊN KẾT TELEGRAM → THIP\n\n"
        f"THIP User ID: {identity['user_id']}\n"
        f"Tên: {identity.get('full_name') or '-'}\n"
        f"Vai trò: {role_text}\n\n"
        "🔒 Chế độ phân quyền đã được kích hoạt."
    )


async def telegram_error_handler(
    update,
    context,
):
    error = context.error

    if isinstance(
        error,
        TelegramAccessDenied,
    ):
        msg = (
            "🔒 THIP TỪ CHỐI THAO TÁC\n\n"
            + str(error)
            + "\n\nDùng /whoami để kiểm tra."
        )

        try:
            if (
                update
                and update.callback_query
            ):
                await update.callback_query.answer(
                    msg,
                    show_alert=True,
                )

            elif (
                update
                and update.effective_message
            ):
                await (
                    update.effective_message
                    .reply_text(msg)
                )

        except Exception:
            pass

        return

    import traceback

    traceback.print_exception(
        type(error),
        error,
        error.__traceback__,
    )



def parse_capture_type(caption: str | None):
    s = (caption or "").strip().lower()

    if (
        "đầu ca" in s
        or "dau ca" in s
        or "mở ca" in s
        or "mo ca" in s
    ):
        return "shift_opening"

    if (
        "cuối ca" in s
        or "cuoi ca" in s
        or "đóng ca" in s
        or "dong ca" in s
    ):
        return "shift_closing"

    if "nhập" in s or "nhap" in s:
        return "in"

    if "kiểm" in s or "kiem" in s or "tồn" in s or "ton" in s:
        return "stock_count"

    return "out"


async def schedule_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return

    if not context.args:
        await update.message.reply_text(
            "Dùng: /lichbao 22:30"
        )
        return

    raw = context.args[0].strip()

    try:
        hh, mm = raw.split(":", 1)
        hour = int(hh)
        minute = int(mm)

        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError()

    except Exception:
        await update.message.reply_text(
            "❌ Giờ không hợp lệ. Ví dụ: /lichbao 22:30"
        )
        return

    chat_id = str(update.message.chat_id)

    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO report_schedules (
                    branch_id,
                    warehouse_id,
                    report_type,
                    telegram_chat_id,
                    send_hour,
                    send_minute,
                    timezone,
                    only_when_anomaly,
                    is_active
                )
                VALUES (
                    :branch_id,
                    :warehouse_id,
                    'daily_loss',
                    :chat_id,
                    :hour,
                    :minute,
                    'Asia/Ho_Chi_Minh',
                    false,
                    true
                )
                ON CONFLICT (
                    branch_id,
                    report_type,
                    telegram_chat_id
                )
                DO UPDATE SET
                    warehouse_id=EXCLUDED.warehouse_id,
                    send_hour=EXCLUDED.send_hour,
                    send_minute=EXCLUDED.send_minute,
                    timezone=EXCLUDED.timezone,
                    is_active=true
            """),
            {
                "branch_id": DEFAULT_BRANCH_ID,
                "warehouse_id": DEFAULT_WAREHOUSE_ID,
                "chat_id": chat_id,
                "hour": hour,
                "minute": minute,
            },
        )

    await update.message.reply_text(
        f"✅ Đã đặt lịch báo cáo THIP lúc {hour:02d}:{minute:02d} mỗi ngày."
    )


async def investigate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime.now(tz)
    target_date = now.date()

    if context.args:
        try:
            target_date = datetime.strptime(
                context.args[0],
                "%d/%m/%Y"
            ).date()
        except ValueError:
            await update.message.reply_text(
                "Dùng: /dieutra hoặc /dieutra 23/08/2026"
            )
            return

    start_time = datetime.combine(
        target_date,
        datetime.min.time(),
        tzinfo=tz
    )
    end_time = start_time + timedelta(days=1)

    with engine.begin() as conn:
        data = investigate_loss(
            conn=conn,
            branch_id=DEFAULT_BRANCH_ID,
            warehouse_id=DEFAULT_WAREHOUSE_ID,
            ingredient_id=1,
            start_time=start_time,
            end_time=end_time,
            persist=True,
        )

        window = find_loss_window(
            conn=conn,
            warehouse_id=DEFAULT_WAREHOUSE_ID,
            ingredient_id=1,
            start_time=start_time,
            end_time=end_time,
        )

    try:
        ai_summary = summarize_investigation(data)
    except Exception:
        ai_summary = data["conclusion"]

    if data.get("investigation_id"):
        with engine.begin() as conn:
            conn.execute(
                text("""
                    UPDATE loss_investigations
                    SET summary=:summary
                    WHERE id=:id
                """),
                {
                    "summary": ai_summary,
                    "id": data["investigation_id"],
                },
            )

    timeline_text = build_investigation_timeline(data)
    evidence_text = build_evidence_text(data)

    unit = data.get("unit_code") or "ML"

    def vn_hm(dt):
        if not dt:
            return "-"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(tz).strftime("%H:%M")

    confirmed_text = (
        f"{vn_hm(window.get('confirmed_start'))}"
        f" → {vn_hm(window.get('confirmed_end'))}"
        if window.get("confirmed_end")
        else "Chưa đủ dữ liệu"
    )

    priority_text = (
        f"{vn_hm(window.get('priority_start'))}"
        f" → {vn_hm(window.get('priority_end'))}"
        if window.get("priority_end")
        else "Chưa đủ dữ liệu"
    )

    confidence_map = {
        "NONE": "Không đủ dữ liệu",
        "LOW": "Thấp",
        "MEDIUM": "Trung bình",
        "HIGH": "Cao",
    }

    confidence_text = confidence_map.get(
        window.get("confidence"),
        window.get("confidence") or "-"
    )

    lines = [
        "🔎 THIP - ĐIỀU TRA CHÊNH LỆCH",
        f"📅 {target_date:%d/%m/%Y}",
        f"🧃 {data['ingredient_name']}",
        "",
        f"Tiêu hao thực tế: {fmt_qty(data['actual_usage'], unit)}",
        f"Theo công thức: {fmt_qty(data['theoretical_usage'], unit)}",
        f"Chênh: {fmt_qty(data['variance_quantity'], unit)}",
        f"Mức: {data['severity']}",
        "",
        "🤖 PHÂN TÍCH THIP:",
        ai_summary,
        "",
        "🎯 KHOANH VÙNG THỜI GIAN:",
        f"• Khoảng xác nhận: {confirmed_text}",
        f"• Khoảng ưu tiên kiểm tra: {priority_text}",
        f"• Độ tin cậy: {confidence_text}",
        f"• Ghi chú: {window.get('reason')}",
        "",
        "🕐 TIMELINE:",
        timeline_text,
        "",
        "📎 BẰNG CHỨNG GỐC:",
        evidence_text,
        "",
        "⚠️ Khoảng ưu tiên chỉ để kiểm tra trước, "
        "không phải kết luận chênh lệch chắc chắn phát sinh tại đó.",
        "⚠️ THIP chỉ khoanh vùng theo dữ liệu, không kết luận lỗi của nhân viên."
    ]

    await update.message.reply_text(
        "\n".join(lines)
    )



def incident_status_label(status):
    return {
        "OPEN": "ĐANG MỞ",
        "REVIEWED": "ĐÃ KIỂM TRA",
        "EXPLAINED": "ĐÃ XÁC NHẬN NGUYÊN NHÂN",
        "DISMISSED": "ĐÃ BỎ CẢNH BÁO",
    }.get(status, status or "-")


def incident_reason_label(code):
    return {
        "PHA_THU": "Pha thử",
        "DO_HONG": "Đổ / hư",
        "SAI_DINH_LUONG": "Sai định lượng",
        "XUAT_NGOAI_DON": "Xuất ngoài đơn",
        "SAI_KIEM_KE": "Sai kiểm kê",
        "KHAC": "Khác",
    }.get(code, code or "-")


def add_incident_event(
    conn,
    incident_id,
    event_type,
    actor_id=None,
    old_status=None,
    new_status=None,
    resolution_code=None,
    note=None,
):
    conn.execute(
        text("""
            INSERT INTO loss_incident_events (
                incident_id,
                event_type,
                old_status,
                new_status,
                resolution_code,
                note,
                actor_id
            )
            VALUES (
                :incident_id,
                :event_type,
                :old_status,
                :new_status,
                :resolution_code,
                :note,
                :actor_id
            )
        """),
        {
            "incident_id": incident_id,
            "event_type": event_type,
            "old_status": old_status,
            "new_status": new_status,
            "resolution_code": resolution_code,
            "note": note,
            "actor_id": actor_id,
        },
    )


async def incident_command(update: Update, context: ContextTypes.DEFAULT_TYPE):

    # --------------------------------------------------------
    # /suco
    # Không có ID => danh sách hồ sơ cần xử lý
    # --------------------------------------------------------

    if not context.args:

        with engine.connect() as conn:

            rows = conn.execute(
                text("""
                    SELECT
                        li.id,
                        li.business_date,
                        li.actual_usage,
                        li.theoretical_usage,
                        li.variance_quantity,
                        li.variance_percent,
                        li.severity,
                        li.status,
                        ws.name AS shift_name,
                        i.name AS ingredient_name,
                        u.code AS unit_code
                    FROM loss_incidents li
                    LEFT JOIN work_shifts ws
                      ON ws.id=li.shift_id
                    JOIN ingredients i
                      ON i.id=li.ingredient_id
                    JOIN units u
                      ON u.id=i.base_unit_id
                    WHERE li.status IN (
                        'OPEN',
                        'REVIEWED'
                    )
                    ORDER BY
                        CASE li.severity
                            WHEN 'RED' THEN 1
                            WHEN 'ORANGE' THEN 2
                            WHEN 'YELLOW' THEN 3
                            ELSE 4
                        END,
                        li.business_date DESC,
                        li.id DESC
                    LIMIT 20
                """)
            ).mappings().all()

        if not rows:
            await update.message.reply_text(
                "✅ Hiện không có hồ sơ sự cố "
                "đang chờ xử lý."
            )
            return

        icons = {
            "GREEN": "🟢",
            "YELLOW": "🟡",
            "ORANGE": "🟠",
            "RED": "🔴",
        }

        lines = [
            "🚨 THIP - HỒ SƠ SỰ CỐ",
            "",
        ]

        for row in rows:

            icon = icons.get(
                row["severity"],
                "⚪",
            )

            unit = row["unit_code"] or ""

            variance = float(
                row["variance_quantity"] or 0
            )

            percent = row["variance_percent"]

            if percent is None:
                variance_text = (
                    f"{variance:+,.0f} {unit}"
                )
            else:
                variance_text = (
                    f"{variance:+,.0f} {unit} "
                    f"({float(percent):+,.1f}%)"
                )

            lines.extend([
                (
                    f"{icon} #{row['id']} "
                    f"{row['ingredient_name']}"
                ),
                (
                    f"   {row['shift_name'] or '-'}"
                    f" | {row['business_date']}"
                ),
                (
                    f"   Chênh: {variance_text}"
                ),
                (
                    "   "
                    + incident_status_label(
                        row["status"]
                    )
                ),
                "",
            ])

        lines.extend([
            "Xem chi tiết:",
            "/suco <ID>",
            "",
            "Ví dụ: /suco 3",
        ])

        await update.message.reply_text(
            "\n".join(lines)
        )

        return


    # --------------------------------------------------------
    # /suco <ID>
    # --------------------------------------------------------

    try:
        incident_id = int(
            context.args[0]
        )

    except (TypeError, ValueError):

        await update.message.reply_text(
            "ID hồ sơ không hợp lệ.\n"
            "Ví dụ: /suco 3"
        )

        return


    with engine.connect() as conn:

        incident = conn.execute(
            text("""
                SELECT
                    li.id,
                    li.business_date,
                    li.actual_usage,
                    li.theoretical_usage,
                    li.variance_quantity,
                    li.variance_percent,
                    li.severity,
                    li.status,
                    li.ai_summary,
                    li.resolution_code,
                    li.resolution_note,
                    li.reviewed_by,
                    li.reviewed_at,
                    li.created_at,

                    ws.name AS shift_name,

                    i.name AS ingredient_name,

                    u.code AS unit_code

                FROM loss_incidents li

                LEFT JOIN work_shifts ws
                  ON ws.id=li.shift_id

                JOIN ingredients i
                  ON i.id=li.ingredient_id

                JOIN units u
                  ON u.id=i.base_unit_id

                WHERE li.id=:id
            """),
            {
                "id": incident_id,
            },
        ).mappings().first()


    if not incident:

        await update.message.reply_text(
            f"Không tìm thấy hồ sơ "
            f"#{incident_id}."
        )

        return


    icons = {
        "GREEN": "🟢",
        "YELLOW": "🟡",
        "ORANGE": "🟠",
        "RED": "🔴",
    }

    icon = icons.get(
        incident["severity"],
        "⚪",
    )

    unit = incident["unit_code"] or ""

    actual = float(
        incident["actual_usage"] or 0
    )

    theoretical = float(
        incident["theoretical_usage"] or 0
    )

    variance = float(
        incident["variance_quantity"] or 0
    )

    percent = incident[
        "variance_percent"
    ]

    if percent is None:

        variance_text = (
            f"{variance:+,.0f} {unit}"
        )

    else:

        variance_text = (
            f"{variance:+,.0f} {unit} "
            f"({float(percent):+,.1f}%)"
        )


    lines = [
        f"📁 HỒ SƠ SỰ CỐ #{incident['id']}",
        "",
        (
            f"{icon} "
            f"{incident['ingredient_name']}"
        ),
        f"🕐 {incident['shift_name'] or '-'}",
        f"📅 {incident['business_date']}",
        "",
        (
            "• Tiêu hao thực tế: "
            f"{actual:,.0f} {unit}"
        ),
        (
            "• Theo món bán: "
            f"{theoretical:,.0f} {unit}"
        ),
        (
            "• Hao vượt: "
            f"{variance_text}"
        ),
        (
            "• Mức cảnh báo: "
            f"{incident['severity']}"
        ),
        (
            "• Trạng thái: "
            + incident_status_label(
                incident["status"]
            )
        ),
    ]


    if incident.get(
        "ai_summary"
    ):

        lines.extend([
            "",
            "🤖 THIP:",
            str(
                incident["ai_summary"]
            ),
        ])


    if incident.get(
        "resolution_code"
    ):

        lines.extend([
            "",
            (
                "📝 Nguyên nhân: "
                + incident_reason_label(
                    incident[
                        "resolution_code"
                    ]
                )
            ),
        ])


    if incident.get(
        "resolution_note"
    ):

        lines.append(
            "📌 Ghi chú: "
            + str(
                incident[
                    "resolution_note"
                ]
            )
        )


    if incident.get(
        "reviewed_at"
    ):

        lines.append(
            "🕒 Xử lý lúc: "
            + str(
                incident[
                    "reviewed_at"
                ]
            )
        )


    keyboard = None


    if incident["status"] in (
        "OPEN",
        "REVIEWED",
    ):

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "📝 XÁC NHẬN NGUYÊN NHÂN",
                    callback_data=(
                        f"incident_reason:"
                        f"{incident_id}"
                    ),
                )
            ],
            [
                InlineKeyboardButton(
                    "👁 ĐÃ KIỂM TRA",
                    callback_data=(
                        f"incident_review:"
                        f"{incident_id}"
                    ),
                ),

                InlineKeyboardButton(
                    "❌ BỎ CẢNH BÁO",
                    callback_data=(
                        f"incident_dismiss:"
                        f"{incident_id}"
                    ),
                ),
            ],
        ])


    lines.extend([
        "",
        "📜 Lịch sử: "
        f"/lichsusuco {incident_id}",
        "",
        (
            "🔒 Hồ sơ sự cố không tự "
            "thay đổi tồn kho."
        ),
    ])


    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=keyboard,
    )



async def incident_history_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):

    if not context.args:

        await update.message.reply_text(
            "Dùng: /lichsusuco <ID>\n"
            "Ví dụ: /lichsusuco 3"
        )

        return


    try:
        incident_id = int(
            context.args[0]
        )

    except (TypeError, ValueError):

        await update.message.reply_text(
            "ID hồ sơ không hợp lệ."
        )

        return


    with engine.connect() as conn:

        incident = conn.execute(
            text("""
                SELECT
                    li.id,
                    li.status,
                    li.resolution_code,
                    i.name AS ingredient_name
                FROM loss_incidents li
                JOIN ingredients i
                  ON i.id=li.ingredient_id
                WHERE li.id=:id
            """),
            {
                "id": incident_id,
            },
        ).mappings().first()


        events = conn.execute(
            text("""
                SELECT
                    id,
                    event_type,
                    old_status,
                    new_status,
                    resolution_code,
                    note,
                    actor_id,
                    created_at
                FROM loss_incident_events
                WHERE incident_id=:incident_id
                ORDER BY created_at, id
            """),
            {
                "incident_id": incident_id,
            },
        ).mappings().all()


    if not incident:

        await update.message.reply_text(
            f"Không tìm thấy hồ sơ "
            f"#{incident_id}."
        )

        return


    lines = [
        f"📜 LỊCH SỬ SỰ CỐ #{incident_id}",
        f"🧃 {incident['ingredient_name']}",
        (
            "Trạng thái hiện tại: "
            + incident_status_label(
                incident["status"]
            )
        ),
        "",
    ]


    if not events:

        lines.append(
            "Chưa có thao tác xử lý "
            "được ghi nhận."
        )

    else:

        for ev in events:

            event_label = {
                "REVIEWED": "👁 Đã kiểm tra",
                "EXPLAINED": "📝 Xác nhận nguyên nhân",
                "DISMISSED": "❌ Bỏ cảnh báo",
            }.get(
                ev["event_type"],
                ev["event_type"],
            )

            lines.append(
                f"{event_label}"
            )

            lines.append(
                f"• {ev['created_at']}"
            )

            if ev.get(
                "actor_id"
            ):

                lines.append(
                    "• Người thao tác: "
                    f"{ev['actor_id']}"
                )

            if ev.get(
                "old_status"
            ) or ev.get(
                "new_status"
            ):

                lines.append(
                    "• "
                    f"{ev['old_status'] or '-'}"
                    " → "
                    f"{ev['new_status'] or '-'}"
                )

            if ev.get(
                "resolution_code"
            ):

                lines.append(
                    "• Nguyên nhân: "
                    + incident_reason_label(
                        ev[
                            "resolution_code"
                        ]
                    )
                )

            if ev.get(
                "note"
            ):

                lines.append(
                    "• Ghi chú: "
                    + str(
                        ev["note"]
                    )
                )

            lines.append("")


    lines.append(
        "🔒 Audit trail chỉ ghi lịch sử, "
        "không thay đổi tồn kho."
    )


    await update.message.reply_text(
        "\n".join(lines)
    )



async def open_incidents_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    with engine.connect() as conn:
        rows = list_incidents(
            conn,
            branch_id=DEFAULT_BRANCH_ID,
            status="OPEN",
            limit=20,
        )

    if not rows:
        await update.message.reply_text(
            "✅ Hiện không có hồ sơ sự cố OPEN."
        )
        return

    summary = incident_summary(rows)

    icons = {
        "RED": "🔴",
        "ORANGE": "🟠",
        "YELLOW": "🟡",
        "GREEN": "🟢",
    }

    lines = [
        "🚨 THIP - SỰ CỐ ĐANG MỞ",
        "",
        f"Tổng: {summary['total']}",
        f"🔴 RED: {summary['RED']}",
        f"🟠 ORANGE: {summary['ORANGE']}",
        f"🟡 YELLOW: {summary['YELLOW']}",
        "",
    ]

    for row in rows:
        icon = icons.get(
            row["severity"],
            "⚪",
        )

        variance = float(
            row["variance_quantity"]
        )

        lines.extend([
            f"{icon} #{row['id']} {row['ingredient_name']}",
            f"• {row['shift_name'] or '-'} | {row['business_date']}",
            f"• Chênh: {variance:+,.0f} {row['unit_code']}",
            f"• /suco {row['id']}",
            "",
        ])

    await update.message.reply_text(
        "\n".join(lines)
    )


async def today_incidents_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    today = datetime.now(tz).date()

    with engine.connect() as conn:
        rows = list_incidents(
            conn,
            branch_id=DEFAULT_BRANCH_ID,
            business_date=today,
            limit=30,
        )

    if not rows:
        await update.message.reply_text(
            "✅ Hôm nay chưa có hồ sơ hao hụt."
        )
        return

    summary = incident_summary(rows)

    icons = {
        "RED": "🔴",
        "ORANGE": "🟠",
        "YELLOW": "🟡",
        "GREEN": "🟢",
    }

    lines = [
        "📋 THIP - SỰ CỐ HÔM NAY",
        f"📅 {today}",
        "",
        f"Tổng hồ sơ: {summary['total']}",
        f"Chưa đóng: {summary['open']}",
        f"🔴 RED: {summary['RED']}",
        f"🟠 ORANGE: {summary['ORANGE']}",
        f"🟡 YELLOW: {summary['YELLOW']}",
        "",
    ]

    for row in rows:
        icon = icons.get(
            row["severity"],
            "⚪",
        )

        variance = float(
            row["variance_quantity"]
        )

        lines.extend([
            f"{icon} #{row['id']} {row['ingredient_name']}",
            f"• {row['shift_name'] or '-'} | {row['status']}",
            f"• Chênh: {variance:+,.0f} {row['unit_code']}",
            f"• /suco {row['id']}",
            "",
        ])

    await update.message.reply_text(
        "\n".join(lines)
    )


async def daily_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    now = datetime.now(tz)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)

    with engine.connect() as conn:
        report = build_daily_loss_report(
            conn=conn,
            branch_id=DEFAULT_BRANCH_ID,
            warehouse_id=DEFAULT_WAREHOUSE_ID,
            start_time=start,
            end_time=end,
        )

    await update.message.reply_text(report["text"])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "THIP KHO đã sẵn sàng.\n\n"
        "Gửi ảnh nguyên liệu và ghi ngắn:\n"
        "• Xuất kho\n"
        "• Nhập kho\n"
        "• Kiểm kê cuối ngày\n"
        "• Kiểm kê đầu ca\n"
        "• Kiểm kê cuối ca\n\n"
        "AI sẽ nhận diện và yêu cầu xác nhận trước khi thay đổi tồn kho."
    )


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message

    if not message or not message.photo:
        return

    capture_type = parse_capture_type(message.caption)

    photo = message.photo[-1]
    tg_file = await photo.get_file()

    filename = f"{uuid.uuid4().hex}.jpg"
    path = IMAGE_DIR / filename

    await tg_file.download_to_drive(custom_path=str(path))

    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()

    with engine.begin() as conn:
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
                    created_at
                )
                VALUES (
                    :branch_id,
                    :warehouse_id,
                    :capture_type,
                    'telegram',
                    :chat_id,
                    :message_id,
                    'processing',
                    now()
                )
                RETURNING id
            """),
            {
                "branch_id": DEFAULT_BRANCH_ID,
                "warehouse_id": DEFAULT_WAREHOUSE_ID,
                "capture_type": capture_type,
                "chat_id": str(message.chat_id),
                "message_id": str(message.message_id),
            },
        ).scalar_one()

        image_id = conn.execute(
            text("""
                INSERT INTO inventory_capture_images (
                    capture_session_id,
                    file_path,
                    file_hash,
                    telegram_file_id,
                    created_at
                )
                VALUES (
                    :session_id,
                    :file_path,
                    :file_hash,
                    :telegram_file_id,
                    now()
                )
                RETURNING id
            """),
            {
                "session_id": session_id,
                "file_path": str(path),
                "file_hash": file_hash,
                "telegram_file_id": photo.file_id,
            },
        ).scalar_one()

    label = {
        "out": "XUẤT KHO",
        "in": "NHẬP KHO",
        "stock_count": "KIỂM KÊ",
        "shift_opening": "KIỂM KÊ ĐẦU CA",
        "shift_closing": "KIỂM KÊ CUỐI CA",
    }[capture_type]

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "🤖 AI đọc ảnh",
                callback_data=f"analyze:{session_id}:{image_id}",
            )
        ],
        [
            InlineKeyboardButton(
                "❌ Hủy",
                callback_data=f"cancel:{session_id}",
            )
        ],
    ])

    await message.reply_text(
        f"📸 Đã nhận ảnh {label}\n"
        f"Phiên #{session_id}\n"
        f"Ảnh #{image_id}\n\n"
        f"Ảnh đã được lưu làm bằng chứng.\n"
        f"Bước tiếp theo: AI nhận diện nguyên liệu và số lượng.",
        reply_markup=keyboard,
    )


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    data = q.data or ""

    # THIP_PURCHASE_CALLBACK_V1
    if data.startswith("purchase_confirm:"):

        from app.purchase_v2 import (
            confirm_draft_v2,
        )

        draft_id = int(
            data.split(":", 1)[1]
        )

        actor_id = telegram_internal_actor(
            update,
            "purchase.confirm",
        )

        try:
            with engine.begin() as conn:
                result = confirm_draft_v2(
                    conn,
                    draft_id=draft_id,
                    actor_id=actor_id,
                )

                if (
                    result["status"]
                    == "CONFIRMED"
                ):
                    balance = conn.execute(
                        text("""
                            SELECT
                                ib.quantity,
                                cb.inventory_value,
                                cb.average_unit_cost,
                                i.name,
                                u.code AS base_unit
                            FROM inventory_balances ib
                            JOIN ingredients i
                              ON i.id=ib.ingredient_id
                            JOIN units u
                              ON u.id=i.base_unit_id
                            LEFT JOIN ingredient_cost_balances cb
                              ON cb.warehouse_id=ib.warehouse_id
                             AND cb.ingredient_id=ib.ingredient_id
                            JOIN purchase_drafts pd
                              ON pd.ingredient_id=ib.ingredient_id
                             AND pd.warehouse_id=ib.warehouse_id
                            WHERE pd.id=:draft_id
                        """),
                        {
                            "draft_id":
                                draft_id,
                        },
                    ).mappings().one()

        except Exception as exc:
            await q.edit_message_text(
                q.message.text
                + "\n\n❌ NHẬP HÀNG THẤT BẠI"
                + f"\n{type(exc).__name__}: {exc}"
                + "\n\nKhông xác nhận thay đổi tồn."
            )
            return

        if (
            result["status"]
            == "ALREADY_CONFIRMED"
        ):
            await q.edit_message_text(
                q.message.text
                + "\n\n🔒 PHIẾU NÀY ĐÃ ĐƯỢC "
                  "XÁC NHẬN TRƯỚC ĐÓ."
                + "\nKhông nhập thêm lần thứ hai."
                + f"\nPhiếu nhập #{result['purchase_receipt_id']}"
            )
            return

        if result["status"] == "CANCELLED":
            await q.edit_message_text(
                q.message.text
                + "\n\n❌ PHIẾU ĐÃ HỦY."
                + "\nKhông thể xác nhận nhập."
            )
            return

        await q.edit_message_text(
            q.message.text
            + "\n\n"
            + "✅ ĐÃ XÁC NHẬN NHẬP HÀNG"
            + f"\n🧾 Phiếu nhập #{result['purchase_receipt_id']}"
            + f"\n🧃 {balance['name']}"
            + f"\n📦 Tồn mới: "
              f"{float(balance['quantity']):,.0f} "
              f"{balance['base_unit']}"
            + f"\n💰 Giá vốn TB mới: "
              f"{float(balance['average_unit_cost']):,.2f} đ/"
              f"{balance['base_unit']}"
            + f"\n💵 Giá trị tồn: "
              f"{float(balance['inventory_value']):,.0f} đ"
            + "\n\n🔒 Phiếu đã khóa."
            + "\nBấm lại không nhập trùng."
        )
        return


    if data.startswith("purchase_cancel:"):

        from app.purchase_v2 import (
            cancel_draft_v2,
        )

        draft_id = int(
            data.split(":", 1)[1]
        )

        actor_id = telegram_internal_actor(
            update,
            "purchase.cancel",
        )

        with engine.begin() as conn:
            result = cancel_draft_v2(
                conn,
                draft_id=draft_id,
                actor_id=actor_id,
            )

        if (
            result["status"]
            == "ALREADY_CONFIRMED"
        ):
            await q.edit_message_text(
                q.message.text
                + "\n\n🔒 Phiếu đã nhập hàng."
                + "\nKhông thể hủy."
            )
            return

        await q.edit_message_text(
            q.message.text
            + "\n\n❌ ĐÃ HỦY PHIẾU NHẬP"
            + f"\nDraft #{draft_id}"
            + "\n\n✅ Tồn kho không thay đổi."
        )
        return


    # ========================================================
    # LOSS INCIDENT ACTIONS
    # ========================================================

    if data.startswith("incident_review:"):

        incident_id = int(
            data.split(":")[1]
        )

        actor_id = telegram_internal_actor(
            update,
            "incident.manage",
        )

        with engine.begin() as conn:

            incident = conn.execute(
                text("""
                    SELECT
                        id,
                        status
                    FROM loss_incidents
                    WHERE id=:id
                    FOR UPDATE
                """),
                {
                    "id": incident_id,
                },
            ).mappings().first()


            if not incident:

                await q.edit_message_text(
                    q.message.text
                    + "\n\n⚠️ Hồ sơ không còn tồn tại."
                )

                return


            old_status = incident["status"]


            if old_status in (
                "EXPLAINED",
                "DISMISSED",
            ):

                await q.edit_message_text(
                    q.message.text
                    + "\n\n🔒 Hồ sơ đã đóng xử lý."
                )

                return


            if old_status == "REVIEWED":

                await q.edit_message_text(
                    q.message.text
                    + "\n\n👁 Hồ sơ này đã được "
                    "đánh dấu kiểm tra trước đó."
                )

                return


            conn.execute(
                text("""
                    UPDATE loss_incidents
                    SET
                        status='REVIEWED',
                        reviewed_by=:actor_id,
                        reviewed_at=now(),
                        updated_at=now()
                    WHERE id=:id
                """),
                {
                    "id": incident_id,
                    "actor_id": actor_id,
                },
            )


            add_incident_event(
                conn,
                incident_id=incident_id,
                event_type="REVIEWED",
                actor_id=actor_id,
                old_status=old_status,
                new_status="REVIEWED",
            )


        await q.edit_message_text(
            q.message.text
            + f"\n\n👁 HỒ SƠ #{incident_id} "
            "ĐÃ ĐƯỢC KIỂM TRA"
            + "\nTrạng thái: REVIEWED"
            + "\n\n🔒 Không thay đổi tồn kho."
        )

        return


    if data.startswith("incident_dismiss:"):

        incident_id = int(
            data.split(":")[1]
        )

        actor_id = telegram_internal_actor(
            update,
            "incident.manage",
        )


        with engine.begin() as conn:

            incident = conn.execute(
                text("""
                    SELECT
                        id,
                        status
                    FROM loss_incidents
                    WHERE id=:id
                    FOR UPDATE
                """),
                {
                    "id": incident_id,
                },
            ).mappings().first()


            if not incident:

                await q.edit_message_text(
                    q.message.text
                    + "\n\n⚠️ Hồ sơ không còn tồn tại."
                )

                return


            old_status = incident["status"]


            if old_status == "DISMISSED":

                await q.edit_message_text(
                    q.message.text
                    + "\n\n❌ Hồ sơ này đã được "
                    "bỏ cảnh báo trước đó."
                )

                return


            if old_status == "EXPLAINED":

                await q.edit_message_text(
                    q.message.text
                    + "\n\n🔒 Hồ sơ đã xác nhận "
                    "nguyên nhân, không thể bỏ "
                    "cảnh báo bằng nút cũ."
                )

                return


            conn.execute(
                text("""
                    UPDATE loss_incidents
                    SET
                        status='DISMISSED',
                        reviewed_by=:actor_id,
                        reviewed_at=now(),
                        updated_at=now()
                    WHERE id=:id
                """),
                {
                    "id": incident_id,
                    "actor_id": actor_id,
                },
            )


            add_incident_event(
                conn,
                incident_id=incident_id,
                event_type="DISMISSED",
                actor_id=actor_id,
                old_status=old_status,
                new_status="DISMISSED",
            )


        await q.edit_message_text(
            q.message.text
            + f"\n\n❌ HỒ SƠ #{incident_id} "
            "ĐÃ BỎ CẢNH BÁO"
            + "\nTrạng thái: DISMISSED"
            + "\n\n🔒 Không cấn tồn kho."
        )

        return


    if data.startswith("incident_reason:"):
        incident_id = int(data.split(":")[1])

        with engine.connect() as conn:
            incident = conn.execute(
                text("""
                    SELECT
                        li.id,
                        li.status,
                        li.variance_quantity,
                        li.variance_percent,
                        i.name AS ingredient_name
                    FROM loss_incidents li
                    JOIN ingredients i
                      ON i.id=li.ingredient_id
                    WHERE li.id=:id
                """),
                {"id": incident_id},
            ).mappings().first()

        if not incident:
            await q.answer(
                "Không tìm thấy hồ sơ.",
                show_alert=True,
            )
            return

        if incident["status"] in ("EXPLAINED", "DISMISSED"):
            await q.answer(
                "Hồ sơ này đã kết thúc xử lý.",
                show_alert=True,
            )
            return

        reason_keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "🧪 Pha thử",
                    callback_data=f"incident_setreason:{incident_id}:PHA_THU",
                ),
                InlineKeyboardButton(
                    "🗑 Đổ / hư",
                    callback_data=f"incident_setreason:{incident_id}:DO_HONG",
                ),
            ],
            [
                InlineKeyboardButton(
                    "⚖️ Sai định lượng",
                    callback_data=f"incident_setreason:{incident_id}:SAI_DINH_LUONG",
                ),
            ],
            [
                InlineKeyboardButton(
                    "📦 Xuất ngoài đơn",
                    callback_data=f"incident_setreason:{incident_id}:XUAT_NGOAI_DON",
                ),
            ],
            [
                InlineKeyboardButton(
                    "📋 Sai kiểm kê",
                    callback_data=f"incident_setreason:{incident_id}:SAI_KIEM_KE",
                ),
            ],
            [
                InlineKeyboardButton(
                    "❓ Khác",
                    callback_data=f"incident_setreason:{incident_id}:KHAC",
                ),
            ],
        ])

        await q.edit_message_text(
            f"📝 XÁC NHẬN NGUYÊN NHÂN\n"
            f"📁 Hồ sơ #{incident_id}\n"
            f"🧃 {incident['ingredient_name']}\n"
            f"Chênh: {float(incident['variance_quantity']):+,.0f} ML\n\n"
            f"Chọn nguyên nhân đã được kiểm tra:",
            reply_markup=reason_keyboard,
        )
        return

    if data.startswith("incident_setreason:"):

        parts = data.split(":", 2)

        if len(parts) != 3:

            await q.edit_message_text(
                q.message.text
                + "\n\n⚠️ Dữ liệu nguyên nhân "
                "không hợp lệ."
            )

            return


        incident_id = int(parts[1])

        resolution_code = parts[2]


        allowed_reasons = {
            "PHA_THU",
            "DO_HONG",
            "SAI_DINH_LUONG",
            "XUAT_NGOAI_DON",
            "SAI_KIEM_KE",
            "KHAC",
        }


        if resolution_code not in allowed_reasons:

            await q.edit_message_text(
                q.message.text
                + "\n\n⚠️ Nguyên nhân không hợp lệ."
            )

            return


        actor_id = telegram_internal_actor(
            update,
            "incident.manage",
        )


        with engine.begin() as conn:

            incident = conn.execute(
                text("""
                    SELECT
                        id,
                        status,
                        resolution_code
                    FROM loss_incidents
                    WHERE id=:id
                    FOR UPDATE
                """),
                {
                    "id": incident_id,
                },
            ).mappings().first()


            if not incident:

                await q.edit_message_text(
                    q.message.text
                    + "\n\n⚠️ Hồ sơ không còn tồn tại."
                )

                return


            old_status = incident["status"]


            if old_status in (
                "EXPLAINED",
                "DISMISSED",
            ):

                await q.edit_message_text(
                    q.message.text
                    + "\n\n🔒 Hồ sơ đã đóng xử lý."
                )

                return


            conn.execute(
                text("""
                    UPDATE loss_incidents
                    SET
                        status='EXPLAINED',
                        resolution_code=:resolution_code,
                        reviewed_by=:actor_id,
                        reviewed_at=now(),
                        updated_at=now()
                    WHERE id=:id
                """),
                {
                    "id": incident_id,
                    "resolution_code": resolution_code,
                    "actor_id": actor_id,
                },
            )


            add_incident_event(
                conn,
                incident_id=incident_id,
                event_type="EXPLAINED",
                actor_id=actor_id,
                old_status=old_status,
                new_status="EXPLAINED",
                resolution_code=resolution_code,
            )


        await q.edit_message_text(
            q.message.text
            + "\n\n✅ ĐÃ XÁC NHẬN NGUYÊN NHÂN"
            + f"\n📁 Hồ sơ #{incident_id}"
            + "\n📝 "
            + incident_reason_label(
                resolution_code
            )
            + "\nTrạng thái: EXPLAINED"
            + "\n\n📜 Xem lịch sử:"
            + f"\n/lichsusuco {incident_id}"
            + "\n\n🔒 Không thay đổi tồn kho."
        )

        return


    if data.startswith("confirmdet:"):
        detection_id = int(data.split(":")[1])

        with engine.begin() as conn:
            d = conn.execute(
                text("""
                    SELECT
                        d.id,
                        d.ingredient_id,
                        d.detected_quantity,
                        d.detected_unit_id,
                        d.status,
                        s.created_by
                    FROM inventory_ai_detections d
                    JOIN inventory_capture_sessions s
                      ON s.id=d.capture_session_id
                    WHERE d.id=:id
                """),
                {"id": detection_id},
            ).mappings().first()

            if not d:
                await q.edit_message_text(
                    q.message.text + "\n\n❌ Không tìm thấy detection."
                )
                return

            if d["status"] == "confirmed":
                await q.edit_message_text(
                    q.message.text + "\n\n⚠️ Giao dịch này đã được xác nhận trước đó."
                )
                return

            if d["detected_quantity"] is None:
                await q.edit_message_text(
                    q.message.text
                    + "\n\n⚠️ Chưa có số lượng."
                    + "\nHãy chọn SỬA SỐ LƯỢNG trước."
                )
                return

            user_id = telegram_internal_actor(
                update,
                "inventory.confirm",
                conn=conn,
            )

            capture_type = conn.execute(
                text("""
                    SELECT s.capture_type
                    FROM inventory_ai_detections d
                    JOIN inventory_capture_sessions s
                      ON s.id=d.capture_session_id
                    WHERE d.id=:id
                """),
                {"id": detection_id},
            ).scalar_one()

            if capture_type in ("shift_opening", "shift_closing"):
                tz = ZoneInfo("Asia/Ho_Chi_Minh")
                counted_at = datetime.now(tz)

                count_type = (
                    "OPENING"
                    if capture_type == "shift_opening"
                    else "CLOSING"
                )

                # AI đang trả quantity theo detected_unit.
                # Quy đổi về base unit trước khi lưu snapshot ca.
                packaging = conn.execute(
                    text("""
                        SELECT
                            ip.base_quantity
                        FROM ingredient_packagings ip
                        WHERE ip.ingredient_id=:ingredient_id
                          AND ip.package_unit_id=:unit_id
                          AND ip.is_active=true
                        ORDER BY ip.id DESC
                        LIMIT 1
                    """),
                    {
                        "ingredient_id": d["ingredient_id"],
                        "unit_id": d["detected_unit_id"],
                    },
                ).scalar_one_or_none()

                if packaging is None:
                    base_quantity = d["detected_quantity"]
                else:
                    base_quantity = (
                        d["detected_quantity"] * packaging
                    )

                result = save_shift_count(
                    conn=conn,
                    branch_id=DEFAULT_BRANCH_ID,
                    warehouse_id=DEFAULT_WAREHOUSE_ID,
                    ingredient_id=d["ingredient_id"],
                    actual_quantity=base_quantity,
                    count_type=count_type,
                    counted_at=counted_at,
                    user_id=user_id,
                    note=f"Telegram AI detection #{detection_id}",
                )

                conn.execute(
                    text("""
                        UPDATE inventory_ai_detections
                        SET status='confirmed'
                        WHERE id=:id
                    """),
                    {
                        "id": detection_id,
                    },
                )

                system_qty = float(result["system_quantity"])
                actual_qty = float(result["actual_quantity"])
                variance = float(result["variance_quantity"])

                sign = "+" if variance > 0 else ""

                count_label = (
                    "ĐẦU CA"
                    if count_type == "OPENING"
                    else "CUỐI CA"
                )

                # ĐẦU CA: chỉ lưu snapshot
                if count_type == "OPENING":
                    await q.edit_message_text(
                        q.message.text
                        + f"\n\n✅ KIỂM KÊ ĐẦU CA ĐÃ LƯU"
                        + f"\n🕐 {result['shift_name']}"
                        + f"\n📅 {result['business_date']}"
                        + f"\nTồn hệ thống: {system_qty:,.0f} ml"
                        + f"\nTồn thực tế: {actual_qty:,.0f} ml"
                        + f"\nChênh tại thời điểm chụp: {sign}{variance:,.0f} ml"
                        + "\n\n🔒 Đã khóa mốc tồn đầu ca."
                        + "\nTHIP không tự cấn tồn."
                    )
                    return

                # CUỐI CA: lưu snapshot xong thì tự tính báo cáo ca
                shift_report = calculate_shift_variance(
                    conn=conn,
                    branch_id=DEFAULT_BRANCH_ID,
                    warehouse_id=DEFAULT_WAREHOUSE_ID,
                    shift_id=result["shift_id"],
                    business_date=counted_at.date(),
                )

                if not shift_report.get("complete"):
                    await q.edit_message_text(
                        q.message.text
                        + "\n\n✅ KIỂM KÊ CUỐI CA ĐÃ LƯU"
                        + f"\n🕐 {result['shift_name']}"
                        + f"\n📅 {result['business_date']}"
                        + f"\nTồn thực tế: {actual_qty:,.0f} ml"
                        + "\n\n⚠️ CHƯA THỂ CHỐT CA"
                        + f"\n{shift_report.get('reason', 'Thiếu dữ liệu kiểm kê đầu ca.')}"
                        + "\n\n🔒 THIP không tự cấn tồn."
                    )
                    return

                icons = {
                    "GREEN": "🟢",
                    "YELLOW": "🟡",
                    "ORANGE": "🟠",
                    "RED": "🔴",
                }

                lines = [
                    q.message.text,
                    "",
                    "✅ KIỂM KÊ CUỐI CA ĐÃ LƯU",
                    "",
                    "🤖 THIP - CHỐT CA",
                    f"🕐 {shift_report['shift_name']}",
                    f"📅 {shift_report['business_date']}",
                    "",
                ]

                for row in shift_report["rows"]:
                    icon = icons.get(
                        row["severity"],
                        "⚪"
                    )

                    opening_qty = float(row["opening_quantity"])
                    inventory_in = float(row["inventory_in"])
                    closing_qty = float(row["closing_quantity"])
                    actual_usage = float(row["actual_usage"])
                    theoretical_usage = float(row["theoretical_usage"])
                    variance_qty = float(row["variance_quantity"])

                    variance_percent = row.get("variance_percent")

                    if variance_percent is None:
                        variance_text = (
                            f"{variance_qty:+,.0f} {row['unit_code']}"
                        )
                    else:
                        variance_text = (
                            f"{variance_qty:+,.0f} {row['unit_code']} "
                            f"({float(variance_percent):+,.1f}%)"
                        )

                    lines.extend([
                        f"{icon} {row['ingredient_name']}",
                        f"• Đầu ca: {opening_qty:,.0f} {row['unit_code']}",
                        f"• Nhập trong ca: {inventory_in:,.0f} {row['unit_code']}",
                        f"• Cuối ca: {closing_qty:,.0f} {row['unit_code']}",
                        f"• Tiêu hao thực tế: {actual_usage:,.0f} {row['unit_code']}",
                        f"• Theo món bán: {theoretical_usage:,.0f} {row['unit_code']}",
                        f"• Chênh tiêu hao: {variance_text}",
                        "",
                    ])

                # Chỉ tự điều tra khi có HAO VƯỢT định mức.
                # GREEN không gọi AI để tránh tốn API.
                alert_rows = [
                    row
                    for row in shift_report["rows"]
                    if row["severity"] in ("YELLOW", "ORANGE", "RED")
                    and float(row["variance_quantity"]) > 0
                ]

                incident_for_action = None

                if alert_rows:
                    lines.extend([
                        "🚨 THIP PHÁT HIỆN HAO VƯỢT ĐỊNH MỨC",
                        "",
                    ])

                    for row in alert_rows:
                        icon = icons.get(row["severity"], "⚠️")

                        try:
                            investigation = investigate_shift_loss(
                                conn=conn,
                                branch_id=DEFAULT_BRANCH_ID,
                                warehouse_id=DEFAULT_WAREHOUSE_ID,
                                shift_id=result["shift_id"],
                                business_date=counted_at.date(),
                                ingredient_id=row["ingredient_id"],
                            )

                            # AI chỉ là lớp giải thích.
                            # AI lỗi không được làm thất bại việc chốt ca.
                            try:
                                ai_summary = summarize_investigation(
                                    investigation
                                )
                            except Exception as ai_error:
                                print(
                                    "SHIFT_AI_SUMMARY_ERROR:",
                                    repr(ai_error),
                                    flush=True,
                                )
                                ai_summary = investigation["conclusion"]

                            evidence = investigation.get("evidence", [])

                            # Lưu hồ sơ sự cố.
                            # UPSERT chống tạo trùng nếu chốt lại cùng ca.
                            incident = upsert_loss_incident(
                                conn,
                                branch_id=DEFAULT_BRANCH_ID,
                                warehouse_id=DEFAULT_WAREHOUSE_ID,
                                shift_id=result["shift_id"],
                                business_date=counted_at.date(),
                                row=row,
                                ai_summary=ai_summary,
                                evidence=evidence,
                                created_by=user_id,
                            )

                            # Giữ incident để gắn nút quản lý
                            # vào cuối báo cáo chốt ca.
                            if incident_for_action is None:
                                incident_for_action = incident

                            order_evidence = [
                                ev for ev in evidence
                                if ev.get("type") == "ORDER_ITEM"
                            ]

                            inventory_evidence = [
                                ev for ev in evidence
                                if ev.get("type") == "INVENTORY_TRANSACTION"
                            ]

                            lines.extend([
                                f"{icon} ĐIỀU TRA: {row['ingredient_name']}",
                                f"📁 Hồ sơ sự cố #{incident['id']}",
                                f"📌 Trạng thái: {incident['status']}",
                                f"• Số chứng cứ đơn hàng: {len(order_evidence)}",
                                f"• Số giao dịch kho: {len(inventory_evidence)}",
                                f"🤖 {ai_summary}",
                                "",
                            ])

                        except Exception as investigate_error:
                            print(
                                "SHIFT_INVESTIGATION_ERROR:",
                                repr(investigate_error),
                                flush=True,
                            )

                            lines.extend([
                                f"{icon} ĐIỀU TRA: {row['ingredient_name']}",
                                "⚠️ Không thể chạy điều tra tự động.",
                                "Số liệu chốt ca phía trên vẫn đã được lưu.",
                                "",
                            ])

                else:
                    lines.extend([
                        "🟢 Không phát hiện hao vượt định mức cần điều tra.",
                        "AI không được gọi cho ca này.",
                        "",
                    ])

                lines.extend([
                    "🔒 Báo cáo dựa trên 2 mốc kiểm kê của ca.",
                    "THIP không tự cấn tồn kho."
                ])

                # THIP_SHIFT_AUTO_CLOSE_FINAL
                # Chốt ca sau khi variance + incident đã xử lý.
                # close_shift idempotent: gọi lại không tạo close event trùng.
                close_result = close_shift(
                    conn,
                    branch_id=DEFAULT_BRANCH_ID,
                    warehouse_id=DEFAULT_WAREHOUSE_ID,
                    shift_id=result["shift_id"],
                    business_date=counted_at.date(),
                    closed_by=user_id,
                )

                lines.extend([
                    "🔒 ĐÃ CHỐT CA",
                    f"• Close event #{close_result['id']}",
                    f"• Hồ sơ cần xử lý: {close_result['incident_count']}",
                    "• Đã khóa mốc kiểm kê đầu/cuối ca.",
                    "• Không cho ghi đè kiểm kê sau khi chốt.",
                    "",
                ])

                incident_keyboard = None

                if incident_for_action:
                    incident_id = incident_for_action["id"]

                    incident_keyboard = InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton(
                                "📝 XÁC NHẬN NGUYÊN NHÂN",
                                callback_data=f"incident_reason:{incident_id}",
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "👁 ĐÃ KIỂM TRA",
                                callback_data=f"incident_review:{incident_id}",
                            ),
                            InlineKeyboardButton(
                                "❌ BỎ CẢNH BÁO",
                                callback_data=f"incident_dismiss:{incident_id}",
                            ),
                        ],
                    ])

                await q.edit_message_text(
                    "\n".join(lines),
                    reply_markup=incident_keyboard,
                )
                return

            if capture_type == "stock_count":
                result = confirm_stock_count(
                    conn=conn,
                    detection_id=detection_id,
                    user_id=user_id,
                )

                variance = float(result["variance_quantity"])
                system_qty = float(result["system_quantity"])
                actual_qty = float(result["actual_quantity"])

                keyboard = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "⚖️ CẤN TỒN",
                            callback_data=f"adjuststock:{result['stock_count_item_id']}"
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "❌ KHÔNG CẤN",
                            callback_data=f"nocount:{result['stock_count_item_id']}"
                        )
                    ],
                ])

                sign = "+" if variance > 0 else ""

                await q.edit_message_text(
                    q.message.text
                    + "\n\n📋 KIỂM KÊ ĐÃ XÁC NHẬN"
                    + f"\nTồn hệ thống: {system_qty:,.0f} ml"
                    + f"\nTồn thực tế: {actual_qty:,.0f} ml"
                    + f"\nChênh lệch: {sign}{variance:,.0f} ml"
                    + "\n\n⚠️ Chưa cấn tồn."
                    + "\nChọn CẤN TỒN nếu số kiểm kê thực tế là đúng.",
                    reply_markup=keyboard,
                )
                return

            result = confirm_inventory_detection(
                conn=conn,
                detection_id=detection_id,
                ingredient_id=d["ingredient_id"],
                quantity=d["detected_quantity"],
                unit_id=d["detected_unit_id"],
                user_id=user_id,
            )

        tx_label = (
            "NHẬP KHO"
            if result["transaction_type"] == "IN"
            else "XUẤT KHO"
        )

        before = float(result["balance_before"])
        after = float(result["balance_after"])

        await q.edit_message_text(
            q.message.text
            + f"\n\n✅ ĐÃ XÁC NHẬN {tx_label}"
            + f"\nTồn trước: {before:,.0f} ml"
            + f"\nTồn sau: {after:,.0f} ml"
            + "\n\n📦 THIP đã ghi giao dịch kho."
        )
        return

    if data.startswith("adjuststock:"):
        item_id = int(data.split(":")[1])

        with engine.begin() as conn:
            result = apply_stock_adjustment(
                conn=conn,
                stock_count_item_id=item_id,
                user_id=telegram_internal_actor(
                    update,
                    "inventory.adjust",
                    conn=conn,
                ),
            )

        before = float(result["before"])
        after = float(result["after"])
        variance = float(result["variance"])

        await q.edit_message_text(
            q.message.text
            + "\n\n✅ ĐÃ CẤN TỒN"
            + f"\nTồn trước: {before:,.0f} ml"
            + f"\nĐiều chỉnh: {variance:+,.0f} ml"
            + f"\nTồn mới: {after:,.0f} ml"
            + "\n\n📦 THIP đã lưu adjustment + audit trail."
        )
        return

    if data.startswith("nocount:"):
        await q.edit_message_text(
            q.message.text
            + "\n\nℹ️ Đã ghi nhận kiểm kê nhưng KHÔNG cấn tồn."
        )
        return

    if data.startswith("analyze:"):
        _, session_id, image_id = data.split(":")

        await q.edit_message_text(
            q.message.text
            + "\n\n🤖 AI đang phân tích ảnh..."
        )

        try:
            with engine.begin() as conn:
                analyzed = analyze_inventory_image(
                    conn,
                    int(image_id)
                )

                r = analyzed["result"]

                if not r.get("matched"):
                    conn.execute(
                        text("""
                            UPDATE inventory_capture_sessions
                            SET status='needs_review'
                            WHERE id=:id
                        """),
                        {"id": int(session_id)},
                    )

                    await q.edit_message_text(
                        q.message.text
                        + "\n\n⚠️ AI KHÔNG TÌM THẤY NGUYÊN LIỆU PHÙ HỢP"
                        + f"\nNhận diện: {r.get('detected_name') or 'Không xác định'}"
                        + f"\nLý do: {r.get('reason') or 'Không đủ dữ liệu'}"
                        + f"\nĐộ tin cậy SP: {float(r.get('product_confidence') or r.get('confidence') or 0)*100:.0f}%"
                        + f"\nĐộ tin cậy SL: {float(r.get('quantity_confidence') or 0)*100:.0f}%"
                        + "\n\n✅ Không thay đổi tồn kho."
                    )
                    return

                ingredient_id = r.get("ingredient_id")

                unit = conn.execute(
                    text("""
                        SELECT id, code
                        FROM units
                        WHERE code=:code
                        LIMIT 1
                    """),
                    {"code": r.get("unit_code")},
                ).mappings().first()

                detection_id = conn.execute(
                    text("""
                        INSERT INTO inventory_ai_detections (
                            capture_session_id,
                            image_id,
                            ingredient_id,
                            detected_name,
                            detected_quantity,
                            detected_unit_id,
                            confidence,
                            raw_ai_data,
                            status
                        )
                        VALUES (
                            :session_id,
                            :image_id,
                            :ingredient_id,
                            :detected_name,
                            :quantity,
                            :unit_id,
                            :confidence,
                            CAST(:raw AS JSON),
                            'pending'
                        )
                        RETURNING id
                    """),
                    {
                        "session_id": int(session_id),
                        "image_id": int(image_id),
                        "ingredient_id": ingredient_id,
                        "detected_name": r.get("detected_name"),
                        "quantity": r.get("quantity"),
                        "unit_id": unit["id"] if unit else None,
                        "confidence": r.get("product_confidence") or r.get("confidence"),
                        "raw": json.dumps(r, ensure_ascii=False),
                    },
                ).scalar_one()

            keyboard = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "✏️ SỬA SỐ LƯỢNG",
                        callback_data=f"editqty:{detection_id}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        "✅ XÁC NHẬN",
                        callback_data=f"confirmdet:{detection_id}"
                    ),
                    InlineKeyboardButton(
                        "❌ HỦY",
                        callback_data=f"cancel:{session_id}"
                    )
                ],
            ])

            await q.edit_message_text(
                q.message.text
                + "\n\n🤖 AI NHẬN DIỆN"
                + f"\nNguyên liệu: {r.get('detected_name')}"
                + f"\nSố lượng: {r.get('quantity') if r.get('quantity') is not None else 'Chưa xác định'}"
                + f" {r.get('unit_code') or ''}"
                + f"\nĐộ tin cậy SP: {float(r.get('product_confidence') or r.get('confidence') or 0)*100:.0f}%"
                        + f"\nĐộ tin cậy SL: {float(r.get('quantity_confidence') or 0)*100:.0f}%"
                + "\n\n⚠️ Chưa thay đổi tồn kho."
                + "\nNhân viên cần xác nhận.",
                reply_markup=keyboard,
            )

        except Exception as e:
            await q.edit_message_text(
                q.message.text
                + f"\n\n❌ AI lỗi: {type(e).__name__}"
                + "\nChưa thay đổi tồn kho."
            )

        return


async def quantity_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    detection_id = context.user_data.get("edit_detection_id")

    if not detection_id:
        return

    message = update.message
    if not message or not message.text:
        return

    raw = message.text.strip().replace(",", ".")

    try:
        qty = float(raw)
    except ValueError:
        await message.reply_text(
            "❌ Số lượng không hợp lệ. Ví dụ nhập: 2 hoặc 2.5"
        )
        return

    if qty <= 0:
        await message.reply_text(
            "❌ Số lượng phải lớn hơn 0."
        )
        return

    with engine.begin() as conn:
        row = conn.execute(
            text("""
                UPDATE inventory_ai_detections
                SET detected_quantity=:qty
                WHERE id=:id
                  AND status='pending'
                RETURNING id, detected_name
            """),
            {
                "qty": qty,
                "id": detection_id,
            },
        ).mappings().first()

    if not row:
        context.user_data.pop("edit_detection_id", None)
        await message.reply_text(
            "⚠️ Detection không còn ở trạng thái chờ xác nhận."
        )
        return

    context.user_data.pop("edit_detection_id", None)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ XÁC NHẬN",
                callback_data=f"confirmdet:{detection_id}"
            ),
            InlineKeyboardButton(
                "❌ HỦY",
                callback_data=f"cancel_detection:{detection_id}"
            )
        ]
    ])

    await message.reply_text(
        f"✏️ Đã sửa số lượng: {qty:g}\n"
        f"Nguyên liệu: {row['detected_name']}\n\n"
        f"⚠️ Chưa thay đổi tồn kho.",
        reply_markup=keyboard,
    )



# THIP_SHIFT_FINANCE_TELEGRAM_V1
async def shift_finance_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    message = update.effective_message

    if not message:
        return

    args = context.args or []

    if args:
        try:
            shift_id = int(args[0])
        except ValueError:
            await message.reply_text(
                "❌ Shift ID không hợp lệ.\n"
                "Ví dụ: /laica 2"
            )
            return
    else:
        tz = ZoneInfo(
            "Asia/Ho_Chi_Minh"
        )

        now = datetime.now(tz)

        with engine.begin() as conn:
            row = conn.execute(
                text("""
                    SELECT id
                    FROM work_shifts
                    WHERE branch_id=:branch_id
                      AND is_active=true
                    ORDER BY id DESC
                    LIMIT 1
                """),
                {
                    "branch_id":
                        DEFAULT_BRANCH_ID,
                },
            ).first()

        if not row:
            await message.reply_text(
                "⚠️ Không tìm thấy ca."
            )
            return

        shift_id = int(row[0])

    tz = ZoneInfo(
        "Asia/Ho_Chi_Minh"
    )

    business_date = datetime.now(
        tz
    ).date()

    with engine.begin() as conn:
        report = build_shift_financial_report(
            conn,
            branch_id=DEFAULT_BRANCH_ID,
            warehouse_id=DEFAULT_WAREHOUSE_ID,
            shift_id=shift_id,
            business_date=business_date,
        )

    if not report.get("complete"):
        await message.reply_text(
            "⚠️ CHƯA THỂ TÍNH LÃI CA\n"
            + report.get(
                "reason",
                "Thiếu dữ liệu."
            )
        )
        return

    revenue = float(
        report["revenue"]
    )

    cogs = float(
        report["theoretical_cogs"]
    )

    loss = float(
        report["loss_value"]
    )

    profit_before = float(
        report[
            "gross_profit_before_loss"
        ]
    )

    profit_after = float(
        report[
            "gross_profit_after_loss"
        ]
    )

    margin = report.get(
        "gross_margin_percent"
    )

    lines = [
        "💰 THIP - LÃI CA",
        "",
        f"🕐 {report['shift_name']}",
        f"📅 {report['business_date']}",
        "",
        f"💵 Doanh thu: {revenue:,.0f} đ",
    ]

    if report["cost_complete"]:
        lines.extend([
            f"🧾 Giá vốn định mức: {cogs:,.0f} đ",
            f"⚠️ Hao vượt quy tiền: {loss:,.0f} đ",
            "",
            f"📈 Lãi gộp trước hao: {profit_before:,.0f} đ",
            f"💰 Lãi sau hao: {profit_after:,.0f} đ",
        ])

        if margin is not None:
            lines.append(
                "📊 Biên lãi sau hao: "
                f"{float(margin):,.1f}%"
            )

    else:
        lines.extend([
            "",
            "⚠️ GIÁ VỐN CHƯA ĐẦY ĐỦ",
            "Chưa đủ dữ liệu để tính lãi chính xác.",
            "",
            "⏳ Giá vốn định mức: CHỜ GIÁ VỐN",
            "⏳ Hao vượt quy tiền: CHỜ GIÁ VỐN",
            "⏳ Lãi gộp: CHƯA TÍNH",
            "⏳ Biên lãi: CHƯA TÍNH",
            "",
            "THIP không dùng giá 0 để kết luận lợi nhuận.",
        ])

    if report["loss_rows"]:
        lines.extend([
            "",
            "🔎 HAO HỤT:",
        ])

        for row in report["loss_rows"]:
            value = float(
                row["loss_value"]
            )

            if value <= 0:
                continue

            lines.append(
                f"• {row['ingredient_name']}: "
                f"{float(row['variance_quantity']):+,.0f} "
                f"{row['unit_code']} "
                f"≈ {value:,.0f} đ"
            )

    lines.extend([
        "",
        "🔒 Báo cáo không tự cấn tồn kho.",
    ])

    await message.reply_text(
        "\n".join(lines)
    )


# THIP_PURCHASE_TELEGRAM_V1
async def ingredient_cost_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    message = update.effective_message

    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT
                    i.id,
                    i.name,
                    bu.code AS base_unit,
                    ib.quantity AS physical_qty,
                    cb.quantity AS cost_qty,
                    cb.average_unit_cost,
                    cb.inventory_value
                FROM ingredients i
                JOIN units bu
                  ON bu.id=i.base_unit_id
                LEFT JOIN inventory_balances ib
                  ON ib.ingredient_id=i.id
                 AND ib.warehouse_id=:warehouse_id
                LEFT JOIN ingredient_cost_balances cb
                  ON cb.ingredient_id=i.id
                 AND cb.warehouse_id=:warehouse_id
                WHERE i.is_active=true
                ORDER BY i.name
            """),
            {
                "warehouse_id":
                    DEFAULT_WAREHOUSE_ID,
            },
        ).mappings().all()

    lines = [
        "💰 THIP - GIÁ VỐN NGUYÊN LIỆU",
        "",
    ]

    for row in rows:
        avg = (
            float(
                row[
                    "average_unit_cost"
                ]
            )
            if row[
                "average_unit_cost"
            ] is not None
            else None
        )

        value = (
            float(
                row[
                    "inventory_value"
                ]
            )
            if row[
                "inventory_value"
            ] is not None
            else None
        )

        qty = (
            float(row["physical_qty"])
            if row["physical_qty"]
            is not None
            else 0
        )

        lines.append(
            f"#{row['id']} "
            f"{row['name']}"
        )

        lines.append(
            f"• Tồn: {qty:,.0f} "
            f"{row['base_unit']}"
        )

        if avg is None:
            lines.append(
                "• Giá vốn: CHƯA CÓ"
            )
        else:
            lines.append(
                f"• Giá vốn TB: "
                f"{avg:,.2f} đ/"
                f"{row['base_unit']}"
            )

            lines.append(
                f"• Giá trị tồn: "
                f"{value:,.0f} đ"
            )

        lines.append("")

    await message.reply_text(
        "\n".join(lines)
    )


async def purchase_preview_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_service import (
        purchase_preview,
    )

    message = update.effective_message
    args = context.args or []

    if len(args) != 3:
        await message.reply_text(
            "📥 XEM TRƯỚC NHẬP HÀNG\n\n"
            "Cú pháp:\n"
            "/nhapxem "
            "<ingredient_id> "
            "<số lượng> "
            "<đơn giá>\n\n"
            "Ví dụ:\n"
            "/nhapxem 1 10 55000\n\n"
            "THIP sẽ tự dùng đơn vị "
            "đóng gói đang active."
        )
        return

    try:
        ingredient_id = int(
            args[0]
        )

        quantity = Decimal(
            args[1].replace(",", "")
        )

        unit_price = Decimal(
            args[2].replace(",", "")
        )

    except Exception:
        await message.reply_text(
            "❌ Dữ liệu không hợp lệ."
        )
        return

    with engine.connect() as conn:

        package = conn.execute(
            text("""
                SELECT
                    ip.package_unit_id,
                    u.code AS unit_code
                FROM ingredient_packagings ip
                JOIN units u
                  ON u.id=ip.package_unit_id
                WHERE ip.ingredient_id=:ingredient_id
                  AND ip.is_active=true
                ORDER BY ip.id DESC
                LIMIT 1
            """),
            {
                "ingredient_id":
                    ingredient_id,
            },
        ).mappings().first()

        if not package:
            await message.reply_text(
                "⚠️ Nguyên liệu chưa có "
                "đơn vị đóng gói active."
            )
            return

        preview = purchase_preview(
            conn,
            warehouse_id=
                DEFAULT_WAREHOUSE_ID,
            ingredient_id=
                ingredient_id,
            quantity=quantity,
            unit_id=
                int(
                    package[
                        "package_unit_id"
                    ]
                ),
            unit_price=unit_price,
        )

    await message.reply_text(
        "📥 THIP - XEM TRƯỚC NHẬP HÀNG\n\n"
        f"🧃 {preview['ingredient_name']}\n"
        f"📦 Nhập: "
        f"{float(preview['quantity']):,.2f} "
        f"{preview['unit_code']}\n"
        f"💵 Đơn giá: "
        f"{float(preview['unit_price']):,.0f} đ/"
        f"{preview['unit_code']}\n"
        f"💰 Tiền hàng: "
        f"{float(preview['total_cost']):,.0f} đ\n"
        f"⚖️ Quy đổi: "
        f"{float(preview['base_quantity']):,.0f} "
        f"{preview['base_unit']}\n\n"
        "TRƯỚC NHẬP\n"
        f"• Tồn cost: "
        f"{float(preview['old_quantity']):,.0f} "
        f"{preview['base_unit']}\n"
        f"• Giá TB: "
        f"{float(preview['old_average']):,.2f} đ/"
        f"{preview['base_unit']}\n\n"
        "SAU NHẬP DỰ KIẾN\n"
        f"• Tồn: "
        f"{float(preview['new_quantity']):,.0f} "
        f"{preview['base_unit']}\n"
        f"• Giá trị: "
        f"{float(preview['new_value']):,.0f} đ\n"
        f"• Giá vốn TB mới: "
        f"{float(preview['new_average']):,.2f} đ/"
        f"{preview['base_unit']}\n\n"
        "🔒 CHỈ XEM TRƯỚC.\n"
        "Chưa thay đổi tồn kho."
    )


async def purchase_history_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_service import (
        list_recent_purchases,
    )

    message = update.effective_message

    with engine.connect() as conn:
        rows = list_recent_purchases(
            conn,
            warehouse_id=
                DEFAULT_WAREHOUSE_ID,
            limit=10,
        )

    if not rows:
        await message.reply_text(
            "📜 CHƯA CÓ PHIẾU NHẬP HÀNG."
        )
        return

    lines = [
        "📜 THIP - LỊCH SỬ NHẬP HÀNG",
        "",
    ]

    for row in rows:
        lines.extend([
            f"🧾 Phiếu #{row['receipt_id']}",
            f"🧃 {row['ingredient_name']}",
            (
                f"📦 {float(row['quantity']):,.2f} "
                f"{row['unit_code']} × "
                f"{float(row['unit_price']):,.0f} đ"
            ),
            (
                f"💰 {float(row['total_cost']):,.0f} đ"
            ),
            (
                f"⚖️ {float(row['base_quantity']):,.0f} "
                f"{row['base_unit']}"
            ),
            (
                f"🏭 {row['supplier_name'] or '-'}"
            ),
            (
                f"🧾 HĐ: {row['invoice_no'] or '-'}"
            ),
            "",
        ])

    await message.reply_text(
        "\n".join(lines)
    )



# THIP_PURCHASE_CONFIRM_V1
async def purchase_create_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_draft import (
        create_purchase_draft,
    )

    message = update.effective_message
    args = context.args or []

    if len(args) != 3:
        await message.reply_text(
            "📥 TẠO PHIẾU NHẬP HÀNG\n\n"
            "Cú pháp:\n"
            "/nhap <ingredient_id> "
            "<số lượng> <đơn giá>\n\n"
            "Ví dụ:\n"
            "/nhap 1 10 55000\n\n"
            "Sau bước này THIP CHƯA tăng tồn.\n"
            "Bạn phải bấm XÁC NHẬN NHẬP."
        )
        return

    try:
        ingredient_id = int(args[0])

        quantity = Decimal(
            args[1].replace(",", "")
        )

        unit_price = Decimal(
            args[2].replace(",", "")
        )

    except Exception:
        await message.reply_text(
            "❌ Dữ liệu nhập không hợp lệ."
        )
        return

    actor_id = telegram_internal_actor(
        update,
        "purchase.create",
    )

    try:
        with engine.begin() as conn:

            package = conn.execute(
                text("""
                    SELECT
                        ip.package_unit_id,
                        u.code AS unit_code
                    FROM ingredient_packagings ip
                    JOIN units u
                      ON u.id=ip.package_unit_id
                    WHERE ip.ingredient_id=:ingredient_id
                      AND ip.is_active=true
                    ORDER BY ip.id DESC
                    LIMIT 1
                """),
                {
                    "ingredient_id":
                        ingredient_id,
                },
            ).mappings().first()

            if not package:
                await message.reply_text(
                    "⚠️ Chưa cấu hình "
                    "đơn vị đóng gói."
                )
                return

            created = create_purchase_draft(
                conn,
                warehouse_id=
                    DEFAULT_WAREHOUSE_ID,
                ingredient_id=
                    ingredient_id,
                quantity=quantity,
                unit_id=int(
                    package[
                        "package_unit_id"
                    ]
                ),
                unit_price=unit_price,
                created_by=actor_id,
            )

        draft = created["draft"]
        preview = created["preview"]

    except Exception as exc:
        await message.reply_text(
            "❌ Không tạo được phiếu nhập.\n"
            f"{type(exc).__name__}: {exc}"
        )
        return

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ XÁC NHẬN NHẬP",
                callback_data=(
                    f"purchase_confirm:"
                    f"{draft['id']}"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "❌ HỦY",
                callback_data=(
                    f"purchase_cancel:"
                    f"{draft['id']}"
                ),
            )
        ],
    ])

    await message.reply_text(
        "📥 THIP - PHIẾU NHẬP CHỜ XÁC NHẬN\n\n"
        f"🧾 Draft #{draft['id']}\n"
        f"🧃 {preview['ingredient_name']}\n"
        f"📦 {float(preview['quantity']):,.2f} "
        f"{preview['unit_code']}\n"
        f"💵 Đơn giá: "
        f"{float(preview['unit_price']):,.0f} đ/"
        f"{preview['unit_code']}\n"
        f"💰 Tổng tiền: "
        f"{float(preview['total_cost']):,.0f} đ\n"
        f"⚖️ Quy đổi: "
        f"{float(preview['base_quantity']):,.0f} "
        f"{preview['base_unit']}\n\n"
        "SAU KHI XÁC NHẬN\n"
        f"• Tồn dự kiến: "
        f"{float(preview['new_quantity']):,.0f} "
        f"{preview['base_unit']}\n"
        f"• Giá vốn TB: "
        f"{float(preview['new_average']):,.2f} đ/"
        f"{preview['base_unit']}\n"
        f"• Giá trị tồn: "
        f"{float(preview['new_value']):,.0f} đ\n\n"
        "⚠️ Hiện tại CHƯA thay đổi tồn kho.",
        reply_markup=keyboard,
    )



# THIP_PURCHASE_TELEGRAM_V2

async def supplier_list_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_v2 import (
        list_suppliers,
    )

    with engine.connect() as conn:
        rows = list_suppliers(
            conn,
            store_id=1,
            limit=50,
        )

    if not rows:
        await update.effective_message.reply_text(
            "🏭 Chưa có nhà cung cấp."
        )
        return

    lines = [
        "🏭 DANH SÁCH NHÀ CUNG CẤP",
        "",
    ]

    for row in rows:
        lines.append(
            f"#{row['id']} - {row['name']}"
        )

        if row.get("phone"):
            lines.append(
                f"☎️ {row['phone']}"
            )

        if row.get("tax_code"):
            lines.append(
                f"MST: {row['tax_code']}"
            )

        lines.append("")

    await update.effective_message.reply_text(
        "\n".join(lines)
    )


async def purchase_draft_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_v2 import (
        draft_preview,
    )

    args = context.args or []

    if len(args) != 1:
        await update.effective_message.reply_text(
            "Cú pháp: /phieunhap <draft_id>"
        )
        return

    try:
        draft_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text(
            "❌ Draft ID không hợp lệ."
        )
        return

    try:
        with engine.connect() as conn:
            result = draft_preview(
                conn,
                draft_id,
            )

    except ValueError as exc:
        await update.effective_message.reply_text(
            f"❌ {exc}"
        )
        return

    d = result["draft"]
    pv = result["preview"]

    await update.effective_message.reply_text(
        "📥 PHIẾU NHẬP CHỜ\n\n"
        f"Draft #{d['id']}\n"
        f"Trạng thái: {d['status']}\n"
        f"🧃 {d['ingredient_name']}\n"
        f"📦 {float(d['quantity']):,.2f} "
        f"{d['unit_code']}\n"
        f"💵 {float(d['unit_price']):,.0f} đ/"
        f"{d['unit_code']}\n"
        f"🏭 {d.get('supplier_name') or '-'}\n"
        f"🧾 HĐ: {d.get('invoice_no') or '-'}\n"
        f"📝 {d.get('note') or '-'}\n\n"
        f"Tổng tiền: "
        f"{float(pv['total_cost']):,.0f} đ\n"
        f"Tồn dự kiến: "
        f"{float(pv['new_quantity']):,.0f} "
        f"{pv['base_unit']}\n"
        f"Giá vốn TB dự kiến: "
        f"{float(pv['new_average']):,.2f} đ/"
        f"{pv['base_unit']}"
    )


async def purchase_receipt_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from app.purchase_v2 import (
        purchase_receipt_detail,
    )

    args = context.args or []

    if len(args) != 1:
        await update.effective_message.reply_text(
            "Cú pháp: /xemnhap <receipt_id>"
        )
        return

    try:
        receipt_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text(
            "❌ Receipt ID không hợp lệ."
        )
        return

    with engine.connect() as conn:
        result = purchase_receipt_detail(
            conn,
            receipt_id,
        )

    if not result:
        await update.effective_message.reply_text(
            "⚠️ Không tìm thấy phiếu nhập."
        )
        return

    r = result["receipt"]

    lines = [
        "🧾 CHI TIẾT PHIẾU NHẬP",
        "",
        f"Phiếu #{r['id']}",
        f"🏭 {r['supplier_name'] or '-'}",
        f"HĐ: {r['invoice_no'] or '-'}",
        f"📝 {r['note'] or '-'}",
        "",
    ]

    total = Decimal("0")

    for item in result["items"]:

        total += Decimal(
            str(item["total_cost"])
        )

        lines.extend([
            f"🧃 {item['ingredient_name']}",
            (
                f"📦 {float(item['quantity']):,.2f} "
                f"{item['unit_code']}"
            ),
            (
                f"💵 {float(item['unit_price']):,.0f} đ/"
                f"{item['unit_code']}"
            ),
            (
                f"💰 {float(item['total_cost']):,.0f} đ"
            ),
            "",
        ])

    lines.append(
        f"💰 TỔNG: {float(total):,.0f} đ"
    )

    await update.effective_message.reply_text(
        "\n".join(lines)
    )


async def purchase_today_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from datetime import date
    from app.purchase_v2 import (
        purchase_summary,
    )

    today = date.today()

    with engine.connect() as conn:
        result = purchase_summary(
            conn,
            warehouse_id=
                DEFAULT_WAREHOUSE_ID,
            start_date=today,
            end_date=today,
        )

    lines = [
        "📊 NHẬP HÀNG HÔM NAY",
        f"📅 {today}",
        "",
        (
            f"🧾 Số phiếu: "
            f"{result['receipt_count']}"
        ),
        (
            f"💰 Tổng tiền nhập: "
            f"{float(result['total_cost']):,.0f} đ"
        ),
        "",
    ]

    for row in result["by_ingredient"]:
        lines.extend([
            f"🧃 {row['ingredient_name']}",
            (
                f"• {float(row['base_quantity']):,.0f} "
                f"{row['base_unit']}"
            ),
            (
                f"• {float(row['total_cost']):,.0f} đ"
            ),
            "",
        ])

    await update.effective_message.reply_text(
        "\n".join(lines)
    )


async def purchase_month_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    from datetime import date
    from app.purchase_v2 import (
        purchase_summary,
    )

    today = date.today()

    first = today.replace(
        day=1
    )

    with engine.connect() as conn:
        result = purchase_summary(
            conn,
            warehouse_id=
                DEFAULT_WAREHOUSE_ID,
            start_date=first,
            end_date=today,
        )

    lines = [
        "📊 NHẬP HÀNG THÁNG NÀY",
        f"📅 {first} → {today}",
        "",
        (
            f"🧾 Số phiếu: "
            f"{result['receipt_count']}"
        ),
        (
            f"💰 Tổng tiền nhập: "
            f"{float(result['total_cost']):,.0f} đ"
        ),
        "",
    ]

    for row in result["by_ingredient"]:
        lines.extend([
            f"🧃 {row['ingredient_name']}",
            (
                f"• {float(row['base_quantity']):,.0f} "
                f"{row['base_unit']}"
            ),
            (
                f"• {float(row['total_cost']):,.0f} đ"
            ),
            "",
        ])

    await update.effective_message.reply_text(
        "\n".join(lines)
    )



# THIP_PURCHASE_TELEGRAM_V21

def _purchase_pipe_args(context):
    raw = " ".join(
        context.args or []
    ).strip()

    return [
        x.strip()
        for x in raw.split("|")
    ]


def _purchase_optional(value):
    value = (
        value.strip()
        if isinstance(value, str)
        else value
    )

    if value in (
        "",
        "-",
        "NONE",
        "None",
        "none",
    ):
        return None

    return value


async def supplier_create_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    from app.purchase_v2 import (
        create_supplier,
    )

    message = update.effective_message

    telegram_internal_actor(
        update,
        "purchase.supplier.manage",
    )
    parts = _purchase_pipe_args(
        context
    )

    if not parts or not parts[0]:
        await message.reply_text(
            "🏭 THÊM NHÀ CUNG CẤP\n\n"
            "Cú pháp:\n"
            "/nccmoi Tên NCC | Mã | SĐT | MST\n\n"
            "Ví dụ:\n"
            "/nccmoi Golden Farm | GF | "
            "0909123456 | 0312345678\n\n"
            "Mã/SĐT/MST có thể để dấu -."
        )
        return

    name = parts[0]

    code = (
        _purchase_optional(parts[1])
        if len(parts) > 1
        else None
    )

    phone = (
        _purchase_optional(parts[2])
        if len(parts) > 2
        else None
    )

    tax_code = (
        _purchase_optional(parts[3])
        if len(parts) > 3
        else None
    )

    try:
        with engine.begin() as conn:
            row = create_supplier(
                conn,
                store_id=1,
                name=name,
                code=code,
                phone=phone,
                tax_code=tax_code,
            )

    except Exception as exc:
        await message.reply_text(
            "❌ Không tạo được nhà cung cấp.\n"
            f"{type(exc).__name__}: {exc}"
        )
        return

    await message.reply_text(
        "✅ ĐÃ TẠO NHÀ CUNG CẤP\n\n"
        f"ID: #{row['id']}\n"
        f"Tên: {row['name']}\n"
        f"Mã: {row.get('code') or '-'}\n"
        f"SĐT: {row.get('phone') or '-'}\n"
        f"MST: {row.get('tax_code') or '-'}\n\n"
        "Dùng /nhacungcap để xem danh sách."
    )


async def purchase_full_create_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    from decimal import Decimal

    from app.purchase_draft import (
        create_purchase_draft,
    )

    from app.purchase_v2 import (
        update_pending_draft,
        draft_preview,
    )

    message = update.effective_message
    parts = _purchase_pipe_args(
        context
    )

    if len(parts) < 5:
        await message.reply_text(
            "📥 NHẬP HÀNG ĐẦY ĐỦ\n\n"
            "Cú pháp:\n"
            "/nhapdaydu "
            "ingredient_id | số lượng | đơn giá | "
            "supplier_id | hóa đơn | ghi chú\n\n"
            "Ví dụ:\n"
            "/nhapdaydu "
            "1 | 10 | 55000 | 2 | HD001 | Nhập syrup\n\n"
            "Sau bước này vẫn CHƯA tăng tồn.\n"
            "Phải bấm XÁC NHẬN NHẬP."
        )
        return

    try:
        ingredient_id = int(
            parts[0]
        )

        quantity = Decimal(
            parts[1].replace(",", "")
        )

        unit_price = Decimal(
            parts[2].replace(",", "")
        )

        supplier_id = int(
            parts[3]
        )

        invoice_no = (
            _purchase_optional(
                parts[4]
            )
        )

        note = (
            _purchase_optional(
                parts[5]
            )
            if len(parts) > 5
            else None
        )

    except Exception:
        await message.reply_text(
            "❌ Dữ liệu không hợp lệ."
        )
        return

    telegram_actor = telegram_internal_actor(
        update,
        "purchase.create",
    )

    try:

        with engine.begin() as conn:

            supplier = conn.execute(
                text("""
                    SELECT id, name
                    FROM suppliers
                    WHERE id=:id
                      AND is_active=true
                """),
                {
                    "id": supplier_id,
                },
            ).mappings().first()

            if not supplier:
                raise ValueError(
                    "Không tìm thấy nhà cung cấp."
                )

            package = conn.execute(
                text("""
                    SELECT
                        ip.package_unit_id,
                        u.code AS unit_code
                    FROM ingredient_packagings ip
                    JOIN units u
                      ON u.id=ip.package_unit_id
                    WHERE ip.ingredient_id=:ingredient_id
                      AND ip.is_active=true
                    ORDER BY ip.id DESC
                    LIMIT 1
                """),
                {
                    "ingredient_id":
                        ingredient_id,
                },
            ).mappings().first()

            if not package:
                raise ValueError(
                    "Nguyên liệu chưa có "
                    "đơn vị đóng gói."
                )

            created = create_purchase_draft(
                conn,
                warehouse_id=
                    DEFAULT_WAREHOUSE_ID,
                ingredient_id=
                    ingredient_id,
                quantity=quantity,
                unit_id=int(
                    package[
                        "package_unit_id"
                    ]
                ),
                unit_price=unit_price,
                supplier_name=
                    supplier["name"],
                invoice_no=invoice_no,
                note=note,
                created_by=telegram_actor,
            )

            draft_id = (
                created["draft"]["id"]
            )

            update_pending_draft(
                conn,
                draft_id=draft_id,
                supplier_id=supplier_id,
                invoice_no=invoice_no,
                note=note,
                actor_id=telegram_actor,
            )

            result = draft_preview(
                conn,
                draft_id,
            )

    except Exception as exc:
        await message.reply_text(
            "❌ Không tạo được phiếu nhập.\n"
            f"{type(exc).__name__}: {exc}"
        )
        return

    d = result["draft"]
    pv = result["preview"]

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ XÁC NHẬN NHẬP",
                callback_data=(
                    f"purchase_confirm:"
                    f"{draft_id}"
                ),
            )
        ],
        [
            InlineKeyboardButton(
                "❌ HỦY",
                callback_data=(
                    f"purchase_cancel:"
                    f"{draft_id}"
                ),
            )
        ],
    ])

    await message.reply_text(
        "📥 PHIẾU NHẬP ĐẦY ĐỦ - CHỜ XÁC NHẬN\n\n"
        f"Draft #{draft_id}\n"
        f"🧃 {pv['ingredient_name']}\n"
        f"🏭 {d.get('supplier_name') or '-'}\n"
        f"🧾 HĐ: {d.get('invoice_no') or '-'}\n"
        f"📝 {d.get('note') or '-'}\n\n"
        f"📦 {float(pv['quantity']):,.2f} "
        f"{pv['unit_code']}\n"
        f"💵 {float(pv['unit_price']):,.0f} đ/"
        f"{pv['unit_code']}\n"
        f"💰 Tổng: {float(pv['total_cost']):,.0f} đ\n\n"
        f"Tồn dự kiến: "
        f"{float(pv['new_quantity']):,.0f} "
        f"{pv['base_unit']}\n"
        f"Giá vốn TB dự kiến: "
        f"{float(pv['new_average']):,.2f} đ/"
        f"{pv['base_unit']}\n\n"
        "⚠️ CHƯA thay đổi tồn kho.",
        reply_markup=keyboard,
    )


async def purchase_edit_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    from decimal import Decimal

    from app.purchase_v2 import (
        update_pending_draft,
        draft_preview,
    )

    message = update.effective_message
    parts = _purchase_pipe_args(
        context
    )

    if len(parts) < 1:
        await message.reply_text(
            "✏️ SỬA PHIẾU NHẬP PENDING\n\n"
            "Cú pháp:\n"
            "/suaphieunhap "
            "draft_id | số lượng | đơn giá | "
            "supplier_id | hóa đơn | ghi chú\n\n"
            "Dùng dấu - để GIỮ NGUYÊN.\n\n"
            "Ví dụ:\n"
            "/suaphieunhap "
            "5 | 12 | 56000 | 2 | HD002 | -"
        )
        return

    try:
        draft_id = int(
            parts[0]
        )

        quantity = None
        unit_price = None
        supplier_id = None
        invoice_no = None
        note = None

        if len(parts) > 1:
            v = _purchase_optional(
                parts[1]
            )

            if v is not None:
                quantity = Decimal(
                    v.replace(",", "")
                )

        if len(parts) > 2:
            v = _purchase_optional(
                parts[2]
            )

            if v is not None:
                unit_price = Decimal(
                    v.replace(",", "")
                )

        if len(parts) > 3:
            v = _purchase_optional(
                parts[3]
            )

            if v is not None:
                supplier_id = int(v)

        if len(parts) > 4:
            invoice_no = (
                _purchase_optional(
                    parts[4]
                )
            )

        if len(parts) > 5:
            note = (
                _purchase_optional(
                    parts[5]
                )
            )

    except Exception:
        await message.reply_text(
            "❌ Dữ liệu sửa không hợp lệ."
        )
        return

    telegram_actor = telegram_internal_actor(
        update,
        "purchase.edit",
    )

    try:
        with engine.begin() as conn:

            update_pending_draft(
                conn,
                draft_id=draft_id,
                quantity=quantity,
                unit_price=unit_price,
                supplier_id=supplier_id,
                invoice_no=invoice_no,
                note=note,
                actor_id=telegram_actor,
            )

            result = draft_preview(
                conn,
                draft_id,
            )

    except Exception as exc:
        await message.reply_text(
            "❌ Không sửa được phiếu.\n"
            f"{type(exc).__name__}: {exc}"
        )
        return

    d = result["draft"]
    pv = result["preview"]

    await message.reply_text(
        "✅ ĐÃ CẬP NHẬT DRAFT\n\n"
        f"Draft #{draft_id}\n"
        f"Trạng thái: {d['status']}\n"
        f"🧃 {pv['ingredient_name']}\n"
        f"🏭 {d.get('supplier_name') or '-'}\n"
        f"🧾 HĐ: {d.get('invoice_no') or '-'}\n"
        f"📝 {d.get('note') or '-'}\n"
        f"📦 {float(pv['quantity']):,.2f} "
        f"{pv['unit_code']}\n"
        f"💵 {float(pv['unit_price']):,.0f} đ/"
        f"{pv['unit_code']}\n"
        f"💰 Tổng: {float(pv['total_cost']):,.0f} đ\n"
        f"Giá vốn TB dự kiến: "
        f"{float(pv['new_average']):,.2f} đ/"
        f"{pv['base_unit']}\n\n"
        "🔒 Chưa thay đổi tồn kho."
    )


async def purchase_cancel_command_v21(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    from app.purchase_v2 import (
        cancel_draft_v2,
    )

    message = update.effective_message
    args = context.args or []

    if len(args) != 1:
        await message.reply_text(
            "Cú pháp: /huyphieunhap <draft_id>"
        )
        return

    try:
        draft_id = int(
            args[0]
        )
    except ValueError:
        await message.reply_text(
            "❌ Draft ID không hợp lệ."
        )
        return

    telegram_actor = telegram_internal_actor(
        update,
        "purchase.cancel",
    )

    try:
        with engine.begin() as conn:
            result = cancel_draft_v2(
                conn,
                draft_id=draft_id,
                actor_id=telegram_actor,
            )

    except Exception as exc:
        await message.reply_text(
            "❌ Không hủy được phiếu.\n"
            f"{type(exc).__name__}: {exc}"
        )
        return

    await message.reply_text(
        "❌ ĐÃ HỦY PHIẾU NHẬP\n\n"
        f"Draft #{draft_id}\n"
        f"Trạng thái: {result['status']}\n\n"
        "✅ Không thay đổi tồn kho."
    )



# THIP_STAFF_MANAGEMENT_V1


def _private_admin_chat(update):
    chat = update.effective_chat

    return bool(
        chat
        and chat.type == "private"
    )


async def _require_private_admin(
    update,
):
    message = update.effective_message

    if not _private_admin_chat(
        update
    ):
        if message:
            await message.reply_text(
                "🔒 Lệnh quản lý nhân viên "
                "chỉ dùng trong chat riêng với bot."
            )

        return False

    return True


def _admin_actor(update):
    return telegram_internal_actor(
        update,
        "identity.manage",
    )


def _parse_branch(value):
    value = (
        value or ""
    ).strip()

    if (
        not value
        or value.upper()
            in {"ALL", "-", "GLOBAL"}
    ):
        return None

    return int(value)


async def staff_list_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    with engine.begin() as conn:
        rows = list_staff(
            conn,
            actor_user_id=actor,
        )

    lines = [
        "👥 THIP - NHÂN VIÊN",
        "",
    ]

    for row in rows:

        link_icon = (
            "🔗"
            if row["telegram_linked"]
            else "⚪"
        )

        status_icon = (
            "🟢"
            if row["status"] == "active"
            else "🔴"
        )

        lines.extend([
            (
                f"{status_icon} "
                f"#{row['user_id']} "
                f"{row['full_name']}"
            ),
            (
                f"• Mã: "
                f"{row['employee_code'] or '-'}"
            ),
            (
                f"• SĐT: "
                f"{row['phone'] or '-'}"
            ),
            (
                f"• Quyền: "
                f"{row['roles']}"
            ),
            (
                f"• Telegram: "
                f"{link_icon}"
            ),
            "",
        ])

    await message.reply_text(
        "\n".join(lines)
    )


async def staff_create_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    raw = " ".join(
        context.args or []
    ).strip()

    parts = [
        x.strip()
        for x in raw.split("|")
    ]

    if len(parts) != 4:

        await message.reply_text(
            "Dùng:\n"
            "/nhanvienmoi "
            "Tên | SĐT | ROLE | ChiNhanh\n\n"
            "Ví dụ:\n"
            "/nhanvienmoi "
            "Nguyễn Văn A | 0901234567 | "
            "STAFF | 1"
        )
        return

    name, phone, role_code, branch_raw = (
        parts
    )

    try:
        branch_id = _parse_branch(
            branch_raw
        )

        with engine.begin() as conn:

            created = create_staff(
                conn,
                actor_user_id=actor,
                full_name=name,
                phone=phone,
                role_code=role_code,
                branch_id=branch_id,
            )

            token = (
                issue_staff_link_token(
                    conn,
                    actor_user_id=actor,
                    target_user_id=
                        created["user_id"],
                    ttl_minutes=60,
                )
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG TẠO ĐƯỢC NHÂN VIÊN\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ TẠO NHÂN VIÊN\n\n"
        f"User ID: {created['user_id']}\n"
        f"Mã NV: {created['employee_code']}\n"
        f"Tên: {created['full_name']}\n"
        f"Vai trò: {created['role_code']}\n"
        f"Chi nhánh: "
        f"{created['branch_id'] or 'TOÀN HỆ THỐNG'}\n\n"
        "🔐 Mã liên kết Telegram:\n"
        f"{token['token']}\n\n"
        "Nhân viên gửi riêng cho bot:\n"
        f"/linkme {token['token']}\n\n"
        "⏱ Mã hết hạn sau 60 phút."
    )


async def role_list_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    with engine.begin() as conn:
        rows = list_roles(
            conn,
            actor_user_id=actor,
        )

    lines = [
        "🛡 THIP - VAI TRÒ",
        "",
    ]

    for row in rows:
        lines.append(
            f"• {row['code']} — "
            f"{row['name']} "
            f"({row['permission_count']} quyền)"
        )

    await message.reply_text(
        "\n".join(lines)
    )


async def branch_list_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    with engine.begin() as conn:
        rows = list_branches(
            conn,
            actor_user_id=actor,
        )

    lines = [
        "🏪 THIP - CHI NHÁNH",
        "",
    ]

    for row in rows:
        lines.append(
            f"• #{row['id']} — "
            f"{row['name']}"
        )

    await message.reply_text(
        "\n".join(lines)
    )


async def role_assign_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    raw = " ".join(
        context.args or []
    ).strip()

    parts = [
        x.strip()
        for x in raw.split("|")
    ]

    if len(parts) != 3:

        await message.reply_text(
            "Dùng:\n"
            "/phanquyen "
            "UserID | ROLE | ChiNhanh\n\n"
            "Ví dụ:\n"
            "/phanquyen 2 | WAREHOUSE | 1\n\n"
            "Toàn hệ thống:\n"
            "/phanquyen 2 | MANAGER | ALL"
        )
        return

    try:

        target_id = int(
            parts[0]
        )

        branch_id = _parse_branch(
            parts[2]
        )

        with engine.begin() as conn:
            result = assign_role(
                conn,
                actor_user_id=actor,
                target_user_id=
                    target_id,
                role_code=
                    parts[1],
                branch_id=
                    branch_id,
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG PHÂN QUYỀN ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ PHÂN QUYỀN\n\n"
        f"User #{result['user_id']}\n"
        f"{result['full_name']}\n"
        f"Vai trò: "
        f"{result['role_name']} "
        f"({result['role_code']})\n"
        f"Phạm vi: "
        f"{result['branch_name']}"
    )


async def role_remove_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    raw = " ".join(
        context.args or []
    ).strip()

    parts = [
        x.strip()
        for x in raw.split("|")
    ]

    if len(parts) != 2:

        await message.reply_text(
            "Dùng:\n"
            "/goquyen UserID | ROLE\n\n"
            "Ví dụ:\n"
            "/goquyen 2 | WAREHOUSE"
        )
        return

    try:

        with engine.begin() as conn:
            result = remove_role(
                conn,
                actor_user_id=actor,
                target_user_id=
                    int(parts[0]),
                role_code=
                    parts[1],
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG GỠ QUYỀN ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ GỠ VAI TRÒ\n\n"
        f"User #{result['user_id']}\n"
        f"Vai trò: "
        f"{result['role_code']}"
    )


async def staff_lock_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    try:
        target_id = int(
            context.args[0]
        )

        with engine.begin() as conn:
            result = set_user_status(
                conn,
                actor_user_id=actor,
                target_user_id=
                    target_id,
                status="inactive",
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG KHÓA ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "🔴 ĐÃ KHÓA TÀI KHOẢN\n\n"
        f"User #{result['user_id']}\n"
        f"{result['full_name']}"
    )


async def staff_unlock_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    try:
        target_id = int(
            context.args[0]
        )

        with engine.begin() as conn:
            result = set_user_status(
                conn,
                actor_user_id=actor,
                target_user_id=
                    target_id,
                status="active",
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG MỞ ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "🟢 ĐÃ MỞ TÀI KHOẢN\n\n"
        f"User #{result['user_id']}\n"
        f"{result['full_name']}"
    )


async def staff_rename_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    raw = " ".join(
        context.args or []
    ).strip()

    parts = [
        x.strip()
        for x in raw.split("|", 1)
    ]

    if len(parts) != 2:

        await message.reply_text(
            "Dùng:\n"
            "/doitennhanvien "
            "UserID | Tên mới"
        )
        return

    try:
        with engine.begin() as conn:
            result = update_staff_name(
                conn,
                actor_user_id=actor,
                target_user_id=
                    int(parts[0]),
                full_name=
                    parts[1],
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG ĐỔI TÊN ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ ĐỔI TÊN\n\n"
        f"User #{result['user_id']}\n"
        f"Tên mới: {result['full_name']}"
    )


async def staff_link_token_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    if not await _require_private_admin(
        update
    ):
        return

    actor = _admin_actor(
        update
    )

    try:
        target_id = int(
            context.args[0]
        )

        with engine.begin() as conn:
            token = issue_staff_link_token(
                conn,
                actor_user_id=actor,
                target_user_id=
                    target_id,
                ttl_minutes=60,
            )

    except Exception as exc:

        await message.reply_text(
            "❌ KHÔNG CẤP ĐƯỢC MÃ\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "🔐 MÃ LIÊN KẾT TELEGRAM\n\n"
        f"User #{token['user_id']}\n"
        f"Tên: {token['full_name'] or '-'}\n\n"
        f"Mã: {token['token']}\n\n"
        "Nhân viên gửi riêng cho bot:\n"
        f"/linkme {token['token']}\n\n"
        "⏱ Hết hạn sau 60 phút."
    )



# THIP_POS_TELEGRAM_V1

async def pos_tables_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    actor = telegram_internal_actor(
        update,
        "pos.view",
    )

    with engine.begin() as conn:
        rows = pos_list_tables(
            conn,
            actor_user_id=actor,
            branch_id=
                DEFAULT_BRANCH_ID,
        )

    lines = [
        "🪑 THIP - BÀN",
        "",
    ]

    for row in rows:
        icon = (
            "🟢"
            if row["effective_status"]
                == "available"
            else "🔴"
        )

        extra = ""

        if row["open_session_id"]:
            extra = (
                f" • Session "
                f"#{row['open_session_id']}"
            )

        lines.append(
            f"{icon} #{row['id']} "
            f"{row['code']} - "
            f"{row['name']}"
            f"{extra}"
        )

    await message.reply_text(
        "\n".join(lines)
    )


async def pos_menu_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    actor = telegram_internal_actor(
        update,
        "pos.view",
    )

    with engine.begin() as conn:
        rows = pos_list_menu(
            conn,
            actor_user_id=actor,
            branch_id=
                DEFAULT_BRANCH_ID,
        )

    lines = [
        "📋 THIP - MENU",
        "",
    ]

    for row in rows:
        lines.append(
            f"#{row['id']} "
            f"{row['name']} — "
            f"{float(row['base_price']):,.0f}đ"
        )

    await message.reply_text(
        "\n".join(lines)
    )


async def pos_order_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message

    if not message:
        return

    actor = telegram_internal_actor(
        update,
        "pos.view",
    )

    try:
        order_id = int(
            context.args[0]
        )

        with engine.begin() as conn:
            result = (
                pos_get_order_detail(
                    conn,
                    actor_user_id=actor,
                    order_id=order_id,
                )
            )

    except Exception as exc:
        await message.reply_text(
            "❌ Không xem được đơn.\n"
            + str(exc)
        )
        return

    order = result["order"]

    lines = [
        "🧾 THIP - ĐƠN HÀNG",
        "",
        f"Order #{order['id']}",
        f"Số đơn: {order['order_no']}",
        (
            f"Bàn: "
            f"{order['table_code']} - "
            f"{order['table_name']}"
        ),
        f"Trạng thái: {order['status']}",
        (
            f"Tổng: "
            f"{float(order['grand_total']):,.0f}đ"
        ),
        "",
    ]

    for item in result["items"]:
        lines.append(
            f"• {item['product_name_snapshot']} "
            f"x {float(item['quantity']):g} "
            f"= {float(item['line_total']):,.0f}đ "
            f"[{item['status']}]"
        )

    await message.reply_text(
        "\n".join(lines)
    )



# THIP_WEB_AUTH_TELEGRAM_V1

async def webpin_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    tg_user = update.effective_user
    chat = update.effective_chat

    if not message or not tg_user:
        return

    if (
        not chat
        or chat.type != "private"
    ):
        await message.reply_text(
            "🔒 /webpin chỉ dùng "
            "trong chat riêng với bot."
        )
        return

    args = context.args or []

    if len(args) != 1:
        await message.reply_text(
            "Dùng:\n"
            "/webpin 6-12-so\n\n"
            "Ví dụ định dạng:\n"
            "/webpin 123456\n\n"
            "Hãy chọn PIN riêng của anh, "
            "không dùng PIN ví dụ."
        )
        return

    try:
        with engine.begin() as conn:

            identity = (
                resolve_telegram_user(
                    conn,
                    telegram_user_id=
                        int(tg_user.id),
                    organization_id=1,
                )
            )

            if (
                not identity
                or identity["mode"]
                    != "LINKED"
            ):
                raise PermissionError(
                    "Telegram chưa liên kết "
                    "với THIP."
                )

            result = set_web_pin(
                conn,
                actor_user_id=
                    identity["user_id"],
                target_user_id=
                    identity["user_id"],
                pin=
                    args[0],
            )

    except Exception as exc:
        await message.reply_text(
            "❌ KHÔNG ĐẶT ĐƯỢC PIN WEB\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ ĐẶT PIN WEB POS\n\n"
        f"User #{result['user_id']}\n"
        f"{result['full_name'] or '-'}\n\n"
        "Tất cả phiên Web cũ đã được đăng xuất.\n"
        "Anh có thể đăng nhập Web POS bằng "
        "mã nhân viên hoặc số điện thoại."
    )


async def weblogout_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message = update.effective_message
    tg_user = update.effective_user
    chat = update.effective_chat

    if not message or not tg_user:
        return

    if (
        not chat
        or chat.type != "private"
    ):
        await message.reply_text(
            "🔒 Lệnh này chỉ dùng "
            "trong chat riêng."
        )
        return

    try:
        with engine.begin() as conn:

            identity = (
                resolve_telegram_user(
                    conn,
                    telegram_user_id=
                        int(tg_user.id),
                    organization_id=1,
                )
            )

            if (
                not identity
                or identity["mode"]
                    != "LINKED"
            ):
                raise PermissionError(
                    "Telegram chưa liên kết THIP."
                )

            result = revoke_all_sessions(
                conn,
                actor_user_id=
                    identity["user_id"],
                target_user_id=
                    identity["user_id"],
            )

    except Exception as exc:
        await message.reply_text(
            "❌ KHÔNG ĐĂNG XUẤT ĐƯỢC\n\n"
            + str(exc)
        )
        return

    await message.reply_text(
        "✅ ĐÃ ĐĂNG XUẤT WEB\n\n"
        f"Đã thu hồi {result['revoked']} "
        "phiên đăng nhập."
    )


def main():
    if not TOKEN or TOKEN == "CHANGE_ME":
        raise RuntimeError("Chưa cấu hình THIP_TELEGRAM_BOT_TOKEN")

    app = Application.builder().token(TOKEN).build()
    app.add_error_handler(telegram_error_handler)

    # THIP_TELEGRAM_PORTAL_V1_INSTALL
    from app.telegram_portal_v1 import (
        install_telegram_portal_v1,
    )

    install_telegram_portal_v1(
        app,
        engine=engine,
        actor_resolver=telegram_internal_actor,
        branch_id=DEFAULT_BRANCH_ID,
        warehouse_id=DEFAULT_WAREHOUSE_ID,
    )


    app.add_handler(CommandHandler("whoami", whoami_command))
    app.add_handler(CommandHandler("linkme", linkme_command))
    app.add_handler(CommandHandler("nhanvien", staff_list_command))
    app.add_handler(CommandHandler("nhanvienmoi", staff_create_command))
    app.add_handler(CommandHandler("vaitro", role_list_command))
    app.add_handler(CommandHandler("chinhanh", branch_list_command))
    app.add_handler(CommandHandler("phanquyen", role_assign_command))
    app.add_handler(CommandHandler("goquyen", role_remove_command))
    app.add_handler(CommandHandler("khoataikhoan", staff_lock_command))
    app.add_handler(CommandHandler("motaikhoan", staff_unlock_command))
    app.add_handler(CommandHandler("doitennhanvien", staff_rename_command))
    app.add_handler(CommandHandler("matg", staff_link_token_command))
    app.add_handler(CommandHandler("ban", pos_tables_command))
    app.add_handler(CommandHandler("menu", pos_menu_command))
    app.add_handler(CommandHandler("don", pos_order_command))
    app.add_handler(CommandHandler("webpin", webpin_command))
    app.add_handler(CommandHandler("weblogout", weblogout_command))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("baocao", daily_report_command))
    app.add_handler(CommandHandler("laica", shift_finance_command))
    app.add_handler(CommandHandler("giavon", ingredient_cost_command))
    app.add_handler(CommandHandler("nhapxem", purchase_preview_command))
    app.add_handler(CommandHandler("nhap", purchase_create_command))
    app.add_handler(CommandHandler("nhacungcap", supplier_list_command))
    app.add_handler(CommandHandler("phieunhap", purchase_draft_command))
    app.add_handler(CommandHandler("xemnhap", purchase_receipt_command))
    app.add_handler(CommandHandler("nhaphomnay", purchase_today_command))
    app.add_handler(CommandHandler("nhapthang", purchase_month_command))
    app.add_handler(CommandHandler("nccmoi", supplier_create_command))
    app.add_handler(CommandHandler("nhapdaydu", purchase_full_create_command))
    app.add_handler(CommandHandler("suaphieunhap", purchase_edit_command))
    app.add_handler(CommandHandler("huyphieunhap", purchase_cancel_command_v21))
    app.add_handler(CommandHandler("lichsunhap", purchase_history_command))
    app.add_handler(CommandHandler("suco", incident_command))
    app.add_handler(CommandHandler("sucomo", open_incidents_command))
    app.add_handler(CommandHandler("sucohomnay", today_incidents_command))
    app.add_handler(CommandHandler("lichsusuco", incident_history_command))
    app.add_handler(CommandHandler("dieutra", investigate_command))
    app.add_handler(CommandHandler("lichbao", schedule_report_command))
    app.add_handler(
        MessageHandler(filters.PHOTO, photo_handler)
    )
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            quantity_message_handler
        )
    )

    # THIP_TELEGRAM_ADMIN_V11_INSTALL
    from app.telegram_admin_v11 import register_telegram_admin_v11
    register_telegram_admin_v11(app)

    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=False,
    )


if __name__ == "__main__":
    main()
