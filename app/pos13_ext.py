"""THIP_POS13_V1 - phần CÒN THIẾU của THIP POS cũ (dùng lại hàm cũ, không viết lại):

1. Gói tính năng theo quán: bảng pos_store_features, API /sysadmin/features, /mini13/features, middleware chặn 403.
2. Trang khách QR: GET /api/v1/guest/table/{qr}/state (món bàn đã gọi + trạng thái yêu cầu) - dùng lại guest_order._table.
3. Topping: sửa/tắt/xóa/chép nhóm sang món khác (API cũ chỉ có TẠO), gắn nguyên liệu cho topping.
4. Trừ kho khi bán: bọc pos_service._consume_order_item cũ:
   - gói tắt kho NL -> bỏ qua;
   - thiếu tồn -> tự bù phần thiếu (ADJUST 'POS13_AUTO_TOPUP', giá vốn theo bình quân) rồi trừ bằng hàm cũ -> không chặn bán;
   - trừ thêm nguyên liệu của topping (bảng pos13_option_ingredients).
Xem POS13.md cùng thư mục.
"""
import json
import re
import time
from collections import defaultdict
from decimal import Decimal
from typing import List, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

import app.pos_service as _ps
import app.pos_ops_v3 as _ops
import app.guest_order as _guest
from app.cost_posting import post_inventory_transaction_cost
from app.web_auth import require_permission
from app.web_pos_routes import _auth, _client_guard, engine
from app.pos_mini_ext import _run, _menu_manager, _product_in_branch

router = APIRouter()
P = "/api/v1/webpos/mini13"
A = "/api/v1/webpos/sysadmin"
D = _ps.D

# ======================================================================= 1) GÓI TÍNH NĂNG
FEATURES = {  # key: (tên, mô tả)
    "qr_order": ("Gọi món QR", "Khách quét QR trên bàn tự gọi món, nhân viên duyệt"),
    "topping": ("Topping / tùy chọn", "Size, topping, mức đường đá cho món"),
    "kitchen": ("Màn Bếp / Quầy pha", "Bếp xem món cần làm, bấm Đã làm / Đã ra món"),
    "stock": ("Kho theo món", "Đếm số lượng món còn (bia, nước ngọt...)"),
    "warehouse": ("Kho nguyên liệu", "Nguyên liệu, nhập hàng, công thức, tự trừ kho khi bán, kiểm kê"),
    "crm": ("Khách thân thiết", "Lưu khách, tích điểm, voucher, khuyến mãi, đặt bàn"),
    "wt32": ("In bill qua bo WT32", "Máy in LAN/Wi-Fi in thẳng không cần máy tính"),
    "report_tg": ("Báo cáo Telegram", "Gửi báo cáo cuối ngày qua Telegram"),
}
PLANS = {
    "BASIC": ("Cơ bản", ["kitchen"]),
    "STANDARD": ("Tiêu chuẩn", ["kitchen", "qr_order", "topping", "stock", "wt32", "report_tg"]),
    "FULL": ("Đầy đủ", list(FEATURES)),
}
_cache = {}  # store_id -> (ts, dict)
_bcache = {}  # branch_id -> store_id


def features_of_store(conn, store_id, fresh=False):
    """Quán chưa có dòng trong pos_store_features = BẬT HẾT (quán cũ không bị ảnh hưởng)."""
    hit = _cache.get(store_id)
    if hit and not fresh and time.time() - hit[0] < 20:
        return hit[1]
    row = conn.execute(text("SELECT plan, features FROM pos_store_features WHERE store_id=:s"), {"s": store_id}).mappings().first()
    if not row:
        out = {"plan": "FULL", "custom": False, "features": {k: True for k in FEATURES}}
    else:
        f = row["features"] or {}
        out = {"plan": row["plan"], "custom": row["plan"] == "CUSTOM", "features": {k: bool(f.get(k, False)) for k in FEATURES}}
    _cache[store_id] = (time.time(), out)
    return out


def store_of_branch(conn, branch_id):
    if branch_id not in _bcache:
        _bcache[branch_id] = conn.execute(text("SELECT store_id FROM branches WHERE id=:b"), {"b": branch_id}).scalar()
    return _bcache[branch_id]


def has_feature(conn, branch_id, key):
    sid = store_of_branch(conn, branch_id)
    return True if sid is None else features_of_store(conn, sid)["features"].get(key, True)


# --- middleware: đường dẫn -> tính năng; chi nhánh lấy từ ?branch_id hoặc tra theo id trên đường dẫn
GUARD = [
    (re.compile(r"^/api/v1/guest/table/([^/]+)/requests$"), "qr_order", "qr", {"POST"}),
    (re.compile(r"^/api/v1/webpos/guest-requests/(\d+)/"), "qr_order", "greq", None),
    (re.compile(r"^/api/v1/webpos/guest-(requests|qr-links|qr-image)"), "qr_order", None, None),
    (re.compile(r"^/api/v1/webpos/admin/products/(\d+)/(option-groups|variants)$"), "topping", "product", None),
    (re.compile(r"^/api/v1/webpos/admin/option-groups/(\d+)/"), "topping", "group", None),
    (re.compile(r"^/api/v1/webpos/mini13/(option-groups|options|variants|products)/"), "topping", None, None),
    (re.compile(r"^/api/v1/webpos/warehouse/"), "warehouse", None, None),
    (re.compile(r"^/api/v1/webpos/crm/"), "crm", None, None),
    (re.compile(r"^/api/v1/webpos/mini/stock"), "stock", None, None),
    (re.compile(r"^/api/v1/webpos/mini/report-"), "report_tg", None, None),
    (re.compile(r"^/api/v1/webpos/(kitchen|mini/kitchen-)"), "kitchen", None, None),
    (re.compile(r"^/api/v1/webpos/print-pairing/(codes|devices|print|jobs/[^/]+/status)"), "wt32", None, None),
]
LOOKUP = {
    "qr": "SELECT branch_id FROM restaurant_tables WHERE qr_token=:v",
    "greq": "SELECT branch_id FROM guest_order_requests WHERE id=CAST(:v AS bigint)",
    "product": "SELECT b.id FROM products p JOIN branches b ON b.store_id=p.store_id WHERE p.id=CAST(:v AS bigint) ORDER BY b.id LIMIT 1",
    "group": "SELECT b.id FROM product_option_groups g JOIN products p ON p.id=g.product_id JOIN branches b ON b.store_id=p.store_id "
             "WHERE g.id=CAST(:v AS bigint) ORDER BY b.id LIMIT 1",
}


def _denied(feat, how, val, qs):
    with engine.begin() as conn:
        bid = None
        if (qs.get("branch_id") or [""])[0].isdigit():
            bid = int(qs["branch_id"][0])
        elif how in LOOKUP:
            bid = conn.execute(text(LOOKUP[how]), {"v": val}).scalar()
        if not bid or has_feature(conn, bid, feat):
            return None
    return f"Gói hiện tại của quán chưa có tính năng «{FEATURES[feat][0]}». Liên hệ THIP để nâng gói."


class Pos13FeatureGuard:
    """ASGI middleware: chặn API của tính năng quán chưa mua (403). Lỗi tra cứu -> cho qua (route gốc tự kiểm quyền)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path, method = scope.get("path", ""), scope.get("method", "GET")
            for rx, feat, how, methods in GUARD:
                m = rx.match(path)
                if not m or (methods and method not in methods):
                    continue
                try:
                    qs = parse_qs((scope.get("query_string") or b"").decode())
                    msg = await run_in_threadpool(_denied, feat, how, m.group(1) if how else None, qs)
                except Exception:
                    msg = None
                if msg:
                    await JSONResponse({"detail": msg}, status_code=403)(scope, receive, send)
                    return
                break
        await self.app(scope, receive, send)


def _is_sysadmin(conn, request):
    from app.pos_admin import _sys
    return _sys(conn, request)


@router.get(A + "/features")
def sys_features(request: Request):
    """Danh mục tính năng + gói + trạng thái từng quán (1 lần gọi cho /pos/admin)."""
    def work(conn):
        _is_sysadmin(conn, request)
        ids = conn.execute(text("SELECT id FROM stores WHERE organization_id=1")).scalars().all()
        return {"features": [{"key": k, "name": v[0], "desc": v[1]} for k, v in FEATURES.items()],
                "plans": [{"key": k, "name": v[0], "features": v[1]} for k, v in PLANS.items()],
                "stores": {int(i): features_of_store(conn, int(i), fresh=True) for i in ids}}
    return _run(work)


class FeatureSave(BaseModel):
    plan: str
    features: Optional[dict] = None


@router.post(A + "/stores/{store_id}/features")
def sys_features_save(store_id: int, payload: FeatureSave, request: Request):
    _client_guard(request)

    def work(conn):
        from app.pos_admin import _log, _store
        user = _is_sysadmin(conn, request)
        _store(conn, store_id)
        plan = (payload.plan or "").upper()
        if plan in PLANS:
            f = {k: k in PLANS[plan][1] for k in FEATURES}
        elif plan == "CUSTOM":
            src = payload.features or {}
            f = {k: bool(src.get(k)) for k in FEATURES}
        else:
            raise ValueError("Gói không hợp lệ.")
        before = features_of_store(conn, store_id, fresh=True)
        conn.execute(text("""INSERT INTO pos_store_features(store_id,plan,features,updated_by) VALUES(:s,:p,CAST(:f AS jsonb),:u)
                             ON CONFLICT (store_id) DO UPDATE SET plan=EXCLUDED.plan, features=EXCLUDED.features,
                             updated_by=EXCLUDED.updated_by, updated_at=now()"""),
                     {"s": store_id, "p": plan, "f": json.dumps(f), "u": user["user_id"]})
        _log(conn, user["user_id"], "STORE_FEATURES", store_id, {"before": before, "plan": plan, "features": f})
        _cache.pop(store_id, None)
        return features_of_store(conn, store_id, fresh=True)
    return _run(work)


class OwnerCreate(BaseModel):
    owner_name: str
    owner_phone: Optional[str] = None
    pin: str


@router.post(A + "/stores/{store_id}/owner-create")
def sys_owner_create(store_id: int, payload: OwnerCreate, request: Request):
    """POS13d: quán cũ (VD THIP01 tạo trước /pos/admin) chưa có tài khoản chủ mã = mã quán -> tạo, quyền MANAGER mọi chi nhánh của quán.
    Dùng lại hàm tạo tài khoản của pos_admin (cùng cách tạo quán mới)."""
    _client_guard(request)

    def work(conn):
        from app.pos_admin import _log, _store, _clean, _phone, _phone_free, _new_user, _grant, ORG
        user = _is_sysadmin(conn, request)
        s = _store(conn, store_id)
        code = (s["code"] or "").upper()
        if not code:
            raise ValueError("Quán chưa có mã.")
        if conn.execute(text("SELECT EXISTS(SELECT 1 FROM employees WHERE organization_id=:o AND upper(employee_code)=:c)"),
                        {"o": ORG, "c": code}).scalar():
            raise ValueError(f"Mã {code} đã có tài khoản — dùng Đặt PIN.")
        name = _clean(payload.owner_name)
        if len(name) < 2:
            raise ValueError("Nhập tên chủ quán.")
        if not re.fullmatch(r"\d{6,12}", payload.pin or ""):
            raise ValueError("PIN 6–12 chữ số.")
        phone = _phone(payload.owner_phone)
        _phone_free(conn, phone)
        bids = conn.execute(text("SELECT id FROM branches WHERE store_id=:s ORDER BY id"), {"s": store_id}).scalars().all()
        if not bids:
            raise ValueError("Quán chưa có chi nhánh.")
        uid = _new_user(conn, code=code, name=name, phone=phone, pin=payload.pin)
        for b in bids:
            _grant(conn, uid, "MANAGER", b)
        _log(conn, user["user_id"], "OWNER_CREATE", store_id, {"user_id": uid, "code": code, "branches": list(bids)})
        return {"owner_code": code, "owner_name": name, "branches": len(bids)}
    return _run(work)


@router.get(P + "/features")
def mini_features(branch_id: int, request: Request):
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        return {**features_of_store(conn, store_of_branch(conn, branch_id)),
                "names": {k: v[0] for k, v in FEATURES.items()}}
    return _run(work)


@router.get(P + "/open-totals")
def mini13_open_totals(branch_id: int, request: Request):
    """POS13 sửa: ô bàn hiện tổng CẢ PHIÊN (open-sales cũ chỉ lấy đơn mới nhất). Cùng cách tính bill_total của sessions/{id}/detail."""
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        rows = conn.execute(text("""
            SELECT ds.id, COALESCE(SUM(o.grand_total),0) AS total
            FROM dining_sessions ds
            LEFT JOIN orders o ON o.dining_session_id=ds.id AND o.source='POS_V1' AND o.status NOT IN ('cancelled','void')
            WHERE ds.branch_id=:b AND ds.source='POS_V1' AND ds.status='open'
            GROUP BY ds.id"""), {"b": branch_id}).all()
        return {str(r[0]): float(r[1]) for r in rows}
    return _run(work)


# ======================================================================= 2) TRANG KHÁCH: MÓN BÀN ĐÃ GỌI
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")
ITEM_ST = {"draft": "WAIT", "confirmed": "COOKING", "preparing": "COOKING", "ready": "READY", "served": "SERVED"}


@router.get("/api/v1/guest/table/{qr_token}/state")
def guest_state(qr_token: str, t: str = ""):
    """Món của phiên đang mở trên bàn + trạng thái các yêu cầu khách đã gửi (token lưu trên máy khách)."""
    def work(conn):
        table = _guest._table(conn, qr_token=qr_token)
        sid = conn.execute(text("""SELECT id FROM dining_sessions WHERE table_id=:t AND status='open' AND source=:src
                                   ORDER BY opened_at DESC LIMIT 1"""), {"t": table["id"], "src": _ps.POS_SOURCE}).scalar()
        items, total = [], Decimal("0")
        if sid:
            for r in conn.execute(text("""
                SELECT oi.product_name_snapshot AS name, oi.variant_name_snapshot AS variant, oi.quantity, oi.line_total,
                       oi.status, oi.note, oi.created_at
                FROM order_items oi JOIN orders o ON o.id=oi.order_id
                WHERE o.dining_session_id=:s AND o.status NOT IN ('draft','cancelled','void')
                  AND oi.status NOT IN ('draft','cancelled','void')
                ORDER BY oi.id"""), {"s": sid}).mappings():
                total += D(r["line_total"])
                items.append({"name": r["name"], "variant": r["variant"], "qty": float(r["quantity"]),
                              "amount": float(r["line_total"]), "st": ITEM_ST.get(r["status"], "COOKING"), "note": r["note"]})
        toks = [x for x in (t or "").split(",") if TOKEN_RE.match(x)][:20]
        reqs = []
        if toks:
            for r in conn.execute(text("""
                SELECT r.id, r.public_token, r.status, r.reject_reason, r.total_amount, r.created_at, r.approved_session_id,
                       ds.status AS session_status
                FROM guest_order_requests r LEFT JOIN dining_sessions ds ON ds.id=r.approved_session_id
                WHERE r.table_id=:t AND r.public_token = ANY(:k) ORDER BY r.id"""), {"t": table["id"], "k": toks}).mappings():
                its = [] if r["status"] != "PENDING" else [
                    {"name": x["product_name_snapshot"], "variant": x["variant_name_snapshot"], "qty": float(x["quantity"]),
                     "amount": float(x["line_total_snapshot"])}
                    for x in conn.execute(text("""SELECT product_name_snapshot, variant_name_snapshot, quantity, line_total_snapshot
                                                  FROM guest_order_request_items WHERE guest_order_request_id=:r ORDER BY id"""),
                                          {"r": r["id"]}).mappings()]
                reqs.append({"t": r["public_token"], "status": r["status"], "reason": r["reject_reason"],
                             "total": float(r["total_amount"] or 0), "at": r["created_at"].isoformat(),
                             "sid": r["approved_session_id"], "closed": r["session_status"] not in (None, "open"), "items": its})
        return {"session_id": sid, "items": items, "total": float(total), "requests": reqs,
                "qr_order": has_feature(conn, table["branch_id"], "qr_order")}
    return _run(work)


# ======================================================================= 3) TOPPING: sửa / tắt / xóa / chép (API cũ chỉ có tạo)
def _group_ctx(conn, request, group_id, branch_id):
    user = _menu_manager(conn, request, branch_id)
    g = conn.execute(text("SELECT id, product_id, name, min_select, max_select FROM product_option_groups WHERE id=:g"),
                     {"g": group_id}).mappings().first()
    if not g:
        raise ValueError("Không tìm thấy nhóm tùy chọn.")
    _product_in_branch(conn, g["product_id"], branch_id)
    return user, dict(g)


@router.get(P + "/products/{product_id}/options")
def mini13_product_options(product_id: int, branch_id: int, request: Request):
    """Cho màn sửa món: size + nhóm topping (gồm cả tùy chọn đang tắt) + nguyên liệu gắn với topping."""
    def work(conn):
        _menu_manager(conn, request, branch_id)
        _product_in_branch(conn, product_id, branch_id)
        variants = [dict(x) for x in conn.execute(text(
            "SELECT id, name, price_delta, is_active FROM product_variants WHERE product_id=:p ORDER BY id"), {"p": product_id}).mappings()]
        groups = []
        for g in conn.execute(text("SELECT id, name, min_select, max_select FROM product_option_groups WHERE product_id=:p ORDER BY id"),
                              {"p": product_id}).mappings():
            opts = [dict(x) for x in conn.execute(text("""
                SELECT o.id, o.name, o.price_delta, o.is_active, i.ingredient_id, i.quantity AS ing_qty
                FROM product_options o LEFT JOIN pos13_option_ingredients i ON i.option_id=o.id
                WHERE o.option_group_id=:g ORDER BY o.id"""), {"g": g["id"]}).mappings()]
            if g["max_select"] == 0 and not any(o["is_active"] for o in opts):
                continue  # nhóm đã xóa (giữ lịch sử)
            groups.append({**dict(g), "options": opts})
        return {"variants": variants, "option_groups": groups}
    return _run(work)


class GroupEdit(BaseModel):
    branch_id: int
    name: Optional[str] = None
    min_select: Optional[int] = None
    max_select: Optional[int] = None


@router.post(P + "/option-groups/{group_id}/edit")
def mini13_group_edit(group_id: int, payload: GroupEdit, request: Request):
    _client_guard(request)

    def work(conn):
        _group_ctx(conn, request, group_id, payload.branch_id)
        f = payload.model_dump(exclude_unset=True)
        name = (f.get("name") or "").strip() if "name" in f else None
        if name is not None and not 1 <= len(name) <= 60:
            raise ValueError("Tên nhóm 1–60 ký tự.")
        mn, mx = f.get("min_select"), f.get("max_select")
        cur = conn.execute(text("SELECT min_select, max_select FROM product_option_groups WHERE id=:g"), {"g": group_id}).mappings().one()
        mn = cur["min_select"] if mn is None else mn
        mx = cur["max_select"] if mx is None else mx
        if not (0 <= mn <= mx <= 20 and mx >= 1):
            raise ValueError("Số chọn không hợp lệ (tối thiểu ≤ tối đa, tối đa 1–20).")
        conn.execute(text("UPDATE product_option_groups SET name=COALESCE(:n,name), min_select=:mn, max_select=:mx WHERE id=:g"),
                     {"n": name, "mn": mn, "mx": mx, "g": group_id})
        return {"id": group_id}
    return _run(work)


class OptionEdit(BaseModel):
    branch_id: int
    name: Optional[str] = None
    price_delta: Optional[Decimal] = None
    is_active: Optional[bool] = None
    ingredient_id: Optional[int] = None  # 0 = bỏ gắn
    ing_qty: Optional[Decimal] = None


def _option_ctx(conn, request, option_id, branch_id):
    gid = conn.execute(text("SELECT option_group_id FROM product_options WHERE id=:o"), {"o": option_id}).scalar()
    if not gid:
        raise ValueError("Không tìm thấy tùy chọn.")
    return _group_ctx(conn, request, gid, branch_id)


def _set_option_ingredient(conn, option_id, store_id, ingredient_id, qty, user_id):
    if not ingredient_id:
        conn.execute(text("DELETE FROM pos13_option_ingredients WHERE option_id=:o"), {"o": option_id})
        return
    ok = conn.execute(text("SELECT EXISTS(SELECT 1 FROM ingredients WHERE id=:i AND store_id=:s)"), {"i": ingredient_id, "s": store_id}).scalar()
    if not ok:
        raise ValueError("Nguyên liệu không thuộc quán.")
    if qty is None or not Decimal("0") < D(qty) <= Decimal("100000"):
        raise ValueError("Định lượng nguyên liệu phải > 0.")
    conn.execute(text("""INSERT INTO pos13_option_ingredients(option_id,ingredient_id,quantity,updated_by) VALUES(:o,:i,:q,:u)
                         ON CONFLICT (option_id) DO UPDATE SET ingredient_id=EXCLUDED.ingredient_id, quantity=EXCLUDED.quantity,
                         updated_by=EXCLUDED.updated_by, updated_at=now()"""),
                 {"o": option_id, "i": ingredient_id, "q": qty, "u": user_id})


@router.post(P + "/options/{option_id}/edit")
def mini13_option_edit(option_id: int, payload: OptionEdit, request: Request):
    _client_guard(request)

    def work(conn):
        user, g = _option_ctx(conn, request, option_id, payload.branch_id)
        f = payload.model_dump(exclude_unset=True)
        if "name" in f:
            n = (f["name"] or "").strip()
            if not 1 <= len(n) <= 60:
                raise ValueError("Tên topping 1–60 ký tự.")
            conn.execute(text("UPDATE product_options SET name=:n WHERE id=:o"), {"n": n, "o": option_id})
        if f.get("price_delta") is not None:
            if not Decimal("-10000000") <= f["price_delta"] <= Decimal("10000000"):
                raise ValueError("Giá không hợp lệ.")
            conn.execute(text("UPDATE product_options SET price_delta=:p WHERE id=:o"), {"p": f["price_delta"], "o": option_id})
        if f.get("is_active") is not None:
            conn.execute(text("UPDATE product_options SET is_active=:a WHERE id=:o"), {"a": f["is_active"], "o": option_id})
        if "ingredient_id" in f:
            sid = store_of_branch(conn, payload.branch_id)
            _set_option_ingredient(conn, option_id, sid, f["ingredient_id"], f.get("ing_qty"), user["user_id"])
        return {"id": option_id}
    return _run(work)


class VariantEdit(BaseModel):
    branch_id: int
    name: Optional[str] = None
    price_delta: Optional[Decimal] = None
    is_active: Optional[bool] = None


@router.post(P + "/variants/{variant_id}/edit")
def mini13_variant_edit(variant_id: int, payload: VariantEdit, request: Request):
    _client_guard(request)

    def work(conn):
        _menu_manager(conn, request, payload.branch_id)
        pid = conn.execute(text("SELECT product_id FROM product_variants WHERE id=:v"), {"v": variant_id}).scalar()
        if not pid:
            raise ValueError("Không tìm thấy size.")
        _product_in_branch(conn, pid, payload.branch_id)
        f = payload.model_dump(exclude_unset=True)
        if "name" in f:
            n = (f["name"] or "").strip()
            if not 1 <= len(n) <= 60:
                raise ValueError("Tên size 1–60 ký tự.")
            conn.execute(text("UPDATE product_variants SET name=:n WHERE id=:v"), {"n": n, "v": variant_id})
        if f.get("price_delta") is not None:
            conn.execute(text("UPDATE product_variants SET price_delta=:p WHERE id=:v"), {"p": f["price_delta"], "v": variant_id})
        if f.get("is_active") is not None:
            conn.execute(text("UPDATE product_variants SET is_active=:a WHERE id=:v"), {"a": f["is_active"], "v": variant_id})
        return {"id": variant_id}
    return _run(work)


class BranchOnly(BaseModel):
    branch_id: int


@router.post(P + "/option-groups/{group_id}/delete")
def mini13_group_delete(group_id: int, payload: BranchOnly, request: Request):
    """Chưa bán lần nào -> xóa hẳn; đã bán -> tắt hết tùy chọn + max_select=0 (giữ lịch sử bill)."""
    _client_guard(request)

    def work(conn):
        _group_ctx(conn, request, group_id, payload.branch_id)
        used = conn.execute(text("""SELECT EXISTS(SELECT 1 FROM order_item_options x JOIN product_options o ON o.id=x.option_id WHERE o.option_group_id=:g)
                                    OR EXISTS(SELECT 1 FROM guest_order_request_item_options x JOIN product_options o ON o.id=x.option_id
                                              WHERE o.option_group_id=:g)"""), {"g": group_id}).scalar()
        if used:
            conn.execute(text("UPDATE product_options SET is_active=false WHERE option_group_id=:g"), {"g": group_id})
            conn.execute(text("UPDATE product_option_groups SET min_select=0, max_select=0 WHERE id=:g"), {"g": group_id})
            return {"id": group_id, "mode": "HIDDEN"}
        conn.execute(text("DELETE FROM pos13_option_ingredients WHERE option_id IN (SELECT id FROM product_options WHERE option_group_id=:g)"),
                     {"g": group_id})
        conn.execute(text("DELETE FROM product_options WHERE option_group_id=:g"), {"g": group_id})
        conn.execute(text("DELETE FROM product_option_groups WHERE id=:g"), {"g": group_id})
        return {"id": group_id, "mode": "DELETED"}
    return _run(work)


class GroupCopy(BaseModel):
    branch_id: int
    product_ids: List[int]


@router.post(P + "/option-groups/{group_id}/copy")
def mini13_group_copy(group_id: int, payload: GroupCopy, request: Request):
    """Chép nhóm topping (kèm giá + nguyên liệu) sang món khác bằng hàm tạo CŨ (pos_ops_v3.create_option_group/create_option)."""
    _client_guard(request)

    def work(conn):
        user, g = _group_ctx(conn, request, group_id, payload.branch_id)
        targets = [int(x) for x in dict.fromkeys(payload.product_ids or []) if int(x) != g["product_id"]]
        if not targets or len(targets) > 200:
            raise ValueError("Chọn món cần chép nhóm topping.")
        opts = conn.execute(text("""SELECT o.id, o.name, o.price_delta, i.ingredient_id, i.quantity FROM product_options o
                                    LEFT JOIN pos13_option_ingredients i ON i.option_id=o.id
                                    WHERE o.option_group_id=:g AND o.is_active ORDER BY o.id"""), {"g": group_id}).mappings().all()
        sid = store_of_branch(conn, payload.branch_id)
        done = 0
        for pid in targets:
            _product_in_branch(conn, pid, payload.branch_id)
            if conn.execute(text("""SELECT EXISTS(SELECT 1 FROM product_option_groups WHERE product_id=:p AND lower(name)=lower(:n)
                                    AND max_select>0)"""), {"p": pid, "n": g["name"]}).scalar():
                continue  # món đã có nhóm cùng tên -> bỏ qua
            ng = _ops.create_option_group(conn, actor_user_id=user["user_id"], branch_id=payload.branch_id, product_id=pid,
                                          name=g["name"], min_select=g["min_select"], max_select=g["max_select"])
            for o in opts:
                no = _ops.create_option(conn, actor_user_id=user["user_id"], branch_id=payload.branch_id,
                                        group_id=int(ng["id"]), name=o["name"], price_delta=o["price_delta"])
                if o["ingredient_id"]:
                    _set_option_ingredient(conn, int(no["id"]), sid, o["ingredient_id"], o["quantity"], user["user_id"])
            done += 1
        return {"copied": done, "skipped": len(targets) - done}
    return _run(work)


@router.get(P + "/ingredients")
def mini13_ingredients(branch_id: int, request: Request):
    """Danh sách nguyên liệu gọn cho ô chọn (gắn topping, công thức) - đọc bảng cũ."""
    def work(conn):
        _menu_manager(conn, request, branch_id)
        return [dict(x) for x in conn.execute(text("""
            SELECT i.id, i.name, i.base_unit_id AS unit_id, u.code AS unit, u.name AS unit_name FROM ingredients i JOIN units u ON u.id=i.base_unit_id
            WHERE i.store_id=:s AND i.is_active ORDER BY i.name"""), {"s": store_of_branch(conn, branch_id)}).mappings()]
    return _run(work)


# ======================================================================= 4) TRỪ KHO: bọc hàm cũ
_orig_consume = _ps._consume_order_item


def _wh_branch(conn, warehouse_id):
    return conn.execute(text("SELECT branch_id FROM warehouses WHERE id=:w"), {"w": warehouse_id}).scalar()


def _bump(conn, *, actor, warehouse_id, ingredient_id, delta, tx_type, ref_type, ref_id, note):
    """Ghi 1 giao dịch kho (tồn + sổ giá vốn bằng hàm CŨ post_inventory_transaction_cost) trong SAVEPOINT.
    Lỗi giá vốn (chưa có giá / sổ lệch) -> hủy cả giao dịch, trả False."""
    sp = conn.begin_nested()
    try:
        unit = conn.execute(text("SELECT base_unit_id FROM ingredients WHERE id=:i"), {"i": ingredient_id}).scalar()
        conn.execute(text("""INSERT INTO inventory_balances(warehouse_id,ingredient_id,quantity,updated_at) VALUES(:w,:i,0,now())
                             ON CONFLICT (warehouse_id,ingredient_id) DO NOTHING"""), {"w": warehouse_id, "i": ingredient_id})
        conn.execute(text("UPDATE inventory_balances SET quantity=quantity+:d, updated_at=now() WHERE warehouse_id=:w AND ingredient_id=:i"),
                     {"d": delta, "w": warehouse_id, "i": ingredient_id})
        tx = conn.execute(text("""INSERT INTO inventory_transactions(warehouse_id,ingredient_id,transaction_type,quantity,unit_id,base_quantity,
                                  reference_type,reference_id,note,created_by) VALUES(:w,:i,:t,:q,:u,:q,:rt,:ri,:n,:by) RETURNING id"""),
                          {"w": warehouse_id, "i": ingredient_id, "t": tx_type, "q": delta, "u": unit, "rt": ref_type,
                           "ri": str(ref_id), "n": note, "by": actor["id"]}).scalar()
        post_inventory_transaction_cost(conn, transaction_id=int(tx))
        sp.commit()
        return int(tx)
    except Exception:
        sp.rollback()
        return False


def _balance(conn, warehouse_id, ingredient_id):
    return D(conn.execute(text("SELECT quantity FROM inventory_balances WHERE warehouse_id=:w AND ingredient_id=:i FOR UPDATE"),
                          {"w": warehouse_id, "i": ingredient_id}).scalar())


def _recipe_need(conn, item):
    """Nhu cầu nguyên liệu (đơn vị gốc) của món theo công thức CŨ - cùng công thức như _consume_order_item."""
    try:
        _, version = _ps._active_recipe(conn, product_id=int(item["product_id"]), variant_id=item["variant_id"], at_time=item["created_at"])
    except ValueError:
        return {}
    need = defaultdict(lambda: Decimal("0"))
    for r in conn.execute(text("SELECT ingredient_id, quantity, unit_id, waste_percent FROM recipe_items WHERE recipe_version_id=:v"),
                          {"v": version["id"]}).mappings():
        factor, _ = _ps._base_factor(conn, ingredient_id=int(r["ingredient_id"]), unit_id=int(r["unit_id"]))
        need[int(r["ingredient_id"])] += D(r["quantity"]) * factor * (1 + D(r["waste_percent"]) / 100) * D(item["quantity"])
    return need


def _topup(conn, *, actor, warehouse_id, item, need):
    """Bán vượt tồn: bù phần thiếu bằng ADJUST 'POS13_AUTO_TOPUP' (giá theo bình quân) để hàm cũ trừ về 0. Thiếu giá vốn -> False."""
    for ing, q in need.items():
        short = q - _balance(conn, warehouse_id, ing)
        if short > 0 and not _bump(conn, actor=actor, warehouse_id=warehouse_id, ingredient_id=ing, delta=short, tx_type="ADJUST",
                                   ref_type="POS13_AUTO_TOPUP", ref_id=item["id"], note=f"Bán vượt tồn - tự bù (món #{item['id']})"):
            return False
    return True


def _consume_options(conn, *, actor, warehouse_id, item):
    rows = conn.execute(text("""
        SELECT i.ingredient_id, SUM(x.quantity*i.quantity) AS q
        FROM order_item_options x JOIN pos13_option_ingredients i ON i.option_id=x.option_id
        WHERE x.order_item_id=:it AND NOT EXISTS(SELECT 1 FROM pos13_option_consumptions c WHERE c.order_item_id=:it AND c.ingredient_id=i.ingredient_id)
        GROUP BY 1"""), {"it": item["id"]}).mappings().all()
    out = []
    for r in rows:
        need = D(r["q"]) * D(item["quantity"])
        if need <= 0:
            continue
        _topup(conn, actor=actor, warehouse_id=warehouse_id, item=item, need={int(r["ingredient_id"]): need})
        tx = _bump(conn, actor=actor, warehouse_id=warehouse_id, ingredient_id=int(r["ingredient_id"]), delta=-need, tx_type="OUT",
                   ref_type="POS_ORDER_ITEM_OPTION", ref_id=item["id"], note=f"Topping món #{item['id']}")
        if tx:
            conn.execute(text("""INSERT INTO pos13_option_consumptions(order_item_id,ingredient_id,base_quantity,inventory_transaction_id)
                                 VALUES(:it,:i,:q,:tx)"""), {"it": item["id"], "i": int(r["ingredient_id"]), "q": need, "tx": tx})
            out.append({"ingredient_id": int(r["ingredient_id"]), "quantity": float(need)})
    return out


def _pos13_consume(conn, *, actor, warehouse_id, item):
    bid = _wh_branch(conn, warehouse_id)
    if bid and not has_feature(conn, bid, "warehouse"):
        return {"status": "SKIPPED_FEATURE_OFF", "order_item_id": int(item["id"]), "recipe_id": None,
                "recipe_version_id": None, "ingredients": []}
    sp = conn.begin_nested()
    try:
        res = _orig_consume(conn, actor=actor, warehouse_id=warehouse_id, item=item)
        sp.commit()
    except ValueError as exc:
        sp.rollback()
        if not str(exc).startswith("Không đủ tồn"):
            raise
        if _topup(conn, actor=actor, warehouse_id=warehouse_id, item=item, need=_recipe_need(conn, item)):
            res = _orig_consume(conn, actor=actor, warehouse_id=warehouse_id, item=item)
        else:  # chưa có giá vốn để bù -> vẫn cho bán, không trừ kho món này
            res = {"status": "SKIPPED_SHORT_NO_COST", "order_item_id": int(item["id"]), "recipe_id": None,
                   "recipe_version_id": None, "ingredients": []}
    opt = _consume_options(conn, actor=actor, warehouse_id=warehouse_id, item=item)
    if opt and isinstance(res, dict):
        res = {**res, "option_ingredients": opt}
    return res


_ps._consume_order_item = _pos13_consume  # confirm_order gọi tên này lúc chạy
