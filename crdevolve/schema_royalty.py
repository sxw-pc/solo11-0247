"""Draft third-party schema publisher royalties."""
from .store import one


def draft(db, invoice_id, version, publisher, unit_fee):
    db.execute('CREATE TABLE IF NOT EXISTS publisher_royalties(id TEXT PRIMARY KEY, version TEXT, publisher TEXT, amount INTEGER, status TEXT)')
    old=one(db,'SELECT * FROM publisher_royalties WHERE id=?',(invoice_id,))
    if old:return {'decision':'reused','amount':old['amount']}
    schema=one(db,"SELECT * FROM schemas WHERE version=? AND status='active'",(version,))
    if not schema or unit_fee<0:return {'decision':'unavailable'}
    count=db.execute("SELECT count(*) FROM resources WHERE version=? AND status='live'",(version,)).fetchone()[0]
    amount=count*unit_fee
    db.execute('INSERT INTO publisher_royalties VALUES(?,?,?,?,?)',(invoice_id,version,publisher,amount,'draft'))
    return {'decision':'drafted','amount':amount}
