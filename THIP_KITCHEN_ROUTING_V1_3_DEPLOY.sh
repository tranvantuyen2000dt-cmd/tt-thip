#!/usr/bin/env bash

cd /opt/thip || {
  echo "KHONG_VAO_DUOC_/opt/thip"
  exit 2
}

SRC="/opt/thip/THIP_KITCHEN_ROUTING_V1_2_DEPLOY.sh"
DST="/opt/thip/THIP_KITCHEN_ROUTING_V1_3_RUNTIME.sh"
TS="$(date +%Y%m%d-%H%M%S)"
BK="/opt/thip/backups/THIP_KITCHEN_ROUTING_V1_2_DEPLOY.before-v13-$TS.sh"

echo "======================================================================"
echo " THIP KITCHEN ROUTING V1.3 - BUILD FROM VERIFIED V1.2"
echo " FIX ONLY: E2E MUST USE POS_SOURCE=POS_V1"
echo "======================================================================"

if [ ! -f "$SRC" ]; then
  echo "MISSING_SOURCE=$SRC"
  echo "V13_BUILD_BLOCKED"
  exit 3
fi

mkdir -p /opt/thip/backups
cp -a "$SRC" "$BK"
cp -a "$SRC" "$DST"

echo "SOURCE=$SRC"
echo "BACKUP=$BK"
echo "RUNTIME=$DST"

echo
echo "=== 1. EXACT PATCH V1.2 -> V1.3 ==="

/opt/thip/.venv/bin/python - <<'PY'
from pathlib import Path

p = Path("/opt/thip/THIP_KITCHEN_ROUTING_V1_3_RUNTIME.sh")
s = p.read_text(encoding="utf-8")

session_old = """VALUES(:b,:t,:c,'open','E2E_KITCHEN_V1',:u) RETURNING id"""
session_new = """VALUES(:b,:t,:c,'open','POS_V1',:u) RETURNING id"""

order_old = """VALUES(:b,:s,:n,'draft',1000,0,1000,'E2E_KITCHEN_V1',:u) RETURNING id"""
order_new = """VALUES(:b,:s,:n,'draft',1000,0,1000,'POS_V1',:u) RETURNING id"""

cleanup_old = """left=c.execute(text("SELECT (SELECT COUNT(*) FROM products WHERE name LIKE '__E2E_NO_RECIPE_%')+(SELECT COUNT(*) FROM orders WHERE source='E2E_KITCHEN_V1')+(SELECT COUNT(*) FROM dining_sessions WHERE source='E2E_KITCHEN_V1')")).scalar_one()"""

cleanup_new = """left=c.execute(text("SELECT (SELECT COUNT(*) FROM products WHERE name LIKE '__E2E_NO_RECIPE_%')+(SELECT COUNT(*) FROM orders WHERE source='POS_V1' AND order_no LIKE 'E2E-%')+(SELECT COUNT(*) FROM dining_sessions WHERE source='POS_V1' AND session_code LIKE 'E2E-KITCHEN-%')")).scalar_one()"""

counts = {
    "session_source": s.count(session_old),
    "order_source": s.count(order_old),
    "cleanup": s.count(cleanup_old),
}

print("PATCH_TARGET_COUNTS", counts)

if counts["session_source"] != 1:
    raise RuntimeError(
        f"Expected exactly 1 E2E dining-session source target, got {counts['session_source']}"
    )

if counts["order_source"] != 2:
    raise RuntimeError(
        f"Expected exactly 2 E2E order source targets, got {counts['order_source']}"
    )

if counts["cleanup"] != 1:
    raise RuntimeError(
        f"Expected exactly 1 E2E cleanup target, got {counts['cleanup']}"
    )

s = s.replace(session_old, session_new, 1)
s = s.replace(order_old, order_new)
s = s.replace(cleanup_old, cleanup_new, 1)

s = s.replace(
    "THIP KITCHEN ROUTING V1.2 - SAFE DEPLOY",
    "THIP KITCHEN ROUTING V1.3 - SAFE DEPLOY",
)
s = s.replace(
    "THIP KITCHEN ROUTING V1.2 = FULL FINAL PASS",
    "THIP KITCHEN ROUTING V1.3 = FULL FINAL PASS",
)
s = s.replace(
    "THIP_KITCHEN_ROUTING_V1_2=BLOCKED",
    "THIP_KITCHEN_ROUTING_V1_3=BLOCKED",
)

if "E2E_KITCHEN_V1" in s:
    raise RuntimeError(
        "Unexpected E2E_KITCHEN_V1 string remains after exact patch."
    )

p.write_text(s, encoding="utf-8")

print("SESSION_SOURCE_PATCHED=1")
print("ORDER_SOURCE_PATCHED=2")
print("CLEANUP_PATCHED=1")
print("E2E_SOURCE_NOW=POS_V1")
print("V13_BUILD_PATCH_OK")
PY

PATCH_RC=$?
echo "PATCH_RC=$PATCH_RC"

if [ "$PATCH_RC" -ne 0 ]; then
  echo "V13_BUILD_BLOCKED"
  exit 4
fi

echo
echo "=== 2. SOURCE PROOF ==="

grep -n -A3 -B3 \
"session_code,status,source,opened_by" \
"$DST" \
| tail -20 \
|| true

echo

grep -n -A3 -B3 \
"order_no,status,subtotal,discount_total,grand_total,source,created_by" \
"$DST" \
| tail -35 \
|| true

echo

grep -n \
"E2E_ROLLBACK_OK\|E2E leftovers\|POS_V1.*E2E" \
"$DST" \
| tail -20 \
|| true

echo
echo "=== 3. SHELL SYNTAX ==="

bash -n "$DST"
SYNTAX_RC=$?

echo "SYNTAX_RC=$SYNTAX_RC"

if [ "$SYNTAX_RC" -ne 0 ]; then
  echo "V13_BUILD_BLOCKED"
  exit 5
fi

echo
echo "=== 4. PRODUCTION PRE-RUN STATE ==="

/opt/thip/.venv/bin/alembic current || true

systemctl show \
thip-api.service \
-p MainPID \
-p NRestarts \
-p ActiveState \
-p SubState

systemctl show \
thip-telegram-bot.service \
-p MainPID \
-p NRestarts \
-p ActiveState \
-p SubState

curl -sS \
http://127.0.0.1:8110/health \
|| true

echo
echo "=== 5. RUN V1.3 ==="
echo "----------------------------------------------------------------------"

bash "$DST"
RUN_RC=$?

echo "----------------------------------------------------------------------"
echo "V13_RUN_RC=$RUN_RC"

if [ "$RUN_RC" -eq 0 ]; then
  echo "THIP_KITCHEN_ROUTING_V1_3_WRAPPER=PASS"
else
  echo "THIP_KITCHEN_ROUTING_V1_3_WRAPPER=NEEDS_CHECK"
fi

exit "$RUN_RC"
