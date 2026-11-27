import unittest

from crdevolve.store import connect, one, rows
from crdevolve.freight_arrival import scan
from crdevolve.import_note import provisional_cleared
from crdevolve.install_order import provisional_install
from crdevolve import import_recovery as ir


class RecoveryBase(unittest.TestCase):
    """Builds the world in which a bonded server was misinstalled: the
    provisional chain said yes, official customs is still inspecting."""

    def setUp(self):
        self.db = connect(":memory:")
        ir.init(self.db)
        self.t = 100
        self.order = "order-1"
        self.slot = "cab-7/u12"
        self.bonded = "SN-BONDED-1"
        self.domestic = "SN-DOMESTIC-1"
        self.container = "BOX-1"
        self.decl = "DECL-1"

    def tearDown(self):
        self.db.close()

    def build_misinstalled_world(self):
        t = self.t
        ir.register_order(self.db, self.order, "客户甲", "cab-7", "u12",
                          {"role": "prod-db", "spec": "r760"}, t)
        ir.register_serial(self.db, self.bonded, ir.BONDED)
        ir.register_serial(self.db, self.domestic, ir.DOMESTIC,
                           accepted_inbound=True)
        ir.register_manifest(self.db, self.container, self.order, [self.bonded])
        # carrier arrival scan + carrier POD: transport evidence only
        scan(self.db, "arrival-scan-1", self.order, self.container, t + 1)
        ir.add_document(self.db, "doc-arrival", "arrival", self.order, t + 1,
                        container=self.container, serial=self.bonded)
        ir.record_freight_receipt(self.db, "pod-1", self.order, "承运商X", t + 2)
        # customs declaration filed, still under inspection, no official serial
        self.assertEqual(
            ir.register_declaration(self.db, self.decl, self.order,
                                    self.container, t + 3)["decision"],
            "declaration_filed")
        # the bonded unit left the bonded warehouse on the (bad) provisional OK
        self.assertEqual(
            ir.outbound_serial(self.db, self.order, self.bonded, t + 4,
                               "doc-outbound-bonded")["decision"],
            "outbound_recorded")
        # crew installs and powers it in the customer cabinet without release
        r = ir.record_install(self.db, "install-1", self.order, "u12",
                              self.bonded, t + 5)
        self.assertEqual(r["decision"], "unpermitted_install_recorded")
        self.assertEqual(
            ir.record_power(self.db, "power-1", self.order, "u12",
                            self.bonded, t + 6)["decision"],
            "power_recorded")
        return t + 7

    def field_db_with_evidence(self, at):
        """Independent field store: rack scan + power proof survive the
        control-plane crash even though local records are lost."""
        field = connect(":memory:")
        ir.init(field)
        self.assertEqual(
            ir.record_rack_scan(field, "rack-1", self.order, "u12",
                                self.bonded, at)["decision"],
            "rack_scan_recorded")
        self.assertEqual(
            ir.record_field_power_proof(field, "field-power-1", self.order,
                                        "u12", self.bonded, at + 1)["decision"],
            "field_power_proof_recorded")
        return field

    def route_a_docs(self, pfx="a"):
        return {
            "failover": f"{pfx}-failover",
            "uninstall": f"{pfx}-uninstall",
            "seal": f"{pfx}-seal",
            "bonded_return": f"{pfx}-bonded-return",
            "domestic_outbound": f"{pfx}-dom-outbound",
            "domestic_install": f"{pfx}-dom-install",
            "acceptance": f"{pfx}-acceptance",
            "ownership": f"{pfx}-ownership",
        }

    def route_b_docs(self, pfx="b"):
        return {
            "failover": f"{pfx}-failover",
            "seal": f"{pfx}-seal",
            "resume_failover": f"{pfx}-resume",
            "acceptance": f"{pfx}-acceptance",
            "ownership": f"{pfx}-ownership",
        }


class ProvisionalChainTest(RecoveryBase):
    def test_scan_flips_provisional_but_real_permit_stays_false_under_inspection(self):
        # before any arrival scan the provisional chain refuses
        self.assertFalse(provisional_cleared(self.db, self.order))
        self.assertEqual(provisional_install(self.db, self.order),
                         {"can_install": False})

        ir.register_order(self.db, self.order, "客户甲", "cab-7", "u12",
                          {"role": "prod-db"}, 1)
        ir.register_serial(self.db, self.bonded, ir.BONDED)
        ir.register_manifest(self.db, self.container, self.order, [self.bonded])
        ir.register_declaration(self.db, self.decl, self.order, self.container, 2)

        # the enhanced test from the bug report: one container scan flips the
        # provisional boolean to true
        scan(self.db, "scan-1", self.order, self.container, 3)
        self.assertTrue(provisional_cleared(self.db, self.order))
        self.assertEqual(provisional_install(self.db, self.order),
                         {"can_install": True})

        # ... yet customs is still inspecting: the real permit is false and
        # stays false no matter how many carrier documents exist
        ir.add_document(self.db, "arr", "arrival", self.order, 4,
                        container=self.container, serial=self.bonded)
        ir.record_freight_receipt(self.db, "pod", self.order, "承运商X", 5)
        permit = ir.real_install_permit(self.db, self.order, self.bonded, "u12")
        self.assertFalse(permit["can_install"])
        self.assertEqual(permit["reason"], "customs_not_released")

        # carrier POD cannot release cargo; release needs the customs original
        ir.outbound_serial(self.db, self.order, self.bonded, 6, "out-1")
        bad = ir.customs_release(self.db, self.decl, 7, "pod")
        self.assertEqual(bad["decision"], "release_doc_must_be_customs_original")
        # even a customs release doc is blocked without official serial + duty
        ir.add_document(self.db, "rel", "release", self.order, 8,
                        declaration_id=self.decl, serial=self.bonded)
        self.assertEqual(ir.customs_release(self.db, self.decl, 9, "rel")["decision"],
                         "official_serial_missing")
        self.assertFalse(ir.is_released(self.db, self.order, self.bonded))
        # provisional boolean remains true while the real gate remains closed
        self.assertEqual(provisional_install(self.db, self.order),
                         {"can_install": True})
        self.assertFalse(
            ir.real_install_permit(self.db, self.order, self.bonded, "u12")["can_install"])


class FieldCrashRecoveryTest(RecoveryBase):
    def test_install_then_lost_receipt_is_reclaimed_and_blocks_redispatch(self):
        t = self.build_misinstalled_world()
        field = self.field_db_with_evidence(t)

        # control process loses its on-site records
        self.assertEqual(
            ir.lose_field_state(self.db, self.order, "u12")["decision"],
            "field_state_lost")
        self.assertIsNone(one(
            self.db,
            "SELECT 1 FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
            (self.order, "u12")))

        # evidence alone is not enough: a rack scan without a power proof fails
        scan_only = connect(":memory:")
        ir.init(scan_only)
        ir.record_rack_scan(scan_only, "rack-only", self.order, "u12",
                            self.bonded, t)
        self.assertEqual(
            ir.recognize_install_from_field(scan_only, scan_only, self.order,
                                            "u12", self.bonded, t + 2)["decision"],
            "power_proof_missing")
        # a power proof without a rack scan fails as well
        power_only = connect(":memory:")
        ir.init(power_only)
        ir.record_field_power_proof(power_only, "power-only", self.order, "u12",
                                    self.bonded, t + 1)
        self.assertEqual(
            ir.recognize_install_from_field(self.db, power_only, self.order,
                                            "u12", self.bonded, t + 2)["decision"],
            "rack_scan_evidence_missing")
        scan_only.close()
        power_only.close()

        # full independent evidence re-claims the physical install
        r = ir.recognize_install_from_field(self.db, field, self.order, "u12",
                                            self.bonded, t + 2)
        self.assertEqual(r["decision"], "install_recognized")
        self.assertFalse(r["permitted"])
        occ = one(self.db,
                  "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
                  (self.order, "u12"))
        self.assertEqual(occ["serial"], self.bonded)
        self.assertEqual(occ["state"], "occupied")

        # the platform must not dispatch another device to the same slot
        self.assertEqual(
            ir.dispatch_to_slot(self.db, self.order, "u12", self.domestic,
                                t + 3, "dispatch-1")["decision"],
            "slot_occupied_dispatch_blocked")
        # and the re-claimed install is still an unpermitted violation
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_install_events WHERE order_id=? AND permitted=0",
            (self.order,)))
        field.close()


class RouteATest(RecoveryBase):
    def test_route_a_quarantine_replacement_and_bonded_return(self):
        t = self.build_misinstalled_world()
        field = self.field_db_with_evidence(t)
        ir.recognize_install_from_field(self.db, field, self.order, "u12",
                                        self.bonded, t + 2)
        self.assertEqual(
            ir.open_case(self.db, "case-a", self.order, self.bonded,
                         self.domestic, ir.ROUTE_REPLACE, t + 3)["decision"],
            "case_opened")
        # opening the case immediately quarantines the unreleased import
        info = one(self.db, "SELECT * FROM ir_serials WHERE serial=?",
                   (self.bonded,))
        self.assertEqual(info["hold"], 1)

        r = ir.run_route_a(self.db, "case-a", t + 4, self.route_a_docs(),
                           compensation=5000)
        self.assertEqual(r["decision"], "route_a_complete")
        case = r["case"]
        self.assertEqual(case["state"], "closed")
        self.assertEqual(case["closed"], 1)

        # customer ends on the domestic unit, formally accepted, ownership moved
        occ = one(self.db,
                  "SELECT * FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
                  (self.order, "u12"))
        self.assertEqual(occ["serial"], self.domestic)
        self.assertEqual(occ["state"], "occupied")
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_documents WHERE kind='acceptance' AND serial=?",
            (self.domestic,)))
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_documents WHERE kind='ownership' AND serial=?",
            (self.domestic,)))

        # the bonded machine is back in the bonded warehouse, never released,
        # so no import duty was ever paid
        self.assertEqual(case["tax_paid"], 0)
        self.assertEqual(
            one(self.db, "SELECT status FROM ir_declarations WHERE declaration_id=?",
                (self.decl,))["status"],
            "inspection")
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_documents WHERE kind='bonded_return' AND serial=?",
            (self.bonded,)))

        # the historical misinstall and its power-on fact survive removal
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_install_events WHERE serial=? AND permitted=0",
            (self.bonded,)))
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_power_events WHERE serial=?", (self.bonded,)))
        # two unplanned downtime impacts (drain + replacement cutover)
        self.assertEqual(case["downtime"], 2)
        self.assertEqual(case["compensation"], 5000)
        # no temporary capacity was sold on this route
        self.assertEqual(case["temp_fees"], 0)
        field.close()

    def test_route_a_refuses_import_duty_after_bonded_return(self):
        t = self.build_misinstalled_world()
        ir.open_case(self.db, "case-a", self.order, self.bonded,
                     self.domestic, ir.ROUTE_REPLACE, t + 1)
        r = ir.run_route_a(self.db, "case-a", t + 2, self.route_a_docs(),
                           tax_declaration_id=self.decl, tax_amount=9000,
                           tax_payment_id="pay-late", compensation=5000)
        # the bonded unit returns before release: no import duty is owed, so
        # routing a tax payment through the replacement is refused outright
        self.assertEqual(r["decision"], "duty_not_owed_after_bonded_return")
        # transaction rolled back: no case closure, no half-written steps
        case = ir.case_summary(self.db, "case-a")
        self.assertNotEqual(case["state"], "closed")
        self.assertEqual(case["closed"], 0)
        self.assertIsNone(one(
            self.db,
            "SELECT 1 FROM ir_tax_payments WHERE payment_id='pay-late'"))


class RouteBTest(RecoveryBase):
    def test_route_b_waits_then_completes_on_official_stream(self):
        t = self.build_misinstalled_world()
        field = self.field_db_with_evidence(t)
        ir.recognize_install_from_field(self.db, field, self.order, "u12",
                                        self.bonded, t + 2)
        ir.open_case(self.db, "case-b", self.order, self.bonded,
                     self.domestic, ir.ROUTE_HOLD, t + 3)
        docs = self.route_b_docs()

        # first call: official query still not back -> park, keep evidence
        r = ir.run_route_b(self.db, "case-b", t + 4, docs,
                           tax_declaration_id=self.decl, temp_fee=1200)
        self.assertEqual(r["decision"], "route_b_waiting_official")
        case = r["case"]
        self.assertEqual(case["state"], "awaiting_customs")
        self.assertEqual(case["temp_fees"], 1200)
        # the sealed import still occupies the slot with its power fact intact
        self.assertEqual(
            one(self.db, "SELECT serial FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
                (self.order, "u12"))["serial"],
            self.bonded)
        self.assertTrue(one(
            self.db, "SELECT 1 FROM ir_documents WHERE kind='seal' AND serial=?",
            (self.bonded,)))

        # official stream answers late: serial, inspection, duty then release
        ir.add_document(self.db, "rel-customs", "release", self.order, t + 20,
                        declaration_id=self.decl, serial=self.bonded)
        r = ir.run_route_b(
            self.db, "case-b", t + 21, docs,
            tax_declaration_id=self.decl, tax_amount=9000,
            tax_payment_id="pay-1", customs_serial="CUSTOMS-S-99",
            release_doc="rel-customs", inspection_doc="inspect-1",
            compensation=2000)
        self.assertEqual(r["decision"], "route_b_complete")
        case = ir.case_summary(self.db, "case-b")
        self.assertEqual(case["state"], "closed")
        self.assertEqual(case["tax_paid"], 9000)
        self.assertEqual(case["compensation"], 2000)

        # customer formally accepts the original import; ownership of the
        # imported serial transfers only now
        self.assertEqual(
            one(self.db,
                "SELECT serial FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
                (self.order, "u12"))["serial"],
            self.bonded)
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_documents WHERE kind='acceptance' AND serial=? AND issuer='customer'",
            (self.bonded,)))
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_documents WHERE kind='ownership' AND serial=?",
            (self.bonded,)))
        # downtime: one unplanned failover + one scheduled resume
        kinds = [d["kind"] for d in case["downtime_events"]]
        self.assertEqual(kinds, ["unplanned", "scheduled"])
        self.assertEqual(case["downtime"], 1)
        # the original power-on fact was never deleted
        self.assertTrue(one(
            self.db, "SELECT 1 FROM ir_power_events WHERE power_id='power-1'"))
        field.close()

    def test_route_b_blocks_release_when_manifest_serial_was_swapped(self):
        t = self.build_misinstalled_world()
        swapped = "SN-BONDED-2"
        ir.register_serial(self.db, swapped, ir.BONDED)
        ir.open_case(self.db, "case-b", self.order, self.bonded,
                     self.domestic, ir.ROUTE_HOLD, t + 1)
        docs = self.route_b_docs()
        ir.run_route_b(self.db, "case-b", t + 2, docs,
                       tax_declaration_id=self.decl, temp_fee=1200)
        # the on-site unit is pulled out for the swap investigation; the
        # historical install/power facts remain on record
        ir.remove_install(self.db, self.order, "u12", self.bonded, t + 9,
                          "b-uninstall")
        # same-box swap at the warehouse: released cargo no longer matches the
        # serial that was physically installed
        self.assertEqual(
            ir.exchange_manifest_serial(self.db, self.container,
                                        self.bonded, swapped, t + 10)["decision"],
            "manifest_amended")
        ir.add_document(self.db, "rel-2", "release", self.order, t + 20,
                        declaration_id=self.decl, serial=swapped)
        r = ir.run_route_b(
            self.db, "case-b", t + 21, docs,
            tax_declaration_id=self.decl, tax_amount=9000,
            tax_payment_id="pay-1", customs_serial="CUSTOMS-S-100",
            release_doc="rel-2", inspection_doc="inspect-1")
        self.assertEqual(r["decision"], "released_serial_mismatch")
        self.assertEqual(
            ir.case_summary(self.db, "case-b")["state"], "awaiting_customs")
        # the original misinstallation is still preserved despite the swap
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_install_events WHERE serial=? AND permitted=0",
            (self.bonded,)))


    def test_route_b_waiting_is_idempotent_across_repeated_official_queries(self):
        t = self.build_misinstalled_world()
        ir.open_case(self.db, "case-b2", self.order, self.bonded,
                     self.domestic, ir.ROUTE_HOLD, t + 1)
        docs = self.route_b_docs("b2")
        for call_at in (t + 2, t + 3, t + 4):
            r = ir.run_route_b(self.db, "case-b2", call_at, docs,
                               tax_declaration_id=self.decl, temp_fee=1200)
            self.assertEqual(r["decision"], "route_b_waiting_official")
        # repeated timeouts must not duplicate failover/seal docs or downtime
        self.assertEqual(
            one(self.db,
                "SELECT COUNT(*) n FROM ir_documents WHERE kind='failover'")["n"],
            1)
        self.assertEqual(
            one(self.db,
                "SELECT COUNT(*) n FROM ir_documents WHERE kind='seal'")["n"],
            1)
        self.assertEqual(ir.case_summary(self.db, "case-b2")["downtime"], 1)

    def test_open_case_requires_order_and_rejects_a_second_open_case(self):
        t = self.build_misinstalled_world()
        self.assertEqual(
            ir.open_case(self.db, "case-z", "missing-order", self.bonded,
                         self.domestic, ir.ROUTE_HOLD, t + 1)["decision"],
            "unknown_order")
        self.assertEqual(
            ir.open_case(self.db, "case-z", self.order, self.bonded,
                         self.domestic, ir.ROUTE_HOLD, t + 2)["decision"],
            "case_opened")
        self.assertEqual(
            ir.open_case(self.db, "case-z2", self.order, self.bonded,
                         self.domestic, ir.ROUTE_HOLD, t + 3)["decision"],
            "open_case_exists_for_order")


class ManifestAndDeclarationTest(RecoveryBase):
    def test_same_box_swap_refused_while_serial_in_production(self):
        t = self.build_misinstalled_world()
        ir.register_serial(self.db, "SN-NEW", ir.BONDED)
        # the old serial is physically installed: swap is refused
        self.assertEqual(
            ir.exchange_manifest_serial(self.db, self.container,
                                        self.bonded, "SN-NEW", t + 1)["decision"],
            "serial_in_production_cannot_swap")
        # after the install is removed the amendment succeeds and is auditable
        ir.open_case(self.db, "case-x", self.order, self.bonded,
                     self.domestic, ir.ROUTE_HOLD, t + 2)
        ir.remove_install(self.db, self.order, "u12", self.bonded, t + 4,
                          "uninstall-x")
        self.assertEqual(
            one(self.db, "SELECT state FROM ir_slot_occupancy WHERE order_id=? AND slot=?",
                (self.order, "u12"))["state"],
            "removed")
        self.assertEqual(
            ir.exchange_manifest_serial(self.db, self.container,
                                        self.bonded, "SN-NEW", t + 5)["decision"],
            "manifest_amended")
        self.assertEqual(
            one(self.db, "SELECT amended_from FROM ir_manifests WHERE container=?",
                (self.container,))["amended_from"],
            self.bonded)

    def test_timed_out_redeclaration_is_idempotent_and_cargo_filed_once(self):
        t = self.build_misinstalled_world()
        # network timeout: the same declaration id is re-sent
        retry = ir.register_declaration(self.db, self.decl, self.order,
                                        self.container, t + 10)
        self.assertEqual(retry["decision"], "declaration_already_filed")
        # a genuinely new id for the same cargo is a duplicate declaration
        self.assertEqual(
            ir.register_declaration(self.db, "DECL-DUP", self.order,
                                    self.container, t + 11)["decision"],
            "duplicate_cargo_declaration")
        self.assertEqual(
            one(self.db, "SELECT COUNT(*) n FROM ir_declarations WHERE order_id=?",
                (self.order,))["n"],
            1)

    def test_tax_is_paid_at_most_once_even_with_two_payment_requests(self):
        t = self.build_misinstalled_world()
        self.assertEqual(
            ir.record_tax_payment(self.db, "pay-1", self.decl, 9000, t + 1)["decision"],
            "tax_paid")
        second = ir.record_tax_payment(self.db, "pay-2", self.decl, 9000, t + 2)
        self.assertEqual(second["decision"], "tax_already_paid")
        retry = ir.record_tax_payment(self.db, "pay-1", self.decl, 9000, t + 3)
        self.assertEqual(retry["decision"], "payment_already_recorded")
        self.assertEqual(
            one(self.db, "SELECT COUNT(*) n FROM ir_tax_payments WHERE declaration_id=?",
                (self.decl,))["n"],
            1)

    def test_carrier_receipt_never_decides_customs_release(self):
        t = self.build_misinstalled_world()
        # full official chain except the release original: freight POD exists
        ir.attach_customs_serial(self.db, self.decl, "CS-1", t + 1)
        ir.add_document(self.db, "insp", "inspection", self.order, t + 2,
                        declaration_id=self.decl, serial=self.bonded)
        ir.record_tax_payment(self.db, "pay", self.decl, 9000, t + 3)
        self.assertEqual(
            ir.customs_release(self.db, self.decl, t + 4, "pod-1")["decision"],
            "release_doc_must_be_customs_original")
        ir.add_document(self.db, "rel", "release", self.order, t + 5,
                        declaration_id=self.decl, serial=self.bonded)
        self.assertEqual(
            ir.customs_release(self.db, self.decl, t + 6, "rel")["decision"],
            "released")


class RejectionAndReclaimTest(RecoveryBase):
    def test_domestic_rejection_is_immutable_and_blocks_that_serial_acceptance(self):
        t = self.build_misinstalled_world()
        # bring the domestic replacement into the slot via route A mechanics
        ir.open_case(self.db, "case-r", self.order, self.bonded,
                     self.domestic, ir.ROUTE_REPLACE, t + 1)
        docs = self.route_a_docs("r")
        r = ir.run_route_a(self.db, "case-r", t + 2, docs, compensation=5000)
        self.assertEqual(r["decision"], "route_a_complete")
        # customer later rejects the domestic unit
        self.assertEqual(
            ir.record_rejection(self.db, "reject-1", self.order, "u12",
                                self.domestic, t + 50)["decision"],
            "document_recorded")
        # an acceptance cannot overwrite the rejection original
        self.assertEqual(
            ir.record_acceptance(self.db, "late-accept", self.order, "u12",
                                 self.domestic, t + 51)["decision"],
            "serial_rejected_by_customer")
        # the case cannot be re-closed/rewritten, but switching to route B on
        # an open case is impossible once closed; the rejection stays on record
        self.assertEqual(
            ir.switch_route(self.db, "case-r", ir.ROUTE_HOLD, t + 52,
                            "customer rejected domestic")["decision"],
            "case_closed_cannot_switch")

    def test_returned_bonded_unit_cannot_be_claimed_or_dispatched_again(self):
        t = self.build_misinstalled_world()
        field = self.field_db_with_evidence(t)
        ir.recognize_install_from_field(self.db, field, self.order, "u12",
                                        self.bonded, t + 2)
        ir.open_case(self.db, "case-a2", self.order, self.bonded,
                     self.domestic, ir.ROUTE_REPLACE, t + 3)
        ir.run_route_a(self.db, "case-a2", t + 4, self.route_a_docs("a2"),
                       compensation=5000)
        # the bonded serial remains on hold after return: second warehouse
        # release is refused
        self.assertEqual(
            ir.outbound_serial(self.db, self.order, self.bonded, t + 30,
                               "second-outbound")["decision"],
            "serial_on_hold")
        # and nobody can re-dispatch it to the same customer slot
        self.assertEqual(
            ir.dispatch_to_slot(self.db, self.order, "u12", self.bonded,
                                t + 31, "redispatch")["decision"],
            "slot_occupied_dispatch_blocked")
        field.close()

    def test_acceptance_cannot_credit_domestic_acceptance_to_bonded_serial(self):
        t = self.build_misinstalled_world()
        ir.open_case(self.db, "case-a3", self.order, self.bonded,
                     self.domestic, ir.ROUTE_REPLACE, t + 1)
        ir.run_route_a(self.db, "case-a3", t + 2, self.route_a_docs("a3"),
                       compensation=5000)
        # attempt to book the domestic acceptance against the bonded serial
        self.assertEqual(
            ir.record_acceptance(self.db, "fake-accept", self.order, "u12",
                                 self.bonded, t + 40)["decision"],
            "acceptance_serial_mismatch")


class PostCompensationTest(RecoveryBase):
    def test_supplementary_evidence_after_payout_cannot_retroactively_clear(self):
        t = self.build_misinstalled_world()
        ir.open_case(self.db, "case-p", self.order, self.bonded,
                     self.domestic, ir.ROUTE_REPLACE, t + 1)
        ir.run_route_a(self.db, "case-p", t + 2, self.route_a_docs("p"),
                       compensation=5000)
        # customs later publishes documents for the returned import
        r = ir.post_compensation_evidence(self.db, "case-p", "late-release",
                                          "release", t + 60,
                                          serial=self.bonded)
        self.assertEqual(r["decision"], "supplementary_evidence_recorded")
        self.assertFalse(r["retroactive_clearance"])
        self.assertTrue(r["violation_preserved"])
        # the original unpermitted install is still exactly that
        self.assertTrue(one(
            self.db,
            "SELECT 1 FROM ir_install_events WHERE serial=? AND permitted=0",
            (self.bonded,)))
        # and the closed case rejects new acceptance/route changes
        self.assertEqual(
            ir.record_acceptance(self.db, "accept-after", self.order, "u12",
                                 self.domestic, t + 61, case_id="case-p")["decision"],
            "case_closed_cannot_accept")
        self.assertEqual(
            ir.switch_route(self.db, "case-p", ir.ROUTE_HOLD, t + 62,
                            "late docs")["decision"],
            "case_closed_cannot_switch")


class CrosscheckTest(RecoveryBase):
    def test_order_declaration_container_serial_consignee_slot_reconcile(self):
        t = self.build_misinstalled_world()
        view = ir.delivery_crosscheck(self.db, self.order)
        self.assertEqual(view["decision"], "crosscheck")
        self.assertTrue(view["consistent"], view["mismatches"])
        self.assertEqual(view["order"]["consignee"], "客户甲")
        self.assertEqual(view["order"]["slot"], "u12")
        self.assertEqual(view["declarations"][0]["container"], self.container)
        self.assertIn(self.bonded, view["declarations"][0]["serials"])
        self.assertEqual(view["occupancy"]["serial"], self.bonded)
        self.assertEqual(view["occupancy"]["serial_info"]["origin"], "bonded")

        # an unknown order is reported, not silently merged
        self.assertEqual(
            ir.delivery_crosscheck(self.db, "nope")["decision"],
            "unknown_order")

    def test_each_stage_has_its_own_original_and_issuer(self):
        t = self.build_misinstalled_world()
        kinds = {r["kind"] for r in rows(
            self.db, "SELECT DISTINCT kind FROM ir_documents")}
        # arrival, outbound already exist; every later stage uses its own kind
        for kind in ("arrival", "outbound"):
            self.assertIn(kind, kinds)
        # issuer separation is enforced on the document itself
        self.assertEqual(
            one(self.db,
                "SELECT issuer FROM ir_documents WHERE kind='arrival' LIMIT 1")["issuer"],
            "carrier")
        # documents cannot be double-filed under the same id
        self.assertEqual(
            ir.add_document(self.db, "doc-arrival", "arrival", self.order,
                            t + 9)["decision"],
            "document_conflict")


if __name__ == "__main__":
    unittest.main()
