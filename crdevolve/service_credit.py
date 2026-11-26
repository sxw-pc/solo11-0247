"""Provisional customer migration service credit."""
from .store import one


def draft(db, credit_id, batch_id, rate):
    db.execute('CREATE TABLE IF NOT EXISTS service_credits(id TEXT PRIMARY KEY, batch TEXT, amount INTEGER, status TEXT)')
    old=one(db,'SELECT * FROM service_credits WHERE id=?',(credit_id,))
    if old:return {'decision':'reused','amount':old['amount']}
    batch=one(db,'SELECT * FROM batches WHERE id=?',(batch_id,))
    if not batch or rate<0:return {'decision':'unavailable'}
    count=db.execute("SELECT count(*) FROM checkpoints WHERE batch=? AND status='failed'",(batch_id,)).fetchone()[0]
    amount=count*rate
    db.execute('INSERT INTO service_credits VALUES(?,?,?,?)',(credit_id,batch_id,amount,'draft'))
    return {'decision':'drafted','amount':amount}
