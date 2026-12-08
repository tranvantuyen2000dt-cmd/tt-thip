"""THIP_POS_MINI_EXT_V1 - API bổ sung cho Mini App /pos/mini (dùng chung POS).

- Bàn nhiều lượt gọi: xem cả phiên, tạo đơn nháp mới sau khi đã gửi bếp, bỏ đơn nháp rỗng.
- Chuyển bàn / gộp bàn.
- Đổi tên món.
- Nhân viên của chi nhánh (thu ngân / phục vụ): tạo, đặt lại PIN, khóa / mở.
Mọi thao tác ghi đều kiểm quyền theo chi nhánh và ghi audit_logs.
"""
import io
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import text

from app.web_auth import require_permission, revoke_all_sessions, set_web_pin
from app.web_pos_routes import (
    _auth,
    _client_guard,
    _permission_error,
    _value_error,
    engine,
)

router = APIRouter()
P = "/api/v1/webpos/mini"
POS_SOURCE = "POS_V1"
STAFF_ROLES = {"CASHIER": "Thu ngân", "STAFF": "Phục vụ", "KITCHEN": "Bếp"}  # THIP_MINI_KITCHEN_V1: thêm Bếp
ROLE_SUFFIX = {"CASHIER": "TN", "STAFF": "PV", "KITCHEN": "B"}  # THIP_POS_MODEL_V1


def next_staff_code(conn, org_id, prefix):
    """THIP_POS_MODEL_V1: mã đăng nhập kế tiếp prefix01, prefix02... (bỏ qua số đã dùng, không phân biệt hoa thường)."""
    used = set(conn.execute(
        text("SELECT upper(employee_code) FROM employees WHERE organization_id=:o AND upper(employee_code) LIKE :p"),
        {"o": org_id, "p": prefix.upper() + "%"},
    ).scalars().all())
    n = 1
    while f"{prefix}{n:02d}".upper() in used:
        n += 1
    return f"{prefix}{n:02d}"


# ---------------------------------------------------------------- helpers
def _audit(conn, *, user_id, branch_id, action, entity_type, entity_id, before=None, after=None):
    org = conn.execute(
        text("SELECT s.organization_id FROM branches b JOIN stores s ON s.id=b.store_id WHERE b.id=:b"),
        {"b": branch_id},
    ).scalar()
    conn.execute(
        text("""
            INSERT INTO audit_logs(organization_id,branch_id,user_id,action,entity_type,entity_id,before_data,after_data)
            VALUES(:o,:b,:u,:a,:t,:i,CAST(:bf AS jsonb),CAST(:af AS jsonb))
        """),
        {"o": org, "b": branch_id, "u": user_id, "a": action, "t": entity_type, "i": entity_id,
         "bf": json.dumps(before, default=str) if before is not None else None,
         "af": json.dumps(after, default=str) if after is not None else None},
    )


def _session(conn, session_id, *, lock=False):
    row = conn.execute(
        text("""
            SELECT ds.id, ds.branch_id, ds.table_id, ds.status, ds.source, ds.session_code, t.name AS table_name
            FROM dining_sessions ds LEFT JOIN restaurant_tables t ON t.id=ds.table_id
            WHERE ds.id=:id
        """ + (" FOR UPDATE OF ds" if lock else "")),
        {"id": session_id},
    ).mappings().first()
    if not row:
        raise ValueError("Không tìm thấy bàn đang mở.")
    if row["source"] != POS_SOURCE:
        raise ValueError("Phiên này không thuộc POS.")
    return dict(row)


def _open_session(conn, session_id, *, lock=False):
    s = _session(conn, session_id, lock=lock)
    if s["status"] != "open":
        raise ValueError("Bàn đã đóng (đã thu tiền hoặc đã hủy).")
    return s


def _is_branch_manager(conn, user_id, branch_id):
    return conn.execute(
        text("""
            SELECT EXISTS(SELECT 1 FROM user_roles ur JOIN roles r ON r.id=ur.role_id
            WHERE ur.user_id=:u AND r.code IN ('OWNER','MANAGER') AND (ur.branch_id IS NULL OR ur.branch_id=:b))
        """),
        {"u": user_id, "b": branch_id},
    ).scalar()


def _require_manager(conn, user_id, branch_id):
    require_permission(conn, user_id=user_id, permission_code="pos.menu.manage", branch_id=branch_id)
    if not _is_branch_manager(conn, user_id, branch_id):
        raise PermissionError("Chỉ quản lý chi nhánh mới quản lý nhân viên.")


def _run(fn):
    try:
        with engine.begin() as conn:
            return {"status": "ok", "data": fn(conn)}
    except PermissionError as exc:
        _permission_error(exc)
    except ValueError as exc:
        _value_error(exc)


# ------------------------------------------------- 1) bàn nhiều lượt gọi
@router.get(P + "/sessions/{session_id}/detail")
def mini_session_detail(session_id: int, request: Request):
    def work(conn):
        user = _auth(conn, request)
        s = _session(conn, session_id)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=s["branch_id"])
        orders = [dict(x) for x in conn.execute(
            text("""
                SELECT id, order_no, status, subtotal, discount_total, grand_total, created_at
                FROM orders WHERE dining_session_id=:s AND source=:src AND status NOT IN ('cancelled','void')
                ORDER BY id
            """),
            {"s": session_id, "src": POS_SOURCE},
        ).mappings().all()]
        ids = [o["id"] for o in orders] or [0]
        items = [dict(x) for x in conn.execute(
            text("""
                SELECT oi.id, oi.order_id, oi.product_id, oi.variant_id, oi.product_name_snapshot,
                       oi.variant_name_snapshot, oi.unit_price, oi.quantity, oi.line_total, oi.status, oi.note,
                       p.production_station
                FROM order_items oi LEFT JOIN products p ON p.id=oi.product_id
                WHERE oi.order_id = ANY(:ids) AND oi.status NOT IN ('cancelled','void')
                ORDER BY oi.id
            """),
            {"ids": ids},
        ).mappings().all()]
        paid = conn.execute(
            text("SELECT COALESCE(SUM(amount),0) FROM payments WHERE dining_session_id=:s AND status='completed'"),
            {"s": session_id},
        ).scalar()
        for o in orders:
            o["items"] = [i for i in items if i["order_id"] == o["id"]]
        total = sum(float(o["grand_total"] or 0) for o in orders)
        return {"session": s, "orders": orders, "bill_total": total, "paid_total": float(paid),
                "outstanding": max(total - float(paid), 0)}
    return _run(work)


@router.post(P + "/sessions/{session_id}/orders")
def mini_new_order(session_id: int, request: Request):
    """Tạo lượt gọi mới (đơn nháp) khi các đơn trước đã gửi bếp. Có đơn nháp rồi thì trả lại đơn đó."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _open_session(conn, session_id, lock=True)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=s["branch_id"])
        draft = conn.execute(
            text("SELECT id, order_no FROM orders WHERE dining_session_id=:s AND source=:src AND status='draft' ORDER BY id DESC LIMIT 1"),
            {"s": session_id, "src": POS_SOURCE},
        ).mappings().first()
        if draft:
            return {"order_id": draft["id"], "order_no": draft["order_no"], "created": False}
        no = "MINI-" + datetime.now(timezone.utc).strftime("%y%m%d%H%M%S") + "-" + secrets.token_hex(2).upper()
        row = conn.execute(
            text("""
                INSERT INTO orders(branch_id,dining_session_id,order_no,status,source,created_by,subtotal,discount_total,grand_total,note)
                VALUES(:b,:s,:no,'draft',:src,:u,0,0,0,'Gọi thêm (mini app)') RETURNING id, order_no
            """),
            {"b": s["branch_id"], "s": session_id, "no": no, "src": POS_SOURCE, "u": user["user_id"]},
        ).mappings().one()
        _audit(conn, user_id=user["user_id"], branch_id=s["branch_id"], action="POS_MINI_ORDER_ADDON",
               entity_type="order", entity_id=row["id"], after={"session_id": session_id, "order_no": no})
        return {"order_id": row["id"], "order_no": row["order_no"], "created": True}
    return _run(work)


@router.post(P + "/sessions/{session_id}/drop-empty")
def mini_drop_empty(session_id: int, request: Request):
    """Bỏ các đơn nháp không còn món (để tính tiền / gộp bàn không vướng)."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _open_session(conn, session_id, lock=True)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=s["branch_id"])
        rows = conn.execute(
            text("""
                UPDATE orders o SET status='cancelled'
                WHERE o.dining_session_id=:s AND o.source=:src AND o.status='draft'
                  AND NOT EXISTS (SELECT 1 FROM order_items i WHERE i.order_id=o.id AND i.status NOT IN ('cancelled','void'))
                RETURNING o.id
            """),
            {"s": session_id, "src": POS_SOURCE},
        ).scalars().all()
        left = conn.execute(
            text("SELECT COUNT(*) FROM orders WHERE dining_session_id=:s AND status NOT IN ('cancelled','void')"),
            {"s": session_id},
        ).scalar()
        if rows:
            _audit(conn, user_id=user["user_id"], branch_id=s["branch_id"], action="POS_MINI_DROP_EMPTY",
                   entity_type="dining_session", entity_id=session_id, after={"orders": rows})
        if left == 0:
            paid = conn.execute(
                text("SELECT COUNT(*) FROM payments WHERE dining_session_id=:s AND status='completed'"), {"s": session_id}
            ).scalar()
            if paid == 0:
                conn.execute(
                    text("UPDATE dining_sessions SET status='closed', closed_at=now(), closed_by=:u WHERE id=:s"),
                    {"u": user["user_id"], "s": session_id},
                )
                if s["table_id"]:
                    conn.execute(text("UPDATE restaurant_tables SET status='available' WHERE id=:t AND status='occupied'"),
                                 {"t": s["table_id"]})
                return {"dropped": rows, "session_closed": True}
        return {"dropped": rows, "session_closed": False}
    return _run(work)


class NoteRequest(BaseModel):
    note: Optional[str] = None


@router.post(P + "/items/{item_id}/note")
def mini_item_note(item_id: int, payload: NoteRequest, request: Request):
    """Ghi chú món (ít cay, không hành...) cho món còn nháp."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        it = conn.execute(
            text("""
                SELECT oi.id, oi.status, oi.note, o.status AS order_status, o.branch_id
                FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE oi.id=:i FOR UPDATE OF oi
            """),
            {"i": item_id},
        ).mappings().first()
        if not it:
            raise ValueError("Không tìm thấy món.")
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=it["branch_id"])
        if it["order_status"] != "draft" or it["status"] != "draft":
            raise ValueError("Món đã gửi bếp, không sửa ghi chú được.")
        note = re.sub(r"\s+", " ", payload.note or "").strip()[:200] or None
        conn.execute(text("UPDATE order_items SET note=:n WHERE id=:i"), {"n": note, "i": item_id})
        return {"id": item_id, "note": note}
    return _run(work)


# ------------------------------------------------- 7) doanh thu theo khoảng ngày
@router.get(P + "/dashboard")
def mini_dashboard(branch_id: int, date_from: str, date_to: str, request: Request):
    from datetime import date, time as dtime, timedelta
    from zoneinfo import ZoneInfo
    import app.pos_ops_v3 as ops

    def work(conn):
        user = _auth(conn, request)
        tz = ZoneInfo(conn.execute(text("SELECT COALESCE(timezone,'Asia/Ho_Chi_Minh') FROM branches WHERE id=:b"),
                                   {"b": branch_id}).scalar() or "Asia/Ho_Chi_Minh")
        try:
            d1, d2 = date.fromisoformat(date_from), date.fromisoformat(date_to)
        except ValueError:
            raise ValueError("Ngày không hợp lệ (YYYY-MM-DD).")
        if d2 < d1 or (d2 - d1).days > 92:
            raise ValueError("Khoảng ngày tối đa 93 ngày.")
        at = lambda d: datetime.combine(d, dtime.min, tz)
        total = ops.dashboard_range(conn, actor_user_id=user["user_id"], branch_id=branch_id,
                                    start_time=at(d1), end_time=at(d2 + timedelta(days=1)))
        days = []
        d = d1
        while d <= d2:
            r = ops.dashboard_range(conn, actor_user_id=user["user_id"], branch_id=branch_id,
                                    start_time=at(d), end_time=at(d + timedelta(days=1)))
            days.append({"date": d.isoformat(), "net_sales": r.get("net_sales"), "order_count": r.get("order_count")})
            d += timedelta(days=1)
        return {"total": total, "days": days}
    return _run(work)


# ------------------------------------------------- 2) chuyển / gộp bàn
class MoveRequest(BaseModel):
    table_id: int


class MergeRequest(BaseModel):
    target_session_id: int


@router.post(P + "/sessions/{session_id}/move")
def mini_move(session_id: int, payload: MoveRequest, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _open_session(conn, session_id, lock=True)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=s["branch_id"])
        t = conn.execute(
            text("SELECT id, branch_id, name, status FROM restaurant_tables WHERE id=:t FOR UPDATE"), {"t": payload.table_id}
        ).mappings().first()
        if not t or t["branch_id"] != s["branch_id"]:
            raise ValueError("Bàn mới không thuộc chi nhánh này.")
        if t["id"] == s["table_id"]:
            raise ValueError("Đang ở bàn này rồi.")
        if t["status"] == "disabled":
            raise ValueError("Bàn mới đang tạm khóa.")
        busy = conn.execute(
            text("SELECT EXISTS(SELECT 1 FROM dining_sessions WHERE table_id=:t AND status='open')"), {"t": t["id"]}
        ).scalar()
        if busy:
            raise ValueError(f"{t['name']} đang có khách. Muốn gom chung thì dùng Gộp bàn.")
        conn.execute(text("UPDATE dining_sessions SET table_id=:t WHERE id=:s"), {"t": t["id"], "s": session_id})
        conn.execute(text("UPDATE restaurant_tables SET status='occupied' WHERE id=:t"), {"t": t["id"]})
        if s["table_id"]:
            conn.execute(text("UPDATE restaurant_tables SET status='available' WHERE id=:t AND status='occupied'"),
                         {"t": s["table_id"]})
        _audit(conn, user_id=user["user_id"], branch_id=s["branch_id"], action="POS_MINI_TABLE_MOVE",
               entity_type="dining_session", entity_id=session_id,
               before={"table_id": s["table_id"], "table": s["table_name"]}, after={"table_id": t["id"], "table": t["name"]})
        return {"session_id": session_id, "table_id": t["id"], "table_name": t["name"]}
    return _run(work)


@router.post(P + "/sessions/{session_id}/merge")
def mini_merge(session_id: int, payload: MergeRequest, request: Request):
    """Gộp bàn: chuyển mọi đơn của bàn này sang phiên của bàn đích, rồi đóng bàn này."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        if payload.target_session_id == session_id:
            raise ValueError("Chọn bàn khác để gộp.")
        a, b = sorted([session_id, payload.target_session_id])
        _open_session(conn, a, lock=True); _open_session(conn, b, lock=True)
        src = _open_session(conn, session_id)
        dst = _open_session(conn, payload.target_session_id)
        if src["branch_id"] != dst["branch_id"]:
            raise ValueError("Hai bàn không cùng chi nhánh.")
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=src["branch_id"])
        paid = conn.execute(
            text("SELECT COUNT(*) FROM payments WHERE dining_session_id=:s AND status='completed'"), {"s": session_id}
        ).scalar()
        if paid:
            raise ValueError("Bàn này đã thu một phần tiền, không gộp được.")
        moved = conn.execute(
            text("UPDATE orders SET dining_session_id=:d WHERE dining_session_id=:s AND status NOT IN ('cancelled','void') RETURNING id"),
            {"d": dst["id"], "s": session_id},
        ).scalars().all()
        conn.execute(
            text("UPDATE dining_sessions SET status='closed', closed_at=now(), closed_by=:u WHERE id=:s"),
            {"u": user["user_id"], "s": session_id},
        )
        if src["table_id"]:
            conn.execute(text("UPDATE restaurant_tables SET status='available' WHERE id=:t AND status='occupied'"),
                         {"t": src["table_id"]})
        _audit(conn, user_id=user["user_id"], branch_id=src["branch_id"], action="POS_MINI_TABLE_MERGE",
               entity_type="dining_session", entity_id=session_id,
               before={"table": src["table_name"], "session_id": session_id},
               after={"into_session_id": dst["id"], "into_table": dst["table_name"], "orders": moved})
        return {"into_session_id": dst["id"], "into_table": dst["table_name"], "orders_moved": moved}
    return _run(work)


# ------------------------------------------------- 8) sửa món: tên, nhóm, trạm bếp
STATIONS = {"BAR", "BEP2", "BEP3", "BEP4"}  # mã trạm của kitchen_routing_v1


class ProductEdit(BaseModel):
    branch_id: int
    name: Optional[str] = None
    category_id: Optional[int] = None
    production_station: Optional[str] = None  # "" = bỏ trạm (không vào bếp)


@router.post(P + "/products/{product_id}/edit")
def mini_edit_product(product_id: int, payload: ProductEdit, request: Request):
    _client_guard(request)
    fields = payload.model_fields_set if hasattr(payload, "model_fields_set") else payload.__fields_set__

    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.menu.manage", branch_id=payload.branch_id)
        p = conn.execute(
            text("""
                SELECT p.id, p.name, p.store_id, p.category_id, p.production_station
                FROM products p JOIN branches b ON b.store_id=p.store_id
                WHERE p.id=:p AND b.id=:b FOR UPDATE OF p
            """),
            {"p": product_id, "b": payload.branch_id},
        ).mappings().first()
        if not p:
            raise ValueError("Món không thuộc quán này.")
        new = {}
        if "name" in fields and payload.name is not None:
            name = re.sub(r"\s+", " ", payload.name).strip()
            if not 1 <= len(name) <= 150:
                raise ValueError("Tên món không hợp lệ.")
            if conn.execute(
                text("SELECT EXISTS(SELECT 1 FROM products WHERE store_id=:s AND lower(name)=lower(:n) AND id<>:p)"),
                {"s": p["store_id"], "n": name, "p": product_id},
            ).scalar():
                raise ValueError("Đã có món trùng tên.")
            new["name"] = name
        if "category_id" in fields and payload.category_id is not None:
            ok = conn.execute(text("SELECT EXISTS(SELECT 1 FROM categories WHERE id=:c AND store_id=:s)"),
                              {"c": payload.category_id, "s": p["store_id"]}).scalar()
            if not ok:
                raise ValueError("Nhóm món không thuộc quán này.")
            new["category_id"] = payload.category_id
        if "production_station" in fields:
            st = (payload.production_station or "").strip().upper() or None
            if st and st not in STATIONS:
                raise ValueError("Trạm bếp không hợp lệ.")
            new["production_station"] = st
        if not new:
            raise ValueError("Chưa có gì để sửa.")
        conn.execute(
            text("UPDATE products SET " + ", ".join(f"{k}=:{k}" for k in new) + " WHERE id=:pid"),
            {**new, "pid": product_id},
        )
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_PRODUCT_EDIT",
               entity_type="product", entity_id=product_id,
               before={k: p[k] for k in new}, after=new)
        return {"id": product_id, **new}
    return _run(work)


# ------------------------------------------------- logo quán (THIP_STORE_LOGO_V1)
LOGO_DIR = Path(os.environ.get("THIP_LOGO_DIR", "/opt/thip/data/store-logos"))
LOGO_MAX_BYTES = 5 * 1024 * 1024


def _logo_path(store_id):
    return LOGO_DIR / f"store_{int(store_id)}.png"


def _store_of_branch(conn, branch_id):
    sid = conn.execute(text("SELECT store_id FROM branches WHERE id=:b"), {"b": branch_id}).scalar()
    if not sid:
        raise ValueError("Không tìm thấy chi nhánh.")
    return sid


def _logo_response(store_id):
    f = _logo_path(store_id) if store_id else None
    if not f or not f.is_file():
        return Response(status_code=404, headers={"Cache-Control": "no-cache"})
    return Response(content=f.read_bytes(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})


@router.post(P + "/logo")
async def mini_logo_upload(request: Request, branch_id: int = Form(...), file: UploadFile = File(...)):
    _client_guard(request)
    raw = await file.read(LOGO_MAX_BYTES + 1)
    if len(raw) > LOGO_MAX_BYTES:
        _value_error(ValueError("Ảnh quá lớn (tối đa 5MB)."))
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(raw))
        if im.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
            raise ValueError
        if im.width * im.height > 40_000_000:
            raise ValueError
        im.load()
        im = im.convert("RGBA")
        im.thumbnail((512, 512))
        buf = io.BytesIO(); im.save(buf, "PNG", optimize=True); png = buf.getvalue()
    except Exception:
        _value_error(ValueError("File không phải ảnh hợp lệ (PNG, JPG, WEBP)."))

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], branch_id)
        store_id = _store_of_branch(conn, branch_id)
        LOGO_DIR.mkdir(parents=True, exist_ok=True)
        dst = _logo_path(store_id); tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(png); os.chmod(tmp, 0o644); tmp.replace(dst)
        _audit(conn, user_id=user["user_id"], branch_id=branch_id, action="POS_MINI_LOGO_SET",
               entity_type="store", entity_id=store_id, after={"bytes": len(png), "size": list(im.size)})
        return {"store_id": store_id, "width": im.size[0], "height": im.size[1]}
    return _run(work)


class BranchOnly(BaseModel):
    branch_id: int


@router.post(P + "/logo/remove")
def mini_logo_remove(payload: BranchOnly, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        store_id = _store_of_branch(conn, payload.branch_id)
        f = _logo_path(store_id)
        if f.is_file():
            f.unlink()
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_LOGO_REMOVE",
               entity_type="store", entity_id=store_id)
        return {"store_id": store_id, "removed": True}
    return _run(work)


@router.get("/api/v1/public/logo/branch/{branch_id}.png")
@router.get("/api/v1/guest/logo/branch/{branch_id}.png")  # THIP_PUBLIC_PATH_FIX_V1
def public_logo_branch(branch_id: int):
    """Logo là ảnh công khai (in trên hóa đơn, trang khách quét QR)."""
    with engine.begin() as conn:
        sid = conn.execute(text("SELECT store_id FROM branches WHERE id=:b"), {"b": branch_id}).scalar()
    return _logo_response(sid)


@router.get("/api/v1/guest/table/{qr_token}/logo.png")
def public_logo_table(qr_token: str):
    with engine.begin() as conn:
        sid = conn.execute(
            text("SELECT b.store_id FROM restaurant_tables t JOIN branches b ON b.id=t.branch_id WHERE t.qr_token=:q"),
            {"q": qr_token},
        ).scalar()
    return _logo_response(sid)


# THIP_MINI_APPICON_V1: biểu tượng "thêm vào màn hình chính" = logo quán (vuông, nền trắng) + manifest tên quán
APPICON_SIZES = (180, 192, 512)


def _branch_store(branch_id):
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT b.store_id, s.name AS store_name, b.name AS branch_name FROM branches b "
                 "JOIN stores s ON s.id=b.store_id WHERE b.id=:b"), {"b": branch_id}).mappings().first()


@router.get("/api/v1/guest/app-icon/branch/{branch_id}/{size}.png")
def public_app_icon(branch_id: int, size: int):
    if size not in APPICON_SIZES:
        return Response(status_code=404)
    r = _branch_store(branch_id)
    f = _logo_path(r["store_id"]) if r else None
    if not f or not f.is_file():
        return Response(status_code=404, headers={"Cache-Control": "no-cache"})
    from PIL import Image
    im = Image.open(f).convert("RGBA")
    inner = int(size * 0.82)
    im.thumbnail((inner, inner))
    bg = Image.new("RGBA", (size, size), (255, 255, 255, 255))
    bg.alpha_composite(im, ((size - im.width) // 2, (size - im.height) // 2))
    buf = io.BytesIO(); bg.convert("RGB").save(buf, "PNG", optimize=True)
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"})


@router.get("/api/v1/guest/mini-manifest/{branch_id}.json")
def public_mini_manifest(branch_id: int):
    r = _branch_store(branch_id)
    name = (r["store_name"] if r else None) or "THIP POS"
    has_logo = bool(r) and _logo_path(r["store_id"]).is_file()
    v = int(_logo_path(r["store_id"]).stat().st_mtime) if has_logo else 0
    m = {"name": name, "short_name": name[:12], "start_url": "/pos/mini/", "scope": "/pos/mini/",
         "display": "standalone", "background_color": "#ffffff", "theme_color": "#ffffff",
         "icons": [{"src": f"/api/v1/guest/app-icon/branch/{branch_id}/{s}.png?v={v}", "sizes": f"{s}x{s}",
                    "type": "image/png", "purpose": "any"} for s in (192, 512)] if has_logo else []}
    return Response(content=json.dumps(m, ensure_ascii=False), media_type="application/manifest+json",
                    headers={"Cache-Control": "no-cache"})


# ------------------------------------------------- 6) nhân viên chi nhánh
class StaffCreate(BaseModel):
    branch_id: int
    full_name: str
    role: str = "CASHIER"
    pin: str
    phone: Optional[str] = None


class StaffPin(BaseModel):
    branch_id: int
    pin: str


class StaffStatus(BaseModel):
    branch_id: int
    active: bool


def _staff_target(conn, user_id, branch_id):
    """Chỉ quản lý được nhân viên mà mọi vai trò đều là thu ngân/phục vụ ở đúng chi nhánh này."""
    roles = conn.execute(
        text("SELECT r.code, ur.branch_id FROM user_roles ur JOIN roles r ON r.id=ur.role_id WHERE ur.user_id=:u"),
        {"u": user_id},
    ).mappings().all()
    if not roles or any(r["code"] not in STAFF_ROLES or r["branch_id"] != branch_id for r in roles):
        raise PermissionError("Nhân viên này không thuộc quyền quản lý của chi nhánh.")
    return roles


@router.get(P + "/staff")
def mini_staff_list(branch_id: int, request: Request):
    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], branch_id)
        rows = conn.execute(
            text("""
                SELECT u.id AS user_id, u.full_name, u.phone, u.status, e.employee_code,
                       string_agg(DISTINCT r.code, ',') AS roles,
                       bool_and(r.code IN ('CASHIER','STAFF','KITCHEN') AND ur.branch_id=:b) AS manageable
                FROM user_roles ur JOIN roles r ON r.id=ur.role_id JOIN users u ON u.id=ur.user_id
                LEFT JOIN employees e ON e.user_id=u.id
                WHERE u.id IN (SELECT user_id FROM user_roles WHERE branch_id=:b)
                GROUP BY u.id, u.full_name, u.phone, u.status, e.employee_code
                ORDER BY u.status, u.full_name
            """),
            {"b": branch_id},
        ).mappings().all()
        return [dict(x) for x in rows]
    return _run(work)


@router.post(P + "/staff")
def mini_staff_create(payload: StaffCreate, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        name = re.sub(r"\s+", " ", payload.full_name or "").strip()
        if len(name) < 2:
            raise ValueError("Tên nhân viên không hợp lệ.")
        role = (payload.role or "").upper()
        if role not in STAFF_ROLES:
            raise ValueError("Vai trò chỉ được Thu ngân, Phục vụ hoặc Bếp.")
        phone = (payload.phone or "").strip() or None
        if phone and conn.execute(text("SELECT EXISTS(SELECT 1 FROM users WHERE phone=:p AND status='active')"), {"p": phone}).scalar():
            raise ValueError(f"Số {phone} đã dùng cho tài khoản khác (đăng nhập bằng số điện thoại sẽ bị nhầm).")
        br = conn.execute(
            text("SELECT b.code, s.code AS store_code, s.organization_id FROM branches b JOIN stores s ON s.id=b.store_id WHERE b.id=:b"),
            {"b": payload.branch_id},
        ).mappings().one()
        # THIP_POS_MODEL_V1: mã = mã quán + B (bếp) / TN (thu ngân) / PV (phục vụ) + số, VD OCMINHB01, OCMINHTN01
        base = re.sub(r"[^A-Z0-9]", "", (br["store_code"] or br["code"] or "CN").upper())
        code = next_staff_code(conn, br["organization_id"], base + ROLE_SUFFIX[role])
        uid = conn.execute(
            text("INSERT INTO users(organization_id,full_name,phone,status) VALUES(:o,:n,:ph,'active') RETURNING id"),
            {"o": br["organization_id"], "n": name, "ph": phone},
        ).scalar()
        conn.execute(
            text("INSERT INTO employees(organization_id,user_id,employee_code,full_name,phone,status) VALUES(:o,:u,:c,:n,:ph,'active')"),
            {"o": br["organization_id"], "u": uid, "c": code, "n": name, "ph": phone},
        )
        rr = conn.execute(
            text("INSERT INTO user_roles(user_id,role_id,branch_id) SELECT :u, id, :b FROM roles WHERE code=:r AND organization_id=:o"),
            {"u": uid, "b": payload.branch_id, "r": role, "o": br["organization_id"]},
        )
        if rr.rowcount != 1:
            raise ValueError("Hệ thống chưa có vai trò này, báo quản trị.")
        set_web_pin(conn, actor_user_id=uid, target_user_id=uid, pin=payload.pin)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_STAFF_CREATE",
               entity_type="user", entity_id=uid, after={"code": code, "name": name, "role": role})
        return {"user_id": uid, "employee_code": code, "full_name": name, "role": role}
    return _run(work)


@router.post(P + "/staff/{user_id}/pin")
def mini_staff_pin(user_id: int, payload: StaffPin, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        _staff_target(conn, user_id, payload.branch_id)
        set_web_pin(conn, actor_user_id=user_id, target_user_id=user_id, pin=payload.pin)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_STAFF_PIN",
               entity_type="user", entity_id=user_id)
        return {"user_id": user_id}
    return _run(work)


@router.post(P + "/staff/{user_id}/status")
def mini_staff_status(user_id: int, payload: StaffStatus, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        _staff_target(conn, user_id, payload.branch_id)
        st = "active" if payload.active else "inactive"
        conn.execute(text("UPDATE users SET status=:s WHERE id=:u"), {"s": st, "u": user_id})
        conn.execute(text("UPDATE employees SET status=:s WHERE user_id=:u"), {"s": st, "u": user_id})
        if not payload.active:
            revoke_all_sessions(conn, actor_user_id=user_id, target_user_id=user_id)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_STAFF_STATUS",
               entity_type="user", entity_id=user_id, after={"status": st})
        return {"user_id": user_id, "status": st}
    return _run(work)


# ================================================================ THIP_POS_MINI_V5
# Ảnh món, thứ tự món/nhóm, món bán chạy, món bán theo cân / thời giá, kho bia-nước (không chặn bán),
# báo cáo cuối ngày qua Telegram. Bảng phụ: pos_mini_product_meta, pos_mini_stock_moves, pos_mini_report_settings.
import time as _time
from decimal import Decimal

from app.pos_mini_report import branch_tz, build_report, send_telegram, stock_levels

IMG_DIR = Path(os.environ.get("THIP_PRODUCT_IMG_DIR", "/opt/thip/data/product-images"))
IMG_MAX_BYTES = 12 * 1024 * 1024
SELL_MODES = {"unit", "weight", "open"}
SOLD = "o.status NOT IN ('draft','cancelled','void') AND oi.status NOT IN ('draft','cancelled','void')"


def _img_path(product_id):
    return IMG_DIR / f"p_{int(product_id)}.jpg"


def _product_in_branch(conn, product_id, branch_id):
    p = conn.execute(
        text("SELECT p.id, p.name, p.store_id FROM products p JOIN branches b ON b.store_id=p.store_id WHERE p.id=:p AND b.id=:b"),
        {"p": product_id, "b": branch_id},
    ).mappings().first()
    if not p:
        raise ValueError("Món không thuộc quán này.")
    return dict(p)


def _meta_set(conn, product_id, **kv):
    cols = list(kv)  # tên cột do code đặt, không lấy từ người dùng
    conn.execute(
        text(f"""
            INSERT INTO pos_mini_product_meta(product_id,{','.join(cols)}) VALUES(:pid,{','.join(':' + c for c in cols)})
            ON CONFLICT (product_id) DO UPDATE SET {','.join(f'{c}=EXCLUDED.{c}' for c in cols)}, updated_at=now()
        """),
        {"pid": product_id, **kv},
    )


def _menu_manager(conn, request, branch_id):
    user = _auth(conn, request)
    require_permission(conn, user_id=user["user_id"], permission_code="pos.menu.manage", branch_id=branch_id)
    return user


@router.get(P + "/menu-meta")
def mini_menu_meta(branch_id: int, request: Request):
    """Một lần gọi cho màn gọi món: thứ tự, cách bán, ảnh, tồn kho, top bán chạy 7 ngày."""
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        store_id = _store_of_branch(conn, branch_id)
        meta = {}
        for r in conn.execute(
            text("SELECT m.* FROM pos_mini_product_meta m JOIN products p ON p.id=m.product_id WHERE p.store_id=:s"),
            {"s": store_id},
        ).mappings():
            meta[int(r["product_id"])] = {
                "sort": r["sort_order"], "mode": r["sell_mode"], "unit": r["unit_label"], "img": r["image_ver"],
                "track": r["stock_track"], "low": None if r["stock_low"] is None else float(r["stock_low"])}
        cats = conn.execute(
            text("SELECT name FROM categories WHERE store_id=:s ORDER BY sort_order NULLS LAST, id"), {"s": store_id}
        ).scalars().all()
        top = conn.execute(
            text(f"""
                SELECT oi.product_id FROM order_items oi JOIN orders o ON o.id=oi.order_id
                WHERE o.branch_id=:b AND {SOLD} AND oi.product_id IS NOT NULL AND oi.created_at>=now()-interval '7 days'
                GROUP BY 1 ORDER BY SUM(oi.quantity) DESC, 1 LIMIT 12
            """),
            {"b": branch_id},
        ).scalars().all()
        stock = {pid: {"qty": v["qty"], "low": v["low"]} for pid, v in stock_levels(conn, branch_id).items()}
        return {"meta": meta, "cats": list(cats), "top": [int(x) for x in top], "stock": stock}
    return _run(work)


# ---------------------------------------------------------------- ảnh món
@router.post(P + "/products/{product_id}/image")
async def mini_product_image(product_id: int, request: Request, branch_id: int = Form(...), file: UploadFile = File(...)):
    _client_guard(request)
    raw = await file.read(IMG_MAX_BYTES + 1)
    if len(raw) > IMG_MAX_BYTES:
        _value_error(ValueError("Ảnh quá lớn (tối đa 12MB)."))
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw))
        if im.format not in {"PNG", "JPEG", "WEBP", "GIF", "MPO"} or im.width * im.height > 60_000_000:
            raise ValueError
        im.load()
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((640, 640))
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=82, optimize=True); jpg = buf.getvalue()
    except Exception:
        _value_error(ValueError("File không phải ảnh hợp lệ (JPG, PNG, WEBP)."))

    def work(conn):
        user = _menu_manager(conn, request, branch_id)
        _product_in_branch(conn, product_id, branch_id)
        IMG_DIR.mkdir(parents=True, exist_ok=True)
        dst = _img_path(product_id); tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(jpg); os.chmod(tmp, 0o644); tmp.replace(dst)
        ver = int(_time.time())
        _meta_set(conn, product_id, image_ver=ver)
        _audit(conn, user_id=user["user_id"], branch_id=branch_id, action="POS_MINI_PRODUCT_IMAGE_SET",
               entity_type="product", entity_id=product_id, after={"bytes": len(jpg), "size": list(im.size)})
        return {"product_id": product_id, "img": ver}
    return _run(work)


@router.post(P + "/products/{product_id}/image/remove")
def mini_product_image_remove(product_id: int, payload: BranchOnly, request: Request):
    _client_guard(request)

    def work(conn):
        user = _menu_manager(conn, request, payload.branch_id)
        _product_in_branch(conn, product_id, payload.branch_id)
        f = _img_path(product_id)
        if f.is_file():
            f.unlink()
        _meta_set(conn, product_id, image_ver=None)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_PRODUCT_IMAGE_REMOVE",
               entity_type="product", entity_id=product_id)
        return {"product_id": product_id, "img": None}
    return _run(work)


@router.get("/api/v1/public/product-image/{product_id}.jpg")
@router.get("/api/v1/guest/product-image/{product_id}.jpg")  # THIP_PUBLIC_PATH_FIX_V1
def public_product_image(product_id: int):
    """Ảnh món là ảnh công khai (trang khách quét QR). URL có ?v=... nên cache dài được."""
    f = _img_path(product_id)
    if not f.is_file():
        return Response(status_code=404, headers={"Cache-Control": "no-cache"})
    return Response(content=f.read_bytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})


@router.get("/api/v1/guest/table/{qr_token}/mini-meta")
def guest_mini_meta(qr_token: str):
    """Trang khách: ảnh món, món bán theo cân / thời giá, thứ tự món."""
    with engine.begin() as conn:
        sid = conn.execute(
            text("SELECT b.store_id FROM restaurant_tables t JOIN branches b ON b.id=t.branch_id WHERE t.qr_token=:q"),
            {"q": qr_token},
        ).scalar()
        rows = conn.execute(
            text("SELECT m.product_id, m.image_ver, m.sell_mode, m.sort_order FROM pos_mini_product_meta m "
                 "JOIN products p ON p.id=m.product_id WHERE p.store_id=:s"),
            {"s": sid or 0},
        ).mappings().all()
    return {"status": "ok", "data": {
        "images": {int(r["product_id"]): r["image_ver"] for r in rows if r["image_ver"]},
        "modes": {int(r["product_id"]): r["sell_mode"] for r in rows if r["sell_mode"] != "unit"},
        "sort": {int(r["product_id"]): r["sort_order"] for r in rows if r["sort_order"] is not None}}}


# ---------------------------------------------------------------- cách bán, theo dõi kho
class ProductMeta(BaseModel):
    branch_id: int
    sell_mode: Optional[str] = None
    unit_label: Optional[str] = None
    stock_track: Optional[bool] = None
    stock_low: Optional[float] = None


@router.post(P + "/products/{product_id}/meta")
def mini_product_meta(product_id: int, payload: ProductMeta, request: Request):
    _client_guard(request)
    fields = payload.model_fields_set if hasattr(payload, "model_fields_set") else payload.__fields_set__

    def work(conn):
        user = _menu_manager(conn, request, payload.branch_id)
        _product_in_branch(conn, product_id, payload.branch_id)
        new = {}
        if "sell_mode" in fields and payload.sell_mode is not None:
            if payload.sell_mode not in SELL_MODES:
                raise ValueError("Cách bán không hợp lệ.")
            new["sell_mode"] = payload.sell_mode
        if "unit_label" in fields:
            new["unit_label"] = re.sub(r"\s+", " ", payload.unit_label or "").strip()[:20] or None
        if "stock_track" in fields and payload.stock_track is not None:
            new["stock_track"] = bool(payload.stock_track)
        if "stock_low" in fields:
            if payload.stock_low is not None and not 0 <= payload.stock_low <= 100000:
                raise ValueError("Mức báo sắp hết không hợp lệ.")
            new["stock_low"] = payload.stock_low
        if not new:
            raise ValueError("Chưa có gì để sửa.")
        _meta_set(conn, product_id, **new)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_PRODUCT_META",
               entity_type="product", entity_id=product_id, after=new)
        return {"product_id": product_id, **new}
    return _run(work)


class Reorder(BaseModel):
    branch_id: int
    kind: str  # category | product
    ids: list[int]


@router.post(P + "/reorder")
def mini_reorder(payload: Reorder, request: Request):
    _client_guard(request)

    def work(conn):
        user = _menu_manager(conn, request, payload.branch_id)
        store_id = _store_of_branch(conn, payload.branch_id)
        ids = list(dict.fromkeys(int(i) for i in payload.ids))
        if not ids or len(ids) > 500:
            raise ValueError("Danh sách sắp xếp không hợp lệ.")
        table = {"category": "categories", "product": "products"}.get(payload.kind)
        if not table:
            raise ValueError("Loại sắp xếp không hợp lệ.")
        n = conn.execute(text(f"SELECT COUNT(*) FROM {table} WHERE store_id=:s AND id = ANY(:ids)"),
                         {"s": store_id, "ids": ids}).scalar()
        if n != len(ids):
            raise ValueError("Có mục không thuộc quán này.")
        for i, x in enumerate(ids, start=1):
            if payload.kind == "category":
                conn.execute(text("UPDATE categories SET sort_order=:o WHERE id=:i"), {"o": i * 10, "i": x})
            else:
                _meta_set(conn, x, sort_order=i * 10)
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_REORDER",
               entity_type=payload.kind, entity_id=ids[0], after={"ids": ids})
        return {"kind": payload.kind, "count": len(ids)}
    return _run(work)


# ---------------------------------------------------------------- giá thời giá / theo cân
class ItemPrice(BaseModel):
    unit_price: float


@router.post(P + "/items/{item_id}/price")
def mini_item_price(item_id: int, payload: ItemPrice, request: Request):
    """Đặt giá cho món bán theo cân / thời giá khi còn nháp (chưa gửi bếp)."""
    _client_guard(request)
    from app.pos_ops_v3 import _recalculate_order

    def work(conn):
        user = _auth(conn, request)
        it = conn.execute(
            text("""
                SELECT oi.id, oi.order_id, oi.product_id, oi.quantity, oi.unit_price, oi.status,
                       o.status AS order_status, o.branch_id, o.source
                FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE oi.id=:i FOR UPDATE OF oi, o
            """),
            {"i": item_id},
        ).mappings().first()
        if not it:
            raise ValueError("Không tìm thấy món.")
        require_permission(conn, user_id=user["user_id"], permission_code="pos.order", branch_id=it["branch_id"])
        if it["source"] != POS_SOURCE or it["order_status"] != "draft" or it["status"] != "draft":
            raise ValueError("Món đã gửi bếp, không đổi giá được.")
        mode = conn.execute(text("SELECT sell_mode FROM pos_mini_product_meta WHERE product_id=:p"),
                            {"p": it["product_id"]}).scalar()
        if mode not in ("weight", "open"):
            raise ValueError("Món này bán giá cố định, đổi giá trong Quản lý → Món.")
        price = Decimal(int(round(payload.unit_price)))
        if not 0 < price <= 100_000_000:
            raise ValueError("Giá không hợp lệ.")
        line = price * Decimal(it["quantity"])
        conn.execute(text("UPDATE order_items SET unit_price=:p, line_total=:l WHERE id=:i"),
                     {"p": price, "l": line, "i": item_id})
        totals = _recalculate_order(conn, order_id=it["order_id"])
        _audit(conn, user_id=user["user_id"], branch_id=it["branch_id"], action="POS_MINI_ITEM_PRICE",
               entity_type="order_item", entity_id=item_id,
               before={"unit_price": str(it["unit_price"])}, after={"unit_price": str(price), "line_total": str(line)})
        return {"id": item_id, "unit_price": float(price), "line_total": float(line),
                "grand_total": float((totals or {}).get("grand_total") or 0)}
    return _run(work)


# ---------------------------------------------------------------- kho bia / nước
class StockMove(BaseModel):
    branch_id: int
    product_id: int
    kind: str  # IN = nhập thêm, COUNT = kiểm kho (số thực tế)
    quantity: float
    note: Optional[str] = None


@router.post(P + "/stock/move")
def mini_stock_move(payload: StockMove, request: Request):
    _client_guard(request)

    def work(conn):
        user = _menu_manager(conn, request, payload.branch_id)
        p = _product_in_branch(conn, payload.product_id, payload.branch_id)
        track = conn.execute(text("SELECT stock_track FROM pos_mini_product_meta WHERE product_id=:p"),
                             {"p": payload.product_id}).scalar()
        if not track:
            raise ValueError("Món này chưa bật theo dõi kho.")
        kind = (payload.kind or "").upper()
        q = round(float(payload.quantity), 2)
        if kind == "IN" and not 0 < q <= 100000:
            raise ValueError("Số lượng nhập phải lớn hơn 0.")
        if kind == "COUNT" and not 0 <= q <= 100000:
            raise ValueError("Số kiểm kho không hợp lệ.")
        if kind not in ("IN", "COUNT"):
            raise ValueError("Loại phiếu kho không hợp lệ.")
        if kind == "IN" and not conn.execute(
            text("SELECT EXISTS(SELECT 1 FROM pos_mini_stock_moves WHERE branch_id=:b AND product_id=:p AND kind='COUNT')"),
            {"b": payload.branch_id, "p": payload.product_id},
        ).scalar():
            raise ValueError("Cần kiểm kho (nhập số đang có) trước khi nhập hàng.")
        before = stock_levels(conn, payload.branch_id).get(payload.product_id, {}).get("qty")
        note = re.sub(r"\s+", " ", payload.note or "").strip()[:200] or None
        conn.execute(
            text("INSERT INTO pos_mini_stock_moves(branch_id,product_id,kind,quantity,note,created_by) VALUES(:b,:p,:k,:q,:n,:u)"),
            {"b": payload.branch_id, "p": payload.product_id, "k": kind, "q": q, "n": note, "u": user["user_id"]},
        )
        after = stock_levels(conn, payload.branch_id).get(payload.product_id, {}).get("qty")
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_STOCK_" + kind,
               entity_type="product", entity_id=payload.product_id,
               before={"qty": before}, after={"qty": after, "move": q, "note": note})
        return {"product_id": payload.product_id, "name": p["name"], "before": before, "qty": after}
    return _run(work)


@router.get(P + "/stock")
def mini_stock(branch_id: int, request: Request):
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        lv = stock_levels(conn, branch_id)
        moves = conn.execute(
            text("""
                SELECT m.id, m.product_id, p.name, m.kind, m.quantity, m.note, m.created_at, u.full_name
                FROM pos_mini_stock_moves m JOIN products p ON p.id=m.product_id LEFT JOIN users u ON u.id=m.created_by
                WHERE m.branch_id=:b ORDER BY m.id DESC LIMIT 40
            """),
            {"b": branch_id},
        ).mappings().all()
        return {"items": [{"product_id": k, **v} for k, v in lv.items()],
                "moves": [{**dict(m), "quantity": float(m["quantity"])} for m in moves]}
    return _run(work)


# ---------------------------------------------------------------- báo cáo Telegram cuối ngày
class ReportSettings(BaseModel):
    branch_id: int
    chat_id: str
    send_hour: int = 23
    send_minute: int = 0
    is_active: bool = True


@router.get(P + "/report-settings")
def mini_report_settings(branch_id: int, request: Request):
    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], branch_id)
        r = conn.execute(text("SELECT chat_id, send_hour, send_minute, is_active, last_sent_date FROM pos_mini_report_settings WHERE branch_id=:b"),
                         {"b": branch_id}).mappings().first()
        return dict(r) if r else None
    return _run(work)


@router.post(P + "/report-settings")
def mini_report_settings_save(payload: ReportSettings, request: Request):
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        chat = (payload.chat_id or "").strip()
        if not re.fullmatch(r"-?\d{4,20}", chat):
            raise ValueError("Chat id Telegram là dãy số (VD 7592371365, nhóm thì có dấu - ở đầu).")
        if not (0 <= payload.send_hour <= 23 and 0 <= payload.send_minute <= 59):
            raise ValueError("Giờ gửi không hợp lệ.")
        now = datetime.now(branch_tz(conn, payload.branch_id))
        old = conn.execute(text("SELECT last_sent_date FROM pos_mini_report_settings WHERE branch_id=:b"),
                           {"b": payload.branch_id}).scalar()
        passed = (now.hour, now.minute) >= (payload.send_hour, payload.send_minute)
        last = now.date() if passed or old == now.date() else old  # lưu sau giờ hẹn thì từ mai mới gửi
        conn.execute(
            text("""
                INSERT INTO pos_mini_report_settings(branch_id,chat_id,send_hour,send_minute,is_active,last_sent_date,updated_by)
                VALUES(:b,:c,:h,:m,:a,:l,:u)
                ON CONFLICT (branch_id) DO UPDATE SET chat_id=EXCLUDED.chat_id, send_hour=EXCLUDED.send_hour,
                  send_minute=EXCLUDED.send_minute, is_active=EXCLUDED.is_active, last_sent_date=EXCLUDED.last_sent_date,
                  updated_by=EXCLUDED.updated_by, updated_at=now()
            """),
            {"b": payload.branch_id, "c": chat, "h": payload.send_hour, "m": payload.send_minute,
             "a": payload.is_active, "l": last, "u": user["user_id"]},
        )
        _audit(conn, user_id=user["user_id"], branch_id=payload.branch_id, action="POS_MINI_REPORT_SETTINGS",
               entity_type="branch", entity_id=payload.branch_id,
               after={"chat_id": chat, "time": f"{payload.send_hour:02d}:{payload.send_minute:02d}", "active": payload.is_active})
        return {"chat_id": chat, "send_hour": payload.send_hour, "send_minute": payload.send_minute,
                "is_active": payload.is_active, "last_sent_date": last}
    return _run(work)


@router.post(P + "/report-test")
def mini_report_test(payload: BranchOnly, request: Request):
    """Gửi ngay báo cáo hôm nay (tính tới giờ này) tới chat đã lưu."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        _require_manager(conn, user["user_id"], payload.branch_id)
        chat = conn.execute(text("SELECT chat_id FROM pos_mini_report_settings WHERE branch_id=:b"),
                            {"b": payload.branch_id}).scalar()
        if not chat:
            raise ValueError("Lưu chat id trước rồi gửi thử.")
        msg = build_report(conn, payload.branch_id, datetime.now(branch_tz(conn, payload.branch_id)).date())
        send_telegram(chat, msg)
        return {"sent": True, "text": msg}
    return _run(work)


# ================================================================ THIP_MINI_BILL9_V1
# Sửa bill đã thu (mở lại), trả món / hoàn một phần, đổi cách thanh toán, hủy món đã gửi bếp,
# nhật ký sửa-hủy-hoàn-in lại (bảng pos_mini_bill_log). Không sửa lõi POS: dùng lại refund_payment.
from typing import List

import app.pos_ops_v3 as _ops
import app.crm_v1 as _crm
from app.pos_service import _recalculate_order

BILL_ACTIONS = {"REOPEN", "ITEM_REFUND", "METHOD", "ITEM_VOID", "REPRINT"}


def _blog(conn, *, branch_id, session_id, action, user_id, amount=None, reason=None, detail=None):
    conn.execute(
        text("""
            INSERT INTO pos_mini_bill_log(branch_id,session_id,action,amount,reason,detail,user_id)
            VALUES(:b,:s,:a,:m,:r,CAST(:d AS jsonb),:u)
        """),
        {"b": branch_id, "s": session_id, "a": action, "m": amount, "r": reason,
         "d": json.dumps(detail or {}, default=str), "u": user_id},
    )
    if action != "REPRINT":
        _audit(conn, user_id=user_id, branch_id=branch_id, action="POS_MINI_BILL_" + action,
               entity_type="dining_session", entity_id=session_id, after={"amount": amount, "reason": reason, **(detail or {})})


def _reason(v, what="lý do"):
    r = re.sub(r"\s+", " ", v or "").strip()[:200]
    if len(r) < 2:
        raise ValueError(f"Phải nhập {what}.")
    return r


def _need_manager(conn, user_id, branch_id, perm="pos.refund"):
    require_permission(conn, user_id=user_id, permission_code=perm, branch_id=branch_id)
    if not _is_branch_manager(conn, user_id, branch_id):
        raise PermissionError("Chỉ chủ quán / quản lý được làm việc này.")


def _completed_payments(conn, session_id, lock=False):
    return [dict(x) for x in conn.execute(
        text("""
            SELECT p.id, p.method, p.amount, p.paid_at, p.branch_id,
                   COALESCE((SELECT SUM(r.amount) FROM pos_refunds r WHERE r.payment_id=p.id),0) AS refunded
            FROM payments p WHERE p.dining_session_id=:s AND p.status='completed' AND p.source=:src ORDER BY p.id
        """ + (" FOR UPDATE OF p" if lock else "")),
        {"s": session_id, "src": POS_SOURCE},
    ).mappings().all()]


def _same_shift(conn, branch_id, payments):
    sh = _ops._open_cashier_shift(conn, branch_id=branch_id)
    if not sh:
        raise ValueError("Chưa mở ca thu ngân. Mở ca rồi làm lại.")
    if any(p["paid_at"] < sh["opened_at"] for p in payments):
        raise ValueError("Bill thuộc ca đã đóng sổ nên không sửa được. Dùng Trả món / Hoàn tiền.")
    return sh


def _session_items(conn, session_id):
    return [dict(x) for x in conn.execute(
        text("""
            SELECT oi.id, oi.order_id, oi.product_name_snapshot AS name, oi.variant_name_snapshot AS variant,
                   oi.unit_price, oi.quantity, oi.line_total, oi.status, o.status AS order_status
            FROM order_items oi JOIN orders o ON o.id=oi.order_id
            WHERE o.dining_session_id=:s AND o.source=:src AND o.status NOT IN ('cancelled','void')
              AND oi.status NOT IN ('cancelled','void') ORDER BY oi.id
        """),
        {"s": session_id, "src": POS_SOURCE},
    ).mappings().all()]


def _returned_qty(conn, session_id):
    """Số lượng đã trả theo từng món (từ các lần Trả món trước)."""
    out = {}
    for d in conn.execute(
        text("SELECT detail FROM pos_mini_bill_log WHERE session_id=:s AND action='ITEM_REFUND'"), {"s": session_id}
    ).scalars().all():
        for it in (d or {}).get("items", []):
            out[int(it["item_id"])] = out.get(int(it["item_id"]), 0) + float(it["quantity"])
    return out


class ReasonReq(BaseModel):
    reason: str


@router.post(P + "/sessions/{session_id}/reopen")
def mini_bill_reopen(session_id: int, payload: ReasonReq, request: Request):
    """Mở lại bill đã thu để thêm/bớt món rồi thu lại. Tiền đã thu bị hủy (payment -> void)."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _session(conn, session_id, lock=True)
        _need_manager(conn, user["user_id"], s["branch_id"])
        why = _reason(payload.reason)
        if s["status"] == "open":
            raise ValueError("Bill này đang mở, sửa trực tiếp ở bàn.")
        pays = _completed_payments(conn, session_id, lock=True)
        if not pays:
            raise ValueError("Bill chưa thu tiền (hoặc đã hủy), không có gì để sửa.")
        if any(float(p["refunded"]) > 0 for p in pays):
            raise ValueError("Bill đã hoàn tiền rồi nên không mở lại được. Dùng Trả món / Hoàn tiền.")
        cust = conn.execute(text("SELECT customer_id FROM dining_sessions WHERE id=:s"), {"s": session_id}).scalar()
        if cust:
            raise ValueError("Bill có gắn khách thành viên (tích điểm) – dùng Trả món / Hoàn tiền.")
        _same_shift(conn, s["branch_id"], pays)
        if s["table_id"]:
            busy = conn.execute(
                text("SELECT id FROM dining_sessions WHERE table_id=:t AND status='open' AND id<>:s LIMIT 1"),
                {"t": s["table_id"], "s": session_id},
            ).scalar()
            if busy:
                raise ValueError(f"{s['table_name'] or 'Bàn'} đang có khách mới. Chuyển khách đó sang bàn khác rồi sửa bill.")
        items = _session_items(conn, session_id)
        total = conn.execute(
            text("SELECT COALESCE(SUM(grand_total),0) FROM orders WHERE dining_session_id=:s AND status NOT IN ('cancelled','void')"),
            {"s": session_id},
        ).scalar()
        ids = [p["id"] for p in pays]
        conn.execute(text("UPDATE payments SET status='void' WHERE id = ANY(:ids)"), {"ids": ids})
        conn.execute(text("UPDATE orders SET status='confirmed' WHERE dining_session_id=:s AND source=:src AND status='paid'"),
                     {"s": session_id, "src": POS_SOURCE})
        conn.execute(text("UPDATE dining_sessions SET status='open', closed_at=NULL, closed_by=NULL WHERE id=:s"), {"s": session_id})
        if s["table_id"]:
            conn.execute(text("UPDATE restaurant_tables SET status='occupied' WHERE id=:t AND code<>'TAKEAWAY'"), {"t": s["table_id"]})
        paid = sum(float(p["amount"]) for p in pays)
        _blog(conn, branch_id=s["branch_id"], session_id=session_id, action="REOPEN", user_id=user["user_id"],
              amount=paid, reason=why,
              detail={"table": s["table_name"], "bill_total": float(total),
                      "payments": [{"id": p["id"], "method": p["method"], "amount": float(p["amount"])} for p in pays],
                      "items": [{"name": i["name"], "quantity": float(i["quantity"]), "line_total": float(i["line_total"])} for i in items]})
        return {"session_id": session_id, "table_id": s["table_id"], "voided_payments": ids, "voided_amount": paid}
    return _run(work)


class RefundLine(BaseModel):
    item_id: int
    quantity: float


class RefundItemsReq(BaseModel):
    items: List[RefundLine] = []
    amount: Optional[float] = None      # hoàn số tiền tự nhập (không theo món)
    reason: str
    request_id: str


@router.post(P + "/sessions/{session_id}/refund-items")
def mini_bill_refund_items(session_id: int, payload: RefundItemsReq, request: Request):
    """Trả món (hoàn đúng tiền các món chọn) hoặc hoàn một số tiền. Chia vào các lần thu, mới nhất trước."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _session(conn, session_id, lock=True)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.refund", branch_id=s["branch_id"])
        why = _reason(payload.reason)
        rid = (payload.request_id or "").strip()[:60]
        if not rid:
            raise ValueError("Thiếu request_id.")
        dup = conn.execute(
            text("SELECT amount FROM pos_mini_bill_log WHERE session_id=:s AND action='ITEM_REFUND' AND detail->>'request_id'=:r"),
            {"s": session_id, "r": rid},
        ).scalar()
        if dup is not None:
            return {"amount": float(dup), "idempotent": True}
        pays = _completed_payments(conn, session_id, lock=True)
        left = sum(float(p["amount"]) - float(p["refunded"]) for p in pays)
        if left <= 0:
            raise ValueError("Bill không còn tiền để hoàn.")
        lines, amount = [], 0.0
        if payload.items:
            items = {i["id"]: i for i in _session_items(conn, session_id)}
            done = _returned_qty(conn, session_id)
            sub = sum(float(i["line_total"]) for i in items.values())
            grand = float(conn.execute(
                text("SELECT COALESCE(SUM(grand_total),0) FROM orders WHERE dining_session_id=:s AND status NOT IN ('cancelled','void')"),
                {"s": session_id}).scalar())
            factor = (grand / sub) if sub > 0 else 1.0          # chia đều phần giảm giá của bill
            for ln in payload.items:
                it = items.get(ln.item_id)
                if not it:
                    raise ValueError("Món không thuộc bill này.")
                q = round(float(ln.quantity), 2)
                can_q = float(it["quantity"]) - done.get(it["id"], 0)
                if q <= 0 or q > can_q + 1e-9:
                    raise ValueError(f"{it['name']}: trả tối đa {can_q:g}.")
                a = round(float(it["line_total"]) * q / float(it["quantity"]) * factor)
                amount += a
                lines.append({"item_id": it["id"], "name": it["name"], "quantity": q, "amount": a})
        elif payload.amount:
            amount = round(float(payload.amount))
        if amount <= 0:
            raise ValueError("Chọn món cần trả hoặc nhập số tiền.")
        if amount > left + 0.5:
            raise ValueError(f"Chỉ còn hoàn được tối đa {left:,.0f}đ.".replace(",", "."))
        amount = min(amount, left)
        label = ("Trả món: " + ", ".join(f"{l['quantity']:g} {l['name']}" for l in lines) + " · " if lines else "") + why
        rest, done_refunds, k = amount, [], 0
        for p in reversed(pays):
            can_p = float(p["amount"]) - float(p["refunded"])
            if rest <= 0 or can_p <= 0:
                continue
            a = min(rest, can_p)
            k += 1
            r = _ops.refund_payment(conn, actor_user_id=user["user_id"], payment_id=p["id"], refund_type="REFUND",
                                    amount=a, reason=label[:500], request_id=f"{rid}-{k}")
            _crm.reverse_after_refund(conn, actor_user_id=user["user_id"], payment_id=p["id"], refund_request_id=f"{rid}-{k}")
            done_refunds.append({"refund_id": r["id"], "payment_id": p["id"], "method": p["method"], "amount": a})
            rest -= a
        _blog(conn, branch_id=s["branch_id"], session_id=session_id, action="ITEM_REFUND", user_id=user["user_id"],
              amount=amount, reason=why, detail={"request_id": rid, "table": s["table_name"], "items": lines, "refunds": done_refunds})
        return {"amount": amount, "refunds": done_refunds, "items": lines}
    return _run(work)


class MethodReq(BaseModel):
    method: str
    reason: str


@router.post(P + "/payments/{payment_id}/method")
def mini_bill_method(payment_id: int, payload: MethodReq, request: Request):
    """Đổi cách thanh toán (tiền mặt <-> chuyển khoản) của lần thu trong ca đang mở."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        p = conn.execute(
            text("SELECT id, branch_id, dining_session_id, method, amount, status, source, paid_at FROM payments WHERE id=:i FOR UPDATE"),
            {"i": payment_id},
        ).mappings().first()
        if not p or p["source"] != POS_SOURCE or p["status"] != "completed":
            raise ValueError("Không tìm thấy lần thu tiền này.")
        _need_manager(conn, user["user_id"], p["branch_id"])
        why = _reason(payload.reason)
        to = (payload.method or "").strip().upper()
        if to not in {"CASH", "QR"}:
            raise ValueError("Chỉ đổi được Tiền mặt / Chuyển khoản.")
        if to == p["method"]:
            raise ValueError("Cách thanh toán không đổi.")
        if conn.execute(text("SELECT COUNT(*) FROM pos_refunds WHERE payment_id=:i"), {"i": payment_id}).scalar():
            raise ValueError("Lần thu này đã hoàn tiền, không đổi được.")
        _same_shift(conn, p["branch_id"], [dict(p)])
        conn.execute(text("UPDATE payments SET method=:m WHERE id=:i"), {"m": to, "i": payment_id})
        s = _session(conn, p["dining_session_id"])
        _blog(conn, branch_id=p["branch_id"], session_id=p["dining_session_id"], action="METHOD", user_id=user["user_id"],
              amount=float(p["amount"]), reason=why,
              detail={"payment_id": payment_id, "from": p["method"], "to": to, "table": s["table_name"]})
        return {"payment_id": payment_id, "from": p["method"], "to": to}
    return _run(work)


class VoidReq(BaseModel):
    reason: str
    quantity: Optional[float] = None


@router.post(P + "/items/{item_id}/void")
def mini_item_void(item_id: int, payload: VoidReq, request: Request):
    """Hủy món đã gửi bếp (chưa thu tiền). Bếp thấy thẻ ĐÃ HỦY."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        it = conn.execute(
            text("""
                SELECT oi.id, oi.order_id, oi.status, oi.quantity, oi.line_total, oi.unit_price,
                       oi.product_name_snapshot AS name, o.status AS order_status, o.branch_id, o.dining_session_id, o.source
                FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE oi.id=:i FOR UPDATE OF oi, o
            """),
            {"i": item_id},
        ).mappings().first()
        if not it or it["source"] != POS_SOURCE:
            raise ValueError("Không tìm thấy món.")
        require_permission(conn, user_id=user["user_id"], permission_code="pos.cancel", branch_id=it["branch_id"])
        why = _reason(payload.reason)
        if it["order_status"] == "draft":
            raise ValueError("Món chưa gửi bếp: bấm − để bớt.")
        if it["order_status"] != "confirmed":
            raise ValueError("Bill đã thu tiền: dùng Trả món ở Lịch sử bill.")
        if it["status"] in ("cancelled", "void"):
            raise ValueError("Món đã hủy rồi.")
        s = _open_session(conn, it["dining_session_id"], lock=True)
        qty = float(it["quantity"])
        q = round(float(payload.quantity), 2) if payload.quantity else qty
        if q <= 0 or q > qty + 1e-9:
            raise ValueError(f"Hủy tối đa {qty:g}.")
        part = round(float(it["line_total"]) * q / qty)
        if q < qty - 1e-9:
            nq = round(qty - q, 2)
            conn.execute(text("UPDATE order_items SET quantity=:q, line_total=:t WHERE id=:i"),
                         {"q": nq, "t": float(it["line_total"]) - part, "i": item_id})
            to = it["status"]
        else:
            conn.execute(text("UPDATE order_items SET status='void' WHERE id=:i"), {"i": item_id})
            to = "void"
        conn.execute(
            text("""INSERT INTO order_item_events(order_item_id,event_type,from_status,to_status,user_id,note)
                    VALUES(:i,'VOIDED',:f,:t,:u,:n)"""),
            {"i": item_id, "f": it["status"], "t": to, "u": user["user_id"], "n": f"Hủy {q:g}: {why}"[:300]},
        )
        _recalculate_order(conn, order_id=it["order_id"])
        order_left = conn.execute(
            text("SELECT COUNT(*) FROM order_items WHERE order_id=:o AND status NOT IN ('cancelled','void')"), {"o": it["order_id"]}
        ).scalar()
        if not order_left:
            conn.execute(text("UPDATE orders SET status='cancelled' WHERE id=:o"), {"o": it["order_id"]})
        closed = False
        live = conn.execute(
            text("SELECT COUNT(*) FROM orders WHERE dining_session_id=:s AND status NOT IN ('cancelled','void')"), {"s": s["id"]}
        ).scalar()
        if not live and not _completed_payments(conn, s["id"]):
            conn.execute(text("UPDATE dining_sessions SET status='closed', closed_at=now(), closed_by=:u WHERE id=:s"),
                         {"u": user["user_id"], "s": s["id"]})
            if s["table_id"]:
                conn.execute(text("UPDATE restaurant_tables SET status='available' WHERE id=:t AND status='occupied'"), {"t": s["table_id"]})
            closed = True
        _blog(conn, branch_id=it["branch_id"], session_id=s["id"], action="ITEM_VOID", user_id=user["user_id"],
              amount=part, reason=why,
              detail={"item_id": item_id, "name": it["name"], "quantity": q, "kitchen_status": it["status"], "table": s["table_name"]})
        return {"item_id": item_id, "voided_quantity": q, "amount": part, "session_closed": closed}
    return _run(work)


def _log_rows(conn, where, params):
    return [dict(x) for x in conn.execute(
        text("""
            SELECT l.id, l.session_id, l.action, l.amount, l.reason, l.detail, l.created_at,
                   u.full_name AS user_name, t.name AS table_name, ds.status AS session_status,
                   COALESCE((SELECT SUM(p.amount) FROM payments p WHERE p.dining_session_id=l.session_id AND p.status='completed'),0) AS paid_now
            FROM pos_mini_bill_log l
            LEFT JOIN users u ON u.id=l.user_id
            LEFT JOIN dining_sessions ds ON ds.id=l.session_id
            LEFT JOIN restaurant_tables t ON t.id=ds.table_id
            WHERE """ + where + " ORDER BY l.id DESC LIMIT 300"),
        params,
    ).mappings().all()]


@router.get(P + "/bill-log")
def mini_bill_log(branch_id: int, request: Request, business_date: Optional[str] = None, session_id: Optional[int] = None):
    """Nhật ký sửa / hủy món / hoàn / đổi cách thu / in lại: theo ngày hoặc theo 1 bill."""
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.history", branch_id=branch_id)
        if session_id:
            return _log_rows(conn, "l.branch_id=:b AND l.session_id=:s", {"b": branch_id, "s": session_id})
        d = business_date or datetime.now(branch_tz(conn, branch_id)).date().isoformat()
        return _log_rows(conn, "l.branch_id=:b AND (l.created_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date=CAST(:d AS date)",
                         {"b": branch_id, "d": d})
    return _run(work)


@router.get(P + "/sessions/{session_id}/bill")
def mini_bill_info(session_id: int, request: Request):
    """Cho màn chi tiết bill: các lần thu (còn hoàn được bao nhiêu), món (đã trả bao nhiêu), nhật ký, có sửa được không."""
    def work(conn):
        user = _auth(conn, request)
        s = _session(conn, session_id)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.history", branch_id=s["branch_id"])
        pays = _completed_payments(conn, session_id)
        sh = _ops._open_cashier_shift(conn, branch_id=s["branch_id"])
        for p in pays:
            p["in_shift"] = bool(sh and p["paid_at"] >= sh["opened_at"])
        done = _returned_qty(conn, session_id)
        items = _session_items(conn, session_id)
        for i in items:
            i["returned"] = done.get(i["id"], 0)
        return {"session": s, "payments": pays, "items": items, "shift_open": bool(sh),
                "log": _log_rows(conn, "l.session_id=:s", {"s": session_id})}
    return _run(work)


@router.get(P + "/kitchen-voids")
def mini_kitchen_voids(branch_id: int, request: Request):
    """Món vừa bị hủy trong 90 phút (bếp có thể đang làm) để màn Bếp hiện thẻ ĐÃ HỦY."""
    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        return _log_rows(conn, "l.branch_id=:b AND l.action='ITEM_VOID' AND l.created_at>now()-interval '90 minutes'"
                               " AND l.detail->>'kitchen_status' IN ('confirmed','preparing','ready')", {"b": branch_id})
    return _run(work)


# THIP_MINI_SERVED_V1: màn Bếp mục "Đã ra món" - món bếp đã ra trong ngày (chỉ đọc order_item_events gốc)
@router.get(P + "/kitchen-served")
def mini_kitchen_served(branch_id: int, request: Request):
    from zoneinfo import ZoneInfo

    def work(conn):
        user = _auth(conn, request)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
        tz = conn.execute(text("SELECT COALESCE(timezone,'Asia/Ho_Chi_Minh') FROM branches WHERE id=:b"),
                          {"b": branch_id}).scalar() or "Asia/Ho_Chi_Minh"
        ZoneInfo(tz)  # tên múi giờ hợp lệ
        return [dict(x) for x in conn.execute(text("""
            SELECT DISTINCT ON (oi.id) oi.id AS order_item_id, t.name AS table_name,
                   oi.product_name_snapshot AS product_name, oi.variant_name_snapshot AS variant_name,
                   oi.quantity, oi.note, oi.created_at, e.created_at AS served_at,
                   ROUND(EXTRACT(EPOCH FROM (e.created_at - oi.created_at))/60)::integer AS wait_minutes,
                   u.full_name AS user_name
            FROM order_item_events e
            JOIN order_items oi ON oi.id=e.order_item_id
            JOIN orders o ON o.id=oi.order_id
            JOIN dining_sessions ds ON ds.id=o.dining_session_id
            LEFT JOIN restaurant_tables t ON t.id=ds.table_id
            JOIN products p ON p.id=oi.product_id
            LEFT JOIN users u ON u.id=e.user_id
            WHERE o.branch_id=:b AND e.to_status='served' AND oi.status='served'
              AND COALESCE(p.production_station,'')<>''
              AND e.created_at >= (date_trunc('day', now() AT TIME ZONE :tz) AT TIME ZONE :tz)
            ORDER BY oi.id, e.created_at DESC
        """), {"b": branch_id, "tz": tz}).mappings().all()]
    rows = _run(work)
    rows["data"] = sorted(rows["data"], key=lambda r: r["served_at"], reverse=True)[:300]
    return rows


@router.post(P + "/sessions/{session_id}/reprint")
def mini_bill_reprint(session_id: int, request: Request):
    """Ghi 1 lần in lại; hóa đơn in ra có dòng BẢN IN LẠI lần N."""
    _client_guard(request)

    def work(conn):
        user = _auth(conn, request)
        s = _session(conn, session_id)
        require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=s["branch_id"])
        _blog(conn, branch_id=s["branch_id"], session_id=session_id, action="REPRINT", user_id=user["user_id"],
              detail={"table": s["table_name"]})
        n = conn.execute(text("SELECT COUNT(*) FROM pos_mini_bill_log WHERE session_id=:s AND action='REPRINT'"),
                         {"s": session_id}).scalar()
        return {"reprint": int(n)}
    return _run(work)


def log_reprint(conn, session_id, user_id):
    """Trang hóa đơn mở với ?reprint=1: ghi 1 lần in lại (cùng giao dịch với lúc dựng hóa đơn)."""
    s = _session(conn, session_id)
    _blog(conn, branch_id=s["branch_id"], session_id=session_id, action="REPRINT", user_id=user_id,
          detail={"table": s["table_name"]})


def receipt_marks(conn, session_id):
    """Cho trang hóa đơn: số lần in lại, số lần sửa, các khoản đã hoàn."""
    out = {"reprint": 0, "reopen": 0, "reopen_at": None, "refunds": []}
    if conn.execute(text("SELECT to_regclass('public.pos_mini_bill_log')")).scalar():
        m = conn.execute(
            text("""SELECT COUNT(*) FILTER (WHERE action='REPRINT') AS reprint, COUNT(*) FILTER (WHERE action='REOPEN') AS reopen,
                    MAX(created_at) FILTER (WHERE action='REOPEN') AS reopen_at
                    FROM pos_mini_bill_log WHERE session_id=:s"""), {"s": session_id}).mappings().one()
        out.update(reprint=int(m["reprint"]), reopen=int(m["reopen"]), reopen_at=m["reopen_at"])
    out["refunds"] = [dict(x) for x in conn.execute(
        text("SELECT amount, reason, method FROM pos_refunds WHERE dining_session_id=:s ORDER BY id"), {"s": session_id}
    ).mappings().all()]
    return out
