"""Draft an account data portability package."""
from .store import one


def draft(db, package_id, name, uid):
    db.execute('CREATE TABLE IF NOT EXISTS portable_packages(id TEXT PRIMARY KEY, name TEXT, uid TEXT, status TEXT)')
    old=one(db,'SELECT * FROM portable_packages WHERE id=?',(package_id,))
    if old:return {'decision':'reused'}
    resource=one(db,'SELECT * FROM resources WHERE name=? AND uid=?',(name,uid))
    if not resource:return {'decision':'unavailable'}
    db.execute('INSERT INTO portable_packages VALUES(?,?,?,?)',(package_id,name,uid,'draft'))
    return {'decision':'drafted'}
