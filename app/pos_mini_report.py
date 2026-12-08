"""THIP_POS_MINI_V5 - báo cáo cuối ngày của Mini App gửi qua Telegram (bot THIP).

Không import web_pos_routes để chạy nhẹ trong thip-report.timer (mỗi phút).
- build_report(conn, branch_id, day): soạn tin.
- send_telegram(chat_id, text): gửi qua Bot API bằng THIP_TELEGRAM_BOT_TOKEN.
- run_due(): gửi các chi nhánh đã tới giờ (gọi từ app/report_scheduler.py).
Thử trên PC: đặt THIP_MINI_TG_DRYRUN=/đường/dẫn/file thì chỉ ghi tin ra file, không gửi.
"""
import json
import os
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text

DEFAULT_TZ = "Asia/Ho_Chi_Minh"
METHOD_NAMES = {"CASH": "Tiền mặt", "QR": "Chuyển khoản", "BANK": "Chuyển khoản", "CARD": "Thẻ"}


def _money(v):
    return f"{int(round(float(v or 0))):,}".replace(",", ".") + "đ"


def _qty(v):
    v = float(v or 0)
    return str(int(v)) if v == int(v) else f"{v:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def branch_tz(conn, branch_id):
    tz = conn.execute(text("SELECT timezone FROM branches WHERE id=:b"), {"b": branch_id}).scalar()
    try:
        return ZoneInfo(tz or DEFAULT_TZ)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def stock_levels(conn, branch_id):
    """Tồn kho món đang theo dõi = lần kiểm gần nhất + nhập sau đó − bán sau đó (món đã gửi/đã thu)."""
    rows = conn.execute(
        text("""
            WITH tr AS (
                SELECT m.product_id, m.stock_low, p.name
                FROM pos_mini_product_meta m
                JOIN products p ON p.id=m.product_id
                JOIN branches b ON b.store_id=p.store_id AND b.id=:b
                WHERE m.stock_track
            ), lc AS (
                SELECT DISTINCT ON (product_id) product_id, id, quantity, created_at
                FROM pos_mini_stock_moves WHERE branch_id=:b AND kind='COUNT'
                ORDER BY product_id, id DESC
            )
            SELECT tr.product_id, tr.name, tr.stock_low, lc.quantity AS base, lc.created_at AS counted_at,
                   COALESCE((SELECT SUM(x.quantity) FROM pos_mini_stock_moves x
                             WHERE x.branch_id=:b AND x.product_id=tr.product_id AND x.kind='IN' AND x.id>lc.id),0) AS added,
                   COALESCE((SELECT SUM(oi.quantity) FROM order_items oi JOIN orders o ON o.id=oi.order_id
                             WHERE o.branch_id=:b AND oi.product_id=tr.product_id
                               AND o.status NOT IN ('draft','cancelled','void')
                               AND oi.status NOT IN ('draft','cancelled','void')
                               AND oi.created_at>lc.created_at),0) AS sold
            FROM tr LEFT JOIN lc ON lc.product_id=tr.product_id
            ORDER BY tr.name
        """),
        {"b": branch_id},
    ).mappings().all()
    out = {}
    for r in rows:
        qty = None if r["base"] is None else float(r["base"]) + float(r["added"]) - float(r["sold"])
        low = None if r["stock_low"] is None else float(r["stock_low"])
        out[int(r["product_id"])] = {"name": r["name"], "qty": qty, "low": low,
                                     "added": float(r["added"]), "sold": float(r["sold"]),
                                     "counted_at": r["counted_at"].isoformat() if r["counted_at"] else None}
    return out


def build_report(conn, branch_id, day: date):
    tz = branch_tz(conn, branch_id)
    t1 = datetime.combine(day, dtime.min, tz)
    t2 = t1 + timedelta(days=1)
    br = conn.execute(
        text("SELECT b.name AS branch_name, s.name AS store_name FROM branches b JOIN stores s ON s.id=b.store_id WHERE b.id=:b"),
        {"b": branch_id},
    ).mappings().first()
    pays = conn.execute(
        text("""
            SELECT method, COALESCE(SUM(amount),0) AS amt, COUNT(DISTINCT dining_session_id) AS bills
            FROM payments WHERE branch_id=:b AND status='completed' AND paid_at>=:t1 AND paid_at<:t2
            GROUP BY method ORDER BY 2 DESC
        """),
        {"b": branch_id, "t1": t1, "t2": t2},
    ).mappings().all()
    bills = conn.execute(
        text("""SELECT COUNT(DISTINCT dining_session_id) FROM payments
                WHERE branch_id=:b AND status='completed' AND paid_at>=:t1 AND paid_at<:t2"""),
        {"b": branch_id, "t1": t1, "t2": t2},
    ).scalar() or 0
    refund = conn.execute(
        text("SELECT COALESCE(SUM(amount),0) FROM pos_refunds WHERE branch_id=:b AND created_at>=:t1 AND created_at<:t2"),
        {"b": branch_id, "t1": t1, "t2": t2},
    ).scalar() or 0
    top = conn.execute(
        text("""
            SELECT oi.product_name_snapshot AS name, SUM(oi.quantity) AS q, SUM(oi.line_total) AS amt
            FROM order_items oi JOIN orders o ON o.id=oi.order_id
            WHERE o.branch_id=:b AND o.status NOT IN ('draft','cancelled','void')
              AND oi.status NOT IN ('draft','cancelled','void') AND oi.created_at>=:t1 AND oi.created_at<:t2
            GROUP BY 1 ORDER BY 2 DESC, 3 DESC LIMIT 5
        """),
        {"b": branch_id, "t1": t1, "t2": t2},
    ).mappings().all()
    opened = conn.execute(
        text("""
            SELECT COUNT(DISTINCT ds.id) AS n, COALESCE(SUM(o.grand_total),0) AS amt
            FROM dining_sessions ds JOIN orders o ON o.dining_session_id=ds.id AND o.status NOT IN ('cancelled','void')
            WHERE ds.branch_id=:b AND ds.status='open'
        """),
        {"b": branch_id},
    ).mappings().first()
    gross = sum(float(p["amt"]) for p in pays)
    names = [] if not br else list(dict.fromkeys(x for x in (br["store_name"], br["branch_name"]) if x))
    lines = ["📊 " + " — ".join(names),
             f"Báo cáo ngày {day.strftime('%d/%m/%Y')}", "",
             f"💰 Doanh thu: {_money(gross - float(refund))} ({bills} bill)"]
    for p in pays:
        lines.append(f"   • {METHOD_NAMES.get(p['method'], p['method'])}: {_money(p['amt'])}")
    if float(refund):
        lines.append(f"↩️ Hoàn tiền: {_money(refund)}")
    if top:
        lines += ["", "🏆 Bán chạy:"] + [f"   {i + 1}. {t['name']} × {_qty(t['q'])}" for i, t in enumerate(top)]
    lows = [s for s in stock_levels(conn, branch_id).values()
            if s["qty"] is not None and s["low"] is not None and s["qty"] <= s["low"]]
    if lows:
        lines += ["", "📦 Sắp hết hàng:"] + [f"   • {s['name']}: còn {_qty(s['qty'])}" for s in lows]
    if opened and opened["n"]:
        lines += ["", f"⏳ Còn {opened['n']} bàn chưa tính tiền ({_money(opened['amt'])})"]
    return "\n".join(lines)


def send_telegram(chat_id, msg):
    dry = os.environ.get("THIP_MINI_TG_DRYRUN")
    if dry:
        with open(dry, "a", encoding="utf-8") as f:
            f.write(json.dumps({"chat_id": str(chat_id), "text": msg}, ensure_ascii=False) + "\n")
        return True
    token = os.environ.get("THIP_TELEGRAM_BOT_TOKEN") or ""
    if not token:
        raise ValueError("Máy chủ chưa cài bot Telegram.")
    data = urllib.parse.urlencode({"chat_id": str(chat_id), "text": msg}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15) as r:
            return json.loads(r.read().decode()).get("ok", False)
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read().decode()).get("description", "")
        except Exception:
            desc = ""
        if "chat not found" in desc or "bot was blocked" in desc or "Forbidden" in desc:
            raise ValueError("Telegram không gửi được: anh cần mở bot THIP và bấm Start trước (hoặc sai chat id).")
        raise ValueError(f"Telegram báo lỗi: {desc or e.code}")
    except OSError:
        raise ValueError("Không kết nối được Telegram, thử lại sau.")


def run_due(engine=None):
    """Gửi báo cáo ngày cho chi nhánh đã tới giờ hẹn mà hôm nay chưa gửi."""
    if engine is None:
        from dotenv import load_dotenv
        from sqlalchemy import create_engine
        load_dotenv("/opt/thip/.env")
        engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT * FROM pos_mini_report_settings WHERE is_active ORDER BY branch_id")).mappings().all()
    sent = 0
    for s in rows:
        try:
            with engine.begin() as conn:
                now = datetime.now(branch_tz(conn, s["branch_id"]))
                late = (now.hour * 60 + now.minute) - (s["send_hour"] * 60 + s["send_minute"])
                # chỉ gửi (và thử lại nếu lỗi) trong 3 giờ sau giờ hẹn
                if late < 0 or late > 180 or s["last_sent_date"] == now.date():
                    continue
                msg = build_report(conn, s["branch_id"], now.date())
                send_telegram(s["chat_id"], msg)
                conn.execute(text("UPDATE pos_mini_report_settings SET last_sent_date=:d WHERE branch_id=:b"),
                             {"d": now.date(), "b": s["branch_id"]})
                sent += 1
        except Exception as exc:  # một chi nhánh lỗi không chặn chi nhánh khác
            print("pos_mini report error branch", s["branch_id"], exc)
    return sent


if __name__ == "__main__":
    print("sent", run_due())
