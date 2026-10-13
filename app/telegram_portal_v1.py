from __future__ import annotations

import math
import re
import uuid

from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

import app.pos_ops_v3 as pos
import app.menu_manager_v2 as menu
import app.warehouse_backoffice as wh
import app.ai_data_entry_v1 as ai


try:
    import app.ai_recipe_prep_v18 as recipe_prep
except Exception:
    recipe_prep = None


PORTAL_MARKER = "THIP_TELEGRAM_PORTAL_V1"
WEB_URL = "https://thip.vn/pos"

AI_DIR = Path(
    "/opt/thip/data/ai_data_entry/telegram"
)

AI_DIR.mkdir(
    parents=True,
    exist_ok=True,
)


def money(value):
    try:
        return f"{float(value):,.0f} đ"
    except Exception:
        return "0 đ"


def number(value):
    try:
        return f"{float(value):,.0f}"
    except Exception:
        return "0"


def first_value(data, *keys, default=None):
    if not isinstance(data, dict):
        return default

    for key in keys:
        if key in data and data[key] is not None:
            return data[key]

    return default


def list_value(data, *keys):
    if isinstance(data, list):
        return data

    if not isinstance(data, dict):
        return []

    for key in keys:
        value = data.get(key)

        if isinstance(value, list):
            return value

    return []


def home_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📊 Tổng quan",
                callback_data="portal:dashboard",
            ),
            InlineKeyboardButton(
                "🍹 Menu",
                callback_data="portal:menu:0",
            ),
        ],
        [
            InlineKeyboardButton(
                "📦 Kho",
                callback_data="portal:warehouse",
            ),
            InlineKeyboardButton(
                "🤖 AI nhập liệu",
                callback_data="portal:ai",
            ),
        ],
        [
            InlineKeyboardButton(
                "🧪 Công thức",
                callback_data="portal:recipe",
            ),
            InlineKeyboardButton(
                "📈 Báo cáo",
                callback_data="portal:reports",
            ),
        ],
        [
            InlineKeyboardButton("🪑 Bàn / Khu vực", callback_data="admin11:tables"),
            InlineKeyboardButton("👥 Nhân viên", callback_data="admin11:staff"),
        ],
        [
            InlineKeyboardButton("👤 Khách hàng", callback_data="admin11:customers"),
            InlineKeyboardButton("⚙️ Quản trị", callback_data="admin11:home"),
        ],
        [
            InlineKeyboardButton(
                "🌐 Mở Web THIP",
                url=WEB_URL,
            ),
        ],
    ])


def back_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "⬅️ THIP",
                callback_data="portal:home",
            ),
        ],
    ])


class TelegramPortalV1:

    def __init__(
        self,
        *,
        engine,
        actor_resolver,
        branch_id,
        warehouse_id,
    ):
        self.engine = engine
        self.actor_resolver = actor_resolver
        self.branch_id = int(branch_id)
        self.warehouse_id = int(warehouse_id)


    def _actor(
        self,
        update,
        conn,
        permission,
    ):
        return int(
            self.actor_resolver(
                update,
                permission,
                conn=conn,
            )
        )


    @staticmethod
    def _auth(user_id):
        return {
            "user_id":
                int(user_id),
        }


    async def command(
        self,
        update,
        context,
    ):
        message = update.effective_message

        if not message:
            return

        await message.reply_text(
            "🏠 THIP RESTAURANT\n\n"
            "Dữ liệu Web và Telegram dùng chung Core.",
            reply_markup=home_keyboard(),
        )


    async def callback(
        self,
        update,
        context,
    ):
        q = update.callback_query

        if not q:
            return

        await q.answer()

        data = q.data or ""

        try:

            if data == "portal:home":

                await q.edit_message_text(
                    "🏠 THIP RESTAURANT\n\n"
                    "Chọn chức năng:",
                    reply_markup=home_keyboard(),
                )

                raise ApplicationHandlerStop


            if data == "portal:dashboard":

                await self.dashboard(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:menu:"
            ):

                parts = data.split(":")

                if (
                    len(parts) >= 4
                    and parts[2] == "item"
                ):

                    await self.menu_item(
                        update,
                        q,
                        int(parts[3]),
                    )

                else:

                    page = (
                        int(parts[2])
                        if len(parts) >= 3
                        and parts[2].isdigit()
                        else 0
                    )

                    await self.menu_page(
                        update,
                        q,
                        page,
                    )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:product:"
            ):

                await self.product_action(
                    update,
                    q,
                    data,
                )

                raise ApplicationHandlerStop


            if data == "portal:warehouse":

                await self.warehouse(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data == "portal:ai":

                await self.ai_home(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:ai:mode:"
            ):

                kind = (
                    data.split(
                        ":",
                        3,
                    )[3]
                    .strip()
                    .upper()
                )

                if kind not in {
                    "AUTO",
                    "MENU",
                    "PURCHASE",
                    "RECIPE",
                }:
                    raise ValueError(
                        "Loại AI không hợp lệ."
                    )

                context.user_data[
                    "thip_ai_mode"
                ] = kind

                await q.edit_message_text(
                    "🤖 AI NHẬP LIỆU\n\n"
                    f"Chế độ: {kind}\n\n"
                    "Gửi ngay:\n"
                    "• Ảnh\n"
                    "• PDF\n"
                    "• Excel\n"
                    "• hoặc text\n\n"
                    "AI chỉ tạo bản nháp trước.",
                    reply_markup=InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton(
                                "❌ Hủy chế độ AI",
                                callback_data=
                                    "portal:ai:cancel",
                            ),
                        ],
                    ]),
                )

                raise ApplicationHandlerStop


            if data == "portal:ai:cancel":

                context.user_data.pop(
                    "thip_ai_mode",
                    None,
                )

                await self.ai_home(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data == "portal:ai:history":

                await self.ai_history(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:ai:view:"
            ):

                import_id = int(
                    data.rsplit(
                        ":",
                        1,
                    )[1]
                )

                await self.ai_detail(
                    update,
                    q,
                    import_id,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:ai:approve:"
            ):

                import_id = int(
                    data.rsplit(
                        ":",
                        1,
                    )[1]
                )

                await self.ai_approve(
                    update,
                    q,
                    import_id,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:ai:reject:"
            ):

                import_id = int(
                    data.rsplit(
                        ":",
                        1,
                    )[1]
                )

                await self.ai_reject(
                    update,
                    q,
                    import_id,
                )

                raise ApplicationHandlerStop


            if data.startswith(
                "portal:recipe:prep:"
            ):

                import_id = int(
                    data.rsplit(
                        ":",
                        1,
                    )[1]
                )

                await self.recipe_prep(
                    update,
                    q,
                    import_id,
                )

                raise ApplicationHandlerStop


            if data == "portal:recipe":

                await self.recipes(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


            if data == "portal:reports":

                await self.reports(
                    update,
                    q,
                )

                raise ApplicationHandlerStop


        except ApplicationHandlerStop:
            raise

        except Exception as exc:

            await q.edit_message_text(
                "❌ THIP không thực hiện được.\n\n"
                + str(exc)[:1500],
                reply_markup=back_keyboard(),
            )

            raise ApplicationHandlerStop


    async def dashboard(
        self,
        update,
        q,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "pos.dashboard",
            )

            result = pos.dashboard_today(
                conn,
                actor_user_id=uid,
                branch_id=self.branch_id,
            )


        gross = first_value(
            result,
            "net_sales",
            "gross_sales",
            "revenue",
            "sales_total",
            "total_sales",
            default=0,
        )

        cash = first_value(
            result,
            "cash_sales",
            "cash_total",
            default=0,
        )

        qr = first_value(
            result,
            "qr_sales",
            "qr_total",
            default=0,
        )

        refund = first_value(
            result,
            "refund_total",
            "refunds",
            default=0,
        )

        orders = first_value(
            result,
            "order_count",
            "orders",
            "total_orders",
            default=0,
        )

        open_sessions = first_value(
            result,
            "open_session_count",
            "open_sessions",
            "active_sessions",
            default=0,
        )


        text = (
            "📊 TỔNG QUAN HÔM NAY\n\n"
            f"💵 Doanh thu: {money(gross)}\n"
            f"💵 Tiền mặt: {money(cash)}\n"
            f"📱 QR: {money(qr)}\n"
            f"↩️ Hoàn tiền: {money(refund)}\n"
            f"🧾 Số đơn: {number(orders)}\n"
            f"🪑 Phiên/bàn mở: {number(open_sessions)}"
        )


        await q.edit_message_text(
            text,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "↻ Làm mới",
                        callback_data="portal:dashboard",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data="portal:home",
                    ),
                ],
            ]),
        )


    async def menu_page(
        self,
        update,
        q,
        page,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "pos.menu.manage",
            )

            result = menu.list_products(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
            )


        products = (
            result.get(
                "products",
                [],
            )
            if isinstance(result, dict)
            else []
        )

        stats = (
            result.get(
                "stats",
                {},
            )
            if isinstance(result, dict)
            else {}
        )


        per_page = 8

        pages = max(
            1,
            math.ceil(
                len(products)
                / per_page
            ),
        )

        page = max(
            0,
            min(
                page,
                pages - 1,
            ),
        )

        start = (
            page
            * per_page
        )

        rows = products[
            start:
            start + per_page
        ]


        keyboard = []


        for p in rows:

            icon = (
                "🟢"
                if p.get(
                    "is_active"
                )
                else "🔴"
            )

            recipe_icon = (
                "✅"
                if p.get(
                    "has_recipe"
                )
                else "🔒"
            )

            name = str(
                p.get(
                    "name"
                )
                or "Món"
            )[:32]

            label = (
                f"{icon} {name} "
                f"{money(p.get('base_price'))} "
                f"{recipe_icon}"
            )[:60]

            keyboard.append([
                InlineKeyboardButton(
                    label,
                    callback_data=
                        f"portal:menu:item:{p['id']}",
                )
            ])


        nav = []

        if page > 0:

            nav.append(
                InlineKeyboardButton(
                    "◀️",
                    callback_data=
                        f"portal:menu:{page-1}",
                )
            )

        nav.append(
            InlineKeyboardButton(
                f"{page+1}/{pages}",
                callback_data=
                    f"portal:menu:{page}",
            )
        )

        if page < pages - 1:

            nav.append(
                InlineKeyboardButton(
                    "▶️",
                    callback_data=
                        f"portal:menu:{page+1}",
                )
            )

        keyboard.append(
            nav
        )

        keyboard.append([
            InlineKeyboardButton(
                "🌐 Quản lý Menu trên Web",
                url=WEB_URL,
            ),
        ])

        keyboard.append([
            InlineKeyboardButton(
                "⬅️ THIP",
                callback_data="portal:home",
            ),
        ])


        text = (
            "🍹 MENU THIP\n\n"
            f"Tổng món: {stats.get('total', len(products))}\n"
            f"🟢 Đang bán: {stats.get('active', 0)}\n"
            f"🔴 Tạm tắt: {stats.get('inactive', 0)}\n"
            f"🔒 Thiếu công thức: {stats.get('missing_recipe', 0)}\n"
            f"✨ AI mới: {stats.get('ai_new', 0)}"
        )


        await q.edit_message_text(
            text,
            reply_markup=
                InlineKeyboardMarkup(
                    keyboard
                ),
        )


    async def menu_item(
        self,
        update,
        q,
        product_id,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "pos.menu.manage",
            )

            result = menu.list_products(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
            )


        products = result.get(
            "products",
            [],
        )

        p = next(
            (
                x
                for x in products
                if int(
                    x.get(
                        "id",
                        0,
                    )
                ) == int(
                    product_id
                )
            ),
            None,
        )

        if not p:

            raise ValueError(
                "Không tìm thấy món."
            )


        status = (
            "🟢 Đang bán"
            if p.get(
                "is_active"
            )
            else "🔴 Tạm tắt"
        )

        recipe = (
            "✅ Có công thức"
            if p.get(
                "has_recipe"
            )
            else "🔒 Chưa công thức"
        )


        text = (
            f"🍹 {p.get('name')}\n\n"
            f"💵 Giá: {money(p.get('base_price'))}\n"
            f"📁 Nhóm: {p.get('category_name') or 'Chưa nhóm'}\n"
            f"👨‍🍳 Trạm: {p.get('production_station') or '—'}\n"
            f"🧪 {recipe}\n"
            f"📌 {status}\n"
            f"Size: {p.get('variant_count', 0)}\n"
            f"Topping: {p.get('option_group_count', 0)}"
        )


        buttons = []


        if p.get(
            "is_active"
        ):

            buttons.append([
                InlineKeyboardButton(
                    "🔴 Tạm tắt món",
                    callback_data=
                        f"portal:product:off:{product_id}",
                )
            ])

        else:

            buttons.append([
                InlineKeyboardButton(
                    (
                        "🟢 Bật bán"
                        if p.get(
                            "has_recipe"
                        )
                        else "🟢 Bật bán"
                    ),
                    callback_data=
                        f"portal:product:on:{product_id}",
                )
            ])


        buttons.extend([
            [
                InlineKeyboardButton(
                    "🌐 Giá / Size / Topping / Recipe",
                    url=WEB_URL,
                ),
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Menu",
                    callback_data="portal:menu:0",
                ),
            ],
        ])


        await q.edit_message_text(
            text,
            reply_markup=
                InlineKeyboardMarkup(
                    buttons
                ),
        )


    async def product_action(
        self,
        update,
        q,
        data,
    ):

        _, _, action, product_id = (
            data.split(
                ":",
                3,
            )
        )

        product_id = int(
            product_id
        )

        active = (
            action == "on"
        )


        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "pos.menu.manage",
            )

            if not hasattr(
                menu,
                "bulk_update",
            ):

                raise ValueError(
                    "Menu Core chưa expose bulk_update."
                )

            menu.bulk_update(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
                payload={
                    "ids":[
                        product_id
                    ],
                    "is_active":
                        active,
                },
            )


        await self.menu_item(
            update,
            q,
            product_id,
        )


    async def warehouse(
        self,
        update,
        q,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "warehouse.view",
            )

            result = wh.overview(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
            )


        lines = [
            "📦 KHO THIP",
            "",
        ]


        if isinstance(
            result,
            dict,
        ):

            known_labels = {
                "ingredients":
                    "Nguyên liệu",
                "balances":
                    "Tồn kho",
                "inventory":
                    "Tồn kho",
                "low_stock":
                    "Cảnh báo tồn thấp",
                "pending_purchases":
                    "Phiếu nhập chờ",
                "purchase_drafts":
                    "Phiếu nhập nháp",
                "suppliers":
                    "Nhà cung cấp",
            }


            shown = set()


            for key, label in known_labels.items():

                value = result.get(
                    key
                )

                if isinstance(
                    value,
                    list,
                ):

                    lines.append(
                        f"• {label}: {len(value)}"
                    )

                    shown.add(
                        key
                    )


            for key, value in result.items():

                if key in shown:
                    continue

                if isinstance(
                    value,
                    (int, float)
                ):

                    title = (
                        str(key)
                        .replace(
                            "_",
                            " ",
                        )
                    )

                    lines.append(
                        f"• {title}: {value}"
                    )


        if len(lines) == 2:

            lines.append(
                "Kho Core đã tải dữ liệu."
            )


        lines.extend([
            "",
            "Lệnh nhanh đang có:",
            "/nhacungcap",
            "/phieunhap",
            "/nhaphomnay",
            "/nhapthang",
            "/lichsunhap",
        ])


        await q.edit_message_text(
            "\n".join(
                lines
            )[:3500],
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "↻ Làm mới",
                        callback_data=
                            "portal:warehouse",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🌐 Kho trên Web",
                        url=WEB_URL,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data=
                            "portal:home",
                    ),
                ],
            ]),
        )


    async def ai_home(
        self,
        update,
        q,
    ):

        await q.edit_message_text(
            "🤖 AI NHẬP LIỆU\n\n"
            "Chọn loại dữ liệu trước khi gửi file/ảnh/text.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "📷 Menu",
                        callback_data=
                            "portal:ai:mode:MENU",
                    ),
                    InlineKeyboardButton(
                        "🧾 Hóa đơn nhập",
                        callback_data=
                            "portal:ai:mode:PURCHASE",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🧪 Công thức",
                        callback_data=
                            "portal:ai:mode:RECIPE",
                    ),
                    InlineKeyboardButton(
                        "✨ Tự nhận diện",
                        callback_data=
                            "portal:ai:mode:AUTO",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🕘 Lịch sử AI",
                        callback_data=
                            "portal:ai:history",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🌐 AI trên Web",
                        url=WEB_URL,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data=
                            "portal:home",
                    ),
                ],
            ]),
        )


    def _ai_rows(
        self,
        result,
    ):

        if isinstance(
            result,
            list,
        ):
            return result

        if not isinstance(
            result,
            dict,
        ):
            return []

        return list_value(
            result,
            "imports",
            "rows",
            "data",
            "items",
        )


    async def ai_history(
        self,
        update,
        q,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "ai.data_entry.view",
            )

            result = ai.list_imports(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
            )


        rows = self._ai_rows(
            result
        )[:8]


        keyboard = []


        for row in rows:

            import_id = int(
                row.get(
                    "id"
                )
            )

            kind = str(
                row.get(
                    "import_kind"
                )
                or row.get(
                    "kind"
                )
                or "AUTO"
            )

            status = str(
                row.get(
                    "status"
                )
                or "?"
            )

            conf = row.get(
                "confidence"
            )

            conf_text = ""

            if conf is not None:
                try:
                    conf_text = (
                        f" {float(conf)*100:.0f}%"
                    )
                except Exception:
                    pass


            keyboard.append([
                InlineKeyboardButton(
                    f"#{import_id} {kind} · {status}{conf_text}"[:60],
                    callback_data=
                        f"portal:ai:view:{import_id}",
                )
            ])


        keyboard.extend([
            [
                InlineKeyboardButton(
                    "↻ Làm mới",
                    callback_data=
                        "portal:ai:history",
                ),
            ],
            [
                InlineKeyboardButton(
                    "⬅️ AI",
                    callback_data=
                        "portal:ai",
                ),
            ],
        ])


        text = (
            "🕘 LỊCH SỬ AI\n\n"
            +(
                "Chọn bản nháp:"
                if rows
                else "Chưa có bản AI."
            )
        )


        await q.edit_message_text(
            text,
            reply_markup=
                InlineKeyboardMarkup(
                    keyboard
                ),
        )


    def _ai_summary(
        self,
        row,
    ):

        data = (
            row.get(
                "normalized_data"
            )
            if isinstance(
                row,
                dict,
            )
            else {}
        )

        if not isinstance(
            data,
            dict,
        ):
            data = {}


        kind = str(
            row.get(
                "import_kind"
            )
            or data.get(
                "kind"
            )
            or "AUTO"
        ).upper()


        lines = [
            f"🤖 AI IMPORT #{row.get('id')}",
            "",
            f"Loại: {kind}",
            f"Trạng thái: {row.get('status')}",
        ]


        conf = row.get(
            "confidence"
        )

        if conf is not None:

            try:
                lines.append(
                    "Độ tin cậy: "
                    f"{float(conf)*100:.0f}%"
                )
            except Exception:
                pass


        if kind == "MENU":

            categories = (
                data.get(
                    "menu",
                    {}
                ).get(
                    "categories",
                    []
                )
                if isinstance(
                    data.get(
                        "menu"
                    ),
                    dict,
                )
                else []
            )

            product_count = 0

            for category in categories:

                if isinstance(
                    category,
                    dict,
                ):

                    product_count += len(
                        category.get(
                            "products"
                        )
                        or []
                    )

            lines.extend([
                "",
                f"📁 Nhóm: {len(categories)}",
                f"🍹 Món: {product_count}",
            ])


        elif kind == "RECIPE":

            recipes = (
                data.get(
                    "recipes"
                )
                or []
            )

            lines.extend([
                "",
                f"🧪 Công thức: {len(recipes)}",
            ])


        elif kind == "PURCHASE":

            purchase = (
                data.get(
                    "purchase"
                )
                or {}
            )

            lines.extend([
                "",
                "🧾 Dòng nhập: "
                +str(
                    len(
                        purchase.get(
                            "lines"
                        )
                        or []
                    )
                ),
            ])


        warnings = (
            data.get(
                "warnings"
            )
            or row.get(
                "warnings"
            )
            or []
        )


        if warnings:

            lines.append("")
            lines.append("⚠️ Cảnh báo:")

            for warning in warnings[:8]:
                lines.append(
                    "• "
                    +str(
                        warning
                    )[:250]
                )


        return "\n".join(
            lines
        )[:3500]


    async def ai_detail(
        self,
        update,
        q,
        import_id,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "ai.data_entry.view",
            )

            row = ai.get_import(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
                import_id=import_id,
            )


        status = str(
            row.get(
                "status"
            )
        ).upper()


        buttons = []


        if status == "ANALYZED":

            buttons.append([
                InlineKeyboardButton(
                    "✅ DUYỆT",
                    callback_data=
                        f"portal:ai:approve:{import_id}",
                ),
                InlineKeyboardButton(
                    "❌ TỪ CHỐI",
                    callback_data=
                        f"portal:ai:reject:{import_id}",
                ),
            ])


            kind = str(
                row.get(
                    "import_kind"
                )
                or (
                    row.get(
                        "normalized_data"
                    )
                    or {}
                ).get(
                    "kind"
                )
                or ""
            ).upper()


            if kind == "RECIPE":

                buttons.append([
                    InlineKeyboardButton(
                        "🧩 Kiểm tra dữ liệu công thức",
                        callback_data=
                            f"portal:recipe:prep:{import_id}",
                    ),
                ])


        buttons.extend([
            [
                InlineKeyboardButton(
                    "🌐 Sửa JSON trên Web",
                    url=WEB_URL,
                ),
            ],
            [
                InlineKeyboardButton(
                    "⬅️ Lịch sử AI",
                    callback_data=
                        "portal:ai:history",
                ),
            ],
        ])


        await q.edit_message_text(
            self._ai_summary(
                row
            ),
            reply_markup=
                InlineKeyboardMarkup(
                    buttons
                ),
        )


    async def ai_approve(
        self,
        update,
        q,
        import_id,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "ai.data_entry.approve",
            )

            result = ai.approve_import(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
                import_id=import_id,
            )


        report = (
            result.get(
                "report"
            )
            if isinstance(
                result,
                dict,
            )
            else {}
        )

        if not isinstance(
            report,
            dict,
        ):
            report = {}


        kind = str(
            result.get(
                "kind"
            )
            if isinstance(
                result,
                dict,
            )
            else ""
        ).upper()


        lines = [
            "✅ DUYỆT THÀNH CÔNG",
            f"Import #{import_id}",
            f"Loại: {kind or 'AI'}",
        ]


        if kind == "RECIPE":

            lines.extend([
                "",
                "🧪 Đã publish: "
                +str(
                    report.get(
                        "published_count",
                        0,
                    )
                ),
                "⚠️ Bỏ qua: "
                +str(
                    report.get(
                        "skipped_count",
                        0,
                    )
                ),
                "📦 Tồn kho không thay đổi.",
            ])


        elif kind == "PURCHASE":

            lines.extend([
                "",
                "🧾 AI chỉ tạo phiếu nhập NHÁP.",
                "📦 Chưa cộng tồn kho.",
            ])


        await q.edit_message_text(
            "\n".join(
                lines
            ),
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🕘 Lịch sử AI",
                        callback_data=
                            "portal:ai:history",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data=
                            "portal:home",
                    ),
                ],
            ]),
        )


    async def ai_reject(
        self,
        update,
        q,
        import_id,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "ai.data_entry.approve",
            )

            ai.reject_import(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
                import_id=import_id,
                reason=
                    "Từ chối từ Telegram THIP",
            )


        await q.edit_message_text(
            f"❌ Đã từ chối AI import #{import_id}.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🕘 Lịch sử AI",
                        callback_data=
                            "portal:ai:history",
                    ),
                ],
            ]),
        )


    async def recipes(
        self,
        update,
        q,
    ):

        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "recipe.manage",
            )

            result = wh.list_recipes(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
            )


        rows = list_value(
            result,
            "recipes",
            "rows",
            "data",
            "items",
        )


        if not rows and isinstance(
            result,
            list,
        ):
            rows = result


        lines = [
            "🧪 CÔNG THỨC THIP",
            "",
        ]


        if not rows:

            lines.append(
                "Chưa có dữ liệu công thức."
            )

        else:

            for row in rows[:25]:

                name = (
                    row.get(
                        "product_name"
                    )
                    or row.get(
                        "name"
                    )
                    or "Món"
                )

                version = (
                    row.get(
                        "version_no"
                    )
                    or row.get(
                        "recipe_version_no"
                    )
                )

                item_count = len(
                    row.get(
                        "items"
                    )
                    or []
                )

                line = (
                    "✅ "
                    +str(name)
                )

                if version:
                    line += (
                        f" · v{version}"
                    )

                if item_count:
                    line += (
                        f" · {item_count} NL"
                    )

                lines.append(
                    line
                )


        await q.edit_message_text(
            "\n".join(
                lines
            )[:3500],
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🤖 AI công thức",
                        callback_data=
                            "portal:ai:mode:RECIPE",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🌐 Quản lý Recipe",
                        url=WEB_URL,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data=
                            "portal:home",
                    ),
                ],
            ]),
        )


    async def recipe_prep(
        self,
        update,
        q,
        import_id,
    ):

        if (
            recipe_prep is None
            or not hasattr(
                recipe_prep,
                "plan",
            )
        ):

            await q.edit_message_text(
                "🧩 Recipe Prep chưa khả dụng trên Bot.\n"
                "Bản nháp vẫn an toàn. Mở Web để xử lý.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "🌐 Mở Web",
                            url=WEB_URL,
                        ),
                    ],
                ]),
            )

            return


        with self.engine.begin() as conn:

            uid = self._actor(
                update,
                conn,
                "ai.data_entry.view",
            )

            result = recipe_prep.plan(
                conn,
                auth=self._auth(uid),
                branch_id=self.branch_id,
                import_id=import_id,
            )


        lines = [
            f"🧩 RECIPE PREP #{import_id}",
            "",
            "Nguyên liệu thiếu: "
            +str(
                len(
                    result.get(
                        "missing_ingredients",
                        [],
                    )
                )
            ),
            "Size thiếu: "
            +str(
                len(
                    result.get(
                        "missing_variants",
                        [],
                    )
                )
            ),
            "Đơn vị chưa có: "
            +str(
                len(
                    result.get(
                        "unknown_units",
                        [],
                    )
                )
            ),
            "Tổng vấn đề: "
            +str(
                result.get(
                    "blocking_count",
                    0,
                )
            ),
        ]


        if result.get(
            "ready"
        ):

            lines.extend([
                "",
                "✅ DỮ LIỆU NỀN ĐÃ SẴN SÀNG",
                "Có thể quay lại và DUYỆT.",
            ])

        else:

            lines.extend([
                "",
                "⚠️ Cần bổ sung trên Web.",
                "Bot không tự đoán đơn vị, định lượng hoặc giá size.",
            ])


        await q.edit_message_text(
            "\n".join(
                lines
            ),
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "🌐 Chuẩn bị dữ liệu trên Web",
                        url=WEB_URL,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ Bản AI",
                        callback_data=
                            f"portal:ai:view:{import_id}",
                    ),
                ],
            ]),
        )


    async def reports(
        self,
        update,
        q,
    ):

        with self.engine.begin() as conn:

            self._actor(
                update,
                conn,
                "report.view",
            )


        await q.edit_message_text(
            "📈 BÁO CÁO THIP\n\n"
            "Các báo cáo Bot đang có sẵn:\n\n"
            "• /baocao — báo cáo ngày\n"
            "• /laica — lãi ca\n"
            "• /nhaphomnay — nhập hàng hôm nay\n"
            "• /nhapthang — nhập hàng tháng\n"
            "• /lichsunhap — lịch sử nhập\n"
            "• /giavon — giá vốn\n"
            "• /lichbao — lịch gửi báo cáo\n\n"
            "📊 Tổng quan tức thời dùng nút bên dưới.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        "📊 Tổng quan hôm nay",
                        callback_data=
                            "portal:dashboard",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "🌐 Báo cáo Web",
                        url=WEB_URL,
                    ),
                ],
                [
                    InlineKeyboardButton(
                        "⬅️ THIP",
                        callback_data=
                            "portal:home",
                    ),
                ],
            ]),
        )


    async def ai_file_handler(
        self,
        update,
        context,
    ):

        kind = context.user_data.get(
            "thip_ai_mode"
        )

        if not kind:
            return


        message = update.effective_message

        if not message:
            return


        try:

            if message.photo:

                obj = message.photo[-1]

                original_name = (
                    "telegram_"
                    +uuid.uuid4().hex
                    +".jpg"
                )


            elif message.document:

                obj = message.document

                original_name = (
                    message.document.file_name
                    or (
                        "telegram_"
                        +uuid.uuid4().hex
                    )
                )


            else:
                return


            suffix = (
                Path(
                    original_name
                ).suffix.lower()
            )


            allowed = {
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
                ".pdf",
                ".xlsx",
                ".xls",
            }


            if suffix not in allowed:

                await message.reply_text(
                    "❌ File chưa hỗ trợ.\n"
                    "Dùng JPG/PNG/WEBP/PDF/XLS/XLSX."
                )

                raise ApplicationHandlerStop


            safe_name = re.sub(
                r"[^A-Za-z0-9._-]+",
                "_",
                Path(
                    original_name
                ).name,
            )


            path = AI_DIR / (
                uuid.uuid4().hex
                +"_"
                +safe_name
            )


            tg_file = await obj.get_file()

            await tg_file.download_to_drive(
                custom_path=str(
                    path
                )
            )


            request_id = (
                "TG-AI-"
                +uuid.uuid4().hex
            )


            with self.engine.begin() as conn:

                uid = self._actor(
                    update,
                    conn,
                    "ai.data_entry.analyze",
                )

                created = ai.create_import(
                    conn,
                    auth=self._auth(uid),
                    branch_id=self.branch_id,
                    kind=kind,
                    file_name=
                        original_name,
                    file_path=
                        str(path),
                    request_id=
                        request_id,
                )


            import_id = int(
                created[
                    "id"
                ]
            )


            await message.reply_text(
                f"🤖 AI import #{import_id}\n"
                "Đã lưu file.\n"
                "AI đang phân tích..."
            )


            try:

                with self.engine.begin() as conn:

                    uid = self._actor(
                        update,
                        conn,
                        "ai.data_entry.analyze",
                    )

                    ai.analyze_import(
                        conn,
                        auth=self._auth(uid),
                        branch_id=self.branch_id,
                        import_id=import_id,
                    )


            except Exception as exc:

                context.user_data.pop(
                    "thip_ai_mode",
                    None,
                )

                await message.reply_text(
                    f"⚠️ Import #{import_id} đã được giữ lại.\n\n"
                    "AI phân tích chưa hoàn tất:\n"
                    +str(exc)[:1200],
                    reply_markup=InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton(
                                "🕘 Lịch sử AI",
                                callback_data=
                                    "portal:ai:history",
                            ),
                        ],
                    ]),
                )

                raise ApplicationHandlerStop


            context.user_data.pop(
                "thip_ai_mode",
                None,
            )


            await message.reply_text(
                f"✅ AI đã phân tích import #{import_id}.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "👁 Xem bản nháp",
                            callback_data=
                                f"portal:ai:view:{import_id}",
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "🏠 THIP",
                            callback_data=
                                "portal:home",
                        ),
                    ],
                ]),
            )


            raise ApplicationHandlerStop


        except ApplicationHandlerStop:
            raise

        except Exception as exc:

            context.user_data.pop(
                "thip_ai_mode",
                None,
            )

            await message.reply_text(
                "❌ Không xử lý được file AI.\n"
                +str(exc)[:1200]
            )

            raise ApplicationHandlerStop


    async def ai_text_handler(
        self,
        update,
        context,
    ):

        kind = context.user_data.get(
            "thip_ai_mode"
        )

        if not kind:
            return


        message = update.effective_message

        if (
            not message
            or not message.text
        ):
            return


        raw = message.text.strip()

        if not raw:
            return


        try:

            with self.engine.begin() as conn:

                uid = self._actor(
                    update,
                    conn,
                    "ai.data_entry.analyze",
                )

                created = ai.create_import(
                    conn,
                    auth=self._auth(uid),
                    branch_id=self.branch_id,
                    kind=kind,
                    text_input=raw,
                    request_id=
                        "TG-TEXT-"
                        +uuid.uuid4().hex,
                )


            import_id = int(
                created[
                    "id"
                ]
            )


            await message.reply_text(
                f"🤖 AI import #{import_id}\n"
                "Đang phân tích text..."
            )


            with self.engine.begin() as conn:

                uid = self._actor(
                    update,
                    conn,
                    "ai.data_entry.analyze",
                )

                ai.analyze_import(
                    conn,
                    auth=self._auth(uid),
                    branch_id=self.branch_id,
                    import_id=import_id,
                )


            context.user_data.pop(
                "thip_ai_mode",
                None,
            )


            await message.reply_text(
                f"✅ AI đã phân tích import #{import_id}.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "👁 Xem bản nháp",
                            callback_data=
                                f"portal:ai:view:{import_id}",
                        ),
                    ],
                ]),
            )


            raise ApplicationHandlerStop


        except ApplicationHandlerStop:
            raise

        except Exception as exc:

            context.user_data.pop(
                "thip_ai_mode",
                None,
            )

            await message.reply_text(
                "❌ AI text lỗi:\n"
                +str(exc)[:1200]
            )

            raise ApplicationHandlerStop



def install_telegram_portal_v1(
    app,
    *,
    engine,
    actor_resolver,
    branch_id,
    warehouse_id,
):

    portal = TelegramPortalV1(
        engine=engine,
        actor_resolver=
            actor_resolver,
        branch_id=
            branch_id,
        warehouse_id=
            warehouse_id,
    )


    app.bot_data[
        "thip_portal_v1"
    ] = portal


    # Group âm để Portal xử lý trước
    # generic photo/callback handler cũ.
    app.add_handler(
        CommandHandler(
            "thip",
            portal.command,
        ),
        group=-20,
    )


    app.add_handler(
        CommandHandler(
            "home",
            portal.command,
        ),
        group=-20,
    )


    app.add_handler(
        CallbackQueryHandler(
            portal.callback,
            pattern=r"^portal:",
        ),
        group=-20,
    )


    app.add_handler(
        MessageHandler(
            filters.PHOTO,
            portal.ai_file_handler,
        ),
        group=-20,
    )


    app.add_handler(
        MessageHandler(
            filters.Document.ALL,
            portal.ai_file_handler,
        ),
        group=-20,
    )


    app.add_handler(
        MessageHandler(
            filters.TEXT
            & ~filters.COMMAND,
            portal.ai_text_handler,
        ),
        group=-20,
    )


    return portal
