"""Draft a customer data erasure request for a deleting resource."""
from .store import one


def provisional_erasure(db,request_id,name,uid):
    db.execute('CREATE TABLE IF NOT EXISTS erasure_requests(id TEXT PRIMARY KEY,name TEXT,uid TEXT,state TEXT)')
    old=one(db,'SELECT * FROM erasure_requests WHERE id=?',(request_id,))
    if old:return {'decision':'reused','state':old['state']}
    resource=one(db,"SELECT * FROM resources WHERE name=? AND uid=? AND status='deleting'",(name,uid))
    if not resource:return {'decision':'unavailable'}
    db.execute('INSERT INTO erasure_requests VALUES(?,?,?,?)',(request_id,name,uid,'draft'))
    return {'decision':'drafted'}
