"""Provisional publisher origin for a schema release."""
from .store import one
from . import schema


def attest_and_activate(db, release_id, version, publisher, digest):
    db.execute('CREATE TABLE IF NOT EXISTS schema_origins(id TEXT PRIMARY KEY, version TEXT, publisher TEXT, digest TEXT, status TEXT)')
    existing=one(db,'SELECT * FROM schema_origins WHERE id=?',(release_id,))
    if existing:return {'decision':'reused'}
    candidate=one(db,'SELECT * FROM schemas WHERE version=?',(version,))
    if not candidate or not publisher or not digest:return {'decision':'unavailable'}
    db.execute('INSERT INTO schema_origins VALUES(?,?,?,?,?)',(release_id,version,publisher,digest,'declared'))
    return schema.run(db,{'op':'activate','version':version})
