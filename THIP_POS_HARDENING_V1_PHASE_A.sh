#!/usr/bin/env bash
cd /opt/thip || { echo 'KHONG_VAO_DUOC_/opt/thip'; }

CHECK_FROM="$(date --iso-8601=seconds)"
TS="$(date +%Y%m%d-%H%M%S)"
BK="/opt/thip/backups/pos-hardening-v1-phase-a-$TS"

PRE=0
WRITE=0
COMPILE=0
MIGRATE=0
IMPORT=0
E2E=0
SAFE=0
MIG_APPLIED=0

mkdir -p "$BK"

echo '======================================================================'
echo ' THIP POS HARDENING V1 - PHASE A'
echo ' STATION VALIDATION + LIVE-TICKET STATION GUARD'
echo '======================================================================'

echo
echo '=== 1. PRECHECK ==='

for f in app/kitchen_routing_v1.py app/pos_service.py app/pos_ops_v3.py app/web_pos_routes.py web/pos/index.html alembic.ini; do
  [ -f "$f" ] || { echo "MISSING=$f"; PRE=1; }
done

CURRENT="$(./.venv/bin/alembic current 2>/dev/null | sed -n 's/^\([0-9A-Za-z_]*\).*/\1/p' | tail -1)"
echo "CURRENT_REV=$CURRENT"
[ "$CURRENT" = '0005_kitchen_routing' ] || { echo 'EXPECTED_REV=0005_kitchen_routing'; PRE=1; }

grep -q 'THIP_KITCHEN_ROUTING_V1_1_NO_RECIPE' app/pos_service.py || { echo 'MISSING_NO_RECIPE_POLICY'; PRE=1; }
grep -q 'THIP_KITCHEN_ROUTING_V1_1_BOARD' app/pos_ops_v3.py || { echo 'MISSING_KITCHEN_BOARD_POLICY'; PRE=1; }
grep -q "CODES=('BAR','BEP2','BEP3','BEP4')" app/kitchen_routing_v1.py || { echo 'MISSING_STATION_CODES'; PRE=1; }
grep -q 'THIP_POS_HARDENING_V1_STATION_GUARD' app/kitchen_routing_v1.py && { echo 'PHASE_A_ALREADY_INSTALLED'; PRE=1; } || true

MIG_DIR="$(./.venv/bin/python - <<'PYMIG'
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
cfg=Config('alembic.ini')
script=ScriptDirectory.from_config(cfg)
rev=script.get_revision('0005_kitchen_routing')
if rev is None or not getattr(rev,'path',None):
    raise SystemExit('Không xác định được revision 0005_kitchen_routing')
print(Path(rev.path).resolve().parent)
PYMIG
)"
MIG_RC=$?
MIG="$MIG_DIR/0006_pos_hardening_station.py"
echo "MIG_DIR=$MIG_DIR"
echo "MIG=$MIG"
[ "$MIG_RC" -eq 0 ] && [ -d "$MIG_DIR" ] || PRE=1
[ ! -e "$MIG" ] || { echo "MIG_ALREADY_EXISTS=$MIG"; PRE=1; }

./.venv/bin/python - <<'PY'
from pathlib import Path
s=Path('app/kitchen_routing_v1.py').read_text(encoding='utf-8')
anchor="""    names=[by[c]['name'].casefold() for c in CODES]
    if len(names)!=len(set(names)): raise ValueError('Tên 4 trạm không được trùng nhau.')
    p={'branch_id':int(branch_id),'enabled':bool(enabled),'uid':int(actor_user_id)}
"""
print("UPDATE_CONFIG_ANCHOR_COUNT",s.count(anchor))
if s.count(anchor)!=1:
    raise RuntimeError('update_config contract changed')
print('UPDATE_CONFIG_CONTRACT_OK')
PY
[ "$?" -eq 0 ] || PRE=1

./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
import os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)
with engine.connect() as c:
    invalid=c.execute(text("""
      SELECT id,name,production_station
      FROM products
      WHERE production_station IS NOT NULL
        AND btrim(production_station)<>''
        AND upper(btrim(production_station)) NOT IN ('BAR','BEP2','BEP3','BEP4')
      ORDER BY id
      LIMIT 30
    """)).mappings().all()
    exists=c.execute(text("""
      SELECT EXISTS(
        SELECT 1 FROM pg_constraint
        WHERE conname='ck_products_production_station_v1'
      )
    """)).scalar_one()
print('INVALID_STATIONS',len(invalid))
for r in invalid: print(dict(r))
print('CONSTRAINT_EXISTS',bool(exists))
if invalid: raise RuntimeError('Có station ngoài bộ mã chuẩn; không tự sửa.')
if exists: raise RuntimeError('Constraint đã tồn tại.')
print('DB_PRECHECK_OK')
PY
[ "$?" -eq 0 ] || PRE=1

echo "PRECHECK_RC=$PRE"

if [ "$PRE" -eq 0 ]; then
  cp -a app/kitchen_routing_v1.py "$BK/kitchen_routing_v1.py"
  echo "BACKUP=$BK"
fi

echo
echo '=== 2. SNAPSHOT BEFORE ==='

if [ "$PRE" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
import json,os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)

def norm(v):
    if v is None or isinstance(v,(str,int,float,bool)): return v
    return str(v)

with engine.connect() as c:
    inv=c.execute(text("""
      SELECT ib.quantity physical_qty,cb.quantity cost_qty,
             cb.inventory_value,cb.average_unit_cost
      FROM inventory_balances ib
      LEFT JOIN ingredient_cost_balances cb
        ON cb.warehouse_id=ib.warehouse_id
       AND cb.ingredient_id=ib.ingredient_id
      WHERE ib.warehouse_id=1 AND ib.ingredient_id=1
    """)).mappings().first()
    products=c.execute(text("SELECT id,production_station,is_active FROM products ORDER BY id")).mappings().all()
    config=c.execute(text("SELECT * FROM pos_kitchen_routing_settings ORDER BY branch_id")).mappings().all()
    counts={}
    for t in ('products','orders','order_items','dining_sessions','inventory_transactions','pos_order_item_consumptions'):
        counts[t]=int(c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one())
    hist_orders=c.execute(text("SELECT * FROM orders WHERE id IN (1,2,3) ORDER BY id")).mappings().all()
    hist_items=c.execute(text("SELECT * FROM order_items WHERE id IN (1,2,3) ORDER BY id")).mappings().all()

payload={
 'inventory':{k:norm(v) for k,v in dict(inv).items()} if inv else None,
 'products':[{k:norm(v) for k,v in dict(x).items()} for x in products],
 'config':[{k:norm(v) for k,v in dict(x).items()} for x in config],
 'counts':counts,
 'hist_orders':[{k:norm(v) for k,v in dict(x).items()} for x in hist_orders],
 'hist_items':[{k:norm(v) for k,v in dict(x).items()} for x in hist_items],
}
json.dump(payload,open('/tmp/thip-hardening-a-before.json','w',encoding='utf-8'),ensure_ascii=False,sort_keys=True)
print('COUNTS_BEFORE',counts)
print('INVENTORY_BEFORE',payload['inventory'])
print('SNAPSHOT_OK')
PY
  [ "$?" -eq 0 ] || PRE=1
fi
echo "SNAPSHOT_RC=$PRE"

echo
echo '=== 3. WRITE MIGRATION ==='

if [ "$PRE" -eq 0 ]; then
cat > "$MIG" <<'PYFILE'
"""POS hardening: station validation.

Revision ID: 0006_pos_hardening_station
Revises: 0005_kitchen_routing
"""
from alembic import op

revision='0006_pos_hardening_station'
down_revision='0005_kitchen_routing'
branch_labels=None
depends_on=None

def upgrade():
    op.create_check_constraint(
        'ck_products_production_station_v1',
        'products',
        """
        production_station IS NULL
        OR btrim(production_station) = ''
        OR upper(btrim(production_station))
           IN ('BAR','BEP2','BEP3','BEP4')
        """,
    )

def downgrade():
    op.drop_constraint(
        'ck_products_production_station_v1',
        'products',
        type_='check',
    )
PYFILE
  [ "$?" -eq 0 ] || WRITE=1
  [ -s "$MIG" ] || WRITE=1
else
  WRITE=1
fi
echo "MIG_WRITE_RC=$WRITE"

echo
echo '=== 4. PATCH KITCHEN STATION GUARD ==='

if [ "$WRITE" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from pathlib import Path
p=Path('app/kitchen_routing_v1.py')
s=p.read_text(encoding='utf-8')

anchor="""    names=[by[c]['name'].casefold() for c in CODES]
    if len(names)!=len(set(names)): raise ValueError('Tên 4 trạm không được trùng nhau.')
    p={'branch_id':int(branch_id),'enabled':bool(enabled),'uid':int(actor_user_id)}
"""

replacement="""    names=[by[c]['name'].casefold() for c in CODES]
    if len(names)!=len(set(names)): raise ValueError('Tên 4 trạm không được trùng nhau.')

    # THIP_POS_HARDENING_V1_STATION_GUARD
    # Cho phép tắt toàn bộ Kitchen. Nhưng khi Kitchen ON, không cho ẩn
    # một trạm đang còn ticket confirmed/preparing/ready.
    if bool(enabled):
        disabled_codes={c for c in CODES if not by[c]['is_active']}
        if disabled_codes:
            live_rows=conn.execute(text("""
              SELECT
                upper(btrim(coalesce(p.production_station,''))) AS code,
                count(*) AS item_count
              FROM order_items oi
              JOIN orders o ON o.id=oi.order_id
              JOIN products p ON p.id=oi.product_id
              WHERE o.branch_id=:branch_id
                AND o.status NOT IN ('paid','cancelled','void')
                AND oi.status IN ('confirmed','preparing','ready')
              GROUP BY upper(btrim(coalesce(p.production_station,'')))
            """),{'branch_id':int(branch_id)}).mappings().all()

            blocked=[
                {'code':str(r['code'] or ''),'item_count':int(r['item_count'] or 0)}
                for r in live_rows
                if str(r['code'] or '') in disabled_codes
                and int(r['item_count'] or 0)>0
            ]
            if blocked:
                detail=', '.join(
                    f"{x['code']}: {x['item_count']} món"
                    for x in blocked
                )
                raise ValueError(
                    'Không thể tắt trạm khi Bếp đang bật vì vẫn còn '
                    'ticket chưa kết thúc: '+detail+
                    '. Hoàn tất món hoặc bật lại trạm trước.'
                )

    p={'branch_id':int(branch_id),'enabled':bool(enabled),'uid':int(actor_user_id)}
"""

if s.count(anchor)!=1:
    raise RuntimeError(f'anchor count={s.count(anchor)}')
s=s.replace(anchor,replacement,1)
p.write_text(s,encoding='utf-8')
print('STATION_GUARD_PATCH_OK')
PY
  [ "$?" -eq 0 ] || WRITE=1
fi
echo "PATCH_RC=$WRITE"

echo
echo '=== 5. COMPILE GATE ==='
if [ "$WRITE" -eq 0 ]; then
  ./.venv/bin/python -m py_compile app/kitchen_routing_v1.py "$MIG"
  COMPILE=$?
else
  COMPILE=1
fi
echo "COMPILE_RC=$COMPILE"

echo
echo '=== 6. MIGRATE ==='
if [ "$COMPILE" -eq 0 ]; then
  ./.venv/bin/alembic upgrade head
  MIGRATE=$?
  NEWREV="$(./.venv/bin/alembic current 2>/dev/null | sed -n 's/^\([0-9A-Za-z_]*\).*/\1/p' | tail -1)"
  echo "NEW_REV=$NEWREV"
  [ "$NEWREV" = '0006_pos_hardening_station' ] && MIG_APPLIED=1 || MIGRATE=1
else
  MIGRATE=1
fi
echo "MIGRATE_RC=$MIGRATE"

echo
echo '=== 7. IMPORT GATE ==='
if [ "$MIGRATE" -eq 0 ]; then
  timeout 120s ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
from app import kitchen_routing_v1 as kr
assert kr.CODES==('BAR','BEP2','BEP3','BEP4')
assert callable(kr.update_config)
print('IMPORT_GATE_OK')
PY
  IMPORT=$?
else
  IMPORT=1
fi
echo "IMPORT_RC=$IMPORT"

echo
echo '=== 8. E2E ROLLBACK ==='
if [ "$IMPORT" -eq 0 ]; then
timeout 180s ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)

import os
from datetime import datetime
from sqlalchemy import create_engine,text
from sqlalchemy.exc import IntegrityError
from app import kitchen_routing_v1 as kr

engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)

with engine.connect() as c:
    b=c.execute(text("SELECT id,store_id FROM branches WHERE status='active' ORDER BY id LIMIT 1")).mappings().first()
    if not b: raise RuntimeError('no active branch')
    branch_id=int(b['id']); store_id=int(b['store_id'])

    actor=c.execute(text("""
      SELECT u.id
      FROM users u
      WHERE u.status='active'
        AND EXISTS(
          SELECT 1
          FROM user_roles ur
          JOIN role_permissions rp ON rp.role_id=ur.role_id
          JOIN permissions p ON p.id=rp.permission_id
          WHERE ur.user_id=u.id
            AND p.code='pos.menu.manage'
            AND (ur.branch_id IS NULL OR ur.branch_id=:b)
        )
      ORDER BY u.id LIMIT 1
    """),{'b':branch_id}).scalar_one_or_none()
    if actor is None: raise RuntimeError('no actor pos.menu.manage')
    actor=int(actor)

    table_id=c.execute(text("SELECT id FROM restaurant_tables WHERE branch_id=:b ORDER BY id LIMIT 1"),{'b':branch_id}).scalar_one_or_none()
    if table_id is None: raise RuntimeError('no table')
    table_id=int(table_id)

conn=engine.connect()
tx=conn.begin()
stamp=datetime.now().strftime('%Y%m%d%H%M%S%f')
try:
    pid=conn.execute(text("""
      INSERT INTO products(store_id,sku,name,base_price,production_station,is_active)
      VALUES(:s,:sku,:n,1000,'BAR',true)
      RETURNING id
    """),{'s':store_id,'sku':f'E2E-HA-{stamp}','n':f'__E2E_HA_{stamp}'}).scalar_one()

    sp=conn.begin_nested()
    blocked=False
    try:
        conn.execute(text("UPDATE products SET production_station='INVALID_STATION' WHERE id=:id"),{'id':pid})
        sp.commit()
    except IntegrityError:
        sp.rollback()
        blocked=True
    if not blocked: raise RuntimeError('invalid station was accepted')
    print('DB_INVALID_STATION_BLOCK_OK')

    conn.execute(text("UPDATE products SET production_station='BEP4' WHERE id=:id"),{'id':pid})

    sid=conn.execute(text("""
      INSERT INTO dining_sessions(branch_id,table_id,session_code,status,source,opened_by)
      VALUES(:b,:t,:c,'open','POS_V1',:u)
      RETURNING id
    """),{'b':branch_id,'t':table_id,'c':f'E2E-HA-{stamp}','u':actor}).scalar_one()

    oid=conn.execute(text("""
      INSERT INTO orders(
        branch_id,dining_session_id,order_no,status,
        subtotal,discount_total,grand_total,source,created_by
      )
      VALUES(:b,:s,:n,'confirmed',1000,0,1000,'POS_V1',:u)
      RETURNING id
    """),{'b':branch_id,'s':sid,'n':f'E2E-HA-{stamp}','u':actor}).scalar_one()

    conn.execute(text("""
      INSERT INTO order_items(
        order_id,product_id,product_name_snapshot,
        unit_price,quantity,line_total,status,created_by
      )
      VALUES(:o,:p,:n,1000,1,1000,'confirmed',:u)
    """),{'o':oid,'p':pid,'n':f'__E2E_HA_{stamp}','u':actor})

    cfg=kr.raw_config(conn,branch_id=branch_id)
    stations=[]
    for x in cfg['stations']:
        y=dict(x)
        y['is_active']=False if y['code']=='BEP4' else True
        stations.append(y)

    guard=False
    try:
        kr.update_config(
            conn,
            actor_user_id=actor,
            branch_id=branch_id,
            enabled=True,
            stations=stations,
        )
    except ValueError as exc:
        if 'ticket chưa kết thúc' not in str(exc):
            raise
        guard=True
        print('EXPECTED_GUARD',str(exc))
    if not guard: raise RuntimeError('live-ticket guard did not block')
    print('LIVE_TICKET_STATION_DISABLE_BLOCK_OK')

    kr.update_config(
        conn,
        actor_user_id=actor,
        branch_id=branch_id,
        enabled=False,
        stations=stations,
    )
    print('GLOBAL_KITCHEN_OFF_ALLOWED_OK')

finally:
    tx.rollback()
    conn.close()

with engine.connect() as c:
    left=c.execute(text("""
      SELECT
        (SELECT COUNT(*) FROM products WHERE name LIKE '__E2E_HA_%')
        +
        (SELECT COUNT(*) FROM orders WHERE order_no LIKE 'E2E-HA-%')
        +
        (SELECT COUNT(*) FROM dining_sessions WHERE session_code LIKE 'E2E-HA-%')
    """)).scalar_one()
if int(left)!=0: raise RuntimeError(f'E2E leftovers={left}')
print('E2E_ROLLBACK_OK')
PY
  E2E=$?
else
  E2E=1
fi
echo "E2E_RC=$E2E"

echo
echo '=== 9. DATA SAFETY ==='
if [ "$E2E" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
import json,os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)
before=json.load(open('/tmp/thip-hardening-a-before.json',encoding='utf-8'))

def norm(v):
    if v is None or isinstance(v,(str,int,float,bool)): return v
    return str(v)

with engine.connect() as c:
    inv=c.execute(text("""
      SELECT ib.quantity physical_qty,cb.quantity cost_qty,
             cb.inventory_value,cb.average_unit_cost
      FROM inventory_balances ib
      LEFT JOIN ingredient_cost_balances cb
        ON cb.warehouse_id=ib.warehouse_id
       AND cb.ingredient_id=ib.ingredient_id
      WHERE ib.warehouse_id=1 AND ib.ingredient_id=1
    """)).mappings().first()
    products=c.execute(text("SELECT id,production_station,is_active FROM products ORDER BY id")).mappings().all()
    config=c.execute(text("SELECT * FROM pos_kitchen_routing_settings ORDER BY branch_id")).mappings().all()
    counts={}
    for t in before['counts']:
        counts[t]=int(c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one())
    hist_orders=c.execute(text("SELECT * FROM orders WHERE id IN (1,2,3) ORDER BY id")).mappings().all()
    hist_items=c.execute(text("SELECT * FROM order_items WHERE id IN (1,2,3) ORDER BY id")).mappings().all()

after={
 'inventory':{k:norm(v) for k,v in dict(inv).items()} if inv else None,
 'products':[{k:norm(v) for k,v in dict(x).items()} for x in products],
 'config':[{k:norm(v) for k,v in dict(x).items()} for x in config],
 'counts':counts,
 'hist_orders':[{k:norm(v) for k,v in dict(x).items()} for x in hist_orders],
 'hist_items':[{k:norm(v) for k,v in dict(x).items()} for x in hist_items],
}
for k in after:
    if after[k]!=before[k]: raise RuntimeError('DATA_CHANGED:'+k)
print('COUNTS_AFTER',after['counts'])
print('INVENTORY_AFTER',after['inventory'])
print('PRODUCTS_UNCHANGED',len(after['products']))
print('KITCHEN_CONFIG_UNCHANGED')
print('HISTORICAL_ROWS_UNCHANGED')
print('DATA_SAFETY_OK')
PY
  SAFE=$?
else
  SAFE=1
fi
echo "SAFETY_RC=$SAFE"

rollback_all(){
  echo
  echo '=== ROLLBACK PHASE A ==='
  if [ "$MIG_APPLIED" -eq 1 ]; then
    ./.venv/bin/alembic downgrade 0005_kitchen_routing
    echo "DOWNGRADE_RC=$?"
  fi
  [ -f "$BK/kitchen_routing_v1.py" ] && cp -a "$BK/kitchen_routing_v1.py" app/kitchen_routing_v1.py
  rm -f "$MIG"
  ./.venv/bin/python -m py_compile app/kitchen_routing_v1.py
  echo "RESTORE_COMPILE_RC=$?"
  echo 'SOURCE_AND_SCHEMA_RESTORE_DONE'
}

if [ "$PRE" -eq 0 ] && [ "$WRITE" -eq 0 ] && [ "$COMPILE" -eq 0 ] && [ "$MIGRATE" -eq 0 ] && [ "$IMPORT" -eq 0 ] && [ "$E2E" -eq 0 ] && [ "$SAFE" -eq 0 ]; then
  DEPLOY=1
else
  DEPLOY=0
fi

echo
echo "DEPLOY_ALLOWED=$DEPLOY"

if [ "$DEPLOY" -ne 1 ]; then
  [ "$PRE" -eq 0 ] && rollback_all
  echo 'API_NOT_RESTARTED'
  echo 'BOT_NOT_RESTARTED'
  echo 'THIP_POS_HARDENING_V1_PHASE_A=BLOCKED'
else
  echo
  echo '=== 10. RESTART API ONLY ==='
  API_BEFORE="$(systemctl show thip-api.service -p MainPID --value)"
  BOT_BEFORE="$(systemctl show thip-telegram-bot.service -p MainPID --value)"
  systemctl restart thip-api.service
  sleep 5
  API_AFTER="$(systemctl show thip-api.service -p MainPID --value)"
  BOT_AFTER="$(systemctl show thip-telegram-bot.service -p MainPID --value)"
  echo "API_PID_BEFORE=$API_BEFORE"
  echo "API_PID_AFTER=$API_AFTER"
  echo "BOT_PID_BEFORE=$BOT_BEFORE"
  echo "BOT_PID_AFTER=$BOT_AFTER"

  POST=1
  systemctl is-active --quiet thip-api.service || POST=0
  [ "$BOT_BEFORE" = "$BOT_AFTER" ] || { echo 'BOT_PID_UNEXPECTEDLY_CHANGED'; POST=0; }

  curl -sS http://127.0.0.1:8110/health -o /tmp/thip-hardening-a-health.json
  [ "$?" -eq 0 ] || POST=0
  cat /tmp/thip-hardening-a-health.json 2>/dev/null || true
  echo

  LIVE_REV="$(./.venv/bin/alembic current 2>/dev/null | sed -n 's/^\([0-9A-Za-z_]*\).*/\1/p' | tail -1)"
  echo "LIVE_REV=$LIVE_REV"
  [ "$LIVE_REV" = '0006_pos_hardening_station' ] || POST=0

  ERRORS="$(journalctl -u thip-api.service --since "$CHECK_FROM" --no-pager | grep -Ei 'Traceback|ERROR|CRITICAL|SyntaxError|ImportError|ModuleNotFoundError' | tail -80 || true)"
  if [ -n "$ERRORS" ]; then echo "$ERRORS"; POST=0; else echo 'NO_NEW_CRITICAL_ERRORS'; fi

  systemctl show thip-api.service -p MainPID -p NRestarts -p ActiveState -p SubState
  echo "POST_OK=$POST"

  if [ "$POST" -ne 1 ]; then
    rollback_all
    systemctl restart thip-api.service
    sleep 5
    curl -sS http://127.0.0.1:8110/health || true
    echo
    echo 'THIP_POS_HARDENING_V1_PHASE_A=ROLLED_BACK'
  else
    echo
    echo '=== 11. FINAL PROOF ==='
    ./.venv/bin/alembic current
    grep -n -A55 -B5 'THIP_POS_HARDENING_V1_STATION_GUARD' app/kitchen_routing_v1.py | head -90 || true
    echo 'THIP_POS_HARDENING_V1_PHASE_A=FULL_FINAL_PASS'
  fi
fi

echo
echo '======================================================================'
echo ' 12. NEXT PHASE EXACT MAP - READ ONLY'
echo ' CANCEL + PRINT + QR + KITCHEN UI'
echo '======================================================================'

echo
echo '--- cancel_order ---'
sed -n '1825,2025p' app/pos_service.py || true

echo
echo '--- cancel_order_and_close ---'
sed -n '2960,3075p' app/pos_ops_v3.py || true

echo
echo '--- payment_print functions ---'
./.venv/bin/python - <<'PY'
import inspect
from app import payment_print_v1 as pp
for name in ('queue_kitchen','kitchen_data'):
    fn=getattr(pp,name,None)
    print('\nFUNCTION',name,'FOUND',bool(fn))
    if fn:
        print('SIGNATURE',inspect.signature(fn))
        print(inspect.getsource(fn))
PY

echo
echo '--- guest approve route ---'
grep -n -A120 -B35 'guest-requests.*approve' app/web_pos_routes.py || true

echo
echo '--- guest approve core candidates ---'
./.venv/bin/python - <<'PY'
import inspect
from app import guest_order
for name,obj in inspect.getmembers(guest_order,inspect.isfunction):
    if any(k in name.lower() for k in ('approve','confirm','accept')):
        print('\nFUNCTION',name)
        print('SIGNATURE',inspect.signature(obj))
        try: print(inspect.getsource(obj))
        except Exception as e: print('SOURCE_ERROR',type(e).__name__,str(e))
PY

echo
echo '--- kitchen UI / loadKitchen ---'
sed -n '755,825p' web/pos/index.html || true
sed -n '2625,2785p' web/pos/index.html || true

echo
echo '--- bulk station UI ---'
grep -n -A45 -B20 'id="mmBulkStation"' web/pos/index.html || true
grep -n -A120 -B15 'function mmBulkApplyFields' web/pos/index.html || true

echo
echo '======================================================================'
echo ' PHASE A + NEXT MAP DONE'
echo '======================================================================'
