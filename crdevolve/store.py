import json,sqlite3
from contextlib import contextmanager

SCHEMA="""
CREATE TABLE IF NOT EXISTS schemas(version TEXT PRIMARY KEY,required TEXT,defaults TEXT,revision INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS edges(id TEXT PRIMARY KEY,source TEXT,target TEXT,rename TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS resources(name TEXT PRIMARY KEY,uid TEXT,version TEXT,rv INTEGER,spec TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS field_owners(name TEXT,field TEXT,owner TEXT,PRIMARY KEY(name,field));
CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,target TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS checkpoints(batch TEXT,name TEXT,uid TEXT,rv INTEGER,status TEXT,error TEXT,PRIMARY KEY(batch,name));
CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY,name TEXT,uid TEXT,kind TEXT,revision INTEGER,schema_version TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY,effect TEXT,uid TEXT,revision INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS finalizers(name TEXT PRIMARY KEY,status TEXT);
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,subsystem TEXT,request_id TEXT UNIQUE,input TEXT,result TEXT);
"""

def connect(path):
 db=sqlite3.connect(path,isolation_level=None);db.row_factory=sqlite3.Row;db.execute('PRAGMA busy_timeout=3000');db.executescript(SCHEMA);return db
@contextmanager
def tx(db):
 db.execute('BEGIN IMMEDIATE')
 try:yield;db.execute('COMMIT')
 except BaseException:db.execute('ROLLBACK');raise
def one(db,q,a=()):
 r=db.execute(q,a).fetchone();return dict(r) if r else None
def rows(db,q,a=()):return [dict(r) for r in db.execute(q,a)]
def execute(db,subsystem,step):
 from . import schema,migration,reconcile,license_settlement
 module={'schema':schema,'migration':migration,'reconcile':reconcile,'settlement':license_settlement}[subsystem]
 with tx(db):
  old=one(db,'SELECT * FROM events WHERE request_id=?',(step['request_id'],))
  if old:return json.loads(old['result']) if old['subsystem']==subsystem and json.loads(old['input'])==step else {'decision':'request_conflict'}
  result=module.run(db,step)
  db.execute('INSERT INTO events(subsystem,request_id,input,result) VALUES(?,?,?,?)',(subsystem,step['request_id'],json.dumps(step,sort_keys=True),json.dumps(result,sort_keys=True)))
  return result
def replay(path):
 source=connect(path);target=connect(':memory:');divergence=[];original=rows(source,'SELECT subsystem,input,result FROM events ORDER BY seq')
 for i,e in enumerate(original,1):
  if execute(target,e['subsystem'],json.loads(e['input']))!=json.loads(e['result']):divergence.append({'event':i})
 for t in [r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT IN ('events','sqlite_sequence') ORDER BY name")]:
  if [tuple(r) for r in source.execute(f'SELECT * FROM {t} ORDER BY rowid')]!=[tuple(r) for r in target.execute(f'SELECT * FROM {t} ORDER BY rowid')]:divergence.append({'table':t})
 source.close();target.close();return {'verified':not divergence,'events':len(original),'divergence':divergence}
