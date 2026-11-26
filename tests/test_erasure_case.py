"""End-to-end tests for verifiable personal-data erasure.

The reference world is resource R (old UID u1) holding customer A's four
personal records and customer B's seven preserved records; backup block Z
seals both customers' ciphertext under one old data key, with an offsite
mirror.  A is approved for erasure while B's preservation hold is active.
"""
import tempfile
import unittest
from pathlib import Path

from crdevolve.erasure_case import (
    Blob, ErasureViolation, aead_open, build_shared_block_world,
    open_standard_request, parse_bundle, recover_secret, sealed_loads,
    verify_record,
)
from crdevolve.store import connect, execute, one

COPY_LOCATIONS = ['media-primary', 'media-checkpoint', 'media-effects',
                  'media-backup', 'media-offsite']
A_RIDS = [f'a-{i}' for i in range(1, 5)]
B_RIDS = [f'b-{i}' for i in range(1, 8)]


def run_s1(lab, case_id, locations=COPY_LOCATIONS):
    """Disposition 1: split, re-wrap B under a new key, shred the old key."""
    open_standard_request(lab, case_id, 'crypto_shred')
    for custodian in ('custodian-1', 'custodian-2'):
        lab.present_custodian_share(case_id, 'dek-z-old', custodian)
    lab.unlock_shared_block(case_id)
    lab.verify_held_records(case_id)
    lab.guard_bulk_erase(case_id)
    lab.repack_held_records(case_id)
    lab.erase_requester_plaintext(case_id)
    lab.crypto_shred_shared_block(case_id)
    for location in locations:
        lab.record_external_receipt(case_id, location)
    report = lab.run_recovery_test(case_id)
    return lab.issue_erasure_certificates(case_id), report


def run_s2(lab, case_id, locations=COPY_LOCATIONS):
    """Disposition 2: migrate B's original bytes, physically rewrite media."""
    open_standard_request(lab, case_id, 'rewrite_media')
    for custodian in ('custodian-1', 'custodian-2'):
        lab.present_custodian_share(case_id, 'dek-z-old', custodian)
    lab.unlock_shared_block(case_id)
    lab.verify_held_records(case_id)
    lab.guard_bulk_erase(case_id)
    lab.erase_requester_plaintext(case_id)
    lab.migrate_held_records(case_id)
    first = lab.overwrite_shared_block_media(case_id)
    lab.reattach_backup(case_id, 'media-offsite')
    retry = lab.retry_media_overwrite(case_id)
    for location in locations:
        lab.record_external_receipt(case_id, location)
    report = lab.run_recovery_test(case_id)
    issued = lab.issue_erasure_certificates(case_id)
    return issued, report, first, retry


class ErasureCaseTest(unittest.TestCase):

    # ----- the two auditor-licensed real dispositions -------------------- #
    def test_crypto_shred_makes_a_unrecoverable_and_preserves_b(self):
        lab = build_shared_block_world()
        issued, report = run_s1(lab, 'case-s1')

        self.assertEqual(issued['decision'], 'certificates_issued')
        self.assertTrue(report['requester_erasure_verified'])
        self.assertEqual(report['requester_still_recoverable'], [])
        self.assertTrue(report['held_customer_verified'])
        self.assertEqual(sorted(report['held_customer_rids']), B_RIDS)

        # The old key and every custodian share are physically destroyed.
        old_key = lab.keys.keys['dek-z-old']
        self.assertEqual(old_key.status, 'destroyed')
        self.assertIsNone(old_key.material)
        self.assertEqual(old_key.issued_shares, {})
        destroyed = lab.cases['case-s1'].destroyed_objects
        self.assertIn('data_key', [item['kind'] for item in destroyed])

        # Z's residual ciphertext cannot be opened by anyone anymore.
        with self.assertRaises(ErasureViolation):
            aead_open(b'x' * 32,
                      sealed_loads(lab.fabric.read_blob_bytes(
                          lab.fabric.blobs['block-z'])))

        # B can still prove all seven records from the new seal vault with a
        # new key and a fresh key chain.
        seal_key = lab.keys.keys['dek-seal-b']
        self.assertEqual(seal_key.status, 'active')
        material = recover_secret(list(seal_key.issued_shares.values())[:2])
        vault = lab.fabric.blobs['seal-vault-b']
        unsealed = parse_bundle(aead_open(
            material, sealed_loads(lab.fabric.read_blob_bytes(vault))))
        self.assertEqual(sorted(r.rid for r in unsealed), B_RIDS)
        self.assertTrue(all(verify_record(r) for r in unsealed))
        chain_events = [entry['event'] for entry in seal_key.lineage]
        self.assertIn('created', chain_events)
        self.assertIn('shares_minted', chain_events)
        self.assertIn('rewrap', chain_events)

        held_cert = issued['held_certificate']
        self.assertEqual(held_cert['cert_type'], 'seal_certificate')
        self.assertEqual(held_cert['new_key_id'], 'dek-seal-b')
        self.assertEqual(issued['erasure_certificate']['strategy'],
                         'crypto_shred')

    def test_rewrite_media_overwrites_pages_and_keeps_b_original_format(self):
        lab = build_shared_block_world()
        issued, report, first, retry = run_s2(lab, 'case-s2')

        # The first pass must report the detached offsite mirror; the retry
        # after re-attachment closes the gap.
        self.assertEqual(first['decision'], 'offline_copy_unverified')
        self.assertEqual(first['skipped_mirrors'], ['media-offsite'])
        self.assertEqual(retry['decision'], 'media_rewritten')
        self.assertEqual(issued['decision'], 'certificates_issued')
        self.assertTrue(report['requester_erasure_verified'])
        self.assertTrue(report['held_customer_verified'])

        # B retains the original data key (not destroyed) and the original
        # bundle bytes/signatures inside the migrated archive.
        retained = lab.keys.keys['dek-z-old']
        self.assertEqual(retained.status, 'active')
        self.assertIsNotNone(retained.material)
        archive = lab.fabric.blobs['archive-b-migrated']
        migrated = parse_bundle(aead_open(
            retained.material,
            sealed_loads(lab.fabric.read_blob_bytes(archive))))
        self.assertEqual(sorted(r.rid for r in migrated), B_RIDS)
        self.assertTrue(all(verify_record(r) for r in migrated))
        original = [r for r in lab.records.values() if r.rid in B_RIDS]
        for record in migrated:
            self.assertEqual(record.payload, lab.records[record.rid].payload)
            self.assertEqual(record.signature,
                             lab.records[record.rid].signature)

        # Physical page overwrite proofs exist for both the backup host and
        # its offsite mirror, a wider blast radius than the crypto-shred
        # disposition (which leaves Z's ciphertext in place and shreds keys).
        proof_media = set(lab.overwrite_proofs)
        self.assertIn('media-backup', proof_media)
        self.assertIn('media-offsite', proof_media)
        backup_pages = {p['page'] for p in
                        lab.overwrite_proofs['media-backup']}
        offsite_pages = {p['page'] for p in
                         lab.overwrite_proofs['media-offsite']}
        self.assertTrue(backup_pages and offsite_pages)
        held_cert = issued['held_certificate']
        self.assertEqual(held_cert['cert_type'], 'migration_certificate')
        self.assertTrue(held_cert['original_format_preserved'])

    def test_dispositions_destroy_different_objects(self):
        s1 = build_shared_block_world()
        run_s1(s1, 's1')
        s2 = build_shared_block_world()
        run_s2(s2, 's2')

        s1_kinds = sorted(item['kind'] for item in s1.cases['s1'].destroyed_objects)
        s2_kinds = sorted(item['kind'] for item in s2.cases['s2'].destroyed_objects)
        self.assertIn('data_key', s1_kinds)
        self.assertNotIn('data_key', s2_kinds)
        self.assertIn('physical_pages', s2_kinds)
        self.assertEqual(s1.keys.keys['dek-z-old'].status, 'destroyed')
        self.assertEqual(s2.keys.keys['dek-z-old'].status, 'active')
        self.assertEqual(s1.keys.keys['dek-seal-b'].status, 'active')
        with self.assertRaises(KeyError):
            s2.keys.keys['dek-seal-b']

    # ----- logical/finalize/access revocation is not physical erasure ----- #
    def test_logical_deleted_marker_and_access_revocation_leave_bytes(self):
        lab = build_shared_block_world()
        # Simulate reconcile.finalize: only a status tombstone.
        lab.register_resource('R', 'u1', generation=1, status='deleted')
        exposed = lab.fabric.raw_digest_hits(lab.records['a-1'], 1)
        self.assertTrue(exposed)
        self.assertEqual(len(exposed), 3)  # primary, checkpoint, effects
        z_bytes = lab.fabric.read_blob_bytes(lab.fabric.blobs['block-z'])
        decrypted = parse_bundle(aead_open(
            lab.keys.keys['dek-z-old'].material, sealed_loads(z_bytes)))
        self.assertEqual(
            sorted(r.rid for r in decrypted
                   if r.customer == 'customer-A'), A_RIDS)

        # Revoking every permission still leaves the bytes on the media.
        lab.authority.clear()
        self.assertTrue(lab.fabric.raw_digest_hits(lab.records['a-2'], 1))

    def test_deleting_only_opens_draft_but_does_not_erase_sqlite_resource(self):
        # Bind the byte-level world to the existing SQLite subsystem: the
        # reconcile state change must not be mistaken for physical erasure.
        with tempfile.TemporaryDirectory() as folder:
            db = connect(str(Path(folder) / 'state.sqlite'))
            execute(db, 'schema', dict(request_id='schema', op='register',
                                       version='v1', required=['owner'],
                                       defaults={}, revision=1))
            execute(db, 'migration', dict(request_id='submit', op='submit',
                                          name='R', uid='u1', version='v1',
                                          rv=1, spec={'owner': 'customer-A'}))
            execute(db, 'reconcile', dict(request_id='delete', op='delete',
                                          name='R', uid='u1'))
            self.assertEqual(
                one(db, "SELECT status FROM resources WHERE name='R'")['status'],
                'deleting')
            lab = build_shared_block_world()
            # The draft state notwithstanding, A's records remain recoverable
            # from the primary store, migration checkpoint and effects store.
            self.assertEqual(
                sorted(lab.fabric.raw_digest_hits(lab.records['a-1'], 1)),
                ['media-checkpoint/blob-checkpoint',
                 'media-effects/blob-effects', 'media-primary/blob-primary'])
            db.close()

    # ----- shared block split / bulk wipe protection ---------------------- #
    def test_bulk_erase_of_shared_block_is_blocked_by_hold(self):
        lab = build_shared_block_world()
        open_standard_request(lab, 'hold-case', 'crypto_shred')
        guard = lab.guard_bulk_erase('hold-case')
        self.assertEqual(guard['decision'],
                         'hold_order_blocks_bulk_erase')
        self.assertEqual(sorted(guard['protected_rids']), B_RIDS)

    def test_plaintext_split_removes_a_and_keeps_b_rows(self):
        lab = build_shared_block_world()
        open_standard_request(lab, 'split-case', 'crypto_shred')
        for custodian in ('custodian-1', 'custodian-2'):
            lab.present_custodian_share('split-case', 'dek-z-old', custodian)
        lab.unlock_shared_block('split-case')
        lab.verify_held_records('split-case')
        result = lab.erase_requester_plaintext('split-case')
        self.assertEqual(result['decision'], 'plaintext_copies_split')
        for split in result['split_blobs']:
            self.assertEqual(split['kept_rids'], B_RIDS)
            self.assertEqual(sorted(split['removed_rids']), A_RIDS)
            surviving = lab.fabric.blobs[split['to']]
            rows = parse_bundle(lab.fabric.read_blob_bytes(surviving))
            self.assertTrue(all(r.customer == 'customer-B' for r in rows))

    # ----- late custodian shares ------------------------------------------ #
    def test_quorum_required_and_late_share_rejected_after_destruction(self):
        lab = build_shared_block_world()
        open_standard_request(lab, 'quorum-case', 'crypto_shred')
        first = lab.present_custodian_share(
            'quorum-case', 'dek-z-old', 'custodian-1')
        self.assertEqual(first['decision'], 'share_accepted')
        self.assertLess(first['quorum'], first['threshold'])
        self.assertEqual(lab.unlock_shared_block('quorum-case')['decision'],
                         'quorum_pending')
        second = lab.present_custodian_share(
            'quorum-case', 'dek-z-old', 'custodian-2')
        self.assertEqual(second['decision'], 'share_accepted')
        self.assertEqual(lab.unlock_shared_block('quorum-case')['decision'],
                         'block_unwrapped')

        # Complete the disposition, then the third share arrives too late.
        lab.verify_held_records('quorum-case')
        lab.guard_bulk_erase('quorum-case')
        lab.repack_held_records('quorum-case')
        lab.erase_requester_plaintext('quorum-case')
        lab.crypto_shred_shared_block('quorum-case')
        late = lab.present_custodian_share(
            'quorum-case', 'dek-z-old', 'custodian-3')
        self.assertEqual(late['decision'], 'late_share_rejected')
        self.assertIsNone(lab.keys.keys['dek-z-old'].material)

    # ----- same-name new UID cannot inherit an old UID's erasure ---------- #
    def test_same_name_new_uid_is_a_distinct_generation(self):
        lab = build_shared_block_world()
        # A request naming the new generation before it exists is rejected.
        rejected = open_standard_request(
            lab, 'gen2-req', 'crypto_shred', generation=2)
        self.assertEqual(rejected['decision'], 'uid_generation_mismatch')

        # The resource is re-created under the same name with a new UID.
        lab.register_resource('R', 'u2', generation=2)
        accepted = open_standard_request(
            lab, 'gen2-req-ok', 'crypto_shred', uid='u2', generation=2)
        self.assertEqual(accepted['decision'], 'request_opened')
        self.assertIn('gen2', accepted['material_generation'])

        # A certificate for u1 cannot be produced from u2's request.
        old = open_standard_request(lab, 'gen1-late', 'crypto_shred')
        self.assertEqual(old['decision'], 'uid_generation_mismatch')
        old_generation = build_shared_block_world()
        open_standard_request(old_generation, 'gen1', 'crypto_shred')
        self.assertIn('gen1',
                      old_generation.cases['gen1'].material_generation)
        self.assertNotEqual(
            lab.cases['gen2-req-ok'].material_generation,
            old_generation.cases['gen1'].material_generation)

    def test_sqlite_migration_preserves_uid_across_schema_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            db = connect(str(Path(folder) / 'state.sqlite'))
            execute(db, 'schema', dict(request_id='s1', op='register',
                                       version='v1', required=['replicas'],
                                       defaults={}, revision=1))
            execute(db, 'migration', dict(request_id='m1', op='submit',
                                          name='R', uid='u1', version='v1',
                                          rv=1, spec={'replicas': 1}))
            execute(db, 'schema', dict(request_id='s2', op='register',
                                       version='v2', required=['desired'],
                                       defaults={}, revision=1))
            execute(db, 'schema', dict(request_id='e12', op='edge', id='e12',
                                       source='v1', target='v2',
                                       rename={'replicas': 'desired'}))
            execute(db, 'schema', dict(request_id='act', op='activate',
                                       version='v2'))
            execute(db, 'migration', dict(request_id='plan', op='plan',
                                          id='batch', target='v2'))
            execute(db, 'migration', dict(request_id='conv', op='convert',
                                          batch='batch', name='R'))
            row = one(db, "SELECT uid,version FROM resources WHERE name='R'")
            self.assertEqual(row['uid'], 'u1')
            self.assertEqual(row['version'], 'v2')
            db.close()

    # ----- backup re-attachment ------------------------------------------- #
    def test_reattached_mirror_blocks_certification_until_rewritten(self):
        lab = build_shared_block_world()
        open_standard_request(lab, 'reattach', 'rewrite_media')
        for custodian in ('custodian-1', 'custodian-2'):
            lab.present_custodian_share('reattach', 'dek-z-old', custodian)
        lab.unlock_shared_block('reattach')
        lab.verify_held_records('reattach')
        lab.erase_requester_plaintext('reattach')
        lab.migrate_held_records('reattach')
        first = lab.overwrite_shared_block_media('reattach')
        self.assertEqual(first['decision'], 'offline_copy_unverified')
        blocked = lab.issue_erasure_certificates('reattach')
        self.assertEqual(blocked['decision'], 'certificate_blocked')
        lab.reattach_backup('reattach', 'media-offsite')
        self.assertEqual(lab.retry_media_overwrite('reattach')['decision'],
                         'media_rewritten')
        for location in COPY_LOCATIONS:
            lab.record_external_receipt('reattach', location)
        lab.run_recovery_test('reattach')
        self.assertEqual(
            lab.issue_erasure_certificates('reattach')['decision'],
            'certificates_issued')

    def test_reattached_s1_backup_is_inert_under_destroyed_key(self):
        lab = build_shared_block_world()
        run_s1(lab, 'reattach-s1')
        lab.fabric.media['media-offsite'].offline = True
        lab.reattach_backup('reattach-s1', 'media-offsite')
        report = lab.run_recovery_test('reattach-s1')
        self.assertTrue(report['requester_erasure_verified'])

    # ----- overwrite failure ---------------------------------------------- #
    def test_overwrite_failure_blocks_certificate_and_retry_succeeds(self):
        lab = build_shared_block_world(
            fault_pages={'media-backup': {0}})
        # Bring the mirror online so the host fault is the only failure.
        lab.fabric.media['media-offsite'].offline = False
        open_standard_request(lab, 'fault', 'rewrite_media')
        for custodian in ('custodian-1', 'custodian-2'):
            lab.present_custodian_share('fault', 'dek-z-old', custodian)
        lab.unlock_shared_block('fault')
        lab.verify_held_records('fault')
        lab.erase_requester_plaintext('fault')
        lab.migrate_held_records('fault')
        failed = lab.overwrite_shared_block_media('fault')
        self.assertEqual(failed['decision'], 'overwrite_failed')
        self.assertEqual(failed['failed'][0]['page'], 0)
        self.assertEqual(lab.issue_erasure_certificates('fault')['decision'],
                         'certificate_blocked')
        # A remains recoverable: a detached backup tape (offline, hence not
        # overwritten) still holds the original sealed block and decrypts all
        # four A records under the surviving old key.
        lab.fabric.add_media('media-detached-tape')
        lab.fabric.media['media-detached-tape'].offline = True
        tape_raw = lab.z_original_envelope
        lab.fabric.media['media-detached-tape'].offline = False
        lab.fabric.media['media-detached-tape'].write(0, tape_raw)
        lab.fabric.media['media-detached-tape'].offline = True
        lab.fabric.blobs['block-z-tape'] = Blob(
            'block-z-tape', 'media-detached-tape', 0, len(tape_raw),
            1, list(lab.z_original_rids), 'aead', key_id='dek-z-old')
        lab.fabric.media['media-detached-tape'].offline = False
        decrypted = parse_bundle(aead_open(
            lab.keys.keys['dek-z-old'].material,
            sealed_loads(tape_raw)))
        self.assertEqual(
            sorted(r.rid for r in decrypted
                   if r.customer == 'customer-A'), A_RIDS)
        # The failed host page itself was never overwritten.
        self.assertEqual(
            lab.fabric.media['media-backup'].fault_pages, {0})
        lab.fabric.media['media-detached-tape'].offline = True

        lab.fabric.media['media-backup'].faults_armed = False
        retry = lab.retry_media_overwrite('fault')
        self.assertEqual(retry['decision'], 'media_rewritten')
        for location in COPY_LOCATIONS:
            lab.record_external_receipt('fault', location)
        report = lab.run_recovery_test('fault')
        self.assertTrue(report['requester_erasure_verified'])
        self.assertEqual(lab.issue_erasure_certificates('fault')['decision'],
                         'certificates_issued')

    # ----- B signature verification failure ------------------------------- #
    def test_corrupt_held_record_aborts_before_any_destruction(self):
        lab = build_shared_block_world(tamper_b_in_z=True)
        open_standard_request(lab, 'tampered', 'crypto_shred')
        for custodian in ('custodian-1', 'custodian-2'):
            lab.present_custodian_share('tampered', 'dek-z-old', custodian)
        lab.unlock_shared_block('tampered')
        result = lab.verify_held_records('tampered')
        self.assertEqual(result['decision'],
                         'held_record_verification_failed')
        self.assertEqual(result['invalid_rids'], ['b-3'])
        with self.assertRaises(ErasureViolation):
            lab.repack_held_records('tampered')
        with self.assertRaises(ErasureViolation):
            lab.crypto_shred_shared_block('tampered')
        # Nothing destructive happened: key and A records are intact.
        self.assertEqual(lab.keys.keys['dek-z-old'].status, 'active')
        z_bytes = lab.fabric.read_blob_bytes(lab.fabric.blobs['block-z'])
        decrypted = parse_bundle(aead_open(
            lab.keys.keys['dek-z-old'].material, sealed_loads(z_bytes)))
        self.assertEqual(len(decrypted), 11)

    # ----- post-certificate missed copy: append-only remediation ---------- #
    def test_missed_copy_is_remediated_without_rewriting_old_reports(self):
        for strategy, expected in (
                ('crypto_shred', 'inert_ciphertext_no_active_key'),
                ('rewrite_media', 'physical_overwrite')):
            with self.subTest(strategy=strategy):
                lab = build_shared_block_world()
                case_id = f'missed-{strategy}'
                if strategy == 'crypto_shred':
                    run_s1(lab, case_id)
                else:
                    run_s2(lab, case_id)
                erasure_hash = lab.cases[case_id].certificates[
                    'erasure']['cert_hash']
                held_hash = lab.cases[case_id].certificates[
                    'held']['cert_hash']
                ledger_len = len(lab.ledger.entries)

                # An external drive is discovered carrying an old-generation
                # copy that predated the erasure window.
                raw = lab.z_original_envelope
                lab.fabric.add_media('media-imported')
                lab.fabric.media['media-imported'].write(0, raw)
                lab.fabric.blobs['block-z-import'] = Blob(
                    'block-z-import', 'media-imported', 0, len(raw),
                    1, list(lab.z_original_rids), 'aead',
                    key_id='dek-z-old')
                if strategy == 'rewrite_media':
                    pre = lab.run_recovery_test(case_id)
                    self.assertTrue(pre['requester_still_recoverable'])

                remediation = lab.discover_missed_copy(
                    case_id, 'block-z-import')
                self.assertEqual(remediation['decision'],
                                 'missed_copy_remediated')
                self.assertEqual(
                    remediation['remediation']['disposition'], expected)
                self.assertTrue(remediation['original_reports_unchanged'])

                # The original certificates are byte-identical; only
                # append-only evidence was added and recipients notified.
                self.assertEqual(
                    lab.cases[case_id].certificates['erasure']['cert_hash'],
                    erasure_hash)
                self.assertEqual(
                    lab.cases[case_id].certificates['held']['cert_hash'],
                    held_hash)
                self.assertGreater(len(lab.ledger.entries), ledger_len)
                self.assertEqual(
                    lab.cases[case_id].notifications[-1]['remediation_id'],
                    'rem-1')
                report = lab.run_recovery_test(case_id)
                self.assertTrue(report['requester_erasure_verified'])
                self.assertTrue(report['held_customer_verified'])
                self.assertTrue(lab.ledger.verify()['verified'])

    # ----- request binding ------------------------------------------------- #
    def test_request_must_bind_identity_scope_locations_and_deadline(self):
        lab = build_shared_block_world()
        self.assertEqual(open_standard_request(
            lab, 'deny-auth', 'crypto_shred', requester='customer-X',
            permission_token='token:customer-X:R')['decision'],
            'authority_denied')
        self.assertEqual(open_standard_request(
            lab, 'deny-token', 'crypto_shred',
            permission_token='forged')['decision'], 'authority_denied')
        self.assertEqual(open_standard_request(
            lab, 'deny-uid', 'crypto_shred',
            uid='u-other')['decision'], 'uid_generation_mismatch')
        self.assertEqual(open_standard_request(
            lab, 'deny-scope-empty', 'crypto_shred',
            field_scope=[])['decision'], 'empty_field_scope')
        self.assertEqual(open_standard_request(
            lab, 'deny-scope-b', 'crypto_shred',
            field_scope=['b-1'])['decision'], 'scope_outside_requester')
        self.assertEqual(open_standard_request(
            lab, 'deny-location', 'crypto_shred',
            external_locations=['media-primary'])['decision'],
            'undeclared_copy_location')
        self.assertEqual(open_standard_request(
            lab, 'deny-deadline', 'crypto_shred',
            ack_deadline=0)['decision'], 'ack_deadline_in_the_past')
        self.assertEqual(open_standard_request(
            lab, 'deny-strategy', 'magnetic_erase')['decision'],
            'unknown_disposition')

    def test_external_receipts_are_generation_bound_and_deadline_bound(self):
        lab = build_shared_block_world(ack_deadline=6)
        open_standard_request(lab, 'receipts', 'crypto_shred',
                              ack_deadline=6)
        for _ in range(8):
            lab.tick()
        self.assertEqual(
            lab.record_external_receipt('receipts', 'media-primary')[
                'decision'],
            'receipt_deadline_breach')
        mismatch = lab.record_external_receipt(
            'receipts', 'media-backup',
            material_generation='u9#gen9#0000000000000000')
        self.assertEqual(mismatch['decision'],
                         'receipt_generation_mismatch')
        case = lab.cases['receipts']
        self.assertNotIn('media-primary', case.receipts)

    def test_missing_receipt_blocks_certificate(self):
        lab = build_shared_block_world()
        open_standard_request(lab, 'missing-receipt', 'crypto_shred')
        for custodian in ('custodian-1', 'custodian-2'):
            lab.present_custodian_share(
                'missing-receipt', 'dek-z-old', custodian)
        lab.unlock_shared_block('missing-receipt')
        lab.verify_held_records('missing-receipt')
        lab.repack_held_records('missing-receipt')
        lab.erase_requester_plaintext('missing-receipt')
        lab.crypto_shred_shared_block('missing-receipt')
        # Only three of five locations acknowledged.
        for location in COPY_LOCATIONS[:3]:
            lab.record_external_receipt('missing-receipt', location)
        lab.run_recovery_test('missing-receipt')
        blocked = lab.issue_erasure_certificates('missing-receipt')
        self.assertEqual(blocked['decision'], 'certificate_blocked')
        self.assertEqual(blocked['reason'], 'external_receipt_missing')
        self.assertEqual(
            sorted(blocked['locations']),
            ['media-backup', 'media-offsite'])

    # ----- evidence integrity and replayability --------------------------- #
    def test_all_materials_share_one_material_generation(self):
        s1 = build_shared_block_world()
        issued_s1, _ = run_s1(s1, 'gen-s1')
        generation = s1.cases['gen-s1'].material_generation
        self.assertEqual(
            issued_s1['erasure_certificate']['material_generation'],
            generation)
        self.assertEqual(
            issued_s1['held_certificate']['material_generation'], generation)
        for receipt in s1.cases['gen-s1'].receipts.values():
            self.assertEqual(receipt['material_generation'], generation)

        s2 = build_shared_block_world()
        issued_s2, _, _, _ = run_s2(s2, 'gen-s2')
        generation2 = s2.cases['gen-s2'].material_generation
        self.assertEqual(
            issued_s2['erasure_certificate']['material_generation'],
            generation2)
        self.assertEqual(
            issued_s2['held_certificate']['material_generation'], generation2)

    def test_script_replay_reproduces_identical_certificate(self):
        lab = build_shared_block_world()
        issued, _ = run_s1(lab, 'replay-case')
        script = [step for step in lab.cases['replay-case'].script]

        fresh = build_shared_block_world()
        decisions = fresh.run_script(script)
        self.assertEqual(decisions[-1]['decision'],
                         'certificates_issued')
        self.assertEqual(
            fresh.cases['replay-case'].certificates['erasure']['cert_hash'],
            lab.cases['replay-case'].certificates['erasure']['cert_hash'])
        self.assertEqual(
            fresh.cases['replay-case'].certificates['held']['cert_hash'],
            lab.cases['replay-case'].certificates['held']['cert_hash'])
        self.assertTrue(fresh.ledger.verify()['verified'])

    def test_evidence_ledger_is_tamper_evident_and_exportable(self):
        lab = build_shared_block_world()
        run_s1(lab, 'export-case')
        package = lab.export_case('export-case')
        self.assertEqual(package['state'], 'certified')
        self.assertIn('erasure', package['certificates'])
        self.assertIn('held', package['certificates'])
        self.assertTrue(package['ledger'])
        self.assertTrue(lab.ledger.verify()['verified'])

        tampered = build_shared_block_world()
        run_s1(tampered, 'export-case')
        tampered.ledger.entries[2].payload['decision'] = 'rewritten'
        verdict = tampered.ledger.verify()
        self.assertFalse(verdict['verified'])
        self.assertEqual(verdict['broken_at_seq'], 2)

    def test_separate_storage_locations_each_report_byte_destination(self):
        lab = build_shared_block_world()
        # Reattach the offsite mirror before disposition so every declared
        # location is online and individually accounted for.
        lab.fabric.media['media-offsite'].offline = False
        _, report = run_s1(lab, 'locs')
        # Main store, migration checkpoint, effects store, backup, mirror and
        # the new seal vault were each scanned for residual bytes.
        self.assertEqual(
            sorted(report['scanned_locations']),
            ['media-backup', 'media-checkpoint', 'media-effects',
             'media-offsite', 'media-primary', 'media-seal'])
        case = lab.cases['locs']
        receipt_locations = sorted(case.receipts)
        self.assertEqual(receipt_locations, sorted(COPY_LOCATIONS))
        # Main store / checkpoint / effects were physically overwritten.
        proof_media = {proof['media'] for proofs in
                       lab.overwrite_proofs.values() for proof in proofs}
        for location in ('media-primary', 'media-checkpoint',
                         'media-effects'):
            self.assertIn(location, proof_media)


if __name__ == '__main__':
    unittest.main()
