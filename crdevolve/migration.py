import json
from .store import one,rows
from .schema import convert

def run(db,x):
 op=x['op']
 if op=='submit':
  schema=one(db,'SELECT * FROM schemas WHERE version=?',(x['version'],))
  if not schema or not all(k in x['spec'] for k in json.loads(schema['required'])):return {'decision':'invalid_resource'}
  old=one(db,'SELECT * FROM resources WHERE name=?',(x['name'],))
  if old and old['status']!='live':return {'decision':'finalizer_in_progress'}
  if old and (old['uid']!=x['uid'] or x['rv']<=old['rv']):return {'decision':'identity_or_version_conflict'}
  db.execute('INSERT INTO resources VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET version=excluded.version,rv=excluded.rv,spec=excluded.spec,status=excluded.status',
             (x['name'],x['uid'],x['version'],x['rv'],json.dumps(x['spec'],sort_keys=True),'live'))
  return {'decision':'stored'}
 if op=='owner':
  r=one(db,'SELECT * FROM resources WHERE name=? AND uid=?',(x['name'],x['uid']))
  if not r:return {'decision':'resource_changed'}
  old=one(db,'SELECT * FROM field_owners WHERE name=? AND field=?',(x['name'],x['field']))
  if old and old['owner']!=x['owner']:return {'decision':'field_owner_conflict'}
  db.execute('INSERT OR IGNORE INTO field_owners VALUES(?,?,?)',(x['name'],x['field'],x['owner']))
  return {'decision':'owned'}
 if op=='plan':
  target=one(db,"SELECT * FROM schemas WHERE version=? AND status='active'",(x['target'],))
  if not target:return {'decision':'inactive_target'}
  if one(db,"SELECT id FROM batches WHERE status='running'"):return {'decision':'concurrent_batch'}
  selected=rows(db,"SELECT * FROM resources WHERE version!=? AND status='live' ORDER BY name",(x['target'],))
  db.execute('INSERT INTO batches VALUES(?,?,?)',(x['id'],x['target'],'running'))
  db.executemany('INSERT INTO checkpoints VALUES(?,?,?,?,?,?)',[(x['id'],r['name'],r['uid'],r['rv'],'pending','') for r in selected])
  return {'decision':'planned','objects':len(selected)}
 if op=='convert':
  batch=one(db,"SELECT * FROM batches WHERE id=? AND status='running'",(x['batch'],))
  c=one(db,'SELECT * FROM checkpoints WHERE batch=? AND name=?',(x['batch'],x['name']))
  if not batch or not c:return {'decision':'not_in_batch'}
  active=one(db,"SELECT version FROM schemas WHERE status='active'")
  if not active or active['version']!=batch['target']:return {'decision':'target_schema_changed'}
  if c['status']=='converted':return {'decision':'idempotent'}
  r=one(db,'SELECT * FROM resources WHERE name=?',(x['name'],))
  if not r or r['uid']!=c['uid'] or r['rv']!=c['rv']:
   db.execute("UPDATE checkpoints SET status='conflict',error='resource_changed' WHERE batch=? AND name=?",(x['batch'],x['name']))
   return {'decision':'resource_changed'}
  result=convert(db,r['version'],batch['target'],json.loads(r['spec']))
  if result is None:
   db.execute("UPDATE checkpoints SET status='failed',error='conversion_failed' WHERE batch=? AND name=?",(x['batch'],x['name']))
   return {'decision':'conversion_failed'}
  edge=one(db,"SELECT rename FROM edges WHERE source=? AND target=? AND status='approved'",(r['version'],batch['target']))
  for oldfield,newfield in (json.loads(edge['rename']) if edge else {}).items():
   owner=one(db,'SELECT * FROM field_owners WHERE name=? AND field=?',(x['name'],oldfield))
   target=one(db,'SELECT * FROM field_owners WHERE name=? AND field=?',(x['name'],newfield))
   if owner and target and owner['owner']!=target['owner']:
    db.execute("UPDATE checkpoints SET status='conflict',error='field_owner_conflict' WHERE batch=? AND name=?",(x['batch'],x['name']))
    return {'decision':'field_owner_conflict'}
  db.execute('UPDATE resources SET version=?,rv=rv+1,spec=? WHERE name=?',(batch['target'],json.dumps(result,sort_keys=True),x['name']))
  for oldfield,newfield in (json.loads(edge['rename']) if edge else {}).items():
   if oldfield==newfield:continue
   owner=one(db,'SELECT owner FROM field_owners WHERE name=? AND field=?',(x['name'],oldfield))
   if owner:
    db.execute('INSERT OR IGNORE INTO field_owners VALUES(?,?,?)',(x['name'],newfield,owner['owner']))
    db.execute('DELETE FROM field_owners WHERE name=? AND field=?',(x['name'],oldfield))
  db.execute("UPDATE checkpoints SET status='converted',error='' WHERE batch=? AND name=?",(x['batch'],x['name']))
  remaining=one(db,"SELECT COUNT(*) n FROM checkpoints WHERE batch=? AND status!='converted'",(x['batch'],))['n']
  if remaining==0:db.execute("UPDATE batches SET status='complete' WHERE id=?",(x['batch'],))
  return {'decision':'converted','remaining':remaining}
 if op=='resume':
  batch=one(db,'SELECT * FROM batches WHERE id=?',(x['batch'],))
  if not batch or batch['status']!='running':return {'decision':'not_running'}
  c=one(db,'SELECT * FROM checkpoints WHERE batch=? AND name=?',(x['batch'],x['name']))
  r=one(db,'SELECT * FROM resources WHERE name=?',(x['name'],))
  if not c or not r or c['status']!='failed' or r['uid']!=c['uid'] or r['rv']!=c['rv']:
   return {'decision':'resume_denied'}
  db.execute("UPDATE checkpoints SET status='pending',error='' WHERE batch=? AND name=?",(x['batch'],x['name']))
  return {'decision':'resumed'}
 if op=='cancel':
  batch=one(db,"SELECT * FROM batches WHERE id=? AND status='running'",(x['batch'],))
  if not batch:return {'decision':'not_running'}
  db.execute("UPDATE batches SET status='cancelled' WHERE id=?",(x['batch'],))
  return {'decision':'cancelled'}
 raise ValueError(op)
