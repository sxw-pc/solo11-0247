"""Draft a regulator event audit package."""
from .store import one


def draft(db, package_id, batch_id):
    db.execute('CREATE TABLE IF NOT EXISTS audit_packages(id TEXT PRIMARY KEY, batch TEXT, event_count INTEGER, status TEXT)')
    old=one(db,'SELECT * FROM audit_packages WHERE id=?',(package_id,))
    if old:return {'decision':'reused','event_count':old['event_count']}
    batch=one(db,'SELECT * FROM batches WHERE id=?',(batch_id,))
    if not batch:return {'decision':'missing_batch'}
    count=db.execute('SELECT count(*) FROM events WHERE input LIKE ?',('%'+batch_id+'%',)).fetchone()[0]
    db.execute('INSERT INTO audit_packages VALUES(?,?,?,?)',(package_id,batch_id,count,'draft'))
    return {'decision':'drafted','event_count':count}
