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
STAFF_ROLES = {"CASHIER": "Thu ngân", "STAFF": "Phục vụ"}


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
                       bool_and(r.code IN ('CASHIER','STAFF') AND ur.branch_id=:b) AS manageable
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
            raise ValueError("Vai trò chỉ được Thu ngân hoặc Phục vụ.")
        phone = (payload.phone or "").strip() or None
        br = conn.execute(
            text("SELECT b.code, s.organization_id FROM branches b JOIN stores s ON s.id=b.store_id WHERE b.id=:b"),
            {"b": payload.branch_id},
        ).mappings().one()
        prefix = re.sub(r"[^A-Z0-9]", "", (br["code"] or "CN").upper()) + "-NV"
        n = conn.execute(
            text("SELECT COUNT(*) FROM employees WHERE employee_code LIKE :p"), {"p": prefix + "%"}
        ).scalar() + 1
        while conn.execute(text("SELECT EXISTS(SELECT 1 FROM employees WHERE employee_code=:c)"),
                           {"c": f"{prefix}{n:02d}"}).scalar():
            n += 1
        code = f"{prefix}{n:02d}"
        uid = conn.execute(
            text("INSERT INTO users(organization_id,full_name,phone,status) VALUES(:o,:n,:ph,'active') RETURNING id"),
            {"o": br["organization_id"], "n": name, "ph": phone},
        ).scalar()
        conn.execute(
            text("INSERT INTO employees(organization_id,user_id,employee_code,full_name,phone,status) VALUES(:o,:u,:c,:n,:ph,'active')"),
            {"o": br["organization_id"], "u": uid, "c": code, "n": name, "ph": phone},
        )
        conn.execute(
            text("INSERT INTO user_roles(user_id,role_id,branch_id) SELECT :u, id, :b FROM roles WHERE code=:r AND organization_id=:o"),
            {"u": uid, "b": payload.branch_id, "r": role, "o": br["organization_id"]},
        )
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
