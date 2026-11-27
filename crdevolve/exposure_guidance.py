"""Evidence-gated exposure guidance with receipt-bound action tracking.

A token sighting in a shared mirror is not handled by mailing the current
field owner: breach handling belongs to the contracting parties attested
at incident time (key holder, deployer, joint security trustee), never to
whatever field_owners or resources happen to say now.  Incident-time
authority is proven by an attested snapshot anchored at or before the
incident, and every recipient channel must show proof of actual control.
Notices are gated by confirmed fact levels, token-identifying detail
stays sealed to the trustee channel until byte-level read proof exists
and both parties authorize, and a case closes only on real receipts for
rotation, deploy halt and new-token go-live -- a successful send proves
nothing.  While the trustee is unreachable, escalate() keeps an
executable emergency path: alias-free time-limited warnings to both
parties, then joint authorization under the raw read proof.
"""
from .store import one,rows

ROLES=('key_holder','deployer','trustee')
PARTY_ROLES=('key_holder','deployer')
FACT_LEVELS=('field_listed','entered_mirror','bytes_read')
DIRECTIVES={'rotate':'key_holder','halt_deploy':'deployer','go_live':'deployer'}

def _ensure(db):
 db.execute('CREATE TABLE IF NOT EXISTS guidance_cases(id TEXT PRIMARY KEY,resource TEXT,field TEXT,incident_at TEXT,authority_as_of TEXT,state TEXT)')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_parties(case_id TEXT,role TEXT,name TEXT,channel TEXT,verified INTEGER,reachable INTEGER,PRIMARY KEY(case_id,role))')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_facts(case_id TEXT,level TEXT,evidence TEXT,recorded_at TEXT,PRIMARY KEY(case_id,level))')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_notices(id TEXT PRIMARY KEY,case_id TEXT,kind TEXT,role TEXT,channel TEXT,alias_included INTEGER,expires_at TEXT,state TEXT)')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_authorizations(case_id TEXT,role TEXT,at TEXT,PRIMARY KEY(case_id,role))')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_directives(id TEXT PRIMARY KEY,case_id TEXT,action TEXT,assignee TEXT,state TEXT)')
 db.execute('CREATE TABLE IF NOT EXISTS guidance_receipts(id TEXT PRIMARY KEY,case_id TEXT,action TEXT,proof TEXT,recorded_at TEXT)')

def _case(db,case_id):return one(db,'SELECT * FROM guidance_cases WHERE id=?',(case_id,))
def _party(db,case_id,role):return one(db,'SELECT * FROM guidance_parties WHERE case_id=? AND role=?',(case_id,role))
def _fact(db,case_id,level):return one(db,'SELECT * FROM guidance_facts WHERE case_id=? AND level=?',(case_id,level))

def _open(db,case_id):
 c=_case(db,case_id)
 if not c:return None,{'decision':'missing_case'}
 if c['state']!='open':return None,{'decision':'case_closed'}
 return c,None

def _scope(db,case_id):
 levels={f['level'] for f in rows(db,'SELECT level FROM guidance_facts WHERE case_id=?',(case_id,))}
 known=[level for level in FACT_LEVELS if level in levels]
 return known[-1] if known else None

def _outstanding(db,case_id):
 done={r['action'] for r in rows(db,'SELECT action FROM guidance_receipts WHERE case_id=?',(case_id,))}
 return [a for a in DIRECTIVES if a not in done]

def open_case(db,case_id,resource,field,incident_at,authority):
 """Open a case on an attested incident-time authority snapshot.

 The snapshot (key holder, deployer, joint trustee, contracted channels,
 as_of) is the only admissible proof of who may act.  A snapshot that
 postdates the incident could have been rebuilt from current field
 ownership and is rejected.
 """
 _ensure(db)
 if _case(db,case_id):return {'decision':'reused'}
 if not one(db,'SELECT * FROM resources WHERE name=?',(resource,)):return {'decision':'unavailable'}
 authority=authority or {};parties=authority.get('parties') or {};as_of=authority.get('as_of')
 if not incident_at or not as_of or sorted(parties)!=sorted(ROLES) or any(not p.get('name') or not p.get('channel') for p in parties.values()):
  return {'decision':'authority_incomplete'}
 if as_of>incident_at:return {'decision':'authority_postdates_incident'}
 db.execute('INSERT INTO guidance_cases VALUES(?,?,?,?,?,?)',(case_id,resource,field,incident_at,as_of,'open'))
 for role in ROLES:
  p=parties[role];db.execute('INSERT INTO guidance_parties VALUES(?,?,?,?,0,1)',(case_id,role,p['name'],p['channel']))
 return {'decision':'opened'}

def verify_channel(db,case_id,role,channel,proof):
 """Bind the contracted channel to a case role on proof of actual control."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 p=_party(db,case_id,role)
 if not p:return {'decision':'unknown_role'}
 if not proof:return {'decision':'proof_required'}
 if channel!=p['channel']:return {'decision':'channel_mismatch'}
 db.execute('UPDATE guidance_parties SET verified=1 WHERE case_id=? AND role=?',(case_id,role))
 return {'decision':'verified'}

def set_reachable(db,case_id,role,reachable):
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 if not _party(db,case_id,role):return {'decision':'unknown_role'}
 db.execute('UPDATE guidance_parties SET reachable=? WHERE case_id=? AND role=?',(1 if reachable else 0,case_id,role))
 return {'decision':'recorded','role':role,'reachable':bool(reachable)}

def record_fact(db,case_id,level,evidence,recorded_at):
 """Record one evidence-backed fact level; scope is the highest confirmed."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 if level not in FACT_LEVELS:return {'decision':'unknown_fact'}
 if not evidence:return {'decision':'evidence_required'}
 if _fact(db,case_id,level):return {'decision':'reused'}
 db.execute('INSERT INTO guidance_facts VALUES(?,?,?,?)',(case_id,level,evidence,recorded_at))
 return {'decision':'recorded','scope':_scope(db,case_id)}

def notify(db,notice_id,case_id,kind,role,channel,alias=None,expires_at=None):
 """Send a notice to a verified case party on its contracted channel.

 sealed_order: trustee only, trustee reachable, mirror fact confirmed;
   carries the token alias through the contracted confidential channel.
 early_warning: key holder or deployer; alias-free and time-limited.
 action_order: key holder or deployer; needs byte-level read proof and
   joint authorization of both parties before the alias may be included.
 """
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 if one(db,'SELECT * FROM guidance_notices WHERE id=?',(notice_id,)):return {'decision':'reused'}
 p=_party(db,case_id,role)
 if not p:return {'decision':'unknown_role'}
 if not p['verified']:return {'decision':'unverified_channel'}
 if channel!=p['channel']:return {'decision':'channel_mismatch'}
 if kind=='sealed_order':
  if role!='trustee':return {'decision':'role_not_permitted'}
  if not p['reachable']:return {'decision':'trustee_unreachable'}
  if not _fact(db,case_id,'entered_mirror'):return {'decision':'fact_required','fact':'entered_mirror'}
  if not alias:return {'decision':'alias_required'}
 elif kind=='early_warning':
  if role not in PARTY_ROLES:return {'decision':'role_not_permitted'}
  if alias:return {'decision':'alias_not_permitted'}
  if not expires_at:return {'decision':'deadline_required'}
 elif kind=='action_order':
  if role not in PARTY_ROLES:return {'decision':'role_not_permitted'}
  if not _fact(db,case_id,'bytes_read'):return {'decision':'fact_required','fact':'bytes_read'}
  if not all(one(db,'SELECT * FROM guidance_authorizations WHERE case_id=? AND role=?',(case_id,r)) for r in PARTY_ROLES):
   return {'decision':'joint_authorization_required'}
  if not alias:return {'decision':'alias_required'}
 else:return {'decision':'unknown_kind'}
 db.execute('INSERT INTO guidance_notices VALUES(?,?,?,?,?,?,?,?)',(notice_id,case_id,kind,role,channel,1 if alias else 0,expires_at,'sent'))
 return {'decision':'sent','recipient':p['name'],'alias_included':bool(alias)}

def escalate(db,notice_id,case_id,expires_at):
 """Emergency path while the trustee is unreachable: alias-free
 time-limited early warnings to both contracting parties at once."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 trustee=_party(db,case_id,'trustee')
 if trustee['reachable']:return {'decision':'trustee_available'}
 if one(db,'SELECT * FROM guidance_notices WHERE id=?',(f'{notice_id}:key_holder',)):return {'decision':'reused'}
 for role in PARTY_ROLES:
  if not _party(db,case_id,role)['verified']:return {'decision':'unverified_channel','role':role}
 sent=[]
 for role in PARTY_ROLES:
  nid=f'{notice_id}:{role}'
  db.execute('INSERT INTO guidance_notices VALUES(?,?,?,?,?,?,?,?)',(nid,case_id,'early_warning',role,_party(db,case_id,role)['channel'],0,expires_at,'sent'))
  sent.append(nid)
 return {'decision':'escalated','notices':sent}

def authorize(db,case_id,role,at):
 """One contracting party's share of the joint authorization for a
 detailed action order: byte-level proof must exist and the party must
 still be inside its early-warning window."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 if role not in PARTY_ROLES:return {'decision':'role_not_permitted'}
 p=_party(db,case_id,role)
 if not p['verified']:return {'decision':'unverified_channel'}
 if not _fact(db,case_id,'bytes_read'):return {'decision':'fact_required','fact':'bytes_read'}
 warning=one(db,"SELECT * FROM guidance_notices WHERE case_id=? AND role=? AND kind='early_warning' ORDER BY expires_at DESC",(case_id,role))
 if not warning:return {'decision':'no_warning'}
 if warning['expires_at']<at:return {'decision':'warning_expired'}
 if one(db,'SELECT * FROM guidance_authorizations WHERE case_id=? AND role=?',(case_id,role)):return {'decision':'reused'}
 db.execute('INSERT INTO guidance_authorizations VALUES(?,?,?)',(case_id,role,at))
 return {'decision':'authorized'}

def direct(db,directive_id,case_id,action):
 """Issue an action directive to its contracted assignee.  Enabled either
 by a delivered sealed trustee order (the trustee commands both parties)
 or by a detailed action order delivered to the assignee."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 if action not in DIRECTIVES:return {'decision':'unknown_action'}
 if one(db,'SELECT * FROM guidance_directives WHERE case_id=? AND action=?',(case_id,action)):return {'decision':'reused'}
 assignee=DIRECTIVES[action]
 sealed=one(db,"SELECT * FROM guidance_notices WHERE case_id=? AND kind='sealed_order' AND role='trustee'",(case_id,))
 order=one(db,"SELECT * FROM guidance_notices WHERE case_id=? AND kind='action_order' AND role=?",(case_id,assignee))
 if not sealed and not order:return {'decision':'no_enabling_notice'}
 db.execute('INSERT INTO guidance_directives VALUES(?,?,?,?,?)',(directive_id,case_id,action,assignee,'issued'))
 return {'decision':'issued','assignee':assignee}

def receipt(db,receipt_id,case_id,action,proof,recorded_at):
 """Record the actual customer action.  Dispatch success is not an
 action: only a proof-carrying receipt against an issued directive."""
 _ensure(db)
 c,err=_open(db,case_id)
 if err:return err
 d=one(db,'SELECT * FROM guidance_directives WHERE case_id=? AND action=?',(case_id,action))
 if not d:return {'decision':'no_directive'}
 if d['state']=='done':return {'decision':'reused'}
 if not proof:return {'decision':'proof_required'}
 if one(db,'SELECT * FROM guidance_receipts WHERE id=?',(receipt_id,)):return {'decision':'receipt_conflict'}
 db.execute('INSERT INTO guidance_receipts VALUES(?,?,?,?,?)',(receipt_id,case_id,action,proof,recorded_at))
 db.execute("UPDATE guidance_directives SET state='done' WHERE id=?",(d['id'],))
 return {'decision':'confirmed','action':action}

def resolve(db,case_id):
 """Close the case only when rotation, deploy halt and new-token go-live
 each hold a real receipt; anything less leaves the case open."""
 _ensure(db)
 c=_case(db,case_id)
 if not c:return {'decision':'missing_case'}
 if c['state']=='resolved':return {'decision':'reused'}
 outstanding=_outstanding(db,case_id)
 if outstanding:return {'decision':'actions_outstanding','outstanding':outstanding}
 db.execute("UPDATE guidance_cases SET state='resolved' WHERE id=?",(case_id,))
 return {'decision':'resolved'}

def status(db,case_id):
 """Case state, confirmed scope, outstanding actions and whether the
 exposed production credential is still live (rotation not receipted)."""
 _ensure(db)
 c=_case(db,case_id)
 if not c:return {'decision':'missing_case'}
 outstanding=_outstanding(db,case_id)
 return {'decision':'ok','state':c['state'],'scope':_scope(db,case_id),'outstanding':outstanding,'credential_exposed':'rotate' in outstanding}
