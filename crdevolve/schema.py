import json
from .store import one,rows

def convert(db,source,target,spec):
 if source==target:return dict(spec)
 edge=one(db,"SELECT * FROM edges WHERE source=? AND target=? AND status='approved'",(source,target))
 if not edge:return None
 result={json.loads(edge['rename']).get(k,k):v for k,v in spec.items()}
 schema=one(db,'SELECT * FROM schemas WHERE version=?',(target,))
 if not schema:return None
 for key,value in json.loads(schema['defaults']).items():result.setdefault(key,value)
 return result if all(k in result for k in json.loads(schema['required'])) else None

def run(db,x):
 op=x['op']
 if op=='register':
  if not x['required'] or len(set(x['required']))!=len(x['required']) or x['revision']<1:return {'decision':'invalid_schema'}
  old=one(db,'SELECT * FROM schemas WHERE version=?',(x['version'],))
  if old:return {'decision':'version_conflict'}
  db.execute('INSERT INTO schemas VALUES(?,?,?,?,?)',(x['version'],json.dumps(x['required'],sort_keys=True),json.dumps(x.get('defaults',{}),sort_keys=True),x['revision'],'draft'))
  return {'decision':'registered'}
 if op=='edge':
  if x['source']==x['target'] or not all(one(db,'SELECT * FROM schemas WHERE version=?',(v,)) for v in (x['source'],x['target'])):return {'decision':'invalid_edge'}
  if one(db,'SELECT * FROM edges WHERE id=?',(x['id'],)):return {'decision':'edge_conflict'}
  source=one(db,'SELECT * FROM schemas WHERE version=?',(x['source'],));target=one(db,'SELECT * FROM schemas WHERE version=?',(x['target'],))
  if len(set(x['rename'].values()))!=len(x['rename']):return {'decision':'ambiguous_conversion'}
  sample={k:f'value-{k}' for k in json.loads(source['required'])}
  mapped={x['rename'].get(k,k):v for k,v in sample.items()};mapped.update(json.loads(target['defaults']))
  if not all(k in mapped for k in json.loads(target['required'])):return {'decision':'lossy_edge'}
  reverse={new:old for old,new in x['rename'].items()}
  roundtrip={reverse.get(k,k):v for k,v in mapped.items()}
  if any(roundtrip.get(k)!=v for k,v in sample.items()):return {'decision':'non_roundtrip_edge'}
  db.execute('INSERT INTO edges VALUES(?,?,?,?,?)',(x['id'],x['source'],x['target'],json.dumps(x['rename'],sort_keys=True),'approved'))
  return {'decision':'approved'}
 if op=='activate':
  schema=one(db,'SELECT * FROM schemas WHERE version=?',(x['version'],))
  if not schema:return {'decision':'unknown_schema'}
  for r in rows(db,"SELECT * FROM resources WHERE status!='deleted'"):
   if convert(db,r['version'],x['version'],json.loads(r['spec'])) is None:return {'decision':'unconvertible_resource','name':r['name']}
  db.execute("UPDATE schemas SET status='retired' WHERE status='active'")
  db.execute("UPDATE schemas SET status='active' WHERE version=?",(x['version'],))
  return {'decision':'active'}
 raise ValueError(op)
