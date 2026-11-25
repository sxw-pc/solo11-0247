from .store import one,rows

def run(db,x):
 op=x['op']
 if op=='plan':
  r=one(db,'SELECT * FROM resources WHERE name=?',(x['name'],))
  active=one(db,"SELECT version FROM schemas WHERE status='active'")
  if not r or not active or r['version']!=active['version'] or r['status']!='live':return {'decision':'unmigrated_resource'}
  if one(db,'SELECT id FROM effects WHERE id=?',(x['id'],)):return {'decision':'effect_conflict'}
  db.execute('INSERT INTO effects VALUES(?,?,?,?,?,?,?)',(x['id'],r['name'],r['uid'],x['kind'],r['rv'],r['version'],'planned'))
  return {'decision':'planned'}
 if op=='apply':
  e=one(db,'SELECT * FROM effects WHERE id=?',(x['effect'],))
  r=one(db,'SELECT * FROM resources WHERE name=?',(e['name'],)) if e else None
  active=one(db,"SELECT version FROM schemas WHERE status='active'")
  if not e or e['status']!='planned' or not r or not active or r['uid']!=e['uid'] or r['rv']!=e['revision'] or r['version']!=e['schema_version'] or active['version']!=e['schema_version']:
   return {'decision':'stale_effect'}
  db.execute("UPDATE effects SET status='pending_receipt' WHERE id=?",(x['effect'],))
  return {'decision':'submitted'}
 if op=='ack':
  e=one(db,'SELECT * FROM effects WHERE id=?',(x['effect'],))
  r=one(db,'SELECT * FROM resources WHERE name=?',(e['name'],)) if e else None
  active=one(db,"SELECT version FROM schemas WHERE status='active'")
  if not e or not r or not active or e['status']!='pending_receipt' or x['uid']!=e['uid'] or r['uid']!=e['uid'] or x['revision']!=e['revision'] or r['rv']!=e['revision'] or r['version']!=e['schema_version'] or active['version']!=e['schema_version']:
   return {'decision':'stale_receipt'}
  if one(db,'SELECT id FROM receipts WHERE id=?',(x['id'],)):return {'decision':'receipt_conflict'}
  db.execute('INSERT INTO receipts VALUES(?,?,?,?,?)',(x['id'],x['effect'],x['uid'],x['revision'],x['status']))
  db.execute('UPDATE effects SET status=? WHERE id=?',('confirmed' if x['status']=='ok' else 'failed',x['effect']))
  return {'decision':'confirmed' if x['status']=='ok' else 'failed'}
 if op=='delete':
  r=one(db,'SELECT * FROM resources WHERE name=? AND uid=?',(x['name'],x['uid']))
  if not r:return {'decision':'identity_conflict'}
  db.execute("UPDATE resources SET status='deleting' WHERE name=?",(x['name'],))
  db.execute('INSERT INTO finalizers VALUES(?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status',(x['name'],'waiting'))
  return {'decision':'waiting_release'}
 if op=='release_ack':
  e=one(db,"SELECT * FROM effects WHERE id=? AND status='confirmed'",(x['effect'],))
  r=one(db,"SELECT * FROM resources WHERE name=? AND uid=? AND status='deleting'",(e['name'],e['uid'])) if e else None
  if not e or not r or x['uid']!=e['uid'] or x['revision']!=e['revision']:
   return {'decision':'stale_release_receipt'}
  if one(db,'SELECT id FROM receipts WHERE id=?',(x['id'],)):return {'decision':'receipt_conflict'}
  db.execute('INSERT INTO receipts VALUES(?,?,?,?,?)',(x['id'],e['id'],e['uid'],e['revision'],'released'))
  return {'decision':'release_confirmed'}
 if op=='release':
  r=one(db,"SELECT * FROM resources WHERE name=? AND uid=? AND status='deleting'",(x['name'],x['uid']))
  if not r:return {'decision':'not_deleting'}
  effects=rows(db,'SELECT * FROM effects WHERE name=? AND uid=?',(x['name'],x['uid']))
  if any(e['status'] not in ('confirmed','released') for e in effects):return {'decision':'effects_pending'}
  if any(not one(db,"SELECT id FROM receipts WHERE effect=? AND uid=? AND revision=? AND status='released'",(e['id'],e['uid'],e['revision'])) for e in effects):
   return {'decision':'release_receipt_missing'}
  db.execute("UPDATE effects SET status='released' WHERE name=? AND uid=?",(x['name'],x['uid']))
  db.execute("UPDATE finalizers SET status='released' WHERE name=?",(x['name'],))
  return {'decision':'released'}
 if op=='finalize':
  r=one(db,"SELECT * FROM resources WHERE name=? AND uid=? AND status='deleting'",(x['name'],x['uid']))
  f=one(db,'SELECT * FROM finalizers WHERE name=?',(x['name'],))
  if not r or not f or f['status']!='released':return {'decision':'finalizer_blocked'}
  db.execute("UPDATE resources SET status='deleted' WHERE name=?",(x['name'],))
  db.execute('DELETE FROM finalizers WHERE name=?',(x['name'],))
  return {'decision':'deleted'}
 raise ValueError(op)
