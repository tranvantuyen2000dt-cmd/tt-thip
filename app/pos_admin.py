"""THIP_POS_MODEL_V1 - trang quản trị THIP /pos/admin.

- Tạo quán theo mô hình TEA (Trà sữa) / PUB (Quán nhậu), thu tiền trước/sau theo quán.
- Danh sách quán + doanh thu hôm nay, sửa thông tin, khóa/mở quán, đặt lại PIN chủ quán.
- Người quản trị THIP (vai trò THIP_ADMIN cấp công ty, chỉ có quyền thip.admin).
Mã đăng nhập: chủ quán = mã quán (VD OCMINH); nhân viên = mã quán + B/TN/PV + số (OCMINHB01, OCMINHTN01).
Tất cả quán chung công ty 1 (đăng nhập web cố định organization_id=1); quyền tách theo chi nhánh.
"""
import json
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import text

from app.web_auth import revoke_all_sessions, set_web_pin
from app.web_pos_routes import _auth, _client_guard
from app.pos_mini_ext import _run, next_staff_code

router = APIRouter()
A = "/api/v1/webpos/sysadmin"
ORG = 1
MODELS = {"TEA": "Trà sữa", "PUB": "Quán nhậu"}
STATION = {"TEA": "Quầy pha", "PUB": "Bếp"}
CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{2,11}$")
PAGE = Path("/opt/thip/web/pos-admin/index.html")


@router.get("/pos/admin")
@router.get("/pos/admin/")
def pos_admin_page():
    return FileResponse(str(PAGE), headers={"Cache-Control": "no-cache"})


# ---------------------------------------------------------------- helpers
def _is_sysadmin(conn, user_id):
    return conn.execute(text("""
        SELECT EXISTS(SELECT 1 FROM user_roles ur
          JOIN role_permissions rp ON rp.role_id=ur.role_id JOIN permissions p ON p.id=rp.permission_id
          JOIN users u ON u.id=ur.user_id
          WHERE ur.user_id=:u AND ur.branch_id IS NULL AND p.code='thip.admin' AND u.status='active')
    """), {"u": user_id}).scalar()


def _sys(conn, request):
    user = _auth(conn, request)
    if not _is_sysadmin(conn, user["user_id"]):
        raise PermissionError("Chỉ người quản trị THIP mới vào được trang này.")
    return user


def _log(conn, user_id, action, store_id=None, detail=None):
    conn.execute(text("INSERT INTO pos_admin_log(user_id,store_id,action,detail) VALUES(:u,:s,:a,CAST(:d AS jsonb))"),
                 {"u": user_id, "s": store_id, "a": action, "d": json.dumps(detail or {}, ensure_ascii=False, default=str)})


def _clean(s, n=120):
    return re.sub(r"\s+", " ", s or "").strip()[:n]


def _phone(p):
    p = re.sub(r"[^0-9+]", "", p or "")
    if p and not re.fullmatch(r"\+?\d{9,12}", p):
        raise ValueError("Số điện thoại không hợp lệ.")
    return p or None


def _phone_free(conn, phone):
    """Đăng nhập nhận cả số điện thoại -> không cho 2 tài khoản đang dùng trùng số."""
    if phone and conn.execute(text("SELECT EXISTS(SELECT 1 FROM users WHERE organization_id=:o AND phone=:p AND status='active')"),
                              {"o": ORG, "p": phone}).scalar():
        raise ValueError(f"Số {phone} đã dùng cho tài khoản khác (đăng nhập bằng số điện thoại sẽ bị nhầm).")


def _new_user(conn, *, code, name, phone, pin):
    uid = conn.execute(text("INSERT INTO users(organization_id,full_name,phone,status) VALUES(:o,:n,:ph,'active') RETURNING id"),
                       {"o": ORG, "n": name, "ph": phone}).scalar()
    conn.execute(text("INSERT INTO employees(organization_id,user_id,employee_code,full_name,phone,status) VALUES(:o,:u,:c,:n,:ph,'active')"),
                 {"o": ORG, "u": uid, "c": code, "n": name, "ph": phone})
    set_web_pin(conn, actor_user_id=uid, target_user_id=uid, pin=pin)
    return uid


def _grant(conn, uid, role, branch_id):
    r = conn.execute(text("INSERT INTO user_roles(user_id,role_id,branch_id) SELECT :u,id,:b FROM roles WHERE organization_id=:o AND code=:r"),
                     {"u": uid, "b": branch_id, "o": ORG, "r": role})
    if r.rowcount != 1:
        raise ValueError(f"Hệ thống chưa có vai trò {role}.")


def _store(conn, store_id):
    s = conn.execute(text("""
        SELECT s.id, s.code, s.name, s.status, s.business_model, s.pay_mode, s.contact_phone,
               b.id AS branch_id, b.address
        FROM stores s JOIN LATERAL (SELECT * FROM branches WHERE store_id=s.id ORDER BY id LIMIT 1) b ON true
        WHERE s.id=:s AND s.organization_id=:o
    """), {"s": store_id, "o": ORG}).mappings().first()
    if not s:
        raise ValueError("Không tìm thấy quán.")
    return dict(s)


def _store_users(conn, store_id):
    """Tài khoản chỉ thuộc chi nhánh của quán này (không đụng người có vai trò ở nơi khác / cấp công ty)."""
    return [x for x in conn.execute(text("""
        SELECT ur.user_id FROM user_roles ur GROUP BY ur.user_id
        HAVING bool_and(ur.branch_id IS NOT NULL AND ur.branch_id IN (SELECT id FROM branches WHERE store_id=:s))
    """), {"s": store_id}).scalars().all()]


# ---------------------------------------------------------------- API
@router.get(A + "/me")
def sys_me(request: Request):
    return _run(lambda conn: {"user_id": _sys(conn, request)["user_id"]})


@router.get(A + "/stores")
def sys_stores(request: Request):
    def work(conn):
        _sys(conn, request)
        rows = conn.execute(text("""
            WITH br AS (SELECT DISTINCT ON (store_id) id, store_id, address, timezone FROM branches ORDER BY store_id, id)
            SELECT s.id, s.code, s.name, s.status, s.business_model, s.pay_mode, s.contact_phone, s.created_at,
                   br.id AS branch_id, br.address,
                   (SELECT e.full_name FROM employees e WHERE e.organization_id=s.organization_id AND e.employee_code=s.code) AS owner_name,
                   (SELECT COUNT(*) FROM restaurant_tables t WHERE t.branch_id=br.id AND t.code<>'TAKEAWAY') AS tables,
                   (SELECT COUNT(*) FROM products p WHERE p.store_id=s.id) AS products,
                   (SELECT COUNT(DISTINCT ur.user_id) FROM user_roles ur WHERE ur.branch_id=br.id) AS staff,
                   (SELECT COALESCE(SUM(p.amount),0) FROM payments p
                     WHERE p.branch_id=br.id AND p.status='completed'
                       AND p.paid_at >= (date_trunc('day', now() AT TIME ZONE br.timezone) AT TIME ZONE br.timezone)) AS today_sales,
                   (SELECT COUNT(DISTINCT p.dining_session_id) FROM payments p
                     WHERE p.branch_id=br.id AND p.status='completed'
                       AND p.paid_at >= (date_trunc('day', now() AT TIME ZONE br.timezone) AT TIME ZONE br.timezone)) AS today_bills,
                   (SELECT MAX(o.created_at) FROM orders o WHERE o.branch_id=br.id) AS last_order_at
            FROM stores s JOIN br ON br.store_id=s.id
            WHERE s.organization_id=:o ORDER BY s.id DESC
        """), {"o": ORG}).mappings().all()
        return [dict(x) for x in rows]
    return _run(work)


class StoreCreate(BaseModel):
    code: str
    name: str
    business_model: str
    pay_mode: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    tables: int = 0
    owner_name: str
    owner_phone: Optional[str] = None
    pin: str


@router.post(A + "/stores")
def sys_store_create(payload: StoreCreate, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        code = re.sub(r"\s+", "", payload.code or "").upper()
        if not CODE_RE.fullmatch(code):
            raise ValueError("Mã quán 3–12 ký tự, chữ không dấu và số, bắt đầu bằng chữ (VD OCMINH).")
        if code.startswith("THIPQT"):
            raise ValueError("Mã THIPQT… dành cho người quản trị.")
        model = (payload.business_model or "").upper()
        if model not in MODELS:
            raise ValueError("Chọn mô hình: Trà sữa hoặc Quán nhậu.")
        pay = payload.pay_mode or ("before" if model == "TEA" else "after")
        if pay not in ("before", "after"):
            raise ValueError("Cách thu tiền không hợp lệ.")
        name, owner = _clean(payload.name), _clean(payload.owner_name)
        if len(name) < 2 or len(owner) < 2:
            raise ValueError("Nhập tên quán và tên chủ quán.")
        n_tab = int(payload.tables or 0)
        if not 0 <= n_tab <= 200:
            raise ValueError("Số bàn 0–200.")
        phone, ophone = _phone(payload.phone), _phone(payload.owner_phone)
        if conn.execute(text("SELECT EXISTS(SELECT 1 FROM stores WHERE upper(code)=:c)"), {"c": code}).scalar():
            raise ValueError(f"Mã quán {code} đã có.")
        if conn.execute(text("SELECT EXISTS(SELECT 1 FROM employees WHERE organization_id=:o AND upper(employee_code)=:c)"),
                        {"o": ORG, "c": code}).scalar():
            raise ValueError(f"Mã {code} đang là mã đăng nhập của người khác.")
        _phone_free(conn, ophone)

        sid = conn.execute(text("""INSERT INTO stores(organization_id,name,code,status,business_model,pay_mode,contact_phone)
                                   VALUES(:o,:n,:c,'active',:m,:p,:ph) RETURNING id"""),
                           {"o": ORG, "n": name, "c": code, "m": model, "p": pay, "ph": phone}).scalar()
        bid = conn.execute(text("""INSERT INTO branches(store_id,name,code,address,timezone,status)
                                   VALUES(:s,:n,:c,:a,'Asia/Ho_Chi_Minh','active') RETURNING id"""),
                           {"s": sid, "n": name, "c": code + "01", "a": _clean(payload.address, 300) or None}).scalar()
        conn.execute(text("INSERT INTO warehouses(branch_id,name,code,warehouse_type,is_active) VALUES(:b,:n,:c,'main',true)"),
                     {"b": bid, "n": "Kho " + name, "c": code + "-MAIN"})
        # trạm bếp: Mini App gán món "làm ở bếp" vào BEP2 -> bật trạm 2, đặt tên theo mô hình
        conn.execute(text("""INSERT INTO pos_kitchen_routing_settings(branch_id,enabled,station1_active,station2_name,station2_active,
                                station3_active,station4_active,updated_by) VALUES(:b,true,false,:st,true,false,false,:u)"""),
                     {"b": bid, "st": STATION[model], "u": user["user_id"]})
        conn.execute(text("""INSERT INTO pos_print_settings(branch_id,receipt_width_mm,receipt_auto_open,kitchen_mode,updated_by)
                             VALUES(:b,80,true,'BROWSER',:u)"""), {"b": bid, "u": user["user_id"]})
        conn.execute(text("""INSERT INTO restaurant_tables(branch_id,name,code,qr_token,status)
                             VALUES(:b,'Mang đi','TAKEAWAY',replace(gen_random_uuid()::text,'-',''),'available')"""), {"b": bid})  # THIP_POS13_V1
        if n_tab:
            conn.execute(text("""INSERT INTO restaurant_tables(branch_id,name,code,qr_token,status)
                                 SELECT :b,'Bàn '||g,:c||'-B'||g,replace(gen_random_uuid()::text,'-',''),'available'
                                 FROM generate_series(1,:n) g"""), {"b": bid, "c": code, "n": n_tab})
        uid = _new_user(conn, code=code, name=owner, phone=ophone, pin=payload.pin)
        _grant(conn, uid, "MANAGER", bid)
        _log(conn, user["user_id"], "STORE_CREATE", sid,
             {"code": code, "name": name, "model": model, "pay_mode": pay, "tables": n_tab, "owner_user_id": uid})
        return {"store_id": sid, "branch_id": bid, "code": code, "name": name, "business_model": model,
                "pay_mode": pay, "tables": n_tab, "owner_code": code, "owner_name": owner}
    return _run(work)


class StoreEdit(BaseModel):
    name: Optional[str] = None
    business_model: Optional[str] = None
    pay_mode: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None


@router.patch(A + "/stores/{store_id}")
def sys_store_edit(store_id: int, payload: StoreEdit, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        s = _store(conn, store_id)
        f = payload.model_dump(exclude_unset=True)
        upd = {}
        if "name" in f:
            if len(_clean(f["name"])) < 2:
                raise ValueError("Tên quán không hợp lệ.")
            upd["name"] = _clean(f["name"])
        if "business_model" in f:
            if (f["business_model"] or "").upper() not in MODELS:
                raise ValueError("Mô hình không hợp lệ.")
            upd["business_model"] = f["business_model"].upper()
        if "pay_mode" in f:
            if f["pay_mode"] not in ("before", "after"):
                raise ValueError("Cách thu tiền không hợp lệ.")
            upd["pay_mode"] = f["pay_mode"]
        if "phone" in f:
            upd["contact_phone"] = _phone(f["phone"])
        for k, v in upd.items():
            conn.execute(text(f"UPDATE stores SET {k}=:v WHERE id=:s"), {"v": v, "s": store_id})
        if "name" in upd:
            conn.execute(text("UPDATE branches SET name=:v WHERE id=:b"), {"v": upd["name"], "b": s["branch_id"]})
        if "address" in f:
            conn.execute(text("UPDATE branches SET address=:v WHERE id=:b"), {"v": _clean(f["address"], 300) or None, "b": s["branch_id"]})
        if "business_model" in upd:
            conn.execute(text("UPDATE pos_kitchen_routing_settings SET station2_name=:n WHERE branch_id=:b"),
                         {"n": STATION[upd["business_model"]], "b": s["branch_id"]})
        _log(conn, user["user_id"], "STORE_EDIT", store_id,
             {"before": {k: s.get(k) for k in ("name", "business_model", "pay_mode", "contact_phone", "address")}, "after": f})
        return _store(conn, store_id)
    return _run(work)


class Active(BaseModel):
    active: bool


@router.post(A + "/stores/{store_id}/status")
def sys_store_status(store_id: int, payload: Active, request: Request):
    """Khóa quán: mọi tài khoản chỉ thuộc quán này bị khóa + đăng xuất; Mở: mở lại đúng những tài khoản lần khóa gần nhất đã khóa."""
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        s = _store(conn, store_id)
        if payload.active:
            if s["status"] == "active":
                raise ValueError("Quán đang hoạt động.")
            last = conn.execute(text("SELECT detail FROM pos_admin_log WHERE store_id=:s AND action='STORE_LOCK' ORDER BY id DESC LIMIT 1"),
                                {"s": store_id}).scalar() or {}
            ids = [int(x) for x in last.get("user_ids", [])]
            if ids:
                conn.execute(text("UPDATE users SET status='active' WHERE id = ANY(:ids)"), {"ids": ids})
                conn.execute(text("UPDATE employees SET status='active' WHERE user_id = ANY(:ids)"), {"ids": ids})
            conn.execute(text("UPDATE stores SET status='active' WHERE id=:s"), {"s": store_id})
            _log(conn, user["user_id"], "STORE_UNLOCK", store_id, {"user_ids": ids})
            return {"store_id": store_id, "status": "active", "users": len(ids)}
        if s["status"] != "active":
            raise ValueError("Quán đã bị khóa.")
        ids = [u for u in _store_users(conn, store_id)
               if conn.execute(text("SELECT status FROM users WHERE id=:u"), {"u": u}).scalar() == "active"]
        if ids:
            conn.execute(text("UPDATE users SET status='inactive' WHERE id = ANY(:ids)"), {"ids": ids})
            conn.execute(text("UPDATE employees SET status='inactive' WHERE user_id = ANY(:ids)"), {"ids": ids})
            for u in ids:
                revoke_all_sessions(conn, actor_user_id=u, target_user_id=u)
        conn.execute(text("UPDATE stores SET status='locked' WHERE id=:s"), {"s": store_id})
        _log(conn, user["user_id"], "STORE_LOCK", store_id, {"user_ids": ids})
        return {"store_id": store_id, "status": "locked", "users": len(ids)}
    return _run(work)


class Pin(BaseModel):
    pin: str


@router.post(A + "/stores/{store_id}/owner-pin")
def sys_owner_pin(store_id: int, payload: Pin, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        s = _store(conn, store_id)
        uid = conn.execute(text("SELECT user_id FROM employees WHERE organization_id=:o AND upper(employee_code)=upper(:c)"),
                           {"o": ORG, "c": s["code"]}).scalar()
        if not uid or uid not in _store_users(conn, store_id):
            raise ValueError(f"Không tìm thấy tài khoản chủ quán {s['code']}.")
        set_web_pin(conn, actor_user_id=uid, target_user_id=uid, pin=payload.pin)
        revoke_all_sessions(conn, actor_user_id=uid, target_user_id=uid)
        _log(conn, user["user_id"], "OWNER_PIN", store_id, {"user_id": uid})
        return {"owner_code": s["code"]}
    return _run(work)


@router.get(A + "/stores/{store_id}/log")
def sys_store_log(store_id: int, request: Request):
    def work(conn):
        _sys(conn, request)
        return [dict(x) for x in conn.execute(text("""
            SELECT l.id, l.action, l.detail, l.created_at, u.full_name AS user_name
            FROM pos_admin_log l LEFT JOIN users u ON u.id=l.user_id WHERE l.store_id=:s ORDER BY l.id DESC LIMIT 50
        """), {"s": store_id}).mappings().all()]
    return _run(work)


# ---------------------------------------------------------------- người quản trị
@router.get(A + "/admins")
def sys_admins(request: Request):
    def work(conn):
        me = _sys(conn, request)
        rows = conn.execute(text("""
            SELECT u.id AS user_id, u.full_name, u.phone, u.status, e.employee_code, string_agg(DISTINCT r.code, ',') AS roles
            FROM user_roles ur JOIN roles r ON r.id=ur.role_id JOIN users u ON u.id=ur.user_id
            LEFT JOIN employees e ON e.user_id=u.id
            WHERE ur.branch_id IS NULL AND r.organization_id=:o AND r.code IN ('OWNER','THIP_ADMIN')
            GROUP BY u.id, u.full_name, u.phone, u.status, e.employee_code ORDER BY u.status, u.id
        """), {"o": ORG}).mappings().all()
        return [dict(x, me=(x["user_id"] == me["user_id"])) for x in rows]
    return _run(work)


class AdminCreate(BaseModel):
    full_name: str
    phone: Optional[str] = None
    pin: str


@router.post(A + "/admins")
def sys_admin_create(payload: AdminCreate, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        name, phone = _clean(payload.full_name), _phone(payload.phone)
        if len(name) < 2:
            raise ValueError("Nhập họ tên.")
        _phone_free(conn, phone)
        code = next_staff_code(conn, ORG, "THIPQT")
        uid = _new_user(conn, code=code, name=name, phone=phone, pin=payload.pin)
        _grant(conn, uid, "THIP_ADMIN", None)
        _log(conn, user["user_id"], "ADMIN_CREATE", None, {"user_id": uid, "code": code, "name": name})
        return {"user_id": uid, "employee_code": code, "full_name": name}
    return _run(work)


def _admin_target(conn, uid, me):
    if uid == me:
        raise ValueError("Không tự khóa / đổi PIN chính mình ở đây.")
    roles = conn.execute(text("SELECT r.code, ur.branch_id FROM user_roles ur JOIN roles r ON r.id=ur.role_id WHERE ur.user_id=:u"),
                         {"u": uid}).mappings().all()
    if not roles or any(r["code"] != "THIP_ADMIN" or r["branch_id"] is not None for r in roles):
        raise PermissionError("Chỉ khóa / đổi PIN được người quản trị THIP (không đụng chủ hệ thống).")


@router.post(A + "/admins/{user_id}/status")
def sys_admin_status(user_id: int, payload: Active, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        _admin_target(conn, user_id, user["user_id"])
        st = "active" if payload.active else "inactive"
        conn.execute(text("UPDATE users SET status=:s WHERE id=:u"), {"s": st, "u": user_id})
        conn.execute(text("UPDATE employees SET status=:s WHERE user_id=:u"), {"s": st, "u": user_id})
        if not payload.active:
            revoke_all_sessions(conn, actor_user_id=user_id, target_user_id=user_id)
        _log(conn, user["user_id"], "ADMIN_STATUS", None, {"user_id": user_id, "status": st})
        return {"user_id": user_id, "status": st}
    return _run(work)


@router.post(A + "/admins/{user_id}/pin")
def sys_admin_pin(user_id: int, payload: Pin, request: Request):
    _client_guard(request)

    def work(conn):
        user = _sys(conn, request)
        _admin_target(conn, user_id, user["user_id"])
        set_web_pin(conn, actor_user_id=user_id, target_user_id=user_id, pin=payload.pin)
        revoke_all_sessions(conn, actor_user_id=user_id, target_user_id=user_id)
        _log(conn, user["user_id"], "ADMIN_PIN", None, {"user_id": user_id})
        return {"user_id": user_id}
    return _run(work)
