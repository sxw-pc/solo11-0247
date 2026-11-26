import json
import tempfile
import unittest
from pathlib import Path

from crdevolve.store import connect, execute, replay, rows, one
from crdevolve.license_settlement import ledger_balance, trial_balance, close_period


class SettlementBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'state.sqlite'
        self.db = connect(str(self.path))
        self.n = 0

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def act(self, **step):
        self.n += 1
        step.setdefault('request_id', f'req-{self.n}')
        return execute(self.db, 'settlement', step)

    def world(self, q_owner='reseller_Q'):
        """Authors P and Q, schema 1, customer with contracts and licences."""
        self.act(op='holder', id='author_P', name='Original author')
        self.act(op='holder', id='reseller_Q', name='Reseller')
        self.act(op='schema', version='1', author='author_P')
        self.act(op='component', id='P', schema_version=1, kind='validate', rights_holder='author_P')
        self.act(op='component', id='Q', schema_version=1, kind='convert', rights_holder=q_owner)
        self.act(op='customer', id='cust', name='Customer', territory='CN')
        self.act(op='contract', id='ct', customer='cust', allowance=0,
                 effective_from='2026-01-01T00:00:00', effective_to='2027-01-01T00:00:00', signatory='cust')
        self.act(op='license', id='licP', component='P', licensee='cust', territory='CN',
                 effective_from='2026-01-01T00:00:00', effective_to='2027-01-01T00:00:00', signatory='cust')
        self.act(op='license', id='licQ', component='Q', licensee='cust', territory='CN',
                 effective_from='2026-01-01T00:00:00', effective_to='2027-01-01T00:00:00', signatory='cust')
        digest = one(self.db, 'SELECT digest FROM ls_components WHERE id=?', ('Q',))['digest']
        return digest


class RoyaltyByCallsTest(SettlementBase):
    def test_counts_calls_not_live_objects(self):
        self.world()
        for i in range(5):
            self.act(op='record', id=f'p{i}', component='P', customer='cust', object=f'o{i}',
                     uid=f'u{i}', rv=2, kind='validate', occurred_at=f'2026-11-0{i+1}T10:00:00')
        close = self.act(op='close', period='2026-11')
        self.assertEqual(close['decision'], 'closed')
        self.assertEqual(close['billable'], 5)
        invoice = self.act(op='draft', id='inv', customer='cust', period='2026-11',
                           issued_at='2026-11-30T23:00:00', unit_fees={'P': 3})
        self.assertEqual(invoice['total'], 15)
        self.assertEqual(invoice['lines'], 5)

    def test_retried_checkpoint_counts_once(self):
        self.world()
        retries = [self.act(op='checkpoint', id=f'chk{i}', component='Q', customer='cust',
                            object='a', uid='u-a', rv=1, occurred_at='2026-11-10T10:00:00')
                   for i in range(12)]
        self.assertEqual(retries[0]['decision'], 'recorded')
        self.assertTrue(all(r['decision'] == 'duplicate' and r['counted'] == 0 for r in retries[1:]))
        close = self.act(op='close', period='2026-11')
        self.assertEqual(close['billable'], 1)

    def test_direct_call_and_checkpoint_share_a_key(self):
        self.world()
        self.act(op='record', id='direct', component='Q', customer='cust', object='a',
                 uid='u-a', rv=1, kind='convert', occurred_at='2026-11-10T10:00:00')
        retry = self.act(op='checkpoint', id='chk', component='Q', customer='cust',
                         object='a', uid='u-a', rv=1, occurred_at='2026-11-10T10:00:00')
        self.assertEqual(retry['decision'], 'duplicate')
        self.assertEqual(self.act(op='close', period='2026-11')['billable'], 1)

    def test_two_components_on_one_object_are_attributed_separately(self):
        self.world()
        self.act(op='record', id='pv', component='P', customer='cust', object='same',
                 uid='u', rv=2, kind='validate', occurred_at='2026-11-04T09:00:00')
        self.act(op='record', id='qc', component='Q', customer='cust', object='same',
                 uid='u', rv=2, kind='convert', occurred_at='2026-11-04T09:00:00')
        self.act(op='close', period='2026-11')
        invoice = self.act(op='draft', id='inv', customer='cust', period='2026-11',
                           issued_at='2026-11-30T23:00:00', unit_fees={'P': 5, 'Q': 2})
        self.assertEqual(invoice['lines'], 2)
        self.assertEqual(invoice['total'], 7)
        recipients = {line['component']: line['recipient']
                      for line in rows(self.db, 'SELECT * FROM ls_invoice_lines WHERE invoice=?', ('inv',))}
        self.assertEqual(recipients, {'P': 'author_P', 'Q': 'reseller_Q'})

    def test_contract_allowance_waives_earliest_calls(self):
        self.world()
        self.act(op='contract', id='ct2', customer='cust', allowance=2,
                 effective_from='2026-02-01T00:00:00', effective_to='2027-01-01T00:00:00', signatory='cust')
        for i in range(5):
            self.act(op='record', id=f'p{i}', component='P', customer='cust', object=f'o{i}',
                     uid=f'u{i}', rv=2, kind='validate', occurred_at=f'2026-11-0{i+1}T10:00:00')
        self.act(op='close', period='2026-11')
        invoice = self.act(op='draft', id='inv', customer='cust', period='2026-11',
                           issued_at='2026-11-30T23:00:00', unit_fees={'P': 4})
        self.assertEqual(invoice['total'], 12)
        self.assertEqual(invoice['allowance_waived'], 8)


class TransferValidityTest(SettlementBase):
    def _transfer(self, **overrides):
        digest = self.world()
        body = dict(op='transfer', id='t1', component='Q', from_holder='reseller_Q',
                    to_holder='author_P', signatory='ceo', component_digest=digest,
                    territory='CN', customer='cust', effective_from='2026-11-01T00:00:00',
                    effective_to='2026-12-01T00:00:00', signed_at='2026-11-15T18:00:00',
                    signature_verified=True)
        body.update(overrides)
        return self.act(**body)

    def test_accepts_valid_transfer(self):
        self.assertEqual(self._transfer()['decision'], 'accepted')

    def test_rejects_unverified_signature(self):
        self.assertEqual(self._transfer(signature_verified=False)['decision'], 'signature_unverified')

    def test_rejects_wrong_digest(self):
        self.assertEqual(self._transfer(component_digest='not-the-digest')['decision'], 'digest_mismatch')

    def test_rejects_missing_territory(self):
        self.assertEqual(self._transfer(territory='')['decision'], 'missing_territory')

    def test_transfer_scoped_to_another_customer_does_not_reach_this_one(self):
        self.act(op='customer', id='other', name='Other', territory='CN')
        self.assertEqual(self._transfer(id='t2', customer='other')['decision'], 'accepted')
        # a Q call by 'cust' is not covered by a transfer scoped to 'other'
        self.act(op='record', id='q', component='Q', customer='cust', object='o', uid='u', rv=1,
                 kind='convert', occurred_at='2026-11-20T10:00:00')
        self.act(op='close', period='2026-11')
        line_recipient = one(self.db, "SELECT recipient FROM ls_usage WHERE id='q'")['recipient']
        self.assertEqual(line_recipient, 'reseller_Q')

    def test_rejects_signature_after_window_ended(self):
        self.assertEqual(self._transfer(effective_from='2026-12-02T00:00:00',
                                        effective_to='2026-12-10T00:00:00',
                                        signed_at='2026-12-20T18:00:00')['decision'],
                         'signed_after_effective_window')

    def test_accepts_forward_dated_window_signed_before_it_opens(self):
        # signed 2026-11-10, window opens 2026-11-20: a valid future-dated grant
        result = self._transfer(effective_from='2026-11-20T00:00:00',
                                effective_to='2026-12-01T00:00:00', signed_at='2026-11-10T18:00:00')
        self.assertEqual(result['decision'], 'accepted')

    def test_rejects_non_holder_grantor(self):
        self.assertEqual(self._transfer(from_holder='author_P')['decision'], 'not_current_holder')


class DisputeSettlementTest(SettlementBase):
    """P validates, Q converts, a back-dated transfer contests seven 17:00 calls."""

    def setUp(self):
        super().setUp()
        self.digest = self.world(q_owner='author_P')
        # Author P, the formal holder, transfers Q to reseller Q for CN/cust from
        # 16:00, but the e-sign platform only proves a signature at 18:00.
        self.act(op='transfer', id='T', component='Q', from_holder='author_P',
                 to_holder='reseller_Q', signatory='ceo', component_digest=self.digest,
                 territory='CN', customer='cust', effective_from='2026-11-15T16:00:00',
                 effective_to='2026-12-01T00:00:00', signed_at='2026-11-15T18:00:00',
                 signature_verified=True)
        for i in range(48):
            self.act(op='record', id=f'p{i}', component='P', customer='cust', object=f'p{i}',
                     uid=f'up{i}', rv=2, kind='validate', occurred_at='2026-11-05T10:00:00')
        # 31 Q conversions after the 18:00 signature: these belong to the new holder P
        for i in range(31):
            self.act(op='record', id=f'q{i}', component='Q', customer='cust', object=f'q{i}',
                     uid=f'uq{i}', rv=1, kind='convert', occurred_at='2026-11-16T10:00:00')
        # seven calls at 17:00, one hour before signature, inside the written window
        for i in range(7):
            self.act(op='record', id=f'd{i}', component='Q', customer='cust', object=f'd{i}',
                     uid=f'ud{i}', rv=1, kind='convert', occurred_at='2026-11-15T17:00:00')
        for i in range(12):
            self.act(op='checkpoint', id=f'chk{i}', component='Q', customer='cust',
                     object='retry', uid='u-retry', rv=1, occurred_at='2026-11-07T10:00:00')
        self.close = self.act(op='close', period='2026-11')
        self.invoice = self.act(op='draft', id='inv', customer='cust', period='2026-11',
                                issued_at='2026-11-30T23:00:00', unit_fees={'P': 5, 'Q': 3})
        self.act(op='issue', id='inv')
        self.act(op='pay', id='pay1', invoice='inv', amount=self.invoice['total'],
                 received_at='2026-12-01T09:00:00')

    def line(self, usage_id):
        return one(self.db, 'SELECT * FROM ls_invoice_lines WHERE usage_id=?', (usage_id,))

    def test_seven_early_calls_are_disputed_not_silently_transferred(self):
        self.assertEqual(self.close['billable'], 48 + 31 + 1)
        self.assertEqual(self.close['disputed'], 7)
        self.assertEqual(len(rows(self.db, "SELECT * FROM ls_usage WHERE status='disputed'")), 7)

    def test_retry_checkpoints_count_once(self):
        self.assertEqual(len(rows(self.db, "SELECT * FROM ls_usage WHERE component='Q' AND object='retry'")), 1)

    def test_current_version_author_does_not_take_everything(self):
        lines = {line['usage_id']: line for line in rows(self.db, 'SELECT * FROM ls_invoice_lines WHERE invoice=?', ('inv',))}
        self.assertEqual(lines['p0']['recipient'], 'author_P')
        self.assertEqual(lines['q0']['recipient'], 'reseller_Q')  # post-signature Q -> reseller
        self.assertEqual(lines['d0']['recipient'], 'author_P')    # pre-signature -> author formal

    def test_paid_invoice_survives_dispute_and_adjudication(self):
        before = one(self.db, 'SELECT * FROM ls_invoices WHERE id=?', ('inv',))
        escrow = self.act(op='dispute', id='D', usage_id='d0', claimant='reseller_Q',
                          strategy='escrow', asserted_at='2026-12-02T09:00:00')
        self.assertEqual(escrow['decision'], 'dispute_recorded')
        self.assertTrue(escrow['invoice_unchanged'])
        after = one(self.db, 'SELECT * FROM ls_invoices WHERE id=?', ('inv',))
        self.assertEqual(before['total'], after['total'])
        self.assertEqual(after['status'], 'paid')
        # the one disputed call's net sits in suspense
        self.assertEqual(ledger_balance(self.db, 'dispute_suspense'), 3)

    def test_escrow_adjudicated_to_claimant_releases_suspense(self):
        for i in range(7):
            self.act(op='dispute', id=f'D{i}', usage_id=f'd{i}', claimant='reseller_Q',
                     strategy='escrow', asserted_at='2026-12-02T09:00:00')
        self.assertEqual(ledger_balance(self.db, 'dispute_suspense'), 7 * 3)
        result = self.act(op='adjudicate', id='D0', winner='reseller_Q', resolved_at='2026-12-10T00:00:00')
        self.assertEqual(result['decision'], 'resolved')
        self.assertEqual(result['recourse'], 0)
        self.assertEqual(ledger_balance(self.db, 'dispute_suspense'), 6 * 3)

    def test_guarantee_pays_claimant_then_recourse_when_it_loses(self):
        cash_before = ledger_balance(self.db, 'bank_platform')
        self.act(op='guarantee', id='G', publisher='reseller_Q', amount=1000,
                 scope='refund_and_recourse', issued_at='2026-12-02T08:00:00')
        result = self.act(op='dispute', id='D', usage_id='d0', claimant='reseller_Q',
                          strategy='guarantee', guarantee='G', asserted_at='2026-12-02T09:00:00')
        self.assertEqual(result['decision'], 'dispute_recorded')
        # the disputed share is paid to the claimant out of platform cash up front
        self.assertEqual(ledger_balance(self.db, 'bank_platform'), cash_before - 3)
        self.assertEqual(ledger_balance(self.db, 'dispute_suspense'), 0)
        ruling = self.act(op='adjudicate', id='D', winner='author_P', resolved_at='2026-12-10T00:00:00')
        self.assertEqual(ruling['recourse'], 3)
        # the claimant now owes the platform the payout, and the author is made whole
        self.assertEqual(ledger_balance(self.db, 'recourse_receivable_reseller_Q'), 3)
        # author keeps its 48 P-validate lines and its own Q lines, plus the restored d0
        self.assertEqual(ledger_balance(self.db, 'publisher_payable_author_P'), 261 + 3)

    def test_guarantee_upheld_leaves_payout_in_place(self):
        self.act(op='guarantee', id='G', publisher='reseller_Q', amount=1000,
                 scope='refund_and_recourse', issued_at='2026-12-02T08:00:00')
        self.act(op='dispute', id='D', usage_id='d0', claimant='reseller_Q',
                 strategy='guarantee', guarantee='G', asserted_at='2026-12-02T09:00:00')
        ruling = self.act(op='adjudicate', id='D', winner='reseller_Q', resolved_at='2026-12-10T00:00:00')
        self.assertEqual(ruling['recourse'], 0)
        self.assertEqual(ledger_balance(self.db, 'recourse_receivable_reseller_Q'), 0)

    def test_dispute_requires_paid_invoice(self):
        self.act(op='customer', id='c2', name='C2', territory='CN')
        self.act(op='license', id='l2', component='P', licensee='c2', territory='CN',
                 effective_from='2026-01-01T00:00:00', effective_to='2027-01-01T00:00:00', signatory='c2')
        self.act(op='late', id='x', component='P', customer='c2', object='x', uid='ux', rv=1,
                 kind='validate', occurred_at='2026-11-20T00:00:00')
        # close was already run in setUp for 2026-11 and covers c2's call too
        drafted = self.act(op='draft', id='i2', customer='c2', period='2026-11',
                           issued_at='2026-11-30T23:00:00', unit_fees={'P': 1})
        self.assertEqual(drafted['decision'], 'drafted')
        result = self.act(op='dispute', id='DX', usage_id='x', claimant='reseller_Q',
                          strategy='escrow', asserted_at='2026-12-01T00:00:00')
        self.assertEqual(result['decision'], 'invoice_unpaid')


class RevocationTest(SettlementBase):
    def _paid_invoice(self):
        self.world()
        self.act(op='record', id='p0', component='P', customer='cust', object='o',
                 uid='u', rv=1, kind='validate', occurred_at='2026-11-03T10:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='inv', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 10})
        self.act(op='issue', id='inv')
        return self.act(op='pay', id='pay', invoice='inv', amount=10, received_at='2026-12-01T09:00:00')

    def test_credit_note_does_not_change_paid_invoice(self):
        self._paid_invoice()
        before = one(self.db, 'SELECT * FROM ls_invoices WHERE id=?', ('inv',))
        note = self.act(op='credit_note', id='cn', invoice='inv', amount=4,
                        action='credit', reason='license revoked', issued_at='2026-12-03T00:00:00')
        self.assertEqual(note['decision'], 'noted')
        after = one(self.db, 'SELECT * FROM ls_invoices WHERE id=?', ('inv',))
        self.assertEqual((before['total'], before['status']), (after['total'], after['status']))
        self.assertEqual(ledger_balance(self.db, 'customer_credit_issued'), 4)

    def test_refund_is_appended_not_mutated(self):
        self._paid_invoice()
        self.act(op='credit_note', id='cn', invoice='inv', amount=10,
                 action='refund', reason='revoked', issued_at='2026-12-03T00:00:00')
        result = self.act(op='refund_void', id='rv', invoice='inv', credit_note='cn', amount=10,
                          at='2026-12-04T00:00:00')
        self.assertEqual(result['decision'], 'refunded')
        invoice = one(self.db, 'SELECT * FROM ls_invoices WHERE id=?', ('inv',))
        self.assertEqual(invoice['total'], 10)
        self.assertEqual(invoice['status'], 'refunded')
        self.assertEqual(ledger_balance(self.db, 'bank_platform'), 0)

    def test_refund_requires_a_refund_note(self):
        self._paid_invoice()
        self.act(op='credit_note', id='cn', invoice='inv', amount=5,
                 action='credit', reason='partial', issued_at='2026-12-03T00:00:00')
        result = self.act(op='refund_void', id='rv', invoice='inv', credit_note='cn', amount=5,
                          at='2026-12-04T00:00:00')
        self.assertEqual(result['decision'], 'refund_note_required')


class LateAndCrossMonthTest(SettlementBase):
    def test_late_call_after_close_is_carried_as_adjustment(self):
        self.world()
        self.act(op='record', id='p0', component='P', customer='cust', object='o',
                 uid='u', rv=1, kind='validate', occurred_at='2026-11-03T10:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='nov', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 2})
        late = self.act(op='late', id='late1', component='P', customer='cust', object='o2',
                        uid='u2', rv=1, kind='validate', occurred_at='2026-11-20T10:00:00')
        self.assertEqual(late['decision'], 'recorded_late')
        self.assertEqual(late['period'], '2026-11')
        self.assertEqual(late['attributed'], 'billable')
        usage = one(self.db, 'SELECT * FROM ls_usage WHERE id=?', ('late1',))
        self.assertEqual(usage['late'], 1)
        # a closed invoice is not rewritten; the late call is its own adjustment bill
        self.assertEqual(one(self.db, "SELECT total FROM ls_invoices WHERE id='nov'")['total'], 2)
        adjustment = self.act(op='draft', id='adj', customer='cust', period='2026-11',
                              issued_at='2026-12-05T00:00:00', unit_fees={'P': 2})
        self.assertEqual(adjustment['lines'], 1)
        self.assertEqual(adjustment['total'], 2)

    def test_late_call_from_closed_prior_month_becomes_its_own_adjustment(self):
        self.world()
        self.act(op='record', id='p0', component='P', customer='cust', object='o',
                 uid='u', rv=1, kind='validate', occurred_at='2026-11-03T10:00:00')
        self.act(op='close', period='2026-11')
        november = self.act(op='draft', id='nov', customer='cust', period='2026-11',
                            issued_at='2026-11-30T23:00:00', unit_fees={'P': 2})
        self.act(op='issue', id='nov')
        self.act(op='pay', id='pay-nov', invoice='nov', amount=2, received_at='2026-12-01T00:00:00')
        # a November call discovered in December: it belongs to November's books but
        # November is closed, so it is billed as a separate adjustment, not folded in
        late = self.act(op='late', id='late-nov', component='P', customer='cust', object='o2',
                        uid='u2', rv=1, kind='validate', occurred_at='2026-11-25T10:00:00')
        self.assertEqual(late['decision'], 'recorded_late')
        self.assertEqual(late['period'], '2026-11')
        self.assertEqual(one(self.db, "SELECT total,status FROM ls_invoices WHERE id='nov'")['total'], 2)
        adjustment = self.act(op='draft', id='adj', customer='cust', period='2026-11',
                              issued_at='2026-12-06T00:00:00', unit_fees={'P': 2})
        self.assertEqual(adjustment['lines'], 1)


class TicketTraceTest(SettlementBase):
    def test_ticket_traces_digest_call_licence_and_payment(self):
        self.world()
        for i in range(3):
            self.act(op='record', id=f'p{i}', component='P', customer='cust', object=f'o{i}',
                     uid=f'u{i}', rv=1, kind='validate', occurred_at=f'2026-11-0{i+1}T10:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='inv', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 4})
        self.act(op='issue', id='inv')
        self.act(op='pay', id='pay', invoice='inv', amount=12, received_at='2026-12-01T09:00:00')
        self.act(op='ticket', id='tkt', invoice='inv')
        verified = self.act(op='verify_ticket', id='tkt')
        self.assertEqual(verified['decision'], 'verified')
        self.assertTrue(verified['paid_entitlement_preserved'])
        self.assertEqual(len(rows(self.db, 'SELECT * FROM ls_ticket_calls WHERE ticket=?', ('tkt',))), 3)
        self.assertEqual(len(rows(self.db, 'SELECT * FROM ls_ticket_payments WHERE ticket=?', ('tkt',))), 1)

    def test_ticket_breaks_without_payment(self):
        self.world()
        self.act(op='record', id='p0', component='P', customer='cust', object='o',
                 uid='u', rv=1, kind='validate', occurred_at='2026-11-03T10:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='inv', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 4})
        self.act(op='issue', id='inv')
        self.act(op='ticket', id='tkt', invoice='inv')
        self.assertEqual(self.act(op='verify_ticket', id='tkt')['decision'], 'broken')


class PublisherFailureTest(SettlementBase):
    def _settled(self):
        self.world()
        self.act(op='record', id='p0', component='P', customer='cust', object='o',
                 uid='u', rv=1, kind='validate', occurred_at='2026-11-03T10:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='inv', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 10})
        self.act(op='issue', id='inv')
        self.act(op='pay', id='pay', invoice='inv', amount=10, received_at='2026-12-01T09:00:00')

    def test_failure_freezes_unpaid_and_preserves_customer(self):
        self._settled()
        self.act(op='ticket', id='tkt', invoice='inv')
        result = self.act(op='fail', id='F', holder='author_P', at='2026-12-05T00:00:00')
        self.assertEqual(result['decision'], 'failed')
        self.assertEqual(result['unpaid_frozen'], 10)
        self.assertTrue(result['customer_entitlement_preserved'])
        self.assertEqual(ledger_balance(self.db, 'publisher_payable_author_P'), 0)
        self.assertEqual(ledger_balance(self.db, 'estate_payable_author_P'), 10)
        self.assertEqual(self.act(op='verify_ticket', id='tkt')['decision'], 'verified')
        self.assertEqual(self.act(op='payout', id='po', holder='author_P', amount=10,
                                  paid_at='2026-12-06T00:00:00')['decision'], 'publisher_failed')

    def test_reconcile_moves_estate_to_unclaimed(self):
        self._settled()
        self.act(op='fail', id='F', holder='author_P', at='2026-12-05T00:00:00')
        result = self.act(op='reconcile_failure', id='RC', holder='author_P', at='2026-12-07T00:00:00')
        self.assertEqual(result['decision'], 'reconciled')
        self.assertEqual(ledger_balance(self.db, 'unclaimed_publisher_funds'), 10)


class ReplayTest(SettlementBase):
    def _record(self):
        digest = self.world()
        self.act(op='transfer', id='T', component='Q', from_holder='author_P',
                 to_holder='reseller_Q', signatory='ceo', component_digest=digest,
                 territory='CN', customer='cust', effective_from='2026-11-15T16:00:00',
                 effective_to='2026-12-01T00:00:00', signed_at='2026-11-15T18:00:00',
                 signature_verified=True)
        for i in range(5):
            self.act(op='record', id=f'p{i}', component='P', customer='cust', object=f'o{i}',
                     uid=f'u{i}', rv=1, kind='validate', occurred_at=f'2026-11-0{i+1}T10:00:00')
        self.act(op='checkpoint', id='c0', component='Q', customer='cust', object='a', uid='ua', rv=1,
                 occurred_at='2026-11-16T10:00:00')
        self.act(op='checkpoint', id='c1', component='Q', customer='cust', object='a', uid='ua', rv=1,
                 occurred_at='2026-11-16T10:00:00')
        self.act(op='record', id='pre', component='Q', customer='cust', object='pre', uid='u-pre', rv=1,
                 kind='convert', occurred_at='2026-11-15T17:00:00')
        self.act(op='close', period='2026-11')
        self.act(op='draft', id='inv', customer='cust', period='2026-11',
                 issued_at='2026-11-30T23:00:00', unit_fees={'P': 4, 'Q': 2})
        self.act(op='issue', id='inv')
        self.act(op='pay', id='pay', invoice='inv', amount=26, received_at='2026-12-01T09:00:00')
        self.act(op='dispute', id='D', usage_id='pre', claimant='reseller_Q',
                 strategy='escrow', asserted_at='2026-12-02T00:00:00')
        self.act(op='adjudicate', id='D', winner='reseller_Q', resolved_at='2026-12-03T00:00:00')
        self.act(op='credit_note', id='cn', invoice='inv', amount=4, action='credit',
                 reason='goodwill', issued_at='2026-12-04T00:00:00')
        self.act(op='ticket', id='tkt', invoice='inv')
        return digest

    def test_replay_reproduces_ledger(self):
        self._record()
        before = trial_balance(self.db)
        self.assertTrue(before['balanced'])
        result = replay(str(self.path))
        self.assertTrue(result['verified'], result['divergence'])
        fresh = connect(':memory:')
        try:
            for event in rows(self.db, 'SELECT subsystem,input FROM events ORDER BY seq'):
                execute(fresh, event['subsystem'], json.loads(event['input']))
            self.assertEqual(trial_balance(fresh), before)
        finally:
            fresh.close()


class FixtureReplayTest(SettlementBase):
    def test_settlement_fixture_runs_and_replays(self):
        steps = json.loads((Path(__file__).resolve().parents[1] / 'fixtures' / 'settlement_normal.json')
                           .read_text(encoding='utf-8'))
        decisions = [execute(self.db, 'settlement', step)['decision'] for step in steps]
        self.assertIn('dispute_recorded', decisions)
        self.assertIn('resolved', decisions)
        self.assertIn('refunded', decisions)
        self.assertIn('verified', decisions)
        self.assertTrue(trial_balance(self.db)['balanced'])
        self.assertTrue(replay(str(self.path))['verified'])


if __name__ == '__main__':
    unittest.main()
