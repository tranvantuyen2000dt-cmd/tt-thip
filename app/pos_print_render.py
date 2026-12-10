"""THIP_PRINT_WT32_V1 - dựng bill 80mm thành ảnh 576 điểm và lệnh ESC/POS (raster GS v 0 + cắt giấy).

Nội dung bám đúng bill trình duyệt BILL80 (/pos/payment-print/session/{id}/receipt).
Font đóng gói kèm ở app/fonts (DejaVu Sans) để có đủ dấu tiếng Việt trên mọi máy.
"""
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont, ImageOps

W = 576                      # 80mm @ 203dpi: 72 byte / dòng
PAD = 4
FONT_DIR = Path(__file__).resolve().parent / "fonts"
TZ = ZoneInfo("Asia/Ho_Chi_Minh")
_fonts = {}


def _font(size, bold=False):
    k = (size, bold)
    if k not in _fonts:
        _fonts[k] = ImageFont.truetype(str(FONT_DIR / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")), size)
    return _fonts[k]


def _t(v=None):
    v = v or datetime.now(timezone.utc)
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(TZ).strftime("%d/%m/%Y %H:%M")


def _money(v):
    return f"{float(v or 0):,.0f}"


def _qty(q):
    try:
        f = float(q)
        return str(int(f)) if f == int(f) else ("%g" % f)
    except Exception:
        return str(q)


METHOD = {"CASH": "Tiền mặt", "QR": "Chuyển khoản", "BANK_TRANSFER": "Chuyển khoản", "TRANSFER": "Chuyển khoản",
          "CARD": "Thẻ", "MOMO": "MoMo", "VNPAY": "VNPay"}


def _method(m):
    return METHOD.get(str(m or "").upper(), str(m or ""))


class Paper:
    def __init__(self):
        self.im = Image.new("L", (W, 6000), 255)
        self.d = ImageDraw.Draw(self.im)
        self.y = 0

    def _w(self, s, f):
        return self.d.textlength(s, font=f)

    def wrap(self, s, f, width):
        out, line = [], ""
        for word in str(s).split():
            cand = (line + " " + word).strip()
            if self._w(cand, f) <= width or not line:
                while self._w(cand, f) > width and len(cand) > 1:          # từ quá dài: cắt cứng
                    k = len(cand)
                    while k > 1 and self._w(cand[:k], f) > width:
                        k -= 1
                    out.append(cand[:k]); cand = cand[k:]
                line = cand
            else:
                out.append(line); line = word
        if line:
            out.append(line)
        return out or [""]

    def lh(self, f):
        a, d = f.getmetrics()
        return a + d + 2

    def text(self, s, size=24, bold=False, align="left", x0=PAD, x1=W - PAD):
        f = _font(size, bold)
        for line in self.wrap(s, f, x1 - x0):
            w = self._w(line, f)
            x = x0 if align == "left" else (x1 - w if align == "right" else x0 + (x1 - x0 - w) / 2)
            self.d.text((x, self.y), line, font=f, fill=0)
            self.y += self.lh(f)

    def row(self, left, right, size=24, bold=False):
        f = _font(size, bold)
        rw = self._w(right, f)
        lines = self.wrap(left, f, W - 2 * PAD - rw - 12)
        self.d.text((W - PAD - rw, self.y), right, font=f, fill=0)
        for line in lines:
            self.d.text((PAD, self.y), line, font=f, fill=0)
            self.y += self.lh(f)

    def sep(self, gap=8):
        self.y += gap
        for x in range(PAD, W - PAD, 12):
            self.d.line((x, self.y, x + 6, self.y), fill=0, width=2)
        self.y += gap + 2

    def space(self, n):
        self.y += n

    def boxed(self, s, size=26):
        f = _font(size, True)
        w, h = self._w(s, f), self.lh(f)
        x = (W - w) / 2
        self.d.rectangle((x - 10, self.y, x + w + 10, self.y + h + 6), outline=0, width=2)
        self.d.text((x, self.y + 3), s, font=f, fill=0)
        self.y += h + 12

    def image(self, path, max_w=300, max_h=160):
        try:
            src = Image.open(path)
            src.load()
        except Exception:
            return
        if src.mode in ("RGBA", "LA", "P"):
            src = src.convert("RGBA")
            bg = Image.new("RGBA", src.size, (255, 255, 255, 255))
            bg.alpha_composite(src)
            src = bg
        g = src.convert("L")
        g.thumbnail((max_w, max_h))
        self.im.paste(g, ((W - g.size[0]) // 2, self.y))
        self.y += g.size[1] + 8

    def items(self, rows):
        """Bảng món: Món | SL | Đ.giá | T.tiền (như bill trình duyệt)."""
        f, fb = _font(22), _font(22, True)
        c_sl, c_gia, c_tt = 300, 440, W - PAD           # cạnh phải các cột số
        self.d.text((PAD, self.y), "Món", font=fb, fill=0)
        for txt, xr in (("SL", c_sl), ("Đ.giá", c_gia), ("T.tiền", c_tt)):
            self.d.text((xr - self._w(txt, fb), self.y), txt, font=fb, fill=0)
        self.y += self.lh(fb) + 2
        for r in rows:
            name_lines = self.wrap(r["name"], f, c_sl - 46 - PAD)
            y0 = self.y
            for txt, xr, ff in ((r["qty"], c_sl, f), (r["price"], c_gia, f), (r["total"], c_tt, fb)):
                self.d.text((xr - self._w(txt, ff), y0), txt, font=ff, fill=0)
            for line in name_lines:
                self.d.text((PAD, self.y), line, font=f, fill=0)
                self.y += self.lh(f)
            if r.get("note"):
                fi = _font(19)
                for line in self.wrap(r["note"], fi, c_sl - PAD):
                    self.d.text((PAD + 8, self.y), line, font=fi, fill=0)
                    self.y += self.lh(fi)
            self.y += 4

    def done(self):
        return self.im.crop((0, 0, W, self.y + 8))


def escpos(img):
    """Ảnh L/1 rộng 576 -> ESC @ + raster GS v 0 (khối 256 dòng) + đẩy giấy + cắt."""
    g = img.convert("L")
    if g.size[0] != W:
        g = g.resize((W, int(g.size[1] * W / g.size[0])))
    bw = ImageOps.invert(g).convert("1", dither=Image.Dither.FLOYDSTEINBERG)   # bit 1 = chấm đen
    wb = W // 8
    out = bytearray(b"\x1b\x40")
    for top in range(0, bw.size[1], 256):
        part = bw.crop((0, top, W, min(top + 256, bw.size[1])))
        h = part.size[1]
        out += b"\x1d\x76\x30\x00" + bytes([wb & 255, wb >> 8, h & 255, h >> 8]) + part.tobytes()
    out += b"\x1b\x64\x04" + b"\x1d\x56\x42\x00"
    return bytes(out)


def bill_image(data, marks, logo_path=None):
    """data = payment_print_v1.receipt_data(...), marks = pos_mini_ext.receipt_marks(...)."""
    h = data["header"]
    p = Paper()
    if logo_path and Path(logo_path).is_file():
        p.image(logo_path)
    p.text(str(h.get("store_name") or ""), 34, True, "center")
    p.text(str(h.get("branch_name") or ""), 20, False, "center")
    p.sep()
    is_open = str(h.get("status") or "") == "open" and not data.get("payments")
    if is_open:
        p.boxed("PHIẾU TẠM TÍNH")
    p.text(f"Phiên: {h.get('session_code') or ''}", 22)
    p.text(f"Bàn: {h.get('table_name') or 'Mang đi'}", 26, True)
    p.text(f"Giờ vào: {_t(h.get('opened_at'))}", 22)
    p.text(f"In lúc: {_t()}", 22)
    if marks.get("reopen"):
        p.text("BILL ĐÃ SỬA" + (f" lần {marks['reopen']}" if marks["reopen"] > 1 else "") + f" · {_t(marks.get('reopen_at'))}",
               22, True, "center")
    if marks.get("reprint"):
        p.boxed(f"BẢN IN LẠI lần {int(marks['reprint'])}", 24)
    p.sep()
    rows = []
    for it in data.get("items") or []:
        if str(it.get("status") or "") in ("cancelled", "void"):
            continue
        unit = it.get("unit_price") or 0
        total = it.get("line_total") or float(it.get("quantity") or 0) * float(unit or 0)
        name = str(it.get("product_name") or "") + (f" - {it['variant_name']}" if it.get("variant_name") else "")
        rows.append({"name": name, "qty": _qty(it.get("quantity")), "price": _money(unit), "total": _money(total),
                     "note": str(it.get("note") or "")})
    p.items(rows)
    p.sep()
    p.row("Tạm tính", _money(data.get("subtotal")) + "đ")
    p.row("Giảm giá", "-" + _money(data.get("discount_total")) + "đ")
    p.space(4)
    p.row("TỔNG", _money(data.get("grand_total")) + "đ", 32, True)
    pays = data.get("payments") or []
    if pays or marks.get("refunds"):
        p.sep()
    for pay in pays:
        p.row(_method(pay.get("method")), _money(pay.get("amount")) + "đ", 24, True)
    refunds = marks.get("refunds") or []
    for r in refunds:
        p.row(f"Hoàn ({_method(r.get('method'))})", "-" + _money(r.get("amount")) + "đ", 22, True)
        if r.get("reason"):
            p.text(str(r["reason"]), 19)
    if refunds:
        p.row("Đã hoàn tổng", "-" + _money(sum(float(r["amount"]) for r in refunds)) + "đ", 22, True)
    p.sep()
    p.text("Cảm ơn quý khách!", 24, False, "center")
    p.space(10)
    return p.done()


def test_image(device_id, printer_ip, port, store_name=""):
    p = Paper()
    p.boxed("IN THỬ – MÁY IN WT32", 30)
    if store_name:
        p.text(store_name, 26, True, "center")
    p.text(f"Bo WT32: {device_id}", 22)
    p.text(f"Máy in: {printer_ip}:{port}", 22)
    p.text(f"Lúc: {_t()}", 22)
    p.sep()
    p.text("Tiếng Việt: Ốc hương xào bơ tỏi, Nghêu hấp sả, Bia Sài Gòn đỏ", 24)
    p.text("ăâđêôơư ĂÂĐÊÔƠƯ àảãáạ ỳỷỹýỵ", 24, True)
    p.sep()
    # thước 576 điểm: vạch mỗi 48 điểm (~6,7mm)
    y = p.y
    p.d.line((0, y + 20, W - 1, y + 20), fill=0, width=2)
    for x in range(0, W, 48):
        p.d.line((x, y + 4, x, y + 20), fill=0, width=2)
    p.d.line((W - 1, y, W - 1, y + 20), fill=0, width=2)
    p.y += 28
    p.text("Thước đủ khổ 80mm: 2 vạch ngoài cùng phải in được.", 20, False, "center")
    p.d.rectangle((PAD, p.y + 6, W - PAD, p.y + 40), fill=0)
    p.y += 50
    p.text("Giấy được cắt ngay dưới dòng này.", 20, False, "center")
    return p.done()
