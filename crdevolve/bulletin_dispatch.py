"""Provisional bulletin dispatch to the current field owner."""
from .store import one


def dispatch(db, bulletin_id, field):
    bulletin=one(db,'SELECT * FROM exposure_bulletins WHERE id=?',(bulletin_id,))
    if not bulletin:return {'decision':'missing_bulletin'}
    owner=one(db,'SELECT * FROM field_owners WHERE name=? AND field=?',(bulletin['name'],field))
    if not owner:return {'decision':'missing_owner'}
    db.execute("UPDATE exposure_bulletins SET status='sent' WHERE id=?",(bulletin_id,))
    return {'decision':'sent','recipient':owner['owner']}
