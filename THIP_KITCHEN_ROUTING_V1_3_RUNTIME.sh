#!/usr/bin/env bash

cd /opt/thip || { echo 'KHONG_VAO_DUOC_/opt/thip'; }

CHECK_FROM="$(date --iso-8601=seconds)"
TS="$(date +%Y%m%d-%H%M%S)"
BK="/opt/thip/backups/kitchen-routing-v1-2-$TS"

# Resolve the REAL Alembic versions directory from the currently installed
# revision instead of assuming alembic/versions or migrations/versions.
MIG_DIR="$(./.venv/bin/python - <<'PYMIG'
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory

cfg=Config('alembic.ini')
script=ScriptDirectory.from_config(cfg)
rev=script.get_revision('0004_loss_investigation')
if rev is None or not getattr(rev,'path',None):
    raise SystemExit('Không xác định được file của revision 0004_loss_investigation')
p=Path(rev.path).resolve().parent
if not p.is_dir():
    raise SystemExit(f'Versions directory không tồn tại: {p}')
print(p)
PYMIG
)"
MIG_RESOLVE_RC=$?
MIG="$MIG_DIR/0005_kitchen_routing.py"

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
echo ' THIP KITCHEN ROUTING V1.3 - SAFE DEPLOY'
echo ' BẾP ON/OFF + BẾP 1-4 + NO-RECIPE CONFIRM'
echo '======================================================================'

echo
echo '=== 1. PRECHECK ==='

echo "ALEMBIC_MIG_DIR=$MIG_DIR"
echo "MIGRATION_FILE=$MIG"
if [ "$MIG_RESOLVE_RC" -ne 0 ] || [ -z "$MIG_DIR" ] || [ ! -d "$MIG_DIR" ]; then
  echo 'MIGRATION_DIR_RESOLVE_FAILED'
  PRE=1
else
  echo 'MIGRATION_DIR_RESOLVE_OK'
fi

for f in app/pos_service.py app/pos_ops_v3.py app/web_pos_routes.py app/menu_manager_v2.py web/pos/index.html alembic.ini; do
  [ -f "$f" ] || { echo "MISSING=$f"; PRE=1; }
done

CURRENT="$(./.venv/bin/alembic current 2>/dev/null | sed -n 's/^\([0-9A-Za-z_]*\).*/\1/p' | tail -1)"
echo "CURRENT_REV=$CURRENT"
[ "$CURRENT" = '0004_loss_investigation' ] || PRE=1
[ ! -e "$MIG" ] || { echo "ALREADY_EXISTS=$MIG"; PRE=1; }

grep -q 'THIP_ALLOW_NO_RECIPE_MENU_V24' app/menu_manager_v2.py || { echo 'MISSING_MENU_POLICY_V24'; PRE=1; }
grep -q 'THIP_ALLOW_NO_RECIPE_POS_V24' app/pos_ops_v3.py || { echo 'MISSING_POS_POLICY_V24'; PRE=1; }
grep -q 'Món chưa có công thức đang hoạt động\.' app/pos_service.py || { echo 'MISSING_EXPECTED_RECIPE_ERROR'; PRE=1; }
grep -q 'def kitchen_board' app/pos_ops_v3.py || { echo 'MISSING_KITCHEN_BOARD'; PRE=1; }
grep -q 'id="mmEditStation"' web/pos/index.html || { echo 'MISSING_MM_EDIT_STATION'; PRE=1; }
grep -q 'Xác nhận / Gửi chế biến' web/pos/index.html || { echo 'MISSING_CONFIRM_TEXT'; PRE=1; }
grep -q 'THIP_KITCHEN_ROUTING_V1_NO_RECIPE' app/pos_service.py && { echo 'OLD_V1_PARTIAL_MARKER_FOUND'; PRE=1; } || true
grep -q 'THIP_KITCHEN_ROUTING_V1_1_NO_RECIPE' app/pos_service.py && { echo 'V11_ALREADY_INSTALLED'; PRE=1; } || true

./.venv/bin/python - <<'PY'
import ast
from pathlib import Path

p=Path('app/pos_service.py')
s=p.read_text(encoding='utf-8')
t=ast.parse(s)

funcs={
    n.name:n for n in t.body
    if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))
}
confirm=funcs.get('confirm_order')
consume=funcs.get('_consume_order_item')
if confirm is None or consume is None:
    raise RuntimeError('Thiếu confirm_order hoặc _consume_order_item')

parents={}
for n in ast.walk(confirm):
    for c in ast.iter_child_nodes(n):
        parents[c]=n

calls=[
    n for n in ast.walk(confirm)
    if isinstance(n,ast.Call)
    and isinstance(n.func,ast.Name)
    and n.func.id=='_consume_order_item'
]
print('CONFIRM_CONSUME_CALL_COUNT',len(calls))
if len(calls)!=1:
    raise RuntimeError(f'confirm_order phải gọi _consume_order_item đúng 1 lần, hiện có {len(calls)}')

call=calls[0]
parent=parents.get(call)
print('CONSUME_CALL_PARENT',type(parent).__name__,getattr(parent,'lineno',None))
if not isinstance(parent,ast.Assign) or len(parent.targets)!=1:
    raise RuntimeError('Contract thay đổi: _consume_order_item không còn được gán trực tiếp')
target=parent.targets[0]
if not isinstance(target,ast.Name) or target.id!='consumption':
    raise RuntimeError('Contract thay đổi: target không phải consumption')

loads=[
    n for n in ast.walk(confirm)
    if isinstance(n,ast.Name)
    and n.id=='consumption'
    and isinstance(n.ctx,ast.Load)
]
print('CONSUMPTION_LOADS',[(n.lineno,type(parents.get(n)).__name__) for n in loads])
if len(loads)!=1:
    raise RuntimeError(f'consumption phải chỉ được đọc 1 lần, hiện có {len(loads)}')
load=loads[0]
use=parents.get(load)
if not (
    isinstance(use,ast.Call)
    and isinstance(use.func,ast.Attribute)
    and use.func.attr=='append'
    and isinstance(use.func.value,ast.Name)
    and use.func.value.id=='consumptions'
    and len(use.args)==1
    and use.args[0] is load
):
    raise RuntimeError('Contract thay đổi: consumption không chỉ được append vào consumptions')

ret_segments=[]
for n in ast.walk(consume):
    if isinstance(n,ast.Return):
        ret_segments.append(ast.get_source_segment(s,n) or '')
joined='\n'.join(ret_segments)
if 'ALREADY_CONSUMED' not in joined or 'CONSUMED' not in joined:
    raise RuntimeError('Return contract _consume_order_item không còn như map đã xác nhận')

print('RETURN_CONTRACT_DICT_OK')
print('AST_PRECHECK_OK')
PY
[ "$?" -eq 0 ] || PRE=1

echo "PRECHECK_RC=$PRE"

if [ "$PRE" -eq 0 ]; then
  cp -a app/pos_service.py "$BK/pos_service.py"
  cp -a app/pos_ops_v3.py "$BK/pos_ops_v3.py"
  cp -a app/web_pos_routes.py "$BK/web_pos_routes.py"
  cp -a web/pos/index.html "$BK/index.html"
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
    inv=c.execute(text('''
      SELECT ib.quantity physical_qty, cb.quantity cost_qty,
             cb.inventory_value, cb.average_unit_cost
      FROM inventory_balances ib
      LEFT JOIN ingredient_cost_balances cb
        ON cb.warehouse_id=ib.warehouse_id AND cb.ingredient_id=ib.ingredient_id
      WHERE ib.warehouse_id=1 AND ib.ingredient_id=1
    ''')).mappings().first()
    products=c.execute(text('SELECT id,production_station,is_active FROM products ORDER BY id')).mappings().all()
    orders=c.execute(text('SELECT * FROM orders WHERE id IN (1,2,3) ORDER BY id')).mappings().all()
    sessions=c.execute(text('SELECT * FROM dining_sessions WHERE id IN (1,2,3) ORDER BY id')).mappings().all()
    items=c.execute(text('SELECT * FROM order_items WHERE id IN (1,2,3) ORDER BY id')).mappings().all()

payload={
 'inventory':{k:norm(v) for k,v in dict(inv).items()} if inv else None,
 'products':[{k:norm(v) for k,v in dict(x).items()} for x in products],
 'orders':[{k:norm(v) for k,v in dict(x).items()} for x in orders],
 'sessions':[{k:norm(v) for k,v in dict(x).items()} for x in sessions],
 'items':[{k:norm(v) for k,v in dict(x).items()} for x in items],
}
json.dump(payload,open('/tmp/thip-kitchen-v11-before.json','w',encoding='utf-8'),ensure_ascii=False,sort_keys=True)
print('INVENTORY_BEFORE',payload['inventory'])
print('PRODUCT_COUNT_BEFORE',len(payload['products']))
print('HISTORICAL_SNAPSHOT_OK')
PY
  [ "$?" -eq 0 ] || PRE=1
fi

echo "SNAPSHOT_RC=$PRE"

echo
echo '=== 3. WRITE MIGRATION + CORE ==='

if [ "$PRE" -eq 0 ]; then
WRITE=0
cat > "$MIG" <<'PYFILE'
"""Kitchen routing V1.

Revision ID: 0005_kitchen_routing
Revises: 0004_loss_investigation
"""
from alembic import op
import sqlalchemy as sa

revision='0005_kitchen_routing'
down_revision='0004_loss_investigation'
branch_labels=None
depends_on=None

def upgrade():
    op.create_table(
        'pos_kitchen_routing_settings',
        sa.Column('branch_id',sa.BigInteger(),sa.ForeignKey('branches.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('enabled',sa.Boolean(),nullable=False,server_default=sa.text('false')),
        sa.Column('station1_name',sa.String(100),nullable=False,server_default='Bếp 1'),
        sa.Column('station1_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station2_name',sa.String(100),nullable=False,server_default='Bếp 2'),
        sa.Column('station2_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station3_name',sa.String(100),nullable=False,server_default='Bếp 3'),
        sa.Column('station3_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('station4_name',sa.String(100),nullable=False,server_default='Bếp 4'),
        sa.Column('station4_active',sa.Boolean(),nullable=False,server_default=sa.text('true')),
        sa.Column('updated_by',sa.BigInteger(),sa.ForeignKey('users.id'),nullable=True),
        sa.Column('updated_at',sa.DateTime(timezone=True),nullable=False,server_default=sa.text('now()')),
    )
    op.execute('''
      INSERT INTO pos_kitchen_routing_settings(branch_id,enabled)
      SELECT id,false FROM branches
      ON CONFLICT (branch_id) DO NOTHING
    ''')

def downgrade():
    op.drop_table('pos_kitchen_routing_settings')
PYFILE
[ "$?" -eq 0 ] || WRITE=1
[ -s "$MIG" ] || { echo "MIGRATION_WRITE_FAILED=$MIG"; WRITE=1; }

cat > app/kitchen_routing_v1.py <<'PYFILE'
from __future__ import annotations
import json
from sqlalchemy import text

CODES=('BAR','BEP2','BEP3','BEP4')
DEFAULT_NAMES=('Bếp 1','Bếp 2','Bếp 3','Bếp 4')

def _ctx(conn,branch_id:int):
    r=conn.execute(text('''
      SELECT b.id branch_id,b.store_id,s.organization_id
      FROM branches b JOIN stores s ON s.id=b.store_id
      WHERE b.id=:branch_id AND b.status='active' AND s.status='active'
    '''),{'branch_id':int(branch_id)}).mappings().first()
    if not r: raise ValueError('Chi nhánh không hợp lệ hoặc đã ngừng hoạt động.')
    return dict(r)

def _actor(conn,*,actor_user_id:int,branch_id:int,permission:str):
    ctx=_ctx(conn,branch_id)
    u=conn.execute(text('SELECT id,organization_id,full_name,status FROM users WHERE id=:id'),{'id':int(actor_user_id)}).mappings().first()
    if not u or str(u['status']).lower()!='active' or int(u['organization_id'])!=int(ctx['organization_id']):
        raise PermissionError('Tài khoản không thuộc chi nhánh này hoặc đã ngừng hoạt động.')
    ok=conn.execute(text('''
      SELECT EXISTS(
        SELECT 1 FROM user_roles ur
        JOIN roles r ON r.id=ur.role_id
        JOIN role_permissions rp ON rp.role_id=r.id
        JOIN permissions p ON p.id=rp.permission_id
        WHERE ur.user_id=:uid AND r.organization_id=:org AND p.code=:perm
          AND (ur.branch_id IS NULL OR ur.branch_id=:branch_id)
      )
    '''),{'uid':int(actor_user_id),'org':int(ctx['organization_id']),'perm':permission,'branch_id':int(branch_id)}).scalar_one()
    if not ok: raise PermissionError(f'Thiếu quyền: {permission}')
    out=dict(u); out.update(ctx); return out

def raw_config(conn,*,branch_id:int):
    r=conn.execute(text('SELECT * FROM pos_kitchen_routing_settings WHERE branch_id=:id'),{'id':int(branch_id)}).mappings().first()
    if not r:
        return {'branch_id':int(branch_id),'enabled':False,'stations':[
          {'code':c,'name':n,'sort_order':i,'is_active':True}
          for i,(c,n) in enumerate(zip(CODES,DEFAULT_NAMES),1)
        ]}
    return {'branch_id':int(branch_id),'enabled':bool(r['enabled']),'stations':[
      {'code':'BAR','name':r['station1_name'],'sort_order':1,'is_active':bool(r['station1_active'])},
      {'code':'BEP2','name':r['station2_name'],'sort_order':2,'is_active':bool(r['station2_active'])},
      {'code':'BEP3','name':r['station3_name'],'sort_order':3,'is_active':bool(r['station3_active'])},
      {'code':'BEP4','name':r['station4_name'],'sort_order':4,'is_active':bool(r['station4_active'])},
    ]}

def get_config(conn,*,actor_user_id:int,branch_id:int):
    _actor(conn,actor_user_id=actor_user_id,branch_id=branch_id,permission='pos.view')
    return raw_config(conn,branch_id=branch_id)

def update_config(conn,*,actor_user_id:int,branch_id:int,enabled:bool,stations:list[dict]):
    actor=_actor(conn,actor_user_id=actor_user_id,branch_id=branch_id,permission='pos.menu.manage')
    before=raw_config(conn,branch_id=branch_id)
    if not isinstance(stations,list) or len(stations)!=4:
        raise ValueError('Kitchen Routing V1 phải có đúng 4 trạm.')
    by={}
    for x in stations:
        code=str(x.get('code') or '').strip().upper()
        name=str(x.get('name') or '').strip()
        if code not in CODES: raise ValueError(f'Mã trạm không hợp lệ: {code or "-"}')
        if not name: raise ValueError(f'Tên {code} không được để trống.')
        if len(name)>100: raise ValueError(f'Tên {code} tối đa 100 ký tự.')
        by[code]={'name':name,'is_active':bool(x.get('is_active',True))}
    if set(by)!=set(CODES): raise ValueError('Phải cấu hình đủ BAR/BEP2/BEP3/BEP4.')
    names=[by[c]['name'].casefold() for c in CODES]
    if len(names)!=len(set(names)): raise ValueError('Tên 4 trạm không được trùng nhau.')
    p={'branch_id':int(branch_id),'enabled':bool(enabled),'uid':int(actor_user_id)}
    for i,c in enumerate(CODES,1):
        p[f'n{i}']=by[c]['name']; p[f'a{i}']=by[c]['is_active']
    conn.execute(text('''
      INSERT INTO pos_kitchen_routing_settings(
        branch_id,enabled,
        station1_name,station1_active,station2_name,station2_active,
        station3_name,station3_active,station4_name,station4_active,
        updated_by,updated_at
      ) VALUES(
        :branch_id,:enabled,:n1,:a1,:n2,:a2,:n3,:a3,:n4,:a4,:uid,now()
      )
      ON CONFLICT(branch_id) DO UPDATE SET
        enabled=EXCLUDED.enabled,
        station1_name=EXCLUDED.station1_name,station1_active=EXCLUDED.station1_active,
        station2_name=EXCLUDED.station2_name,station2_active=EXCLUDED.station2_active,
        station3_name=EXCLUDED.station3_name,station3_active=EXCLUDED.station3_active,
        station4_name=EXCLUDED.station4_name,station4_active=EXCLUDED.station4_active,
        updated_by=EXCLUDED.updated_by,updated_at=now()
    '''),p)
    after=raw_config(conn,branch_id=branch_id)
    conn.execute(text('''
      INSERT INTO audit_logs(
        organization_id,branch_id,user_id,action,entity_type,entity_id,before_data,after_data
      ) VALUES(:org,:branch_id,:uid,'KITCHEN_ROUTING_UPDATED','pos_kitchen_routing_settings',:eid,CAST(:before AS json),CAST(:after AS json))
    '''),{
      'org':int(actor['organization_id']),'branch_id':int(branch_id),'uid':int(actor_user_id),'eid':str(branch_id),
      'before':json.dumps(before,ensure_ascii=False,default=str),'after':json.dumps(after,ensure_ascii=False,default=str),
    })
    return after
PYFILE
[ "$?" -eq 0 ] || WRITE=1
[ -s app/kitchen_routing_v1.py ] || { echo 'CORE_MODULE_WRITE_FAILED'; WRITE=1; }
if [ "$WRITE" -eq 0 ]; then
  echo 'MIGRATION_AND_CORE_WRITE_OK'
fi
else
  WRITE=1
fi

echo "WRITE_BASE_RC=$WRITE"

echo
echo '=== 4. PATCH PYTHON CORE + ROUTES ==='

if [ "$WRITE" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from pathlib import Path

p=Path('app/pos_service.py'); s=p.read_text(encoding='utf-8')
if 'THIP_KITCHEN_ROUTING_V1_1_NO_RECIPE' in s: raise RuntimeError('pos_service V1.1 marker đã tồn tại')
s += r'''

# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_NO_RECIPE
# Missing recipe: confirm sale, skip inventory consumption for that item.
# Preserve the dictionary return contract consumed by confirm_order.
# ======================================================================
_thip_consume_order_item_before_kitchen_v11 = _consume_order_item

def _consume_order_item(conn, *, actor, warehouse_id, item):
    try:
        return _thip_consume_order_item_before_kitchen_v11(
            conn, actor=actor, warehouse_id=warehouse_id, item=item
        )
    except ValueError as exc:
        if str(exc).strip() == "Món chưa có công thức đang hoạt động.":
            return {
                "status": "SKIPPED_NO_RECIPE",
                "order_item_id": int(item["id"]),
                "recipe_id": None,
                "recipe_version_id": None,
                "ingredients": [],
            }
        raise
'''
p.write_text(s,encoding='utf-8')

p=Path('app/pos_ops_v3.py'); s=p.read_text(encoding='utf-8')
if 'THIP_KITCHEN_ROUTING_V1_1_BOARD' in s: raise RuntimeError('pos_ops marker đã tồn tại')
s += r'''

# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_BOARD
# ======================================================================
_thip_kitchen_board_before_v11 = kitchen_board

def kitchen_board(conn, *, actor_user_id: int, branch_id: int, station=None):
    from app import kitchen_routing_v1 as _kr
    result=_thip_kitchen_board_before_v11(
        conn, actor_user_id=actor_user_id, branch_id=branch_id, station=station
    )
    cfg=_kr.raw_config(conn,branch_id=branch_id)
    names={x['code']:x['name'] for x in cfg['stations'] if x['is_active']}
    wanted=str(station or '').strip().upper() or None
    def filt(rows):
        out=[]
        for raw in rows or []:
            row=dict(raw)
            code=str(row.get('production_station') or '').strip().upper()
            if not code or code not in names: continue
            if wanted and code!=wanted: continue
            row['production_station_code']=code
            row['production_station']=names[code]
            out.append(row)
        return out
    if isinstance(result,dict):
        out=dict(result)
        for key in ('confirmed','preparing','ready'):
            if key in out: out[key]=[] if not cfg['enabled'] else filt(out.get(key))
        return out
    if isinstance(result,list):
        return [] if not cfg['enabled'] else filt(result)
    return result
'''
p.write_text(s,encoding='utf-8')

p=Path('app/web_pos_routes.py'); s=p.read_text(encoding='utf-8')
if 'THIP_KITCHEN_ROUTING_V1_1_ROUTES' in s: raise RuntimeError('route marker đã tồn tại')
s += r'''

# ======================================================================
# THIP_KITCHEN_ROUTING_V1_1_ROUTES
# ======================================================================
from app import kitchen_routing_v1 as kitchen_routing_v1

class KitchenRoutingStationRequest(BaseModel):
    code: str
    name: str
    is_active: bool = True

class KitchenRoutingUpdateRequest(BaseModel):
    branch_id: int
    enabled: bool
    stations: list[KitchenRoutingStationRequest]

@router.get('/api/v1/webpos/kitchen-routing')
def web_kitchen_routing_get(branch_id: int, request: Request):
    try:
        with engine.begin() as conn:
            user=_auth(conn,request)
            result=kitchen_routing_v1.get_config(
                conn,actor_user_id=user['user_id'],branch_id=branch_id
            )
    except PermissionError as exc:
        _permission_error(exc)
    except ValueError as exc:
        _value_error(exc)
    return {'status':'ok','data':result}

@router.patch('/api/v1/webpos/kitchen-routing')
def web_kitchen_routing_update(payload: KitchenRoutingUpdateRequest, request: Request):
    _client_guard(request)
    try:
        with engine.begin() as conn:
            user=_auth(conn,request)
            result=kitchen_routing_v1.update_config(
                conn,
                actor_user_id=user['user_id'],
                branch_id=payload.branch_id,
                enabled=payload.enabled,
                stations=[x.model_dump() if hasattr(x,'model_dump') else x.dict() for x in payload.stations],
            )
    except PermissionError as exc:
        _permission_error(exc)
    except ValueError as exc:
        _value_error(exc)
    return {'status':'ok','data':result}
'''
p.write_text(s,encoding='utf-8')
print('PYTHON_PATCH_OK')
PY
  [ "$?" -eq 0 ] || WRITE=1
fi

echo "PYTHON_PATCH_RC=$WRITE"

echo
echo '=== 5. PATCH WEB UI ==='

if [ "$WRITE" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from pathlib import Path
import re
p=Path('web/pos/index.html'); s=p.read_text(encoding='utf-8')
if 'THIP_KITCHEN_ROUTING_V1_1_UI' in s: raise RuntimeError('UI marker đã tồn tại')

old='    Xác nhận / Gửi chế biến'
if s.count(old)!=1: raise RuntimeError(f'confirm label count={s.count(old)}')
s=s.replace(old,'    ${window.thipKitchenEnabled === true ? "Xác nhận / Gửi chế biến" : "Xác nhận đơn"}',1)

old='"Đã gửi chế biến và trừ nguyên liệu."'
if s.count(old)!=1: raise RuntimeError(f'confirm toast count={s.count(old)}')
s=s.replace(old,'(window.thipKitchenEnabled === true ? "Đã xác nhận đơn. Món có công thức đã trừ kho; món có trạm đã gửi chế biến." : "Đã xác nhận đơn. Món có công thức đã trừ kho.")',1)

s=s.replace('🔒 Chưa công thức','⚠️ Chưa công thức')
s=s.replace('🔒 Chưa có công thức','⚠️ Chưa có công thức')
guard='${!p.has_recipe?"disabled":""}'
if guard not in s: raise RuntimeError('missing UI recipe disabled guard')
s=s.replace(guard,'',1)

old='${mmEsc(p.production_station||"—")}'
if old not in s: raise RuntimeError('missing station label')
s=s.replace(old,'${mmEsc(thipKitchenStationLabel(p.production_station))}',1)

pat=re.compile(r'<input\s+id="mmEditStation"[\s\S]{0,350}?placeholder="BAR / BẾP">')
s,n=pat.subn('<select id="mmEditStation">\n    ${thipKitchenStationOptions(p.production_station)}\n   </select>',s,count=1)
if n!=1: raise RuntimeError(f'mmEditStation replace={n}')

anchor='''   <button
    class="mm-btn"
    onclick="mmV2Load()">
    ↻ Làm mới
   </button>'''
if s.count(anchor)!=1: raise RuntimeError('missing Menu V2 refresh anchor')
s=s.replace(anchor,anchor+'''\n\n   ${\n    hasPermission("pos.menu.manage")\n    ?`<button class="mm-btn dark" onclick="thipKitchenOpenSettings()">⚙️ Bếp / Chế biến</button>`\n    :""\n   }''',1)

copies={
'Duyệt xong mới trừ nguyên liệu và gửi Bếp/Bar.':'Duyệt xong mới xác nhận đơn; món có công thức mới trừ kho, món có trạm mới gửi chế biến.',
'Sau bước này hệ thống sẽ xác nhận order, trừ recipe/kho và gửi Bếp/Bar.':'Sau bước này hệ thống sẽ xác nhận đơn. Món có công thức mới trừ kho; món có trạm mới gửi chế biến.',
'Đã duyệt và gửi Bếp/Bar.':'Đã duyệt yêu cầu gọi món.',
'Khách gửi yêu cầu → nhân viên duyệt → mới trừ kho và gửi Bếp/Bar.':'Khách gửi yêu cầu → nhân viên duyệt → xác nhận đơn theo cấu hình kho và chế biến.',
'Sau khi duyệt, hệ thống sẽ tạo order, xác nhận recipe, trừ kho và gửi Bếp/Bar.':'Sau khi duyệt, hệ thống sẽ tạo và xác nhận đơn. Món có công thức mới trừ kho; món có trạm mới gửi chế biến.',
}
for a,b in copies.items(): s=s.replace(a,b)

ui=r'''
<!-- THIP_KITCHEN_ROUTING_V1_1_UI -->
<div id="thipKitchenConfigModal" style="display:none;position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.45);align-items:center;justify-content:center;padding:18px">
 <div style="width:min(620px,96vw);max-height:90vh;overflow:auto;background:#fff;border-radius:16px;padding:18px;box-shadow:0 12px 40px rgba(0,0,0,.25)">
  <div style="display:flex;justify-content:space-between;gap:12px;align-items:center">
   <div><b style="font-size:20px">⚙️ Bếp / Chế biến</b><div class="meta">Tắt Bếp: đơn vẫn xác nhận bình thường, không hiện Kitchen Board.</div></div>
   <button class="btn secondary small" onclick="thipKitchenCloseSettings()">Đóng</button>
  </div>
  <label style="display:flex;gap:10px;align-items:center;padding:12px;border:1px solid #e3e4e7;border-radius:12px;margin:14px 0">
   <input id="thipKitchenEnabledInput" type="checkbox" style="width:20px;height:20px"><b>Sử dụng Bếp / Chế biến</b>
  </label>
  <div id="thipKitchenStationRows"></div>
  <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">
   <button class="btn secondary" onclick="thipKitchenCloseSettings()">Hủy</button>
   <button class="btn ok" onclick="thipKitchenSaveSettings()">Lưu cấu hình</button>
  </div>
 </div>
</div>
<script>
(function(){
 window.thipKitchenEnabled=false;
 window.thipKitchenRouting={enabled:false,stations:[
  {code:"BAR",name:"Bếp 1",sort_order:1,is_active:true},
  {code:"BEP2",name:"Bếp 2",sort_order:2,is_active:true},
  {code:"BEP3",name:"Bếp 3",sort_order:3,is_active:true},
  {code:"BEP4",name:"Bếp 4",sort_order:4,is_active:true}
 ]};
 function bid(){try{return (typeof branchId!=="undefined"&&Number(branchId)>0)?Number(branchId):0}catch(e){return 0}}
 function esc(v){return String(v??"").replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;").replaceAll("'","&#039;")}
 window.thipKitchenStationLabel=function(code){code=String(code||"").trim().toUpperCase();if(!code)return "Không gửi bếp";const s=(window.thipKitchenRouting?.stations||[]).find(x=>String(x.code||"").toUpperCase()===code);return s?.name||code};
 window.thipKitchenStationOptions=function(selected){selected=String(selected||"").trim().toUpperCase();let h=`<option value="" ${!selected?"selected":""}>Không gửi bếp</option>`;for(const x of (window.thipKitchenRouting?.stations||[]).filter(x=>x.is_active||String(x.code||"").toUpperCase()===selected)){const c=String(x.code||"").toUpperCase();h+=`<option value="${esc(c)}" ${c===selected?"selected":""}>${esc(x.name)}</option>`}return h};
 async function req(url,opt={}){const r=await fetch(url,{credentials:"same-origin",...opt,headers:{"X-Requested-With":"XMLHttpRequest",...(opt.headers||{})}});let j={};try{j=await r.json()}catch(e){}if(!r.ok)throw new Error(typeof j?.detail==="string"?j.detail:(j?.message||`HTTP ${r.status}`));return j?.data??j}
 window.thipKitchenApplyUi=function(){const on=window.thipKitchenEnabled===true;const nav=document.getElementById("navKitchen");if(nav)nav.style.display=on?"":"none";document.querySelectorAll('button[onclick="confirmOrder()"]')?.forEach(b=>{const label=on?"Xác nhận / Gửi chế biến":"Xác nhận đơn";if(String(b.textContent||"").trim()!==label)b.textContent=label})};
 window.thipKitchenReloadConfig=async function(){const b=bid();if(!b)return null;const d=await req(`/api/v1/webpos/kitchen-routing?branch_id=${encodeURIComponent(b)}`);window.thipKitchenRouting=d;window.thipKitchenEnabled=d?.enabled===true;window.thipKitchenApplyUi();return d};
 window.thipKitchenRenderSettingsRows=function(){const root=document.getElementById("thipKitchenStationRows");if(!root)return;root.innerHTML=(window.thipKitchenRouting?.stations||[]).map(x=>`<div style="display:grid;grid-template-columns:82px 1fr 100px;gap:10px;align-items:center;border:1px solid #e3e4e7;border-radius:12px;padding:10px;margin-bottom:8px"><b>${esc(x.code)}</b><input class="thip-kitchen-name" data-code="${esc(x.code)}" value="${esc(x.name)}" maxlength="100" style="width:100%;box-sizing:border-box;padding:9px;border:1px solid #ccc;border-radius:9px"><label style="display:flex;gap:6px;align-items:center;justify-content:flex-end"><input class="thip-kitchen-active" data-code="${esc(x.code)}" type="checkbox" ${x.is_active?"checked":""}>Bật</label></div>`).join("")};
 window.thipKitchenOpenSettings=async function(){try{if(typeof hasPermission==="function"&&!hasPermission("pos.menu.manage"))throw new Error("Bạn không có quyền quản lý menu.");await window.thipKitchenReloadConfig();document.getElementById("thipKitchenEnabledInput").checked=window.thipKitchenEnabled===true;window.thipKitchenRenderSettingsRows();document.getElementById("thipKitchenConfigModal").style.display="flex"}catch(e){typeof toast==="function"?toast(e.message,true):alert(e.message)}};
 window.thipKitchenCloseSettings=function(){const m=document.getElementById("thipKitchenConfigModal");if(m)m.style.display="none"};
 window.thipKitchenSaveSettings=async function(){try{const b=bid();if(!b)throw new Error("Chưa xác định được chi nhánh.");const stations=(window.thipKitchenRouting?.stations||[]).map(x=>{const c=String(x.code||"").toUpperCase();return {code:c,name:String(document.querySelector(`.thip-kitchen-name[data-code="${CSS.escape(c)}"]`)?.value||"").trim(),is_active:document.querySelector(`.thip-kitchen-active[data-code="${CSS.escape(c)}"]`)?.checked===true}});const enabled=document.getElementById("thipKitchenEnabledInput")?.checked===true;const d=await req("/api/v1/webpos/kitchen-routing",{method:"PATCH",headers:{"Content-Type":"application/json"},body:JSON.stringify({branch_id:b,enabled,stations})});window.thipKitchenRouting=d;window.thipKitchenEnabled=d?.enabled===true;window.thipKitchenApplyUi();window.thipKitchenCloseSettings();if(typeof toast==="function")toast(enabled?"Đã bật Bếp / Chế biến.":"Đã tắt Bếp / Chế biến.");if(typeof mmV2Load==="function"&&document.getElementById("mmRows"))await mmV2Load();if(enabled&&typeof loadKitchen==="function")await loadKitchen()}catch(e){typeof toast==="function"?toast(e.message,true):alert(e.message)}};
 new MutationObserver(()=>window.thipKitchenApplyUi()).observe(document.body,{childList:true,subtree:true});
 let tries=0;const timer=setInterval(async()=>{tries++;if(bid()||tries>=60){clearInterval(timer);if(bid())try{await window.thipKitchenReloadConfig()}catch(e){console.warn("Kitchen routing config",e)}}},500);
 window.addEventListener("focus",()=>{if(bid())window.thipKitchenReloadConfig().catch(()=>{})});
 window.thipKitchenApplyUi();
})();
</script>
'''
if '</body>' not in s: raise RuntimeError('missing </body>')
s=s.replace('</body>',ui+'\n</body>',1)
p.write_text(s,encoding='utf-8')
print('WEB_UI_PATCH_OK')
PY
  [ "$?" -eq 0 ] || WRITE=1
fi

echo "WRITE_RC=$WRITE"

echo
echo '=== 6. COMPILE GATE ==='

if [ "$WRITE" -eq 0 ]; then
  ./.venv/bin/python -m py_compile app/kitchen_routing_v1.py app/pos_service.py app/pos_ops_v3.py app/web_pos_routes.py "$MIG"
  COMPILE=$?
else
  COMPILE=1
fi

echo "COMPILE_RC=$COMPILE"

echo
echo '=== 7. MIGRATION ==='

if [ "$COMPILE" -eq 0 ]; then
  ./.venv/bin/alembic upgrade head
  MIGRATE=$?
  NEWREV="$(./.venv/bin/alembic current 2>/dev/null | sed -n 's/^\([0-9A-Za-z_]*\).*/\1/p' | tail -1)"
  echo "NEW_REV=$NEWREV"
  if [ "$NEWREV" = '0005_kitchen_routing' ]; then MIG_APPLIED=1; else MIGRATE=1; fi
else
  MIGRATE=1
fi

echo "MIGRATE_RC=$MIGRATE"

echo
echo '=== 8. IMPORT GATE ==='

if [ "$MIGRATE" -eq 0 ]; then
  timeout 180s ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
from app import kitchen_routing_v1,pos_service,pos_ops_v3,web_pos_routes
assert hasattr(pos_service,'_thip_consume_order_item_before_kitchen_v11')
assert hasattr(pos_ops_v3,'_thip_kitchen_board_before_v11')
print('IMPORT_GATE_OK')
PY
  IMPORT=$?
else
  IMPORT=1
fi

echo "IMPORT_RC=$IMPORT"

echo
echo '=== 9. E2E ROLLBACK ==='

if [ "$IMPORT" -eq 0 ]; then
  timeout 180s ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
from datetime import datetime
import os
from sqlalchemy import create_engine,text
from app import kitchen_routing_v1 as kr
from app import pos_service
from app import pos_ops_v3 as ops
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)

def flatten(r):
    if isinstance(r,list): return [dict(x) for x in r]
    if isinstance(r,dict):
        out=[]
        for k in ('confirmed','preparing','ready'):
            if isinstance(r.get(k),list): out += [dict(x) for x in r[k]]
        return out
    return []

with engine.connect() as c:
    b=c.execute(text("SELECT id,store_id FROM branches WHERE status='active' ORDER BY id LIMIT 1")).mappings().first()
    if not b: raise RuntimeError('no active branch')
    branch_id=int(b['id']); store_id=int(b['store_id'])
    actor=c.execute(text('''
      SELECT u.id FROM users u WHERE u.status='active'
      AND NOT EXISTS(
        SELECT req.code FROM (VALUES('pos.order'),('pos.prepare'),('pos.view'),('pos.menu.manage')) req(code)
        WHERE NOT EXISTS(
          SELECT 1 FROM user_roles ur
          JOIN role_permissions rp ON rp.role_id=ur.role_id
          JOIN permissions p ON p.id=rp.permission_id
          WHERE ur.user_id=u.id AND p.code=req.code AND (ur.branch_id IS NULL OR ur.branch_id=:b)
        )
      ) ORDER BY u.id LIMIT 1
    '''),{'b':branch_id}).scalar_one_or_none()
    if actor is None: raise RuntimeError('no actor with required permissions')
    actor=int(actor)
    table_id=c.execute(text('''
      SELECT t.id FROM restaurant_tables t WHERE t.branch_id=:b
      AND NOT EXISTS(SELECT 1 FROM dining_sessions ds WHERE ds.table_id=t.id AND ds.status='open')
      ORDER BY t.id LIMIT 1
    '''),{'b':branch_id}).scalar_one_or_none()
    if table_id is None: table_id=c.execute(text('SELECT id FROM restaurant_tables WHERE branch_id=:b ORDER BY id LIMIT 1'),{'b':branch_id}).scalar_one_or_none()
    if table_id is None: raise RuntimeError('no table')
    warehouse_id=c.execute(text('SELECT id FROM warehouses WHERE branch_id=:b ORDER BY id LIMIT 1'),{'b':branch_id}).scalar_one_or_none()
    if warehouse_id is None: raise RuntimeError('no warehouse')
    table_id=int(table_id); warehouse_id=int(warehouse_id)

conn=engine.connect(); tx=conn.begin(); stamp=datetime.now().strftime('%Y%m%d%H%M%S%f')
try:
    inv0=conn.execute(text('SELECT quantity FROM inventory_balances WHERE warehouse_id=:w AND ingredient_id=1'),{'w':warehouse_id}).scalar_one_or_none()
    pid=conn.execute(text('''
      INSERT INTO products(store_id,sku,name,base_price,production_station,is_active)
      VALUES(:s,:sku,:n,1000,'BEP2',true) RETURNING id
    '''),{'s':store_id,'sku':f'E2E-KITCHEN-{stamp}','n':f'__E2E_NO_RECIPE_{stamp}'}).scalar_one()
    sid=conn.execute(text('''
      INSERT INTO dining_sessions(branch_id,table_id,session_code,status,source,opened_by)
      VALUES(:b,:t,:c,'open','POS_V1',:u) RETURNING id
    '''),{'b':branch_id,'t':table_id,'c':f'E2E-KITCHEN-{stamp}','u':actor}).scalar_one()
    oid=conn.execute(text('''
      INSERT INTO orders(branch_id,dining_session_id,order_no,status,subtotal,discount_total,grand_total,source,created_by)
      VALUES(:b,:s,:n,'draft',1000,0,1000,'POS_V1',:u) RETURNING id
    '''),{'b':branch_id,'s':sid,'n':f'E2E-{stamp}','u':actor}).scalar_one()
    iid=conn.execute(text('''
      INSERT INTO order_items(order_id,product_id,product_name_snapshot,unit_price,quantity,line_total,status,created_by)
      VALUES(:o,:p,:n,1000,1,1000,'draft',:u) RETURNING id
    '''),{'o':oid,'p':pid,'n':f'__E2E_NO_RECIPE_{stamp}','u':actor}).scalar_one()

    confirm_result=pos_service.confirm_order(conn,actor_user_id=actor,order_id=int(oid),warehouse_id=warehouse_id)
    st=conn.execute(text('SELECT status FROM orders WHERE id=:id'),{'id':oid}).scalar_one()
    if st!='confirmed': raise RuntimeError(f'order not confirmed: {st}')
    item_st=conn.execute(text('SELECT status FROM order_items WHERE id=:id'),{'id':iid}).scalar_one()
    if item_st!='confirmed': raise RuntimeError(f'order item not confirmed: {item_st}')
    no_recipe_consumptions=conn.execute(text('SELECT COUNT(*) FROM pos_order_item_consumptions WHERE order_item_id=:id'),{'id':iid}).scalar_one()
    if int(no_recipe_consumptions)!=0: raise RuntimeError(f'no-recipe item created consumption rows={no_recipe_consumptions}')
    inv1=conn.execute(text('SELECT quantity FROM inventory_balances WHERE warehouse_id=:w AND ingredient_id=1'),{'w':warehouse_id}).scalar_one_or_none()
    if inv1!=inv0: raise RuntimeError('no-recipe item changed inventory')
    if isinstance(confirm_result,dict):
        cs=confirm_result.get('consumptions')
        if isinstance(cs,list):
            skipped=[x for x in cs if isinstance(x,dict) and x.get('status')=='SKIPPED_NO_RECIPE']
            if not skipped: raise RuntimeError('confirm result did not expose SKIPPED_NO_RECIPE')
    print('NO_RECIPE_RETURN_CONTRACT_OK')

    # Regression proof: a product WITH an active recipe must still consume normally.
    recipe_product=conn.execute(text('''
      SELECT p.id,p.name
      FROM products p
      JOIN recipes r ON r.product_id=p.id AND r.is_active=true AND r.variant_id IS NULL
      JOIN recipe_versions rv ON rv.recipe_id=r.id
      WHERE p.store_id=:s
        AND rv.effective_from<=now()
        AND (rv.effective_to IS NULL OR rv.effective_to>now())
        AND EXISTS(SELECT 1 FROM recipe_items ri WHERE ri.recipe_version_id=rv.id)
      ORDER BY p.id
      LIMIT 1
    '''),{'s':store_id}).mappings().first()
    if not recipe_product: raise RuntimeError('no active recipe product for regression test')
    oid2=conn.execute(text('''
      INSERT INTO orders(branch_id,dining_session_id,order_no,status,subtotal,discount_total,grand_total,source,created_by)
      VALUES(:b,:s,:n,'draft',1000,0,1000,'POS_V1',:u) RETURNING id
    '''),{'b':branch_id,'s':sid,'n':f'E2E-R-{stamp}','u':actor}).scalar_one()
    iid2=conn.execute(text('''
      INSERT INTO order_items(order_id,product_id,product_name_snapshot,unit_price,quantity,line_total,status,created_by)
      VALUES(:o,:p,:n,1000,1,1000,'draft',:u) RETURNING id
    '''),{'o':oid2,'p':int(recipe_product['id']),'n':str(recipe_product['name']),'u':actor}).scalar_one()
    pos_service.confirm_order(conn,actor_user_id=actor,order_id=int(oid2),warehouse_id=warehouse_id)
    recipe_consumptions=conn.execute(text('SELECT COUNT(*) FROM pos_order_item_consumptions WHERE order_item_id=:id'),{'id':iid2}).scalar_one()
    if int(recipe_consumptions)<=0: raise RuntimeError('recipe item no longer created consumption rows')
    print('EXISTING_RECIPE_CONSUMPTION_OK')

    conn.execute(text('UPDATE pos_kitchen_routing_settings SET enabled=false WHERE branch_id=:b'),{'b':branch_id})
    if any(int(x.get('order_item_id') or 0)==int(iid) for x in flatten(ops.kitchen_board(conn,actor_user_id=actor,branch_id=branch_id,station=None))):
        raise RuntimeError('kitchen off still shows item')

    conn.execute(text("UPDATE pos_kitchen_routing_settings SET enabled=true,station2_name='Bếp 2',station2_active=true WHERE branch_id=:b"),{'b':branch_id})
    rows=[x for x in flatten(ops.kitchen_board(conn,actor_user_id=actor,branch_id=branch_id,station=None)) if int(x.get('order_item_id') or 0)==int(iid)]
    if not rows: raise RuntimeError('kitchen on did not route BEP2 item')
    if str(rows[0].get('production_station') or '')!='Bếp 2': raise RuntimeError('station display mapping failed')
    print('NO_RECIPE_CONFIRM_OK')
    print('KITCHEN_OFF_OK')
    print('KITCHEN_ON_ROUTE_OK')
finally:
    tx.rollback(); conn.close()

with engine.connect() as c:
    left=c.execute(text("SELECT (SELECT COUNT(*) FROM products WHERE name LIKE '__E2E_NO_RECIPE_%')+(SELECT COUNT(*) FROM orders WHERE source='POS_V1' AND order_no LIKE 'E2E-%')+(SELECT COUNT(*) FROM dining_sessions WHERE source='POS_V1' AND session_code LIKE 'E2E-KITCHEN-%')")).scalar_one()
    if int(left)!=0: raise RuntimeError(f'E2E leftovers={left}')
print('E2E_ROLLBACK_OK')
PY
  E2E=$?
else
  E2E=1
fi

echo "E2E_RC=$E2E"

echo
echo '=== 10. DATA SAFETY ==='

if [ "$E2E" -eq 0 ]; then
./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
import json,os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)
before=json.load(open('/tmp/thip-kitchen-v11-before.json',encoding='utf-8'))
def norm(v):
    if v is None or isinstance(v,(str,int,float,bool)): return v
    return str(v)
with engine.connect() as c:
    inv=c.execute(text('''SELECT ib.quantity physical_qty,cb.quantity cost_qty,cb.inventory_value,cb.average_unit_cost FROM inventory_balances ib LEFT JOIN ingredient_cost_balances cb ON cb.warehouse_id=ib.warehouse_id AND cb.ingredient_id=ib.ingredient_id WHERE ib.warehouse_id=1 AND ib.ingredient_id=1''')).mappings().first()
    products=c.execute(text('SELECT id,production_station,is_active FROM products ORDER BY id')).mappings().all()
    orders=c.execute(text('SELECT * FROM orders WHERE id IN (1,2,3) ORDER BY id')).mappings().all()
    sessions=c.execute(text('SELECT * FROM dining_sessions WHERE id IN (1,2,3) ORDER BY id')).mappings().all()
    items=c.execute(text('SELECT * FROM order_items WHERE id IN (1,2,3) ORDER BY id')).mappings().all()
after={
 'inventory':{k:norm(v) for k,v in dict(inv).items()} if inv else None,
 'products':[{k:norm(v) for k,v in dict(x).items()} for x in products],
 'orders':[{k:norm(v) for k,v in dict(x).items()} for x in orders],
 'sessions':[{k:norm(v) for k,v in dict(x).items()} for x in sessions],
 'items':[{k:norm(v) for k,v in dict(x).items()} for x in items],
}
for k in after:
    if after[k]!=before[k]: raise RuntimeError('DATA_CHANGED:'+k)
print('INVENTORY_AFTER',after['inventory'])
print('PRODUCTS_UNCHANGED',len(after['products']))
print('HISTORICAL_ROWS_UNCHANGED')
print('DATA_SAFETY_OK')
PY
  SAFE=$?
else
  SAFE=1
fi

echo "SAFETY_RC=$SAFE"

rollback_all(){
  echo '=== ROLLBACK SOURCE + SCHEMA ==='
  if [ "$MIG_APPLIED" -eq 1 ]; then
    ./.venv/bin/alembic downgrade 0004_loss_investigation
    echo "DOWNGRADE_RC=$?"
  fi
  [ -f "$BK/pos_service.py" ] && cp -a "$BK/pos_service.py" app/pos_service.py
  [ -f "$BK/pos_ops_v3.py" ] && cp -a "$BK/pos_ops_v3.py" app/pos_ops_v3.py
  [ -f "$BK/web_pos_routes.py" ] && cp -a "$BK/web_pos_routes.py" app/web_pos_routes.py
  [ -f "$BK/index.html" ] && cp -a "$BK/index.html" web/pos/index.html
  rm -f app/kitchen_routing_v1.py "$MIG"
  ./.venv/bin/python -m py_compile app/pos_service.py app/pos_ops_v3.py app/web_pos_routes.py
  echo 'SOURCE_RESTORE_DONE'
}

if [ "$PRE" -eq 0 ] && [ "$WRITE" -eq 0 ] && [ "$COMPILE" -eq 0 ] && [ "$MIGRATE" -eq 0 ] && [ "$IMPORT" -eq 0 ] && [ "$E2E" -eq 0 ] && [ "$SAFE" -eq 0 ]; then
  DEPLOY=1
else
  DEPLOY=0
fi

echo "DEPLOY_ALLOWED=$DEPLOY"

if [ "$DEPLOY" -ne 1 ]; then
  [ "$PRE" -eq 0 ] && rollback_all
  echo 'API_NOT_RESTARTED'
  echo 'BOT_NOT_RESTARTED'
  echo 'THIP_KITCHEN_ROUTING_V1_3=BLOCKED'
else
  echo
echo '=== 11. RESTART API ONLY ==='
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

  curl -sS http://127.0.0.1:8110/health -o /tmp/thip-kitchen-v11-health.json
  [ "$?" -eq 0 ] || POST=0
  cat /tmp/thip-kitchen-v11-health.json 2>/dev/null || true
  echo

  curl -sS http://127.0.0.1:8110/openapi.json -o /tmp/thip-kitchen-v11-openapi.json
  if [ "$?" -eq 0 ]; then
    ./.venv/bin/python - <<'PY'
import json
d=json.load(open('/tmp/thip-kitchen-v11-openapi.json',encoding='utf-8'))
r=d.get('paths',{}).get('/api/v1/webpos/kitchen-routing') or {}
methods={x.lower() for x in r}
if not {'get','patch'}.issubset(methods): raise RuntimeError(methods)
print('OPENAPI_KITCHEN_ROUTING_OK',sorted(methods))
PY
    [ "$?" -eq 0 ] || POST=0
  else
    POST=0
  fi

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
    echo 'THIP_KITCHEN_ROUTING_V1_2=ROLLED_BACK'
  else
    echo
echo '=== 12. FINAL PROOF ==='
    ./.venv/bin/alembic current
    ./.venv/bin/python - <<'PY'
from dotenv import load_dotenv
load_dotenv('/opt/thip/.env',override=False)
import os
from sqlalchemy import create_engine,text
engine=create_engine(os.environ['DATABASE_URL'],future=True,pool_pre_ping=True)
with engine.connect() as c:
    cfg=c.execute(text('SELECT * FROM pos_kitchen_routing_settings ORDER BY branch_id')).mappings().all()
    inv=c.execute(text('''SELECT ib.quantity physical_qty,cb.quantity cost_qty,cb.inventory_value,cb.average_unit_cost FROM inventory_balances ib LEFT JOIN ingredient_cost_balances cb ON cb.warehouse_id=ib.warehouse_id AND cb.ingredient_id=ib.ingredient_id WHERE ib.warehouse_id=1 AND ib.ingredient_id=1''')).mappings().first()
print('KITCHEN_CONFIG',[dict(x) for x in cfg])
print('FINAL_INVENTORY',dict(inv) if inv else None)
PY
    echo '======================================================================'
    echo ' THIP KITCHEN ROUTING V1.3 = FULL FINAL PASS'
    echo ' - Bếp mặc định OFF'
    echo ' - BAR/BEP2/BEP3/BEP4 = Bếp 1/2/3/4'
    echo ' - Món không recipe: xác nhận được, không trừ kho'
    echo ' - Món không gán trạm: không vào Kitchen Board'
    echo ' - API restart; Telegram bot không restart'
    echo " MIGRATION_FILE=$MIG"
    echo " BACKUP=$BK"
    echo '======================================================================'
  fi
fi
