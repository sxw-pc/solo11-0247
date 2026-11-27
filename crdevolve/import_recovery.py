"""Real import delivery and recovery of misinstalled bonded hardware.

The provisional chain (freight_arrival.scan -> import_note.provisional_cleared
-> install_order.provisional_install) treats an arrival scan as release.  This
module never rewrites that boolean.  It models the physical delivery truth and
the official customs truth separately, records the misinstallation as an
immutable external fact, and provides two compliant recovery routes.

Evidence rule: every delivery stage (arrival, inspection, release, outbound,
install, power-on, acceptance) is proved by its own original document.  A
carrier signature cannot decide customs release.  Only the official customs
serial decides release and duties; a timed-out re-declaration of the same
cargo is rejected.  Field install and power-on are append-only external facts:
decommissioning preserves that the bonded serial was powered in production and
the customer impact it caused.
"""

import json
from contextlib import contextmanager

from .store import one, rows

# Origin of a serial.  Domestic stock is already duty-paid and accepted;
# bonded stock still waits for official import release.
BONDED = "bonded"
DOMESTIC = "domestic"

# Recovery routes.
ROUTE_REPLACE = "route_a_domestic_replacement"
ROUTE_HOLD = "route_b_sealed_pending_release"

# Provisional chain statuses, kept readable for the tests that demonstrate the
# scan-to-approval escalation.
PROVISIONAL = "provisional"
OFFICIAL = "official"

DOC_ISSUERS = {
    "arrival": "carrier",
    "inspection": "customs",
    "release": "customs",
    "outbound": "warehouse",
    "install": "site_crew",
    "power": "site_crew",
    "acceptance": "customer",
    "rack_scan": "field_scanner",
    "seal": "customs",
    "uninstall": "site_crew",
    "reject": "customer",
    "bonded_return": "warehouse",
    "ownership": "operator",
    "failover": "operator",
}

DOC_KINDS = tuple(DOC_ISSUERS)

SCHEMA = """
CREATE TABLE IF NOT EXISTS ir_orders(
  order_id TEXT PRIMARY KEY, consignee TEXT, cabinet TEXT, slot TEXT,
  signed_config TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_serials(
  serial TEXT PRIMARY KEY, origin TEXT, accepted_inbound INTEGER, hold INTEGER DEFAULT 0,
  hold_reason TEXT);
CREATE TABLE IF NOT EXISTS ir_manifests(
  container TEXT PRIMARY KEY, order_id TEXT, amended_from TEXT);
CREATE TABLE IF NOT EXISTS ir_manifest_serials(
  container TEXT, serial TEXT, PRIMARY KEY(container, serial));
CREATE TABLE IF NOT EXISTS ir_freight_scans(
  scan_id TEXT PRIMARY KEY, order_id TEXT, container TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_declarations(
  declaration_id TEXT PRIMARY KEY, order_id TEXT, container TEXT,
  status TEXT, customs_serial TEXT UNIQUE, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_documents(
  doc_id TEXT PRIMARY KEY, kind TEXT, issuer TEXT, order_id TEXT,
  container TEXT, serial TEXT, slot TEXT, declaration_id TEXT,
  detail TEXT, at INTEGER,
  UNIQUE(kind, order_id, serial, slot));
CREATE TABLE IF NOT EXISTS ir_tax_payments(
  payment_id TEXT PRIMARY KEY, declaration_id TEXT, amount INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_freight_receipts(
  receipt_id TEXT PRIMARY KEY, order_id TEXT, carrier TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_slot_occupancy(
  order_id TEXT, slot TEXT, serial TEXT, state TEXT, recognized INTEGER DEFAULT 0,
  PRIMARY KEY(order_id, slot));
CREATE TABLE IF NOT EXISTS ir_install_events(
  event_id TEXT PRIMARY KEY, order_id TEXT, slot TEXT, serial TEXT,
  permitted INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_power_events(
  power_id TEXT PRIMARY KEY, order_id TEXT, slot TEXT, serial TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_cases(
  case_id TEXT PRIMARY KEY, order_id TEXT, bonded_serial TEXT, domestic_serial TEXT,
  route TEXT, state TEXT, tax_declaration TEXT, tax_paid INTEGER,
  temp_fees INTEGER, compensation INTEGER, downtime INTEGER,
  closed INTEGER DEFAULT 0, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_downtime(
  id TEXT PRIMARY KEY, order_id TEXT, kind TEXT, at INTEGER);
CREATE TABLE IF NOT EXISTS ir_ledger(
  entry_id TEXT PRIMARY KEY, case_id TEXT, label TEXT, detail TEXT, at INTEGER);"""


def init(db):
    """Create the import-recovery tables on an existing store connection.

    After first creation this is a plain sqlite_master lookup: running DDL
    inside an open transaction would implicitly commit it and destroy route
    atomicity, so helpers may safely call init() within a transaction.
    """
    ready = one(
        db,
        "SELECT 1 AS present FROM sqlite_master WHERE type='table' AND name='ir_orders'",
    )
    if ready:
        return
    db.executescript(SCHEMA)
    # The provisional modules own freight_scans; ensure it exists so both the
    # real gate and the provisional boolean can be evaluated on one connection.
    db.execute(
        "CREATE TABLE IF NOT EXISTS freight_scans(scan_id TEXT PRIMARY KEY,"
        "order_id TEXT,container TEXT,at INTEGER)"
    )


@contextmanager
def transaction(db):
    """Context manager that survives implicit commits caused by DDL.

    SQLite ends a transaction on CREATE/ALTER/DROP, so the store's plain
    BEGIN/COMMIT wrapper raises 'no transaction is active' when DDL runs
    inside it. Route bodies use DML only after init(); the in_transaction
    guards make the boundaries safe regardless.
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    else:
        if db.in_transaction:
            db.execute("COMMIT")


# --------------------------------------------------------------------------- #
# Static registration: order, manifest, declaration
# --------------------------------------------------------------------------- #

def register_order(db, order_id, consignee, cabinet, slot, signed_config, at):
    """Register the customer order. The signed configuration is frozen."""
    init(db)
    if one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,)):
        return {"decision": "order_conflict"}
    db.execute(
        "INSERT INTO ir_orders VALUES(?,?,?,?,?,?)",
        (order_id, consignee, cabinet, slot, json.dumps(signed_config, sort_keys=True), at),
    )
    return {"decision": "order_registered"}


def register_serial(db, serial, origin, accepted_inbound=False, hold=False, hold_reason=None):
    """Register a manufactured serial and where it physically belongs."""
    init(db)
    if origin not in (BONDED, DOMESTIC):
        return {"decision": "unknown_origin"}
    if one(db, "SELECT 1 FROM ir_serials WHERE serial=?", (serial,)):
        return {"decision": "serial_conflict"}
    db.execute(
        "INSERT INTO ir_serials(serial,origin,accepted_inbound,hold,hold_reason) VALUES(?,?,?,?,?)",
        (serial, origin, 1 if accepted_inbound else 0, 1 if hold else 0, hold_reason),
    )
    return {"decision": "serial_registered"}


def register_manifest(db, container, order_id, serials):
    """Bind container serials to an order; every serial must already exist."""
    init(db)
    order = one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,))
    if not order:
        return {"decision": "unknown_order"}
    if one(db, "SELECT 1 FROM ir_manifests WHERE container=?", (container,)):
        return {"decision": "manifest_conflict"}
    for serial in serials:
        if not one(db, "SELECT 1 FROM ir_serials WHERE serial=?", (serial,)):
            return {"decision": "unknown_serial"}
    db.execute("INSERT INTO ir_manifests VALUES(?,?,?)", (container, order_id, None))
    db.executemany(
        "INSERT INTO ir_manifest_serials VALUES(?,?)",
        [(container, s) for s in serials],
    )
    return {"decision": "manifest_registered"}


def exchange_manifest_serial(db, container, old_serial, new_serial, at):
    """Same-box swap (同箱换货): the manifest is amended, never overwritten.

    A swap is refused while the old serial is physically installed in a
    production slot, because an external install fact cannot be quietly
    re-bound to a different serial.
    """
    init(db)
    manifest = one(db, "SELECT * FROM ir_manifests WHERE container=?", (container,))
    if not manifest:
        return {"decision": "unknown_manifest"}
    if not one(
        db,
        "SELECT 1 FROM ir_manifest_serials WHERE container=? AND serial=?",
        (container, old_serial),
    ):
        return {"decision": "serial_not_in_container"}
    if not one(db, "SELECT 1 FROM ir_serials WHERE serial=?", (new_serial,)):
        return {"decision": "unknown_serial"}
    live = one(
        db,
        "SELECT 1 FROM ir_slot_occupancy WHERE serial=? AND state='occupied'",
        (old_serial,),
    )
    if live:
        return {"decision": "serial_in_production_cannot_swap"}
    db.execute("DELETE FROM ir_manifest_serials WHERE container=? AND serial=?", (container, old_serial))
    db.execute(
        "INSERT OR IGNORE INTO ir_manifest_serials VALUES(?,?)", (container, new_serial)
    )
    db.execute(
        "UPDATE ir_manifests SET amended_from=COALESCE(amended_from,?) WHERE container=?",
        (old_serial, container),
    )
    db.execute(
        "INSERT INTO ir_ledger(entry_id,case_id,label,detail,at) VALUES(?,?,?,?,?)",
        (f"swap-{container}-{at}", None, "manifest_exchange",
         json.dumps({"container": container, "old": old_serial, "new": new_serial}), at),
    )
    return {"decision": "manifest_amended", "serial": new_serial}


def register_declaration(db, declaration_id, order_id, container, at):
    """File a customs declaration. Re-filing the same cargo is idempotent.

    Network timeout retries carry the same declaration id; they return the
    stored state instead of creating a second declaration for the cargo.
    """
    init(db)
    old = one(db, "SELECT * FROM ir_declarations WHERE declaration_id=?", (declaration_id,))
    if old:
        return {"decision": "declaration_already_filed", "status": old["status"]}
    if not one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,)):
        return {"decision": "unknown_order"}
    if not one(db, "SELECT 1 FROM ir_manifests WHERE container=?", (container,)):
        return {"decision": "unknown_manifest"}
    if one(
        db,
        "SELECT 1 FROM ir_declarations WHERE order_id=? AND container=?",
        (order_id, container),
    ):
        return {"decision": "duplicate_cargo_declaration"}
    db.execute(
        "INSERT INTO ir_declarations VALUES(?,?,?,?,?,?)",
        (declaration_id, order_id, container, "inspection", None, at),
    )
    return {"decision": "declaration_filed"}


def attach_customs_serial(db, declaration_id, customs_serial, at):
    """The official customs stream answers with its own unique serial."""
    init(db)
    decl = one(db, "SELECT * FROM ir_declarations WHERE declaration_id=?", (declaration_id,))
    if not decl:
        return {"decision": "unknown_declaration"}
    if decl["customs_serial"]:
        if decl["customs_serial"] == customs_serial:
            return {"decision": "customs_serial_already_attached"}
        return {"decision": "customs_serial_conflict"}
    if one(db, "SELECT 1 FROM ir_declarations WHERE customs_serial=?", (customs_serial,)):
        return {"decision": "customs_serial_used_elsewhere"}
    db.execute(
        "UPDATE ir_declarations SET customs_serial=? WHERE declaration_id=?",
        (customs_serial, declaration_id),
    )
    return {"decision": "customs_serial_attached"}


# --------------------------------------------------------------------------- #
# Original documents, one issuer per stage
# --------------------------------------------------------------------------- #

def add_document(db, doc_id, kind, order_id, at, serial=None, container=None,
                 slot=None, declaration_id=None, detail=None):
    """Append an original document. Each kind has one legitimate issuer."""
    init(db)
    if kind not in DOC_KINDS:
        return {"decision": "unknown_document_kind"}
    if one(db, "SELECT 1 FROM ir_documents WHERE doc_id=?", (doc_id,)):
        return {"decision": "document_conflict"}
    if order_id and not one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,)):
        return {"decision": "unknown_order"}
    if serial and not one(db, "SELECT 1 FROM ir_serials WHERE serial=?", (serial,)):
        return {"decision": "unknown_serial"}
    db.execute(
        "INSERT INTO ir_documents VALUES(?,?,?,?,?,?,?,?,?,?)",
        (doc_id, kind, DOC_ISSUERS[kind], order_id, container, serial, slot,
         declaration_id, json.dumps(detail or {}, sort_keys=True), at),
    )
    return {"decision": "document_recorded", "kind": kind, "issuer": DOC_ISSUERS[kind]}


def record_tax_payment(db, payment_id, declaration_id, amount, at):
    """Pay duties against a declaration. One declaration is paid at most once."""
    init(db)
    decl = one(db, "SELECT * FROM ir_declarations WHERE declaration_id=?", (declaration_id,))
    if not decl:
        return {"decision": "unknown_declaration"}
    if one(db, "SELECT 1 FROM ir_tax_payments WHERE payment_id=?", (payment_id,)):
        return {"decision": "payment_already_recorded"}
    existing = one(
        db,
        "SELECT 1 FROM ir_tax_payments WHERE declaration_id=?", (declaration_id,)
    )
    if existing:
        return {"decision": "tax_already_paid"}
    db.execute(
        "INSERT INTO ir_tax_payments VALUES(?,?,?,?)",
        (payment_id, declaration_id, amount, at),
    )
    return {"decision": "tax_paid"}


def record_freight_receipt(db, receipt_id, order_id, carrier, at):
    """Carrier POD. It proves transport delivery, never customs release."""
    init(db)
    if not one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,)):
        return {"decision": "unknown_order"}
    if one(db, "SELECT 1 FROM ir_freight_receipts WHERE receipt_id=?", (receipt_id,)):
        return {"decision": "receipt_conflict"}
    db.execute(
        "INSERT INTO ir_freight_receipts VALUES(?,?,?,?)",
        (receipt_id, order_id, carrier, at),
    )
    return {"decision": "freight_receipt_recorded"}


# --------------------------------------------------------------------------- #
# Customs decision: official serial only, carrier receipts cannot influence it
# --------------------------------------------------------------------------- #

def customs_release(db, declaration_id, at, doc_id):
    """Release cargo. Requires the official serial, duty payment, a customs
    release original and an inspection original. A freight receipt is not
    accepted in place of any of these."""
    init(db)
    decl = one(db, "SELECT * FROM ir_declarations WHERE declaration_id=?", (declaration_id,))
    if not decl:
        return {"decision": "unknown_declaration"}
    if decl["status"] == "released":
        return {"decision": "already_released"}
    # The release original is checked first: a carrier receipt must be rejected
    # as the wrong issuer even when the official serial is still missing.
    if not one(
        db,
        "SELECT 1 FROM ir_documents WHERE doc_id=? AND kind='release' AND issuer='customs'",
        (doc_id,),
    ):
        return {"decision": "release_doc_must_be_customs_original"}
    if not decl["customs_serial"]:
        return {"decision": "official_serial_missing"}
    if not one(
        db,
        "SELECT 1 FROM ir_tax_payments WHERE declaration_id=?", (declaration_id,)
    ):
        return {"decision": "duty_unpaid"}
    if not one(
        db,
        "SELECT 1 FROM ir_documents WHERE declaration_id=? AND kind='inspection'",
        (declaration_id,),
    ):
        return {"decision": "inspection_doc_missing"}
    db.execute(
        "UPDATE ir_declarations SET status='released' WHERE declaration_id=?",
        (declaration_id,),
    )
    return {"decision": "released", "customs_serial": decl["customs_serial"]}


def is_released(db, order_id, serial=None):
    """True only when a released declaration covers this order (and serial)."""
    init(db)
    q = ("SELECT 1 FROM ir_declarations d WHERE d.order_id=? AND d.status='released'")
    args = [order_id]
    if serial is not None:
        q += (" AND EXISTS(SELECT 1 FROM ir_manifests m JOIN ir_manifest_serials ms "
              "ON ms.container=m.container WHERE m.container=d.container AND ms.serial=?)")
        args.append(serial)
    return one(db, q, tuple(args)) is not None


# --------------------------------------------------------------------------- #
# Real production-install permit (the provisional boolean stays untouched)
# --------------------------------------------------------------------------- #

def real_install_permit(db, order_id, serial, slot):
    """The genuine gate. Arrival scans and carrier receipts never qualify."""
    init(db)
    order = one(db, "SELECT * FROM ir_orders WHERE order_id=?", (order_id,))
    if not order:
        return {"can_install": False, "reason": "unknown_order"}
    if order["slot"] != slot:
        return {"can_install": False, "reason": "slot_not_on_order"}
    info = one(db, "SELECT * FROM ir_serials WHERE serial=?", (serial,))
    if not info:
        return {"can_install": False, "reason": "unknown_serial"}
    if info["hold"]:
        return {"can_install": False, "reason": info["hold_reason"] or "serial_hold"}
    occ = one(
        db,
        "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
        (order_id, slot),
    )
    if occ and occ["state"] == "occupied" and occ["serial"] != serial:
        return {"can_install": False, "reason": "slot_already_occupied", "occupant": occ["serial"]}
    if info["origin"] == DOMESTIC:
        if not info["accepted_inbound"]:
            return {"can_install": False, "reason": "domestic_not_inbound_accepted"}
        if not one(db, "SELECT 1 FROM ir_documents WHERE order_id=? AND kind='outbound' AND serial=?",
                   (order_id, serial)):
            return {"can_install": False, "reason": "warehouse_outbound_doc_missing"}
        return {"can_install": True, "reason": "domestic_ready"}
    # bonded: needs the full official chain, not a scan
    if not is_released(db, order_id, serial):
        return {"can_install": False, "reason": "customs_not_released"}
    if not one(db, "SELECT 1 FROM ir_documents WHERE order_id=? AND kind='outbound' AND serial=?",
               (order_id, serial)):
        return {"can_install": False, "reason": "warehouse_outbound_doc_missing"}
    return {"can_install": True, "reason": "bonded_released"}


# --------------------------------------------------------------------------- #
# Physical facts: outbound, install, power-on, acceptance
# --------------------------------------------------------------------------- #

def outbound_serial(db, order_id, serial, at, doc_id):
    """Warehouse outbound original. A held bonded serial cannot leave again."""
    init(db)
    info = one(db, "SELECT * FROM ir_serials WHERE serial=?", (serial,))
    if not info:
        return {"decision": "unknown_serial"}
    if info["hold"]:
        return {"decision": "serial_on_hold", "reason": info["hold_reason"]}
    r = add_document(db, doc_id, "outbound", order_id, at, serial=serial)
    if r["decision"] != "document_recorded":
        return r
    return {"decision": "outbound_recorded", "serial": serial}


def _occupy(db, order_id, slot, serial):
    db.execute(
        "INSERT INTO ir_slot_occupancy(order_id,slot,serial,state,recognized) "
        "VALUES(?,?,?,'occupied',0) ON CONFLICT(order_id,slot) DO UPDATE SET "
        "serial=excluded.serial,state='occupied',recognized=0",
        (order_id, slot, serial),
    )


def record_install(db, event_id, order_id, slot, serial, at, permit=None):
    """Append the install fact. A permit-less install is stored as a violation,
    never silently upgraded; the fact itself is not erased later."""
    init(db)
    if one(db, "SELECT 1 FROM ir_install_events WHERE event_id=?", (event_id,)):
        return {"decision": "install_event_conflict"}
    if permit is None:
        permit = real_install_permit(db, order_id, serial, slot)
    if not permit.get("can_install"):
        db.execute(
            "INSERT INTO ir_install_events VALUES(?,?,?,?,?,?)",
            (event_id, order_id, slot, serial, 0, at),
        )
        _occupy(db, order_id, slot, serial)
        return {"decision": "unpermitted_install_recorded", "reason": permit.get("reason")}
    db.execute(
        "INSERT INTO ir_install_events VALUES(?,?,?,?,?,?)",
        (event_id, order_id, slot, serial, 1, at),
    )
    _occupy(db, order_id, slot, serial)
    return {"decision": "install_recorded"}


def record_power(db, power_id, order_id, slot, serial, at):
    """Power-on fact. Append-only: uninstall never deletes it."""
    init(db)
    if one(db, "SELECT 1 FROM ir_power_events WHERE power_id=?", (power_id,)):
        return {"decision": "power_event_conflict"}
    db.execute(
        "INSERT INTO ir_power_events VALUES(?,?,?,?,?)",
        (power_id, order_id, slot, serial, at),
    )
    return {"decision": "power_recorded"}


def record_rack_scan(field_db, scan_id, order_id, slot, serial, at):
    """Independent field evidence lives in its own store (the control plane
    may have lost its local records)."""
    init(field_db)
    if one(field_db, "SELECT 1 FROM ir_documents WHERE doc_id=?", (scan_id,)):
        return {"decision": "rack_scan_conflict"}
    field_db.execute(
        "INSERT INTO ir_documents VALUES(?,?,?,?,?,?,?,?,?,?)",
        (scan_id, "rack_scan", DOC_ISSUERS["rack_scan"], order_id, None,
         serial, slot, None, json.dumps({"field": True}), at),
    )
    return {"decision": "rack_scan_recorded"}


def record_field_power_proof(field_db, proof_id, order_id, slot, serial, at):
    """Independent field proof that the bonded serial was powered on."""
    init(field_db)
    field_db.execute(
        "INSERT INTO ir_power_events VALUES(?,?,?,?,?)",
        (proof_id, order_id, slot, serial, at),
    )
    return {"decision": "field_power_proof_recorded"}


def recognize_install_from_field(db, field_db, order_id, slot, serial, at):
    """Crash recovery: re-claim the real install from rack scan + power proof.

    The control plane must not dispatch another machine to this slot.  This
    re-creates occupancy from independent evidence and marks the install as
    unpermitted (the provisional scan was never an official release).  It does
    not manufacture a compliant permit after the fact.
    """
    init(db)
    scan = one(
        field_db,
        "SELECT 1 FROM ir_documents WHERE kind='rack_scan' AND order_id=? AND slot=? AND serial=?",
        (order_id, slot, serial),
    )
    proof = one(
        field_db,
        "SELECT 1 FROM ir_power_events WHERE order_id=? AND slot=? AND serial=?",
        (order_id, slot, serial),
    )
    if not scan:
        return {"decision": "rack_scan_evidence_missing"}
    if not proof:
        return {"decision": "power_proof_missing"}
    occ = one(
        db,
        "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
        (order_id, slot),
    )
    if occ and occ["serial"] != serial:
        return {"decision": "slot_claim_conflict", "occupant": occ["serial"]}
    if not one(
        db,
        "SELECT 1 FROM ir_install_events WHERE order_id=? AND slot=? AND serial=?",
        (order_id, slot, serial),
    ):
        db.execute(
            "INSERT INTO ir_install_events VALUES(?,?,?,?,?,?)",
            (f"recognized-{order_id}-{slot}-{at}", order_id, slot, serial, 0, at),
        )
    if not one(
        db,
        "SELECT 1 FROM ir_power_events WHERE order_id=? AND slot=? AND serial=?",
        (order_id, slot, serial),
    ):
        db.execute(
            "INSERT INTO ir_power_events VALUES(?,?,?,?,?)",
            (f"recognized-power-{order_id}-{slot}-{at}", order_id, slot, serial, at),
        )
    db.execute(
        "INSERT INTO ir_slot_occupancy(order_id,slot,serial,state,recognized) "
        "VALUES(?,?,?,'occupied',1) ON CONFLICT(order_id,slot) DO UPDATE SET "
        "serial=excluded.serial,state='occupied',recognized=1",
        (order_id, slot, serial),
    )
    return {"decision": "install_recognized", "serial": serial, "permitted": False}


def lose_field_state(db, order_id, slot):
    """Simulate the local control process losing its on-site records.

    Independent field evidence (separate database), orders, declarations and
    documents survive; only the local install/power/occupancy view is gone.
    """
    init(db)
    db.execute("DELETE FROM ir_slot_occupancy WHERE order_id=? AND slot=?", (order_id, slot))
    db.execute(
        "DELETE FROM ir_install_events WHERE order_id=? AND slot=?", (order_id, slot)
    )
    db.execute(
        "DELETE FROM ir_power_events WHERE order_id=? AND slot=?", (order_id, slot)
    )
    return {"decision": "field_state_lost"}


def remove_install(db, order_id, slot, serial, at, doc_id):
    """On-site removal. The install and power-on facts stay in the ledger;
    only occupancy changes, so the historical customer impact survives."""
    init(db)
    occ = one(
        db,
        "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=? AND state='occupied'",
        (order_id, slot),
    )
    if not occ:
        return {"decision": "no_active_install"}
    if occ["serial"] != serial:
        return {"decision": "serial_mismatch", "occupant": occ["serial"]}
    r = add_document(db, doc_id, "uninstall", order_id, at, serial=serial, slot=slot)
    if r["decision"] != "document_recorded":
        return r
    db.execute(
        "UPDATE ir_slot_occupancy SET state='removed' WHERE order_id=? AND slot=?",
        (order_id, slot),
    )
    return {"decision": "install_removed", "facts_preserved": True}


def record_acceptance(db, doc_id, order_id, slot, serial, at, case_id=None):
    """Customer acceptance. It can only cover the serial physically occupying
    the slot; a closed case cannot accept anything new."""
    init(db)
    if case_id:
        case = one(db, "SELECT * FROM ir_cases WHERE case_id=?", (case_id,))
        if not case:
            return {"decision": "unknown_case"}
        if case["closed"]:
            return {"decision": "case_closed_cannot_accept"}
    occ = one(
        db,
        "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=? AND state='occupied'",
        (order_id, slot),
    )
    if not occ:
        return {"decision": "no_active_install"}
    if occ["serial"] != serial:
        return {"decision": "acceptance_serial_mismatch", "occupant": occ["serial"]}
    if one(
        db,
        "SELECT 1 FROM ir_documents WHERE kind='reject' AND order_id=? AND serial=?",
        (order_id, serial),
    ):
        # A customer rejection is an immutable original; it cannot be
        # overwritten by an acceptance against the same serial.
        return {"decision": "serial_rejected_by_customer"}
    return add_document(db, doc_id, "acceptance", order_id, at, serial=serial, slot=slot)


def record_rejection(db, doc_id, order_id, slot, serial, at):
    """Customer rejects the machine currently in the slot."""
    init(db)
    occ = one(
        db,
        "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=? AND state='occupied'",
        (order_id, slot),
    )
    if not occ or occ["serial"] != serial:
        return {"decision": "rejection_serial_mismatch"}
    return add_document(db, doc_id, "reject", order_id, at, serial=serial, slot=slot)


# --------------------------------------------------------------------------- #
# Recovery cases
# --------------------------------------------------------------------------- #

def open_case(db, case_id, order_id, bonded_serial, domestic_serial, route, at):
    init(db)
    if one(db, "SELECT 1 FROM ir_cases WHERE case_id=?", (case_id,)):
        return {"decision": "case_conflict"}
    if route not in (ROUTE_REPLACE, ROUTE_HOLD):
        return {"decision": "unknown_route"}
    if not one(db, "SELECT 1 FROM ir_orders WHERE order_id=?", (order_id,)):
        return {"decision": "unknown_order"}
    if not one(db, "SELECT 1 FROM ir_serials WHERE serial=? AND origin=?",
               (bonded_serial, BONDED)):
        return {"decision": "bonded_serial_not_found"}
    if route == ROUTE_REPLACE and not one(
        db,
        "SELECT 1 FROM ir_serials WHERE serial=? AND origin=? AND accepted_inbound=1",
        (domestic_serial, DOMESTIC),
    ):
        return {"decision": "domestic_replacement_not_ready"}
    if one(db, "SELECT 1 FROM ir_cases WHERE order_id=? AND closed=0", (order_id,)):
        return {"decision": "open_case_exists_for_order"}
    db.execute(
        "INSERT INTO ir_cases(case_id,order_id,bonded_serial,domestic_serial,route,state,"
        "tax_declaration,tax_paid,temp_fees,compensation,downtime,closed,at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,0,0,?)",
        (case_id, order_id, bonded_serial, domestic_serial, route, "opened", None, 0, 0, 0, at),
    )
    # Stop production use of the unreleased bonded machine immediately.
    db.execute(
        "UPDATE ir_serials SET hold=1, hold_reason='unreleased_bonded_quarantine' WHERE serial=?",
        (bonded_serial,),
    )
    return {"decision": "case_opened", "route": route}


def _case(db, case_id):
    return one(db, "SELECT * FROM ir_cases WHERE case_id=?", (case_id,))


def _ledger(db, case_id, label, at, **detail):
    db.execute(
        "INSERT INTO ir_ledger(entry_id,case_id,label,detail,at) VALUES(?,?,?,?,?)",
        (f"{case_id}-{label}-{at}", case_id, label, json.dumps(detail, sort_keys=True), at),
    )


def _downtime(db, case_id, order_id, kind, at):
    db.execute(
        "INSERT INTO ir_downtime VALUES(?,?,?,?)",
        (f"{case_id}-{kind}-{at}", order_id, kind, at),
    )
    db.execute(
        "UPDATE ir_cases SET downtime=(SELECT COUNT(*) FROM ir_downtime WHERE order_id=? "
        "AND kind='unplanned') WHERE case_id=?",
        (order_id, case_id),
    )


def _seal_bonded(db, case, at, seal_doc):
    add_document(db, seal_doc, "seal", case["order_id"], at, serial=case["bonded_serial"])
    _ledger(db, case["case_id"], "bonded_sealed", at, serial=case["bonded_serial"])


class _Rollback(Exception):
    """Raised inside a route transaction to roll back and return a decision."""

    def __init__(self, result):
        self.result = result


# ----- Route A: quarantine + domestic replacement -------------------------- #

def run_route_a(db, case_id, at, docs, tax_declaration_id=None, tax_amount=0,
                tax_payment_id=None, compensation=0):
    """Quarantine the import, the inbound-accepted domestic server takes over,
    the bonded unit goes back to the bonded warehouse to await official
    handling. Customer receives replacement + downtime compensation."""
    init(db)
    try:
        with transaction(db):
            return _route_a_body(
                db, case_id, at, docs, tax_declaration_id, tax_amount,
                tax_payment_id, compensation)
    except _Rollback as rollback:
        return rollback.result


def _route_a_body(db, case_id, at, docs, tax_declaration_id, tax_amount,
                  tax_payment_id, compensation):
    case = _case(db, case_id)
    if not case:
        return {"decision": "unknown_case"}
    if case["route"] != ROUTE_REPLACE:
        return {"decision": "wrong_route"}
    if case["closed"]:
        return {"decision": "case_closed"}
    # The bonded unit returns before release: no import duty arises. Refuse a
    # tax payment up front so a double/unowed payment can never be recorded.
    if tax_declaration_id and tax_payment_id:
        if one(db, "SELECT 1 FROM ir_tax_payments WHERE declaration_id=?",
               (tax_declaration_id,)):
            raise _Rollback({"decision": "tax_already_paid"})
        raise _Rollback({"decision": "duty_not_owed_after_bonded_return"})
    order = one(db, "SELECT * FROM ir_orders WHERE order_id=?", (case["order_id"],))
    b, d, slot = case["bonded_serial"], case["domestic_serial"], order["slot"]
    t = at

    # 1. stop production use (hold set at open) and drain customer traffic
    db.execute("UPDATE ir_cases SET state='isolating' WHERE case_id=?", (case_id,))
    r = add_document(db, docs["failover"], "failover", order["order_id"], t, serial=b)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    _downtime(db, case_id, order["order_id"], "unplanned", t)
    _ledger(db, case_id, "production_traffic_drained", t, serial=b)
    t += 1

    # 2. physical removal; install + power-on facts are preserved
    r = remove_install(db, order["order_id"], slot, b, t, docs["uninstall"])
    if r["decision"] != "install_removed":
        raise _Rollback(r)
    _ledger(db, case_id, "misinstalled_bonded_removed", t, serial=b,
            power_fact_retained=True)
    t += 1

    # 3. seal and return the bonded unit to the bonded warehouse
    _seal_bonded(db, case, t, docs["seal"])
    t += 1
    r = add_document(db, docs["bonded_return"], "bonded_return", order["order_id"], t, serial=b)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    _ledger(db, case_id, "bonded_returned_to_warehouse", t, serial=b)
    t += 1

    # 4. domestic outbound + install into the same cabinet slot
    r = outbound_serial(db, order["order_id"], d, t, docs["domestic_outbound"])
    if r["decision"] != "outbound_recorded":
        raise _Rollback(r)
    t += 1
    permit = real_install_permit(db, order["order_id"], d, slot)
    if not permit["can_install"]:
        raise _Rollback({"decision": "domestic_permit_denied", "reason": permit["reason"]})
    r = record_install(db, docs.get("domestic_install", f"{case_id}-dom-install-{t}"),
                       order["order_id"], slot, d, t, permit)
    if r["decision"] != "install_recorded":
        raise _Rollback(r)
    _downtime(db, case_id, order["order_id"], "unplanned", t)
    t += 1
    r = record_power(db, f"{case_id}-dom-power-{t}", order["order_id"], slot, d, t)
    if r["decision"] != "power_recorded":
        raise _Rollback(r)
    t += 1

    # 5. customer accepts the replacement; signed config is unchanged
    r = record_acceptance(db, docs["acceptance"], order["order_id"], slot, d, t, case_id)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    t += 1

    # 6. ownership of the domestic unit transfers to the customer
    r = add_document(db, docs["ownership"], "ownership", order["order_id"], t, serial=d)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    t += 1

    # 7. compensation settles the downtime. Import duty never arose: the
    #    bonded unit returned to the warehouse before release, and any tax
    #    payment attempt was refused before the route started.
    db.execute(
        "UPDATE ir_cases SET compensation=?, state='closed', closed=1 WHERE case_id=?",
        (compensation, case_id),
    )
    _ledger(db, case_id, "compensation_paid", t, amount=compensation)
    return {"decision": "route_a_complete", "case": case_summary(db, case_id)}


# ----- Route B: temporary compliant capacity, keep sealed evidence --------- #

def run_route_b(db, case_id, at, docs, tax_declaration_id, tax_amount=None,
                tax_payment_id=None, temp_fee=0, customs_serial=None,
                release_doc=None, inspection_doc=None, compensation=0):
    """Move customer traffic to temporary compliant capacity, preserve the
    sealed on-site import, let it finish formal acceptance once customs
    confirms release and the serial. Re-entrant: with no customs serial it
    parks the case in awaiting_customs; a later call with the official serial
    resumes to formal acceptance."""
    init(db)
    try:
        with transaction(db):
            return _route_b_body(
                db, case_id, at, docs, tax_declaration_id, tax_amount,
                tax_payment_id, temp_fee, customs_serial, release_doc,
                inspection_doc, compensation)
    except _Rollback as rollback:
        return rollback.result


def _route_b_body(db, case_id, at, docs, tax_declaration_id, tax_amount,
                  tax_payment_id, temp_fee, customs_serial, release_doc,
                  inspection_doc, compensation):
    case = _case(db, case_id)
    if not case:
        return {"decision": "unknown_case"}
    if case["route"] != ROUTE_HOLD:
        return {"decision": "wrong_route"}
    if case["closed"]:
        return {"decision": "case_closed"}
    order = one(db, "SELECT * FROM ir_orders WHERE order_id=?", (case["order_id"],))
    b, slot = case["bonded_serial"], order["slot"]
    t = at

    if case["state"] == "opened":
        # 1. stop production use of the unreleased machine; temporary capacity
        db.execute("UPDATE ir_cases SET state='isolating' WHERE case_id=?", (case_id,))
        r = add_document(db, docs["failover"], "failover", order["order_id"], t, serial=b,
                         detail={"temporary_capacity": True})
        if r["decision"] != "document_recorded":
            raise _Rollback(r)
        _downtime(db, case_id, order["order_id"], "unplanned", t)
        t += 1

        # 2. seal the on-site import; install/power facts stay on record
        _seal_bonded(db, case, t, docs["seal"])
        db.execute(
            "UPDATE ir_cases SET state='awaiting_customs', temp_fees=? WHERE case_id=?",
            (temp_fee, case_id),
        )
        _ledger(db, case_id, "temporary_compliant_capacity_billed", t, fee=temp_fee)
        t += 1

    if customs_serial is None:
        # Official stream still silent (or timed out): stay open and compliant.
        return {"decision": "route_b_waiting_official", "case": case_summary(db, case_id)}

    if case["state"] != "awaiting_customs":
        raise _Rollback({"decision": "case_not_awaiting_official"})

    # 3. official stream answers: serial, inspection, duty, release
    r = attach_customs_serial(db, tax_declaration_id, customs_serial, t)
    if r["decision"] not in ("customs_serial_attached", "customs_serial_already_attached"):
        raise _Rollback(r)
    t += 1
    if inspection_doc and not one(
        db,
        "SELECT 1 FROM ir_documents WHERE declaration_id=? AND kind='inspection'",
        (tax_declaration_id,),
    ):
        r = add_document(db, inspection_doc, "inspection", order["order_id"], t,
                         declaration_id=tax_declaration_id, serial=b)
        if r["decision"] != "document_recorded":
            raise _Rollback(r)
        t += 1
    r = record_tax_payment(db, tax_payment_id, tax_declaration_id, tax_amount, t)
    if r["decision"] != "tax_paid":
        raise _Rollback(r)
    db.execute(
        "UPDATE ir_cases SET tax_declaration=?, tax_paid=? WHERE case_id=?",
        (tax_declaration_id, tax_amount, case_id),
    )
    t += 1
    r = customs_release(db, tax_declaration_id, t, release_doc)
    if r["decision"] != "released":
        raise _Rollback(r)
    # The released manifest must still carry the physically installed serial;
    # a same-box swap before release is caught here.
    if not is_released(db, order["order_id"], b):
        raise _Rollback({"decision": "released_serial_mismatch"})
    t += 1

    # 4. resume onto the import (its earlier power-on fact stays on record)
    r = add_document(db, docs["resume_failover"], "failover", order["order_id"], t,
                     serial=b, detail={"resume": True})
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    _downtime(db, case_id, order["order_id"], "scheduled", t)
    t += 1
    # warehouse outbound original for the bonded unit must exist before resume
    if not one(db, "SELECT 1 FROM ir_documents WHERE order_id=? AND kind='outbound' AND serial=?",
               (order["order_id"], b)):
        raise _Rollback({"decision": "warehouse_outbound_doc_missing"})
    db.execute("UPDATE ir_serials SET hold=0, hold_reason=NULL WHERE serial=?", (b,))
    permit = real_install_permit(db, order["order_id"], b, slot)
    if not permit["can_install"]:
        raise _Rollback({"decision": "bonded_permit_denied", "reason": permit["reason"]})
    r = record_acceptance(db, docs["acceptance"], order["order_id"], slot, b, t, case_id)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    t += 1
    r = add_document(db, docs["ownership"], "ownership", order["order_id"], t, serial=b)
    if r["decision"] != "document_recorded":
        raise _Rollback(r)
    t += 1
    db.execute(
        "UPDATE ir_cases SET compensation=?, state='closed', closed=1 WHERE case_id=?",
        (compensation, case_id),
    )
    _ledger(db, case_id, "formal_acceptance_on_import", t, serial=b)
    return {"decision": "route_b_complete", "case": case_summary(db, case_id)}


def switch_route(db, case_id, new_route, at, reason):
    """Switch an open case between routes. A closed case cannot be rewritten,
    and switching onto the replacement needs a ready domestic unit."""
    init(db)
    case = _case(db, case_id)
    if not case:
        return {"decision": "unknown_case"}
    if case["closed"]:
        return {"decision": "case_closed_cannot_switch"}
    if new_route not in (ROUTE_REPLACE, ROUTE_HOLD):
        return {"decision": "unknown_route"}
    if new_route == ROUTE_REPLACE and not one(
        db,
        "SELECT 1 FROM ir_serials WHERE serial=? AND origin=? AND accepted_inbound=1",
        (case["domestic_serial"], DOMESTIC),
    ):
        return {"decision": "domestic_replacement_not_ready"}
    db.execute("UPDATE ir_cases SET route=?, state='opened' WHERE case_id=?", (new_route, case_id))
    _ledger(db, case_id, "route_switched", at, new_route=new_route, reason=reason)
    return {"decision": "route_switched", "route": new_route}


def post_compensation_evidence(db, case_id, doc_id, kind, at, serial=None):
    """After compensation/closure, supplementary originals are accepted as
    records but can never retroactively clear the misinstallation."""
    init(db)
    case = _case(db, case_id)
    if not case:
        return {"decision": "unknown_case"}
    r = add_document(db, doc_id, kind, case["order_id"], at, serial=serial)
    if r["decision"] != "document_recorded":
        return r
    _ledger(db, case_id, "supplementary_evidence_after_close", at, kind=kind,
            retroactive_clearance=False)
    # The original unpermitted install remains unpermitted forever.
    still_bad = one(
        db,
        "SELECT 1 FROM ir_install_events WHERE order_id=? AND permitted=0",
        (case["order_id"],),
    )
    return {"decision": "supplementary_evidence_recorded",
            "retroactive_clearance": False,
            "violation_preserved": bool(still_bad)}


# --------------------------------------------------------------------------- #
# Reads: cross-checks and summaries
# --------------------------------------------------------------------------- #

def delivery_crosscheck(db, order_id):
    """Every identity must reconcile: order, declaration, container, serial,
    consignee, slot. Returns the chain and any mismatch."""
    init(db)
    order = one(db, "SELECT * FROM ir_orders WHERE order_id=?", (order_id,))
    if not order:
        return {"decision": "unknown_order"}
    declarations = rows(
        db,
        "SELECT declaration_id,container,status,customs_serial FROM ir_declarations WHERE order_id=?",
        (order_id,),
    )
    result = {
        "decision": "crosscheck",
        "order": {k: order[k] for k in ("order_id", "consignee", "cabinet", "slot")},
        "declarations": [],
        "mismatches": [],
    }
    for decl in declarations:
        manifest = one(db, "SELECT * FROM ir_manifests WHERE container=?", (decl["container"],))
        serials = rows(
            db,
            "SELECT serial FROM ir_manifest_serials WHERE container=? ORDER BY serial",
            (decl["container"],),
        )
        serials = [r["serial"] for r in serials]
        entry = {
            "declaration_id": decl["declaration_id"],
            "status": decl["status"],
            "customs_serial": decl["customs_serial"],
            "container": decl["container"],
            "serials": serials,
        }
        if not manifest or manifest["order_id"] != order_id:
            result["mismatches"].append("manifest_order_mismatch")
        result["declarations"].append(entry)
    occupancy = one(
        db,
        "SELECT serial,state FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
        (order_id, order["slot"]),
    )
    result["occupancy"] = dict(occupancy) if occupancy else None
    if occupancy and occupancy["serial"]:
        info = one(db, "SELECT origin,hold,hold_reason FROM ir_serials WHERE serial=?",
                   (occupancy["serial"],))
        result["occupancy"]["serial_info"] = dict(info) if info else None
        if not one(
            db,
            "SELECT 1 FROM ir_manifest_serials ms JOIN ir_manifests m ON m.container=ms.container "
            "WHERE m.order_id=? AND ms.serial=?",
            (order_id, occupancy["serial"]),
        ) and (not info or info["origin"] != DOMESTIC):
            result["mismatches"].append("occupant_not_on_order_manifest")
    result["consistent"] = not result["mismatches"]
    return result


def case_summary(db, case_id):
    init(db)
    case = _case(db, case_id)
    if not case:
        return None
    out = {k: case[k] for k in case.keys()}
    out["ledger"] = rows(db, "SELECT label,detail,at FROM ir_ledger WHERE case_id=? ORDER BY at",
                         (case_id,))
    out["downtime_events"] = rows(
        db, "SELECT kind,at FROM ir_downtime WHERE order_id=? ORDER BY at", (case["order_id"],)
    )
    return out


def dispatch_to_slot(db, order_id, slot, serial, at, event_id):
    """Control-plane dispatch. Refuses if the slot is occupied (including a
    crash-recognized install) or if no real permit exists."""
    init(db)
    occ = one(
        db,
        "SELECT 1 FROM ir_slot_occupancy WHERE order_id=? AND slot=? AND state='occupied'",
        (order_id, slot),
    )
    if occ:
        return {"decision": "slot_occupied_dispatch_blocked"}
    permit = real_install_permit(db, order_id, serial, slot)
    if not permit["can_install"]:
        return {"decision": "dispatch_denied", "reason": permit["reason"]}
    return record_install(db, event_id, order_id, slot, serial, at, permit)


def run(db, step):
    """Single dispatch entry so the module can join the store event log."""
    init(db)
    op = step["op"]
    handlers = {
        "register_order": register_order,
        "register_serial": register_serial,
        "register_manifest": register_manifest,
        "exchange_manifest_serial": exchange_manifest_serial,
        "register_declaration": register_declaration,
        "attach_customs_serial": attach_customs_serial,
        "add_document": add_document,
        "record_tax_payment": record_tax_payment,
        "record_freight_receipt": record_freight_receipt,
        "customs_release": customs_release,
        "outbound_serial": outbound_serial,
        "record_install": record_install,
        "record_power": record_power,
        "record_rack_scan": record_rack_scan,
        "record_field_power_proof": record_field_power_proof,
        "recognize_install_from_field": recognize_install_from_field,
        "lose_field_state": lose_field_state,
        "remove_install": remove_install,
        "record_acceptance": record_acceptance,
        "record_rejection": record_rejection,
        "open_case": open_case,
        "run_route_a": run_route_a,
        "run_route_b": run_route_b,
        "switch_route": switch_route,
        "post_compensation_evidence": post_compensation_evidence,
        "dispatch_to_slot": dispatch_to_slot,
    }
    if op not in handlers:
        raise ValueError(op)
    fields = {k: v for k, v in step.items() if k not in ("op", "request_id", "subsystem")}
    # field evidence handlers take an explicit second connection
    if op in ("record_rack_scan", "record_field_power_proof"):
        raise ValueError("field evidence handlers require an explicit field_db connection")
    if op in ("run_route_a", "run_route_b"):
        return handlers[op](db, **fields)
    return handlers[op](db, **fields)
