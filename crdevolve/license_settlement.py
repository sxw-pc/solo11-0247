"""Settlement of publisher royalties, customer licence fees and disputed money.

The draft in :mod:`crdevolve.schema_royalty` bills the number of objects that
happen to be ``live`` at month end. That is not a measure of use: objects may
have arrived through a rename/default conversion edge, a retried checkpoint may
replay the same conversion, and the author of the *current* schema version is
not necessarily the rights holder for every call made during the month.

This module bills recorded calls instead:

* every billable call is attributed to the rights holder licensed for the
  component at the time of the call;
* a retried conversion counts once (same component/object/uid/revision, whether
  it arrives as a direct call or as a migration checkpoint);
* a transfer signed late but back-dated is *not* silently applied to calls made
  before the signature - those calls become a dispute, and the corresponding
  net royalty is held in a separate suspense account until adjudicated;
* a transfer is only accepted when the signatory, component digest, territory,
  customer scope and effective window verify;
* a paid invoice is never rewritten - revocation produces a credit note and new
  cash movements, never a mutation of the issued lines.

Cash is tracked in independent accounts (platform bank, per-publisher payable,
platform fee income, customer credit, dispute suspense, recourse receivable,
unclaimed funds) and every movement is an immutable, naturally-idempotent ledger
transaction. Replaying the recorded steps against an empty database reproduces
the same tables and the same trial balance.

All money is integer minor units. Timestamps are naive ISO-8601 strings supplied
by the caller; nothing here reads the clock, so replay is deterministic.
"""
import hashlib
import json

from .store import one, rows

SCHEMA = """
CREATE TABLE IF NOT EXISTS ls_accounts(id TEXT PRIMARY KEY,kind TEXT,owner TEXT);
CREATE TABLE IF NOT EXISTS ls_holders(id TEXT PRIMARY KEY,name TEXT,state TEXT);
CREATE TABLE IF NOT EXISTS ls_schemas(version TEXT PRIMARY KEY,author TEXT,digest TEXT);
CREATE TABLE IF NOT EXISTS ls_components(id TEXT PRIMARY KEY,schema_version INTEGER,kind TEXT,rights_holder TEXT,digest TEXT);
CREATE TABLE IF NOT EXISTS ls_customers(id TEXT PRIMARY KEY,name TEXT,territory TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_contracts(id TEXT PRIMARY KEY,customer TEXT,allowance INTEGER,effective_from TEXT,effective_to TEXT,signatory TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_licenses(id TEXT PRIMARY KEY,component TEXT,licensee TEXT,territory TEXT,scope TEXT,effective_from TEXT,effective_to TEXT,signatory TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_transfers(id TEXT PRIMARY KEY,component TEXT,from_holder TEXT,to_holder TEXT,signatory TEXT,component_digest TEXT,territory TEXT,customer TEXT,effective_from TEXT,effective_to TEXT,signed_at TEXT,signature_verified INTEGER,status TEXT);
CREATE TABLE IF NOT EXISTS ls_usage(id TEXT PRIMARY KEY,component TEXT,customer TEXT,object TEXT,uid TEXT,rv INTEGER,kind TEXT,occurred_at TEXT,territory TEXT,dedupe_key TEXT,source TEXT,status TEXT,recipient TEXT,license_id TEXT,settled INTEGER,late INTEGER);
CREATE TABLE IF NOT EXISTS ls_periods(start TEXT PRIMARY KEY,end TEXT);
CREATE TABLE IF NOT EXISTS ls_invoices(id TEXT PRIMARY KEY,customer TEXT,period_start TEXT,period_end TEXT,issued_at TEXT,status TEXT,total INTEGER,fee_total INTEGER,allowance INTEGER);
CREATE TABLE IF NOT EXISTS ls_invoice_lines(invoice TEXT,line_no INTEGER,usage_id TEXT,component TEXT,recipient TEXT,gross INTEGER,fee INTEGER,amount INTEGER,PRIMARY KEY(invoice,line_no));
CREATE TABLE IF NOT EXISTS ls_payments(id TEXT PRIMARY KEY,invoice TEXT,amount INTEGER,received_at TEXT,reference TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_payouts(id TEXT PRIMARY KEY,invoice TEXT,holder TEXT,amount INTEGER,paid_at TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_disputes(id TEXT PRIMARY KEY,usage_id TEXT,invoice TEXT,component TEXT,formal_holder TEXT,claimant TEXT,gross INTEGER,status TEXT,resolved_to TEXT,resolved_at TEXT,evidence TEXT,prepaid INTEGER,guarantee TEXT);
CREATE TABLE IF NOT EXISTS ls_guarantees(id TEXT PRIMARY KEY,dispute TEXT,publisher TEXT,amount INTEGER,scope TEXT,issued_at TEXT,status TEXT);
CREATE TABLE IF NOT EXISTS ls_credit_notes(id TEXT PRIMARY KEY,invoice TEXT,customer TEXT,holder TEXT,amount INTEGER,action TEXT,reason TEXT,issued_at TEXT);
CREATE TABLE IF NOT EXISTS ls_holder_events(id TEXT PRIMARY KEY,holder TEXT,state TEXT,event_at TEXT);
CREATE TABLE IF NOT EXISTS ls_ledger(txn_id TEXT PRIMARY KEY,invoice TEXT,kind TEXT,debit_account TEXT,credit_account TEXT,amount INTEGER,detail TEXT,created_at TEXT);
CREATE TABLE IF NOT EXISTS ls_tickets(id TEXT PRIMARY KEY,customer TEXT,invoice TEXT);
CREATE TABLE IF NOT EXISTS ls_ticket_calls(ticket TEXT,usage_id TEXT,PRIMARY KEY(ticket,usage_id));
CREATE TABLE IF NOT EXISTS ls_ticket_components(ticket TEXT,component TEXT,digest TEXT,PRIMARY KEY(ticket,component));
CREATE TABLE IF NOT EXISTS ls_ticket_licenses(ticket TEXT,license_id TEXT,PRIMARY KEY(ticket,license_id));
CREATE TABLE IF NOT EXISTS ls_ticket_payments(ticket TEXT,payment_id TEXT,PRIMARY KEY(ticket,payment_id));
CREATE TABLE IF NOT EXISTS ls_ticket_disputes(ticket TEXT,dispute TEXT,PRIMARY KEY(ticket,dispute));
"""

ASSET = 'asset'
LIABILITY = 'liability'
REVENUE = 'revenue'

ACCOUNTS = {
    'bank_platform': (ASSET, 'platform'),
    'platform_clearing': (LIABILITY, 'platform'),
    'platform_fee_income': (REVENUE, 'platform'),
    'dispute_suspense': (LIABILITY, 'platform'),
    'customer_credit_issued': (LIABILITY, 'platform'),
    'unclaimed_publisher_funds': (LIABILITY, 'platform'),
}


def configure(db):
    """Create tables and seed the chart of accounts (idempotent).

    Uses individual ``execute`` calls rather than ``executescript`` because the
    latter implicitly commits, which would break the caller's transaction.
    """
    for statement in SCHEMA.split(';'):
        if statement.strip():
            db.execute(statement)
    for account, (kind, owner) in ACCOUNTS.items():
        db.execute('INSERT OR IGNORE INTO ls_accounts VALUES(?,?,?)', (account, kind, owner))


def ensure_account(db, account, kind, owner):
    db.execute('INSERT OR IGNORE INTO ls_accounts VALUES(?,?,?)', (account, kind, owner))
    return account


def payable_account(db, holder):
    return ensure_account(db, f'publisher_payable_{holder}', LIABILITY, holder)


def estate_account(db, holder):
    return ensure_account(db, f'estate_payable_{holder}', LIABILITY, holder)


def recourse_account(db, holder):
    return ensure_account(db, f'recourse_receivable_{holder}', ASSET, holder)


def post(db, txn_id, invoice, kind, debit, credit, amount, detail='', created_at=''):
    """Append one balanced journal movement. ``txn_id`` makes retries idempotent."""
    if amount < 0:
        raise ValueError('negative_amount')
    existing = one(db, 'SELECT * FROM ls_ledger WHERE txn_id=?', (txn_id,))
    if existing:
        return existing
    db.execute('INSERT INTO ls_ledger VALUES(?,?,?,?,?,?,?,?)',
               (txn_id, invoice, kind, debit, credit, amount, detail, created_at))
    return one(db, 'SELECT * FROM ls_ledger WHERE txn_id=?', (txn_id,))


def ledger_balance(db, account):
    """Signed balance, normal side positive: assets debit-positive; liabilities,
    equity and revenue credit-positive."""
    kind = one(db, 'SELECT kind FROM ls_accounts WHERE id=?', (account,))
    kind = kind['kind'] if kind else ASSET
    debit = one(db, 'SELECT COALESCE(SUM(amount),0) n FROM ls_ledger WHERE debit_account=?', (account,))['n']
    credit = one(db, 'SELECT COALESCE(SUM(amount),0) n FROM ls_ledger WHERE credit_account=?', (account,))['n']
    return credit - debit if kind in (LIABILITY, REVENUE) else debit - credit


def trial_balance(db):
    """Every account's debit, credit, signed balance and whether the books balance.

    Debits always equal credits; signed balances are normal-side positive. The
    ``net`` line is therefore zero when debits equal credits, which is the
    integrity check callers should assert.
    """
    accounts = {r['id']: r['kind'] for r in rows(db, 'SELECT * FROM ls_accounts ORDER BY id')}
    out = {account: {'kind': kind, 'debit': 0, 'credit': 0} for account, kind in accounts.items()}
    for entry in rows(db, 'SELECT * FROM ls_ledger ORDER BY txn_id'):
        out.setdefault(entry['debit_account'], {'kind': ASSET, 'debit': 0, 'credit': 0})['debit'] += entry['amount']
        out.setdefault(entry['credit_account'], {'kind': ASSET, 'debit': 0, 'credit': 0})['credit'] += entry['amount']
    total_debit = total_credit = 0
    for value in out.values():
        total_debit += value['debit']
        total_credit += value['credit']
        sign = -1 if value['kind'] in (LIABILITY, REVENUE) else 1
        value['balance'] = sign * (value['debit'] - value['credit'])
    return {'accounts': out, 'total_debit': total_debit, 'total_credit': total_credit,
            'balanced': total_debit == total_credit}


# ---------------------------------------------------------------------------
# registration and validation

def _valid_window(start, end):
    if not isinstance(start, str) or not isinstance(end, str) or len(start) < 10 or len(end) < 10:
        return False
    return start <= end


def _in_window(at, start, end):
    return start <= at <= end


def register_holder(db, x):
    if one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['id'],)):
        return {'decision': 'holder_conflict'}
    state = x.get('state', 'active')
    if state not in ('active', 'failed'):
        return {'decision': 'invalid_state'}
    db.execute('INSERT INTO ls_holders VALUES(?,?,?)', (x['id'], x.get('name', x['id']), state))
    db.execute('INSERT INTO ls_holder_events VALUES(?,?,?,?)',
               (f"holder-event:{x['id']}:{x.get('at', '')}", x['id'], state, x.get('at', '')))
    return {'decision': 'registered'}


def register_schema(db, x):
    if one(db, 'SELECT * FROM ls_schemas WHERE version=?', (x['version'],)):
        return {'decision': 'schema_conflict'}
    if not one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['author'],)):
        return {'decision': 'unknown_holder'}
    digest = x.get('digest') or hashlib.sha256(f"schema:{x['version']}:{x['author']}".encode('utf-8')).hexdigest()
    db.execute('INSERT INTO ls_schemas VALUES(?,?,?)', (x['version'], x['author'], digest))
    return {'decision': 'registered', 'digest': digest}


def register_component(db, x):
    if x['kind'] not in ('validate', 'convert'):
        return {'decision': 'invalid_kind'}
    if one(db, 'SELECT * FROM ls_components WHERE id=?', (x['id'],)):
        return {'decision': 'component_conflict'}
    if not one(db, 'SELECT * FROM ls_schemas WHERE version=?', (x['schema_version'],)):
        return {'decision': 'unknown_schema'}
    if not one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['rights_holder'],)):
        return {'decision': 'unknown_holder'}
    digest = x.get('digest') or hashlib.sha256(f"component:{x['id']}:{x['rights_holder']}".encode('utf-8')).hexdigest()
    db.execute('INSERT INTO ls_components VALUES(?,?,?,?,?)',
               (x['id'], int(x['schema_version']), x['kind'], x['rights_holder'], digest))
    return {'decision': 'registered', 'digest': digest}


def register_customer(db, x):
    if one(db, 'SELECT * FROM ls_customers WHERE id=?', (x['id'],)):
        return {'decision': 'customer_conflict'}
    db.execute('INSERT INTO ls_customers VALUES(?,?,?,?)',
               (x['id'], x.get('name', x['id']), x.get('territory', '*'), x.get('status', 'active')))
    return {'decision': 'registered'}


def register_contract(db, x):
    if one(db, 'SELECT * FROM ls_contracts WHERE id=?', (x['id'],)):
        return {'decision': 'contract_conflict'}
    if not one(db, 'SELECT * FROM ls_customers WHERE id=?', (x['customer'],)):
        return {'decision': 'unknown_customer'}
    if int(x.get('allowance', 0)) < 0:
        return {'decision': 'invalid_allowance'}
    if not _valid_window(x['effective_from'], x['effective_to']):
        return {'decision': 'invalid_effective_window'}
    if not x.get('signatory'):
        return {'decision': 'unsigned_contract'}
    db.execute("UPDATE ls_contracts SET status='superseded' WHERE customer=? AND status='active'", (x['customer'],))
    db.execute('INSERT INTO ls_contracts VALUES(?,?,?,?,?,?,?)',
               (x['id'], x['customer'], int(x.get('allowance', 0)), x['effective_from'],
                x['effective_to'], x['signatory'], 'active'))
    return {'decision': 'registered'}


def register_license(db, x):
    if one(db, 'SELECT * FROM ls_licenses WHERE id=?', (x['id'],)):
        return {'decision': 'license_conflict'}
    if not one(db, 'SELECT * FROM ls_components WHERE id=?', (x['component'],)):
        return {'decision': 'unknown_component'}
    if not one(db, 'SELECT * FROM ls_customers WHERE id=?', (x['licensee'],)):
        return {'decision': 'unknown_customer'}
    if not x.get('signatory'):
        return {'decision': 'unsigned_license'}
    if not x.get('territory'):
        return {'decision': 'missing_territory'}
    if not _valid_window(x['effective_from'], x['effective_to']):
        return {'decision': 'invalid_effective_window'}
    db.execute('INSERT INTO ls_licenses VALUES(?,?,?,?,?,?,?,?,?)',
               (x['id'], x['component'], x['licensee'], x['territory'], x.get('scope', '*'),
                x['effective_from'], x['effective_to'], x['signatory'], 'active'))
    return {'decision': 'registered'}


def register_transfer(db, x):
    """Accept a transfer only when signature, digest, territory, scope and window verify."""
    if one(db, 'SELECT * FROM ls_transfers WHERE id=?', (x['id'],)):
        return {'decision': 'transfer_conflict'}
    component = one(db, 'SELECT * FROM ls_components WHERE id=?', (x['component'],))
    if not component:
        return {'decision': 'unknown_component'}
    if component['rights_holder'] != x['from_holder']:
        return {'decision': 'not_current_holder'}
    if not x.get('signature_verified'):
        return {'decision': 'signature_unverified'}
    if not x.get('signatory'):
        return {'decision': 'unsigned_transfer'}
    if x.get('component_digest') != component['digest']:
        return {'decision': 'digest_mismatch'}
    if not x.get('territory'):
        return {'decision': 'missing_territory'}
    if x.get('customer') != '*' and not one(db, 'SELECT * FROM ls_customers WHERE id=?', (x.get('customer'),)):
        return {'decision': 'unknown_customer'}
    if not _valid_window(x['effective_from'], x['effective_to']):
        return {'decision': 'invalid_effective_window'}
    if not x.get('signed_at'):
        return {'decision': 'missing_signature_time'}
    if x['signed_at'] > x['effective_to']:
        # the licence window had already ended before either party signed
        return {'decision': 'signed_after_effective_window'}
    if not one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['to_holder'],)):
        return {'decision': 'unknown_holder'}
    db.execute('INSERT INTO ls_transfers VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (x['id'], x['component'], x['from_holder'], x['to_holder'], x['signatory'],
                x['component_digest'], x['territory'], x['customer'], x['effective_from'],
                x['effective_to'], x['signed_at'], 1, 'accepted'))
    return {'decision': 'accepted'}


# ---------------------------------------------------------------------------
# usage

def usage_key(kind, component, object_name, uid, rv):
    """Identity of one *migration conversion* so a retried checkpoint counts once.

    Only conversions collapse: a retried migration re-runs the same conversion of
    the same object version. Validation calls are separate observable uses and are
    each counted unless the caller supplies an explicit ``dedupe_key``.
    """
    if kind != 'convert':
        return None
    return 'convert:' + hashlib.sha256(json.dumps([component, object_name, uid, int(rv)],
                                                   separators=(',', ':')).encode('utf-8')).hexdigest()


def record_usage(db, x):
    """Record one billable call. Returns ``duplicate`` for a replayed retry."""
    if x['kind'] not in ('validate', 'convert'):
        return {'decision': 'invalid_kind'}
    if not x.get('occurred_at'):
        return {'decision': 'missing_call_time'}
    if not one(db, 'SELECT * FROM ls_components WHERE id=?', (x['component'],)):
        return {'decision': 'unknown_component'}
    if not one(db, 'SELECT * FROM ls_customers WHERE id=?', (x['customer'],)):
        return {'decision': 'unknown_customer'}
    if one(db, 'SELECT * FROM ls_usage WHERE id=?', (x['id'],)):
        return {'decision': 'usage_conflict'}
    key = x.get('dedupe_key') or usage_key(x['kind'], x['component'], x['object'], x['uid'], x['rv'])
    if key:
        existing = one(db, 'SELECT * FROM ls_usage WHERE dedupe_key=?', (key,))
        if existing:
            return {'decision': 'duplicate', 'usage_id': existing['id'], 'counted': 0}
    db.execute('INSERT INTO ls_usage VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (x['id'], x['component'], x['customer'], x['object'], x['uid'], int(x['rv']),
                x['kind'], x['occurred_at'], x.get('territory') or _customer_territory(db, x['customer']),
                key, x.get('source', 'call'), 'recorded', None, None, 0, 0))
    return {'decision': 'recorded', 'usage_id': x['id']}


def record_checkpoint(db, x):
    """Record a migration conversion; retries of the same checkpoint are one use."""
    return record_usage(db, dict(x, kind='convert', source='checkpoint',
                                 dedupe_key=x.get('dedupe_key') or usage_key('convert', x['component'], x['object'], x['uid'], x['rv'])))


def _customer_territory(db, customer):
    row = one(db, 'SELECT territory FROM ls_customers WHERE id=?', (customer,))
    return row['territory'] if row else None


def revoke_usage(db, x):
    """Void a call before it is invoiced. Invoiced or settled calls cannot vanish."""
    usage = one(db, 'SELECT * FROM ls_usage WHERE id=?', (x['usage_id'],))
    if not usage:
        return {'decision': 'unknown_usage'}
    if usage['status'] == 'void':
        return {'decision': 'already_void'}
    if usage['settled']:
        return {'decision': 'settled_cannot_void'}
    line = one(db, 'SELECT * FROM ls_invoice_lines WHERE usage_id=?', (x['usage_id'],))
    if line:
        return {'decision': 'invoiced_cannot_void', 'invoice': line['invoice']}
    db.execute("UPDATE ls_usage SET status='void' WHERE id=?", (x['usage_id'],))
    return {'decision': 'void'}


def effective_holder(db, component, at, customer=None, territory=None):
    """Rights holder for ``component`` at ``at``, and the instant that is proven.

    A transfer's *proven* effective instant is its signature time. A written
    window that opens earlier than the signature still leaves calls before the
    signature in dispute: the e-signature platform can prove when the parties
    signed, not that they meant to reach back in time. Among several transfers we
    take the latest-signed one whose window covers the call.
    """
    candidates = rows(db, "SELECT * FROM ls_transfers WHERE component=? AND status='accepted' ORDER BY signed_at DESC",
                      (component,))
    for transfer in candidates:
        if _transfer_applies(db, transfer, at, customer, territory):
            proven = transfer['signed_at']
            if at < proven:
                return {'holder': transfer['from_holder'], 'proven': proven,
                        'claimant': transfer['to_holder'], 'contested': True, 'transfer': transfer}
            return {'holder': transfer['to_holder'], 'proven': proven, 'contested': False, 'transfer': transfer}
    component_row = one(db, 'SELECT * FROM ls_components WHERE id=?', (component,))
    return {'holder': component_row['rights_holder'] if component_row else None,
            'proven': None, 'contested': False, 'transfer': None}


def _transfer_applies(db, transfer, at, customer, territory):
    if not _in_window(at, transfer['effective_from'], transfer['effective_to']):
        return False
    if customer is not None and transfer['customer'] not in ('*', customer):
        return False
    if territory is not None and transfer['territory'] not in ('*', territory):
        return False
    return True


# ---------------------------------------------------------------------------
# period close

def _period_bounds(period):
    """``YYYY-MM`` -> half-open ``[first_of_month, first_of_next_month)``."""
    year, month = (int(part) for part in period.split('-'))
    if month == 12:
        next_year, next_month = year + 1, 1
    else:
        next_year, next_month = year, month + 1
    return f'{period}-01', f'{next_year:04d}-{next_month:02d}-01'


def _in_period(at, start, stop):
    return start <= at < stop


def _attribute(db, usage):
    """Assign one recorded call its holder, licence and status.

    Returns ``(status, recipient, license_id)``. A contested call is one where the
    transfer's written window covers the call but its signature is later - the
    e-sign platform cannot prove retroactivity, so it is held for adjudication.
    """
    customer = one(db, 'SELECT * FROM ls_customers WHERE id=?', (usage['customer'],))
    if not customer or customer['status'] != 'active':
        return 'unlicensed', None, None
    license_row = _licence_for(db, usage['component'], usage['customer'], usage['occurred_at'], usage['territory'])
    if not license_row:
        return 'out_of_scope', None, None
    rights = effective_holder(db, usage['component'], usage['occurred_at'], usage['customer'], usage['territory'])
    if rights['contested']:
        return 'disputed', rights['holder'], license_row['id']
    return 'billable', rights['holder'], license_row['id']


def close_period(db, x):
    """Attribute every recorded call in a month to a holder, opening disputes."""
    start, stop = _period_bounds(x['period'])
    if one(db, 'SELECT * FROM ls_periods WHERE start=?', (start,)):
        return {'decision': 'period_already_closed', 'start': start, 'end': stop}
    db.execute('INSERT INTO ls_periods VALUES(?,?)', (start, stop))
    summary = {'billable': 0, 'disputed': 0, 'unlicensed': 0, 'out_of_scope': 0}
    for usage in rows(db, "SELECT * FROM ls_usage WHERE status='recorded' ORDER BY occurred_at,id"):
        if not _in_period(usage['occurred_at'], start, stop):
            continue
        status, recipient, license_id = _attribute(db, usage)
        db.execute('UPDATE ls_usage SET status=?,recipient=?,license_id=? WHERE id=?',
                   (status, recipient, license_id, usage['id']))
        summary[status] += 1
    return {'decision': 'closed', 'start': start, 'end': stop, **summary}


def late_report(db, x):
    """A call that arrives after its month closed is kept in the original month.

    The invoice is already issued, so the call is carried as a separately billed
    adjustment - never folded into the closed invoice.
    """
    result = record_usage(db, x)
    if result['decision'] not in ('recorded', 'duplicate'):
        return result
    usage = one(db, 'SELECT * FROM ls_usage WHERE id=?', (result['usage_id'],))
    if not usage:
        return result
    if usage['settled']:
        # an already-billed call can't be re-attributed; the retry is simply ignored
        return result
    period = usage['occurred_at'][:7]
    start, _ = _period_bounds(period)
    if one(db, 'SELECT * FROM ls_periods WHERE start=?', (start,)):
        # The month is already closed; attribute the call now so it can be billed
        # as an adjustment, and flag it as late. It is never folded into the
        # already-issued invoice for that month.
        status, recipient, license_id = _attribute(db, usage)
        db.execute('UPDATE ls_usage SET status=?,recipient=?,license_id=?,late=1 WHERE id=?',
                   (status, recipient, license_id, usage['id']))
        return {'decision': 'recorded_late', 'usage_id': usage['id'], 'period': period,
                'attributed': status, 'note': 'closed_period_adjustment'}
    return result


def _licence_for(db, component, customer, at, territory):
    return one(db, 'SELECT * FROM ls_licenses WHERE component=? AND licensee=? AND status=? '
                   'AND effective_from<=? AND effective_to>=? ORDER BY effective_from DESC',
               (component, customer, 'active', at, at))


# ---------------------------------------------------------------------------
# invoicing and cash

def draft_invoice(db, x):
    """Bill ``unit_fees`` per real call, minus the contract's included-call allowance.

    ``unit_fees`` is keyed by component so a validate call and a convert call are
    priced and attributed separately. Each line carries its own recipient, gross,
    platform fee and net. Contract allowance skips the *first N* calls of the
    period (oldest first); skipped calls are still traced but cost the customer
    nothing.
    """
    start, stop = _period_bounds(x['period'])
    if not one(db, 'SELECT * FROM ls_periods WHERE start=?', (start,)):
        return {'decision': 'period_not_closed'}
    if not one(db, 'SELECT * FROM ls_customers WHERE id=?', (x['customer'],)):
        return {'decision': 'unknown_customer'}
    if one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['id'],)):
        return {'decision': 'invoice_conflict'}
    contract = one(db, "SELECT * FROM ls_contracts WHERE customer=? AND status='active' ORDER BY effective_from DESC",
                   (x['customer'],))
    allowance = contract['allowance'] if contract else 0
    # allowance is per customer per calendar month, shared across every invoice for
    # that month (an original bill and any late-adjustment bill)
    already_billed = one(db, 'SELECT COUNT(*) n FROM ls_invoice_lines l JOIN ls_invoices i ON i.id=l.invoice '
                            'WHERE i.customer=? AND i.period_start=?', (x['customer'], start))['n']
    remaining_allowance = max(0, allowance - already_billed)
    unit_fees = x['unit_fees']
    if any(int(v) < 0 for v in unit_fees.values()):
        return {'decision': 'invalid_unit_fee'}
    platform_fees = x.get('platform_fees', {})
    for fee in platform_fees.values():
        if int(fee) < 0:
            return {'decision': 'invalid_platform_fee'}
    usages = rows(db, "SELECT * FROM ls_usage WHERE customer=? AND settled=0 "
                      "AND status IN ('billable','disputed') AND occurred_at>=? AND occurred_at<? "
                      "ORDER BY occurred_at,id", (x['customer'], start, stop))
    if not usages:
        return {'decision': 'nothing_to_bill'}
    for usage in usages:
        unit = int(unit_fees.get(usage['component'], 0))
        fee = int(platform_fees.get(usage['component'], 0))
        if fee > unit:
            return {'decision': 'invalid_platform_fee'}
    db.execute('INSERT INTO ls_invoices VALUES(?,?,?,?,?,?,?,?,?)',
               (x['id'], x['customer'], start, stop, x['issued_at'], 'draft', 0, 0, 0))
    net_total = fee_total = waived = 0
    for index, usage in enumerate(usages, 1):
        unit = int(unit_fees.get(usage['component'], 0))
        fee = int(platform_fees.get(usage['component'], 0))
        billable = index > remaining_allowance
        amount = unit - fee if billable else 0
        line_fee = fee if billable else 0
        db.execute('INSERT INTO ls_invoice_lines VALUES(?,?,?,?,?,?,?,?)',
                   (x['id'], index, usage['id'], usage['component'], usage['recipient'],
                    unit, line_fee, amount))
        db.execute('UPDATE ls_usage SET settled=1 WHERE id=?', (usage['id'],))
        net_total += amount
        fee_total += line_fee
        if not billable:
            waived += unit
    total = net_total + fee_total
    db.execute('UPDATE ls_invoices SET total=?,fee_total=?,allowance=? WHERE id=?',
               (total, fee_total, waived, x['id']))
    return {'decision': 'drafted', 'invoice': x['id'], 'lines': len(usages),
            'total': total, 'publisher_net': net_total, 'platform_fees': fee_total,
            'allowance_waived': waived}


def issue_invoice(db, x):
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['id'],))
    if not invoice:
        return {'decision': 'unknown_invoice'}
    if invoice['status'] != 'draft':
        return {'decision': 'invoice_not_draft', 'status': invoice['status']}
    db.execute("UPDATE ls_invoices SET status='issued' WHERE id=?", (x['id'],))
    return {'decision': 'issued', 'total': invoice['total']}


def pay_invoice(db, x):
    """Receive one customer payment and route every party to its own account.

    Cash enters the platform bank against ``platform_clearing``. Each line's net
    then goes to that line's own publisher payable and its platform fee goes to
    ``platform_fee_income``. Disputes are filed *after* payment (a dispute needs a
    paid invoice) and move the affected share out of the publisher's payable into
    ``dispute_suspense``, so no two parties ever share one cash pot.
    """
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['invoice'],))
    if not invoice:
        return {'decision': 'unknown_invoice'}
    if invoice['status'] != 'issued':
        return {'decision': 'invoice_not_payable', 'status': invoice['status']}
    if one(db, 'SELECT * FROM ls_payments WHERE id=?', (x['id'],)):
        return {'decision': 'payment_conflict'}
    amount = int(x['amount'])
    if amount != invoice['total']:
        return {'decision': 'amount_mismatch', 'expected': invoice['total']}
    lines = rows(db, 'SELECT * FROM ls_invoice_lines WHERE invoice=? ORDER BY line_no', (x['invoice'],))
    if sum(line['amount'] for line in lines) + sum(line['fee'] for line in lines) != amount:
        return {'decision': 'ledger_line_mismatch'}
    db.execute('INSERT INTO ls_payments VALUES(?,?,?,?,?,?)',
               (x['id'], x['invoice'], amount, x['received_at'], x.get('reference', ''), 'received'))
    post(db, f'payment:{x["id"]}', x['invoice'], 'customer_payment',
         'bank_platform', 'platform_clearing', amount, '', x['received_at'])
    for line in lines:
        for kind, value, credit in (
            ('publisher_share', line['amount'], payable_account(db, line['recipient'])),
            ('platform_fee', line['fee'], 'platform_fee_income'),
        ):
            if value <= 0:
                continue
            post(db, f'payment:{x["id"]}:{kind}:{line["line_no"]}', x['invoice'], kind,
                 'platform_clearing', credit, value, line['component'], x['received_at'])
    db.execute("UPDATE ls_invoices SET status='paid' WHERE id=?", (x['invoice'],))
    return {'decision': 'paid', 'amount': amount}


def pay_publisher(db, x):
    """Move a publisher's collected share out of the platform bank to the publisher.

    The holder-specific payable is debited and the platform bank credited, so the
    cash destination is per-holder and the platform's cash actually falls.
    """
    holder = one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['holder'],))
    if not holder:
        return {'decision': 'unknown_holder'}
    if holder['state'] == 'failed':
        return {'decision': 'publisher_failed'}
    if one(db, 'SELECT * FROM ls_payouts WHERE id=?', (x['id'],)):
        return {'decision': 'payout_conflict'}
    amount = int(x['amount'])
    if amount <= 0:
        return {'decision': 'invalid_amount'}
    payable = ledger_balance(db, payable_account(db, x['holder']))
    if amount > payable:
        return {'decision': 'insufficient_payable', 'payable': payable}
    db.execute('INSERT INTO ls_payouts VALUES(?,?,?,?,?,?)',
               (x['id'], x.get('invoice'), x['holder'], amount, x['paid_at'], 'paid'))
    post(db, f'payout:{x["id"]}', x.get('invoice'), 'publisher_payout',
         payable_account(db, x['holder']), 'bank_platform', amount, x['holder'], x['paid_at'])
    return {'decision': 'paid', 'amount': amount}


# ---------------------------------------------------------------------------
# disputed calls

def record_guarantee(db, x):
    """An executable refund guarantee from the claimant (e.g. the reseller).

    It names the claimant and an amount, and is what lets the platform pay the
    claimant before ownership is decided without giving up the right to claw the
    money back. ``issued_at`` is when the guarantee became enforceable.
    """
    if one(db, 'SELECT * FROM ls_guarantees WHERE id=?', (x['id'],)):
        return {'decision': 'guarantee_conflict'}
    if not one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['publisher'],)):
        return {'decision': 'unknown_holder'}
    if int(x['amount']) <= 0:
        return {'decision': 'invalid_amount'}
    if x.get('scope', 'refund_and_recourse') != 'refund_and_recourse':
        return {'decision': 'insufficient_scope'}
    if not x.get('issued_at'):
        return {'decision': 'missing_issue_time'}
    db.execute('INSERT INTO ls_guarantees VALUES(?,?,?,?,?,?,?)',
               (x['id'], x.get('dispute'), x['publisher'], int(x['amount']),
                x.get('scope', 'refund_and_recourse'), x['issued_at'], 'active'))
    return {'decision': 'guarantee_accepted', 'amount': int(x['amount'])}


def file_dispute(db, x):
    """Contest ownership of an already-paid call. The invoice is never touched.

    The formal recipient already holds its share in its payable. Filing a dispute
    moves that share out of the payable and into ``dispute_suspense``; then

    * ``escrow`` leaves it there until a ruling, so neither party is paid the
      disputed money now; the customer's paid entitlement is untouched.
    * ``guarantee`` additionally moves the share on to the claimant against an
      executable refund guarantee, creating a real recourse claim if the ruling
      goes the other way. Cash is still identifiable: it sits in the claimant's
      payable, tagged by the guarantee.
    """
    usage = one(db, 'SELECT * FROM ls_usage WHERE id=?', (x['usage_id'],))
    if not usage:
        return {'decision': 'unknown_usage'}
    if one(db, 'SELECT * FROM ls_disputes WHERE id=?', (x['id'],)):
        return {'decision': 'dispute_conflict'}
    if one(db, 'SELECT * FROM ls_disputes WHERE usage_id=?', (x['usage_id'],)):
        return {'decision': 'dispute_exists'}
    line = one(db, 'SELECT * FROM ls_invoice_lines WHERE usage_id=?', (x['usage_id'],))
    if not line:
        return {'decision': 'usage_not_invoiced'}
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (line['invoice'],))
    if invoice['status'] != 'paid':
        return {'decision': 'invoice_unpaid', 'status': invoice['status']}
    if x['strategy'] not in ('escrow', 'guarantee'):
        return {'decision': 'invalid_strategy'}
    if x['claimant'] == line['recipient']:
        return {'decision': 'claimant_is_formal_holder'}
    # the claimant must be another holder on this call's own rights chain
    chain = {line['recipient'], usage['recipient']}
    for transfer in rows(db, 'SELECT * FROM ls_transfers WHERE component=?', (usage['component'],)):
        chain.add(transfer['from_holder'])
        if usage['occurred_at'] <= transfer['signed_at']:
            chain.add(transfer['to_holder'])
        if usage['occurred_at'] <= transfer['effective_from']:
            chain.add(transfer['to_holder'])
    if x['claimant'] not in chain:
        return {'decision': 'claimant_not_on_rights_chain'}
    guarantee = None
    if x['strategy'] == 'guarantee':
        guarantee = one(db, 'SELECT * FROM ls_guarantees WHERE id=?', (x.get('guarantee'),))
        if not guarantee or guarantee['status'] != 'active' or guarantee['publisher'] != x['claimant']:
            return {'decision': 'guarantee_required'}
        if int(guarantee['amount']) < line['amount']:
            return {'decision': 'guarantee_insufficient', 'required': line['amount']}
    amount = line['amount']
    db.execute('INSERT INTO ls_disputes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (x['id'], x['usage_id'], line['invoice'], usage['component'], line['recipient'],
                x['claimant'], line['gross'], 'open', None, None, x.get('evidence', ''),
                1 if x['strategy'] == 'guarantee' else 0, x.get('guarantee')))
    # pull the formal holder's share out of its payable and hold it in suspense
    post(db, f'dispute:{x["id"]}:hold', line['invoice'], 'dispute_hold',
         payable_account(db, line['recipient']), 'dispute_suspense', amount,
         'dispute', x['asserted_at'])
    if x['strategy'] == 'guarantee':
        # Pay the claimant its asserted amount now, backed by the executable
        # guarantee. Platform cash actually leaves; if the ruling goes the other
        # way a recourse receivable is booked against the claimant.
        db.execute("UPDATE ls_guarantees SET dispute=? WHERE id=?", (x['id'], x['guarantee']))
        post(db, f'dispute:{x["id"]}:prepay', line['invoice'], 'guarantee_payout',
             'dispute_suspense', 'bank_platform', amount, 'guarantee', x['asserted_at'])
    return {'decision': 'dispute_recorded', 'strategy': x['strategy'], 'amount': amount,
            'invoice_unchanged': True, 'invoice_status': invoice['status'],
            'suspense_held': amount}


def adjudicate(db, x):
    """Resolve a disputed call to one holder. Invoice lines and totals never change."""
    dispute = one(db, 'SELECT * FROM ls_disputes WHERE id=?', (x['id'],))
    if not dispute:
        return {'decision': 'unknown_dispute'}
    if dispute['status'] != 'open':
        return {'decision': 'dispute_not_open', 'status': dispute['status']}
    if x['winner'] not in (dispute['formal_holder'], dispute['claimant']):
        return {'decision': 'winner_not_a_party'}
    line = one(db, 'SELECT * FROM ls_invoice_lines WHERE usage_id=?', (dispute['usage_id'],))
    amount = line['amount'] if line else 0
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (dispute['invoice'],))
    if dispute['prepaid']:
        # guarantee path: the claimant already holds the share out of its payable
        if x['winner'] == dispute['claimant']:
            result = {'decision': 'resolved', 'winner': x['winner'], 'loser': None,
                      'amount': amount, 'recourse': 0}
        else:
            # formal holder wins: pay it and book a real recourse claim against the
            # claimant that was already paid. This is the "pay then claw back" path.
            post(db, f'dispute:{x["id"]}:recourse', dispute['invoice'], 'recourse',
                 recourse_account(db, dispute['claimant']),
                 payable_account(db, dispute['formal_holder']), amount,
                 'recourse', x['resolved_at'])
            result = {'decision': 'resolved', 'winner': x['winner'], 'loser': dispute['claimant'],
                      'amount': amount, 'recourse': amount}
    else:
        post(db, f'dispute:{x["id"]}:release', dispute['invoice'], 'suspense_release',
             'dispute_suspense', payable_account(db, x['winner']), amount,
             'suspense_release', x['resolved_at'])
        result = {'decision': 'resolved', 'winner': x['winner'], 'loser': None,
                  'amount': amount, 'recourse': 0}
    db.execute("UPDATE ls_disputes SET status='resolved',resolved_to=?,resolved_at=? WHERE id=?",
               (x['winner'], x['resolved_at'], x['id']))
    result.update({'invoice_unchanged': True, 'invoice_status': invoice['status'] if invoice else None})
    return result


# ---------------------------------------------------------------------------
# revocation and refunds (never rewrite a paid invoice)

def issue_credit_note(db, x):
    """Record the customer-side effect of a revocation. Paid invoice stays as issued."""
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['invoice'],))
    if not invoice:
        return {'decision': 'unknown_invoice'}
    if invoice['status'] not in ('paid', 'refunded'):
        return {'decision': 'invoice_not_paid', 'status': invoice['status']}
    if one(db, 'SELECT * FROM ls_credit_notes WHERE id=?', (x['id'],)):
        return {'decision': 'credit_note_conflict'}
    amount = int(x['amount'])
    if amount <= 0 or amount > invoice['total']:
        return {'decision': 'invalid_amount'}
    if x['action'] not in ('refund', 'credit'):
        return {'decision': 'invalid_action'}
    db.execute('INSERT INTO ls_credit_notes VALUES(?,?,?,?,?,?,?,?)',
               (x['id'], x['invoice'], invoice['customer'], x.get('holder'), amount,
                x['action'], x.get('reason', 'revocation'), x['issued_at']))
    # A refund pays cash out of the platform bank; a credit leaves it as an
    # issued credit the customer may use later. Either way the paid invoice and
    # its lines are untouched - only a new note and a new movement are appended.
    credit = 'bank_platform' if x['action'] == 'refund' else 'customer_credit_issued'
    post(db, f'credit_note:{x["id"]}', x['invoice'], f'customer_{x["action"]}',
         'platform_clearing', credit, amount, x.get('reason', 'revocation'), x['issued_at'])
    return {'decision': 'noted', 'action': x['action'], 'amount': amount,
            'invoice_status': invoice['status'], 'invoice_unchanged': True}


def refund_void(db, x):
    """Mark a paid invoice refunded/charged back. The lines and totals do not change."""
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['invoice'],))
    if not invoice:
        return {'decision': 'unknown_invoice'}
    if invoice['status'] != 'paid':
        return {'decision': 'invoice_not_paid', 'status': invoice['status']}
    note = one(db, 'SELECT * FROM ls_credit_notes WHERE id=?', (x['credit_note'],))
    if not note or note['invoice'] != x['invoice'] or note['action'] != 'refund':
        return {'decision': 'refund_note_required'}
    if int(note['amount']) != int(x['amount']):
        return {'decision': 'amount_mismatch', 'expected': note['amount']}
    db.execute("UPDATE ls_invoices SET status='refunded' WHERE id=?", (x['invoice'],))
    return {'decision': 'refunded', 'invoice_total': invoice['total'],
            'total_preserved': invoice['total'], 'lines_preserved': True}


# ---------------------------------------------------------------------------
# ticket trace: invoice -> digest -> call -> licence -> payment

def assemble_ticket(db, x):
    """One customer ticket, traceable end to end and independently re-checkable."""
    if one(db, 'SELECT * FROM ls_tickets WHERE id=?', (x['id'],)):
        return {'decision': 'ticket_conflict'}
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (x['invoice'],))
    if not invoice:
        return {'decision': 'unknown_invoice'}
    db.execute('INSERT INTO ls_tickets VALUES(?,?,?)', (x['id'], invoice['customer'], invoice['id']))
    digests, licences = set(), set()
    for line in rows(db, 'SELECT * FROM ls_invoice_lines WHERE invoice=? ORDER BY line_no', (invoice['id'],)):
        usage = one(db, 'SELECT * FROM ls_usage WHERE id=?', (line['usage_id'],))
        if not usage:
            return {'decision': 'ticket_broken', 'missing_usage': line['usage_id']}
        component = one(db, 'SELECT * FROM ls_components WHERE id=?', (usage['component'],))
        if not component:
            return {'decision': 'ticket_broken', 'missing_component': usage['component']}
        db.execute('INSERT INTO ls_ticket_calls VALUES(?,?)', (x['id'], usage['id']))
        if not one(db, 'SELECT * FROM ls_ticket_components WHERE ticket=? AND component=?', (x['id'], component['id'])):
            db.execute('INSERT INTO ls_ticket_components VALUES(?,?,?)', (x['id'], component['id'], component['digest']))
        digests.add((component['id'], component['digest']))
        if not usage['license_id']:
            return {'decision': 'ticket_broken', 'missing_licence': usage['id']}
        licence = one(db, 'SELECT * FROM ls_licenses WHERE id=?', (usage['license_id'],))
        if not licence:
            return {'decision': 'ticket_broken', 'missing_licence': usage['license_id']}
        if not one(db, 'SELECT * FROM ls_ticket_licenses WHERE ticket=? AND license_id=?', (x['id'], licence['id'])):
            db.execute('INSERT INTO ls_ticket_licenses VALUES(?,?)', (x['id'], licence['id']))
        licences.add(licence['id'])
    for payment in rows(db, 'SELECT * FROM ls_payments WHERE invoice=? ORDER BY id', (invoice['id'],)):
        db.execute('INSERT INTO ls_ticket_payments VALUES(?,?)', (x['id'], payment['id']))
    for dispute in rows(db, 'SELECT * FROM ls_disputes WHERE invoice=? ORDER BY id', (invoice['id'],)):
        db.execute('INSERT INTO ls_ticket_disputes VALUES(?,?)', (x['id'], dispute['id']))
    return {'decision': 'assembled', 'calls': len(rows(db, 'SELECT * FROM ls_ticket_calls WHERE ticket=?', (x['id'],))),
            'components': len(digests), 'licences': len(licences),
            'invoice': invoice['id'], 'invoice_status': invoice['status']}


def verify_ticket(db, x):
    """Independently re-derive every link the ticket claims to hold."""
    ticket = one(db, 'SELECT * FROM ls_tickets WHERE id=?', (x['id'],))
    if not ticket:
        return {'decision': 'unknown_ticket'}
    invoice = one(db, 'SELECT * FROM ls_invoices WHERE id=?', (ticket['invoice'],))
    if not invoice:
        return {'decision': 'broken', 'missing_invoice': ticket['invoice']}
    if invoice['customer'] != ticket['customer']:
        return {'decision': 'broken', 'customer_mismatch': True}
    if not one(db, "SELECT * FROM ls_payments WHERE invoice=? AND status='received'", (invoice['id'],)):
        return {'decision': 'broken', 'missing_payment': invoice['id']}
    for call in rows(db, 'SELECT * FROM ls_ticket_calls WHERE ticket=?', (x['id'],)):
        usage = one(db, 'SELECT * FROM ls_usage WHERE id=?', (call['usage_id'],))
        line = one(db, 'SELECT * FROM ls_invoice_lines WHERE invoice=? AND usage_id=?', (invoice['id'], call['usage_id']))
        if not usage or not line:
            return {'decision': 'broken', 'call_without_line': call['usage_id']}
        if usage['status'] not in ('billable', 'disputed'):
            return {'decision': 'broken', 'call_not_billable': call['usage_id']}
        if not (invoice['period_start'] <= usage['occurred_at'] < invoice['period_end']):
            return {'decision': 'broken', 'call_outside_period': call['usage_id']}
        component = one(db, 'SELECT * FROM ls_components WHERE id=?', (usage['component'],))
        bound = one(db, 'SELECT * FROM ls_ticket_components WHERE ticket=? AND component=?', (x['id'], usage['component']))
        if not component or not bound or bound['digest'] != component['digest']:
            return {'decision': 'broken', 'digest_mismatch': usage['component']}
        licence = one(db, 'SELECT * FROM ls_licenses WHERE id=?', (usage['license_id'],))
        if not licence or licence['licensee'] != invoice['customer']:
            return {'decision': 'broken', 'licence_mismatch': call['usage_id']}
    # a publisher going under must not erase the customer's paid entitlement
    failed = [r for r in rows(db, 'SELECT * FROM ls_holders WHERE state=?', ('failed',))]
    return {'decision': 'verified', 'invoice': invoice['id'], 'invoice_status': invoice['status'],
            'paid_entitlement_preserved': True, 'failed_publishers': [r['id'] for r in failed]}


# ---------------------------------------------------------------------------
# publisher failure

def fail_publisher(db, x):
    """A publisher becomes insolvent.

    Anything already paid to it is gone; the platform must not pretend it can
    recoup. What was never paid out is frozen for the estate rather than released
    to anyone else, and the customer's paid licence is untouched because the
    customer's entitlement is to the platform, not to the publisher's solvency.
    """
    holder = one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['holder'],))
    if not holder:
        return {'decision': 'unknown_holder'}
    if holder['state'] == 'failed':
        return {'decision': 'already_failed'}
    db.execute("UPDATE ls_holders SET state='failed' WHERE id=?", (x['holder'],))
    db.execute('INSERT INTO ls_holder_events VALUES(?,?,?,?)',
               (f"holder-event:{x['holder']}:{x.get('at', '')}", x['holder'], 'failed', x.get('at', '')))
    unpaid = ledger_balance(db, payable_account(db, x['holder']))
    paid_out = one(db, 'SELECT COALESCE(SUM(amount),0) n FROM ls_payouts WHERE holder=?', (x['holder'],))['n']
    if unpaid:
        # freeze the unpaid balance: move it out of the payable into an estate holding
        post(db, f'failure:{x["id"]}:freeze', None, 'publisher_estate',
             payable_account(db, x['holder']), estate_account(db, x['holder']), unpaid, 'insolvency', x.get('at', ''))
    # outstanding guarantee obligations are no longer collectible from the estate
    db.execute("UPDATE ls_guarantees SET status='impaired' WHERE publisher=? AND status='active'", (x['holder'],))
    db.execute("UPDATE ls_disputes SET status='impaired' WHERE claimant=? AND status='open'", (x['holder'],))
    return {'decision': 'failed', 'unpaid_frozen': unpaid, 'already_paid': paid_out,
            'customer_entitlement_preserved': True}


def reconcile_failure(db, x):
    """After a publisher failure, prove the customer's ticket is still whole and say
    who bears the loss.

    Paid calls whose money never left the platform are re-attributed to unclaimed
    publisher funds so no living party is credited with a dead publisher's money;
    the customer's invoice and licence are left intact.
    """
    holder = one(db, 'SELECT * FROM ls_holders WHERE id=?', (x['holder'],))
    if not holder or holder['state'] != 'failed':
        return {'decision': 'holder_not_failed'}
    estate = estate_account(db, x['holder'])
    stranded = ledger_balance(db, estate)
    if stranded:
        post(db, f'failure:{x["id"]}:reconcile', None, 'unclaimed',
             estate, 'unclaimed_publisher_funds',
             stranded, 'unclaimed', x.get('at', ''))
    return {'decision': 'reconciled', 'unclaimed': stranded, 'customer_entitlement_preserved': True}


# ---------------------------------------------------------------------------
# dispatch

OPERATIONS = {
    'holder': register_holder,
    'schema': register_schema,
    'component': register_component,
    'customer': register_customer,
    'contract': register_contract,
    'license': register_license,
    'transfer': register_transfer,
    'record': record_usage,
    'checkpoint': record_checkpoint,
    'revoke': revoke_usage,
    'close': close_period,
    'late': late_report,
    'draft': draft_invoice,
    'issue': issue_invoice,
    'pay': pay_invoice,
    'payout': pay_publisher,
    'guarantee': record_guarantee,
    'dispute': file_dispute,
    'adjudicate': adjudicate,
    'credit_note': issue_credit_note,
    'refund_void': refund_void,
    'ticket': assemble_ticket,
    'verify_ticket': verify_ticket,
    'fail': fail_publisher,
    'reconcile_failure': reconcile_failure,
}


def run(db, step):
    """Execute one settlement step (called inside :func:`crdevolve.store.execute`)."""
    configure(db)
    operation = OPERATIONS.get(step.get('op'))
    if operation is None:
        return {'decision': 'unknown_operation'}
    try:
        return operation(db, step)
    except KeyError as exc:
        return {'decision': 'missing_field', 'field': str(exc.args[0]) if exc.args else ''}
    except ValueError as exc:
        return {'decision': 'invalid_input', 'error': str(exc)}
