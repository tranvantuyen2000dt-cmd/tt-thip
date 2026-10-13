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
