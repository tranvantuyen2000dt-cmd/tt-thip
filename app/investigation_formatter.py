from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def fmt_number(value):
    if value is None:
        return "-"

    n = Decimal(str(value))

    if n == n.to_integral():
        return f"{int(n):,}".replace(",", ".")

    s = f"{n:,.2f}"
    s = s.rstrip("0").rstrip(".")
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_qty(value, unit=""):
    text = fmt_number(value)

    unit = (unit or "").upper()

    display_units = {
        "ML": "ml",
        "L": "l",
        "G": "g",
        "KG": "kg",
        "CHAI": "chai",
        "GOI": "gói",
        "HOP": "hộp",
        "CAI": "cái",
    }

    u = display_units.get(unit, unit.lower())

    return f"{text} {u}".strip()


def to_vn_time(value):
    if not value:
        return None

    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))

    if value.tzinfo is None:
        value = value.replace(tzinfo=VN_TZ)

    return value.astimezone(VN_TZ)


def fmt_time(value):
    dt = to_vn_time(value)

    if not dt:
        return "-"

    return dt.strftime("%H:%M")


def fmt_datetime(value):
    dt = to_vn_time(value)

    if not dt:
        return "-"

    return dt.strftime("%H:%M %d/%m/%Y")


def build_investigation_timeline(data):
    evidence = data.get("evidence") or []
    unit = data.get("unit_code") or "ML"

    events = []

    for e in evidence:
        etype = e.get("type")
        raw = e.get("data") or {}

        event_time = (
            raw.get("created_at")
            or raw.get("confirmed_at")
            or raw.get("updated_at")
        )

        if not event_time:
            continue

        if etype == "STOCK_OUT":
            qty = abs(Decimal(str(
                raw.get("base_quantity")
                or e.get("quantity")
                or 0
            )))

            events.append({
                "time": to_vn_time(event_time),
                "text": f"📤 Xuất kho {fmt_qty(qty, unit)}",
            })

        elif etype == "STOCK_IN":
            qty = abs(Decimal(str(
                raw.get("base_quantity")
                or e.get("quantity")
                or 0
            )))

            events.append({
                "time": to_vn_time(event_time),
                "text": f"📥 Nhập kho {fmt_qty(qty, unit)}",
            })

        elif etype == "STOCK_COUNT":
            system_qty = raw.get("system_quantity")
            actual_qty = raw.get("actual_quantity")
            variance = raw.get("variance_quantity")

            events.append({
                "time": to_vn_time(event_time),
                "text": (
                    "📋 Kiểm kê "
                    f"{fmt_qty(system_qty, unit)} → "
                    f"{fmt_qty(actual_qty, unit)} "
                    f"(lệch {fmt_qty(variance, unit)})"
                ),
            })

    events.sort(
        key=lambda x: x["time"]
        if x["time"]
        else datetime.max.replace(tzinfo=VN_TZ)
    )

    if not events:
        return "Chưa có sự kiện đủ dữ liệu thời gian."

    lines = []

    for e in events:
        lines.append(
            f"{fmt_time(e['time'])}  {e['text']}"
        )

    return "\n".join(lines)


def build_evidence_text(data):
    evidence = data.get("evidence") or []
    unit = data.get("unit_code") or "ML"

    lines = []

    for e in evidence:
        etype = e.get("type")
        raw = e.get("data") or {}

        if etype == "STOCK_OUT":
            qty = abs(Decimal(str(
                raw.get("base_quantity")
                or e.get("quantity")
                or 0
            )))

            lines.append(
                f"• Xuất kho {fmt_qty(qty, unit)}"
                f" lúc {fmt_datetime(raw.get('created_at'))}"
            )

        elif etype == "STOCK_IN":
            qty = abs(Decimal(str(
                raw.get("base_quantity")
                or e.get("quantity")
                or 0
            )))

            lines.append(
                f"• Nhập kho {fmt_qty(qty, unit)}"
                f" lúc {fmt_datetime(raw.get('created_at'))}"
            )

        elif etype == "STOCK_COUNT":
            lines.append(
                "• Kiểm kê: "
                f"hệ thống {fmt_qty(raw.get('system_quantity'), unit)}, "
                f"thực tế {fmt_qty(raw.get('actual_quantity'), unit)}, "
                f"lệch {fmt_qty(raw.get('variance_quantity'), unit)}"
                f" lúc {fmt_datetime(raw.get('confirmed_at'))}"
            )

    return "\n".join(lines) if lines else "• Chưa có bằng chứng gốc."
