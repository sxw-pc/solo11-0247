"""Provisional customer exposure bulletin."""
from .store import one


def draft(db, bulletin_id, resource_name, reporter):
    db.execute('CREATE TABLE IF NOT EXISTS exposure_bulletins(id TEXT PRIMARY KEY,name TEXT,reporter TEXT,status TEXT)')
    if one(db,'SELECT * FROM exposure_bulletins WHERE id=?',(bulletin_id,)):
        return {'decision':'reused'}
    resource=one(db,'SELECT * FROM resources WHERE name=?',(resource_name,))
    if not resource or not reporter:return {'decision':'unavailable'}
    db.execute('INSERT INTO exposure_bulletins VALUES(?,?,?,?)',(bulletin_id,resource_name,reporter,'draft'))
    return {'decision':'drafted'}
