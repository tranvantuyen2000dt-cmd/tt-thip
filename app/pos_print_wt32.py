"""THIP_PRINT_WT32_V1 - in bill POS qua bo WT32 (Wi-Fi ra thip.vn, dây LAN thẳng vào máy in ITP5 cổng 9100).

Hợp đồng chung với firmware: patches/ocminh/wt32/DAC-TA-WT32-POS.md (mục 2).
- API cho bo (Bearer token, chỉ lưu SHA-256): /enroll, /heartbeat, /jobs/{id}, /jobs/{id}/result
- API cho POS (cookie phiên POS): mã ghép, danh sách bo, cấu hình máy in, kiểm tra kết nối, in thử, in bill, gỡ bo
Máy chủ dựng sẵn byte ESC/POS (pos_print_render), bo chỉ chuyển nguyên khối sang cổng 9100.
"""
import hashlib
import re
import secrets
import threading
import time
import uuid
from ipaddress import IPv4Address, IPv4Network
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

import app.payment_print_v1 as pp
from app.web_auth import require_permission
from app.web_pos_routes import _auth, _client_guard, engine
from app.pos_mini_ext import _run, _require_manager, receipt_marks, log_reprint, _logo_path
from app import pos_print_render as R

router = APIRouter()
A = "/api/v1/webpos/print-pairing"
OFFLINE_S = 20
CODE_TTL_S = 600
PROBE_TTL_S = 120
JOB_QUEUE_TTL_S = 45
JOB_SENT_TTL_S = 60
MAX_JOB = 512 * 1024
DEV_RE = re.compile(r"^[0-9a-f]{12}$")
CODE_RE = re.compile(r"^[0-9A-F]{12}$")
TOK_RE = re.compile(r"^[0-9a-f]{64}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ERRORS = {"PRINTER_UNREACHABLE", "PRINTER_TIMEOUT", "DOWNLOAD_FAILED", "TOO_LARGE", "NO_PRINTER_CONFIG", "OTHER"}


def _h(s):
    return hashlib.sha256(s.encode()).hexdigest()


def _ms(dt):
    return int(dt.timestamp() * 1000) if dt else None


# ------------------------------------------------------------- rate limit (RAM, theo tiến trình)
_rl, _rl_lock = {}, threading.Lock()


def _limited(key, n, per_s):
    now = time.time()
    with _rl_lock:
        q = [t for t in _rl.get(key, []) if now - t < per_s]
        if len(q) >= n:
            _rl[key] = q
            return True
        q.append(now)
        _rl[key] = q
        if len(_rl) > 5000:
            for k in list(_rl)[:1000]:
                _rl.pop(k, None)
    return False


def _ip(request):
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "?")


def _j(status, body):
    return JSONResponse(status_code=status, content=body, headers={"Cache-Control": "no-store"})


# ============================================================= API cho bo WT32
def _device_auth(conn, request, device_id=None):
    m = re.fullmatch(r"Bearer ([0-9a-f]{64})", request.headers.get("authorization", ""))
    if not m:
        return None
    d = conn.execute(text("SELECT * FROM pos_wt32_devices WHERE token_hash=:t AND revoked_at IS NULL"),
                     {"t": _h(m.group(1))}).mappings().first()
    if not d or (device_id is not None and d["device_id"] != device_id):
        return None
    return dict(d)


async def _body(request):
    try:
        b = await request.json()
        return b if isinstance(b, dict) else None
    except Exception:
        return None


@router.post(A + "/enroll")
async def dev_enroll(request: Request):
    b = await _body(request)
    if b is None:
        return _j(400, {"detail": "JSON không hợp lệ"})
    dev = str(b.get("deviceId") or "")
    code = str(b.get("code") or "").upper()
    tok = str(b.get("deviceToken") or "")
    fw = str(b.get("firmware") or "")[:40]
    if not (DEV_RE.match(dev) and CODE_RE.match(code) and TOK_RE.match(tok)):
        return _j(400, {"detail": "Sai định dạng deviceId / code / deviceToken"})
    if _limited("en-ip:" + _ip(request), 20, 600) or _limited("en-dev:" + dev, 10, 600):
        return _j(429, {"detail": "Thử quá nhiều lần, đợi vài phút"})
    with engine.begin() as conn:
        c = conn.execute(text("SELECT * FROM pos_wt32_pair_codes WHERE code_hash=:h FOR UPDATE"), {"h": _h(code)}).mappings().first()
        if not c or c["expires_at"] <= conn.execute(text("SELECT now()")).scalar():
            return _j(410, {"detail": "Mã ghép không tồn tại hoặc đã hết hạn"})
        th = _h(tok)
        if c["used_device_id"]:
            if c["used_device_id"] == dev and c["used_token_hash"] == th:
                return _j(200, {"deviceId": dev})
            return _j(409, {"detail": "Mã đã dùng cho bo khác"})
        old = conn.execute(text("SELECT * FROM pos_wt32_devices WHERE device_id=:d FOR UPDATE"), {"d": dev}).mappings().first()
        if old and old["revoked_at"] is None and old["branch_id"] != c["branch_id"]:
            return _j(409, {"detail": "Bo đang thuộc quán khác, quán đó phải Gỡ thiết bị trước"})
        if old:
            same = old["branch_id"] == c["branch_id"]
            conn.execute(text("""
                UPDATE pos_wt32_devices SET branch_id=:b, token_hash=:t, firmware=:f, revoked_at=NULL, last_seen=NULL,
                  eth_link=NULL, printer_reachable=NULL, dev_cfg_ver=NULL, created_by=:u, created_at=now(),
                  printer_ip=CASE WHEN :same THEN printer_ip END, local_ip=CASE WHEN :same THEN local_ip END,
                  cfg_ver=cfg_ver+1
                WHERE device_id=:d"""), {"b": c["branch_id"], "t": th, "f": fw, "u": c["created_by"], "same": same, "d": dev})
            conn.execute(text("UPDATE pos_wt32_jobs SET status='CANCELLED' WHERE device_id=:d AND status IN ('QUEUED','SENT')"), {"d": dev})
        else:
            conn.execute(text("INSERT INTO pos_wt32_devices(device_id,branch_id,token_hash,firmware,created_by) VALUES(:d,:b,:t,:f,:u)"),
                         {"d": dev, "b": c["branch_id"], "t": th, "f": fw, "u": c["created_by"]})
        conn.execute(text("UPDATE pos_wt32_pair_codes SET used_device_id=:d, used_token_hash=:t, used_at=now() WHERE id=:i"),
                     {"d": dev, "t": th, "i": c["id"]})
    return _j(201, {"deviceId": dev})


def _expire_jobs(conn, dev):
    conn.execute(text(f"""UPDATE pos_wt32_jobs SET status='EXPIRED', done_at=now()
        WHERE device_id=:d AND status='QUEUED' AND created_at < now() - interval '{JOB_QUEUE_TTL_S} seconds'"""), {"d": dev})
    conn.execute(text(f"""UPDATE pos_wt32_jobs SET status='FAILED', error='NO_RESULT', done_at=now()
        WHERE device_id=:d AND status='SENT' AND fetched_at < now() - interval '{JOB_SENT_TTL_S} seconds'"""), {"d": dev})


def _int(v, lo, hi):
    try:
        v = int(v)
        return v if lo <= v <= hi else None
    except Exception:
        return None


@router.post(A + "/heartbeat")
async def dev_heartbeat(request: Request):
    b = await _body(request)
    if b is None:
        return _j(400, {"detail": "JSON không hợp lệ"})
    with engine.begin() as conn:
        d = _device_auth(conn, request, str(b.get("deviceId") or ""))
        if not d:
            return _j(401, {"detail": "Token không hợp lệ hoặc bo đã bị gỡ"})
        eth = b.get("ethLink", b.get("printerLink"))
        reach = b.get("printerReachable")
        conn.execute(text("""
            UPDATE pos_wt32_devices SET last_seen=now(), firmware=COALESCE(:f, firmware), eth_link=:e, printer_reachable=:r,
              dev_cfg_ver=:cv, rssi=:rs, free_heap=:fh, uptime=:up WHERE id=:id"""),
                     {"f": (str(b["firmware"])[:40] if b.get("firmware") else None),
                      "e": eth if isinstance(eth, bool) else None, "r": reach if isinstance(reach, bool) else None,
                      "cv": _int(b.get("cfgVer"), 0, 2**31 - 1), "rs": _int(b.get("rssi"), -150, 0),
                      "fh": _int(b.get("freeHeap"), 0, 2**31 - 1), "up": _int(b.get("uptime"), 0, 2**62), "id": d["id"]})
        ack = str(b.get("probeAck") or "")
        if UUID_RE.match(ack):
            conn.execute(text(f"""UPDATE pos_wt32_probes SET acked_at=now() WHERE id=CAST(:p AS uuid) AND device_id=:d
                AND acked_at IS NULL AND created_at > now() - interval '{PROBE_TTL_S} seconds'"""), {"p": ack, "d": d["device_id"]})
        _expire_jobs(conn, d["device_id"])
        probe = conn.execute(text(f"""SELECT id::text FROM pos_wt32_probes WHERE device_id=:d AND acked_at IS NULL
            AND created_at > now() - interval '{PROBE_TTL_S} seconds' ORDER BY created_at LIMIT 1"""), {"d": d["device_id"]}).scalar()
        job = conn.execute(text("""SELECT id::text FROM pos_wt32_jobs WHERE device_id=:d AND status='QUEUED'
            ORDER BY created_at LIMIT 1"""), {"d": d["device_id"]}).scalar()
        watch = d["watch_until"] is not None and d["watch_until"] > conn.execute(text("SELECT now()")).scalar()
        printer = None
        if d["printer_ip"] and _int(b.get("cfgVer"), 0, 2**31 - 1) != d["cfg_ver"]:
            printer = {"cfgVer": d["cfg_ver"], "link": d["printer_link"], "ip": d["printer_ip"], "port": d["printer_port"],
                       "localIp": d["local_ip"], "mask": d["mask"]}
    return _j(200, {"probeId": probe or "", "jobId": job or "", "next": 1 if (probe or job or watch) else 3, "printer": printer})


@router.get(A + "/jobs/{job_id}")
def dev_job_get(job_id: str, request: Request):
    if not UUID_RE.match(job_id):
        return _j(404, {"detail": "Không có lệnh in"})
    with engine.begin() as conn:
        d = _device_auth(conn, request)
        if not d:
            return _j(401, {"detail": "Token không hợp lệ"})
        _expire_jobs(conn, d["device_id"])
        j = conn.execute(text("SELECT id, status, payload FROM pos_wt32_jobs WHERE id=CAST(:j AS uuid) AND device_id=:d FOR UPDATE"),
                         {"j": job_id, "d": d["device_id"]}).mappings().first()
        if not j:
            return _j(404, {"detail": "Không có lệnh in"})
        if j["status"] not in ("QUEUED", "SENT"):
            return _j(410, {"detail": f"Lệnh in đã {j['status']}"})
        conn.execute(text("UPDATE pos_wt32_jobs SET status='SENT', fetched_at=COALESCE(fetched_at, now()) WHERE id=:i"), {"i": j["id"]})
        data = bytes(j["payload"])
    return Response(content=data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


@router.post(A + "/jobs/{job_id}/result")
async def dev_job_result(job_id: str, request: Request):
    b = await _body(request)
    if b is None or not UUID_RE.match(job_id):
        return _j(400, {"detail": "Sai định dạng"})
    with engine.begin() as conn:
        d = _device_auth(conn, request)
        if not d:
            return _j(401, {"detail": "Token không hợp lệ"})
        ok = b.get("ok") is True
        err = None if ok else (str(b.get("error") or "OTHER") if str(b.get("error") or "OTHER") in ERRORS else "OTHER")
        r = conn.execute(text("""UPDATE pos_wt32_jobs SET status=:s, error=:e, done_at=now()
            WHERE id=CAST(:j AS uuid) AND device_id=:d AND status IN ('QUEUED','SENT')"""),
                         {"s": "DONE" if ok else "FAILED", "e": err, "j": job_id, "d": d["device_id"]})
        if r.rowcount == 0 and not conn.execute(text("SELECT 1 FROM pos_wt32_jobs WHERE id=CAST(:j AS uuid) AND device_id=:d"),
                                                {"j": job_id, "d": d["device_id"]}).scalar():
            return _j(404, {"detail": "Không có lệnh in"})
    return _j(200, {})


# ============================================================= API cho POS
def _view(conn, request, branch_id):
    user = _auth(conn, request)
    require_permission(conn, user_id=user["user_id"], permission_code="pos.view", branch_id=branch_id)
    return user


def _mgr(conn, request, branch_id):
    user = _auth(conn, request)
    _require_manager(conn, user["user_id"], branch_id)
    return user


def _dev_of_branch(conn, device_id, branch_id, lock=False):
    d = conn.execute(text("SELECT * FROM pos_wt32_devices WHERE device_id=:d AND branch_id=:b AND revoked_at IS NULL"
                          + (" FOR UPDATE" if lock else "")), {"d": device_id, "b": branch_id}).mappings().first()
    if not d:
        raise ValueError("Không tìm thấy bo WT32 của quán này.")
    return dict(d)


def _online(conn, d):
    return bool(d["last_seen"]) and conn.execute(
        text(f"SELECT :t > now() - interval '{OFFLINE_S} seconds'"), {"t": d["last_seen"]}).scalar()


class BranchOnly(BaseModel):
    branch_id: int


@router.post(A + "/codes")
def pos_code(payload: BranchOnly, request: Request, response: Response):
    _client_guard(request)

    def work(conn):
        user = _mgr(conn, request, payload.branch_id)
        if _limited(f"code-u:{user['user_id']}", 10, 600):
            raise HTTPException(429, "Tạo mã quá nhiều, đợi vài phút.")
        code = secrets.token_hex(6).upper()
        exp = conn.execute(text(f"""INSERT INTO pos_wt32_pair_codes(code_hash,branch_id,expires_at,created_by)
            VALUES(:h,:b,now()+interval '{CODE_TTL_S} seconds',:u) RETURNING expires_at"""),
                           {"h": _h(code), "b": payload.branch_id, "u": user["user_id"]}).scalar()
        response.status_code = 201
        return {"code": code, "expiresAt": _ms(exp), "ttl": CODE_TTL_S}
    return _run(work)


def _dev_out(conn, d):
    probe = conn.execute(text(f"""SELECT id::text, acked_at, created_at > now() - interval '{PROBE_TTL_S} seconds' AS alive
        FROM pos_wt32_probes WHERE device_id=:d ORDER BY created_at DESC LIMIT 1"""), {"d": d["device_id"]}).mappings().first()
    pst = None
    if probe:
        pst = {"id": probe["id"], "state": "ACKNOWLEDGED" if probe["acked_at"] else ("PENDING" if probe["alive"] else "EXPIRED")}
    last = conn.execute(text("""SELECT id::text, kind, status, error, created_at FROM pos_wt32_jobs WHERE device_id=:d
        ORDER BY created_at DESC LIMIT 1"""), {"d": d["device_id"]}).mappings().first()
    return {"deviceId": d["device_id"], "name": d["name"], "firmware": d["firmware"], "lastSeen": _ms(d["last_seen"]),
            "online": _online(conn, d), "ethLink": d["eth_link"], "printerReachable": d["printer_reachable"],
            "printerLink": d["printer_link"], "printerIp": d["printer_ip"], "printerPort": d["printer_port"], "localIp": d["local_ip"], "mask": d["mask"],
            "cfgVer": d["cfg_ver"], "cfgSynced": d["printer_ip"] is not None and d["dev_cfg_ver"] == d["cfg_ver"],
            "useForBill": d["use_for_bill"], "rssi": d["rssi"], "probe": pst,
            "lastJob": ({**dict(last), "created_at": _ms(last["created_at"])} if last else None)}


@router.get(A + "/devices")
def pos_devices(branch_id: int, request: Request, watch: int = 0):
    def work(conn):
        _view(conn, request, branch_id)
        if watch:
            conn.execute(text("UPDATE pos_wt32_devices SET watch_until=now()+interval '60 seconds' WHERE branch_id=:b AND revoked_at IS NULL"),
                         {"b": branch_id})
        rows = conn.execute(text("SELECT * FROM pos_wt32_devices WHERE branch_id=:b AND revoked_at IS NULL ORDER BY id"),
                            {"b": branch_id}).mappings().all()
        return {"devices": [_dev_out(conn, dict(r)) for r in rows]}
    return _run(work)


class DevCfg(BaseModel):
    branch_id: int
    name: Optional[str] = None
    printer_ip: Optional[str] = None
    printer_port: int = 9100
    printer_link: str = "ETH"
    local_ip: Optional[str] = None
    mask: str = "255.255.255.0"
    use_for_bill: bool = True


def _ipv4(s, what):
    try:
        return IPv4Address(str(s).strip())
    except Exception:
        raise ValueError(f"{what} không hợp lệ (dạng 192.168.1.87).")


@router.patch(A + "/devices/{device_id}")
def pos_dev_cfg(device_id: str, payload: DevCfg, request: Request):
    _client_guard(request)

    def work(conn):
        user = _mgr(conn, request, payload.branch_id)
        d = _dev_of_branch(conn, device_id, payload.branch_id, lock=True)
        name = re.sub(r"\s+", " ", payload.name or d["name"]).strip()[:60] or "Máy in quầy"
        pip = _ipv4(payload.printer_ip, "IP máy in")
        try:
            net = IPv4Network(f"{pip}/{payload.mask}", strict=False)
        except Exception:
            raise ValueError("Subnet mask không hợp lệ.")
        if net.prefixlen < 16 or net.prefixlen > 30:
            raise ValueError("Subnet mask phải từ /16 tới /30 (thường là 255.255.255.0).")
        if pip in (net.network_address, net.broadcast_address):
            raise ValueError("IP máy in không dùng được trong dải này.")
        if not (1 <= payload.printer_port <= 65535):
            raise ValueError("Cổng không hợp lệ (thường là 9100).")
        link = (payload.printer_link or "ETH").upper()
        if link not in ("ETH", "WIFI"):
            raise ValueError("Kiểu kết nối máy in phải là ETH (dây LAN) hoặc WIFI.")
        lip = None
        if link == "ETH":
            if payload.local_ip:
                lip = _ipv4(payload.local_ip, "IP của bo")
            else:
                lip = IPv4Address(int(net.network_address) + 250) if net.num_addresses > 252 else net.broadcast_address - 1
                if lip == pip:
                    lip = lip + 1
            if lip not in net or lip in (net.network_address, net.broadcast_address):
                raise ValueError("IP của bo phải cùng dải với IP máy in.")
            if lip == pip:
                raise ValueError("IP của bo phải khác IP máy in.")
        conn.execute(text("""UPDATE pos_wt32_devices SET name=:n, printer_link=:lk, printer_ip=:ip, printer_port=:pt, local_ip=:l,
            mask=:m, use_for_bill=:u, cfg_ver=cfg_ver+1 WHERE id=:id"""),
                     {"n": name, "lk": link, "ip": str(pip), "pt": payload.printer_port, "l": str(lip) if lip else None,
                      "m": str(net.netmask), "u": payload.use_for_bill, "id": d["id"]})
        return _dev_out(conn, _dev_of_branch(conn, device_id, payload.branch_id))
    return _run(work)


@router.post(A + "/devices/{device_id}/probes")
def pos_probe(device_id: str, payload: BranchOnly, request: Request, response: Response):
    _client_guard(request)

    def work(conn):
        user = _mgr(conn, request, payload.branch_id)
        d = _dev_of_branch(conn, device_id, payload.branch_id, lock=True)
        if not _online(conn, d):
            raise HTTPException(409, "Bo WT32 đang mất kết nối với thip.vn.")
        old = conn.execute(text(f"""SELECT id::text FROM pos_wt32_probes WHERE device_id=:d AND acked_at IS NULL
            AND created_at > now() - interval '{PROBE_TTL_S} seconds' ORDER BY created_at LIMIT 1"""), {"d": device_id}).scalar()
        pid = old or str(uuid.uuid4())
        if not old:
            conn.execute(text("INSERT INTO pos_wt32_probes(id,device_id,created_by) VALUES(CAST(:p AS uuid),:d,:u)"),
                         {"p": pid, "d": device_id, "u": user["user_id"]})
        conn.execute(text("UPDATE pos_wt32_devices SET watch_until=now()+interval '60 seconds' WHERE id=:i"), {"i": d["id"]})
        response.status_code = 202
        return {"id": pid}
    return _run(work)


def _queue(conn, d, kind, payload, user_id, session_id=None):
    if len(payload) > MAX_JOB:
        raise ValueError("Bill quá dài để in qua WT32.")
    jid = str(uuid.uuid4())
    conn.execute(text("""INSERT INTO pos_wt32_jobs(id,device_id,branch_id,kind,session_id,payload,created_by)
        VALUES(CAST(:j AS uuid),:d,:b,:k,:s,:p,:u)"""),
                 {"j": jid, "d": d["device_id"], "b": d["branch_id"], "k": kind, "s": session_id, "p": payload, "u": user_id})
    conn.execute(text("UPDATE pos_wt32_devices SET watch_until=now()+interval '30 seconds' WHERE id=:i"), {"i": d["id"]})
    return jid


def _store_of_branch(conn, branch_id):
    return conn.execute(text("SELECT s.id, s.name FROM branches b JOIN stores s ON s.id=b.store_id WHERE b.id=:b"),
                        {"b": branch_id}).mappings().first()


@router.post(A + "/devices/{device_id}/test-print")
def pos_test_print(device_id: str, payload: BranchOnly, request: Request, response: Response):
    _client_guard(request)

    def work(conn):
        user = _mgr(conn, request, payload.branch_id)
        d = _dev_of_branch(conn, device_id, payload.branch_id, lock=True)
        if not d["printer_ip"]:
            raise ValueError("Nhập IP máy in trước rồi mới in thử.")
        if not _online(conn, d):
            raise HTTPException(409, "Bo WT32 đang mất kết nối với thip.vn.")
        st = _store_of_branch(conn, payload.branch_id)
        data = R.escpos(R.test_image(device_id, d["printer_ip"], d["printer_port"], st["name"] if st else ""))
        response.status_code = 202
        return {"jobId": _queue(conn, d, "TEST", data, user["user_id"])}
    return _run(work)


@router.post(A + "/devices/{device_id}/revoke")
def pos_revoke(device_id: str, payload: BranchOnly, request: Request):
    _client_guard(request)

    def work(conn):
        _mgr(conn, request, payload.branch_id)
        d = _dev_of_branch(conn, device_id, payload.branch_id, lock=True)
        conn.execute(text("UPDATE pos_wt32_devices SET revoked_at=now() WHERE id=:i"), {"i": d["id"]})
        conn.execute(text("UPDATE pos_wt32_jobs SET status='CANCELLED', done_at=now() WHERE device_id=:d AND status IN ('QUEUED','SENT')"),
                     {"d": device_id})
        return {"deviceId": device_id, "revoked": True}
    return _run(work)


class PrintReq(BaseModel):
    branch_id: int
    session_id: int
    reprint: bool = False


def bill_escpos(conn, user, session_id):
    data = pp.receipt_data(conn, auth=user, session_id=session_id)
    marks = receipt_marks(conn, session_id)
    st = _store_of_branch(conn, data["header"]["branch_id"])
    return data, R.escpos(R.bill_image(data, marks, _logo_path(st["id"]) if st else None))


@router.post(A + "/print")
def pos_print(payload: PrintReq, request: Request, response: Response):
    _client_guard(request)

    def work(conn):
        user = _view(conn, request, payload.branch_id)
        d = conn.execute(text("""SELECT * FROM pos_wt32_devices WHERE branch_id=:b AND revoked_at IS NULL AND use_for_bill
            AND printer_ip IS NOT NULL ORDER BY last_seen DESC NULLS LAST LIMIT 1 FOR UPDATE"""), {"b": payload.branch_id}).mappings().first()
        if not d:
            raise HTTPException(409, "Quán chưa có máy in WT32.")
        d = dict(d)
        if not _online(conn, d):
            raise HTTPException(409, "Máy in WT32 đang mất kết nối.")
        sb = conn.execute(text("SELECT branch_id FROM dining_sessions WHERE id=:s"), {"s": payload.session_id}).scalar()
        if sb != payload.branch_id:
            raise ValueError("Bill không thuộc quán này.")
        if payload.reprint:
            log_reprint(conn, payload.session_id, user["user_id"])
        _data, raw = bill_escpos(conn, user, payload.session_id)
        response.status_code = 202
        return {"jobId": _queue(conn, d, "BILL", raw, user["user_id"], payload.session_id), "device": d["name"]}
    return _run(work)


@router.get(A + "/jobs/{job_id}/status")
def pos_job_status(job_id: str, branch_id: int, request: Request):
    def work(conn):
        _view(conn, request, branch_id)
        if not UUID_RE.match(job_id):
            raise ValueError("Không có lệnh in.")
        j = conn.execute(text("SELECT device_id, status, error FROM pos_wt32_jobs WHERE id=CAST(:j AS uuid) AND branch_id=:b"),
                         {"j": job_id, "b": branch_id}).mappings().first()
        if not j:
            raise ValueError("Không có lệnh in.")
        _expire_jobs(conn, j["device_id"])
        j = conn.execute(text("SELECT status, error FROM pos_wt32_jobs WHERE id=CAST(:j AS uuid)"), {"j": job_id}).mappings().first()
        return {"status": j["status"], "error": j["error"]}
    return _run(work)
