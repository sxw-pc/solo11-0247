"""Verifiable personal-data erasure laboratory.

A resource entering ``deleting`` only means the controller is about to release
its side effects; it is not physical deletion.  This module models the byte
level of that gap and provides two auditor-licensed real dispositions for a
shared backup block:

1. ``crypto_shred``  - verify the other customer's preserved records, re-wrap
   them under an independent new key into a seal vault, then destroy the old
   data-encryption key and every custodian share.  The requester's ciphertext
   becomes inert rubble; the preserved customer receives a new key chain.
2. ``rewrite_media`` - on a controlled device, unwrap the shared block, migrate
   only the preserved customer's original bytes and signature chain, then
   physically overwrite every page (and mirror) that held the requester's
   data.  The preserved customer keeps the original key and format.

Everything is deterministic (seeded RNG) and recorded in an append-only,
hash-chained evidence ledger so a deletion proof can be replayed.  Only the
Python standard library is used; the cryptography is lab-grade simulation, not
production crypto.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
from dataclasses import dataclass, field
from typing import Optional

__all__ = [
    'ErasureLaboratory', 'ErasureCase', 'ErasureRequest', 'HoldOrder',
    'EvidenceLedger', 'LedgerEntry', 'PersonalRecord', 'Media', 'StorageFabric',
    'Blob', 'KeyStore', 'DataKey', 'build_shared_block_world',
    'canonical', 'digest', 'aead_seal', 'aead_open', 'split_secret',
    'recover_secret', 'sign_record', 'verify_record', 'record_digest',
    'bundle_records', 'parse_bundle', 'sealed_dumps', 'sealed_loads',
    'ErasureViolation', 'build_shared_block_world', 'open_standard_request',
]

AUDITOR_KEY = b'auditor-evidence-signing-key'
NOTARY_KEY = b'record-notary-signing-key'


class ErasureViolation(Exception):
    """Raised only for programming errors; workflow denials return decisions."""

    def __init__(self, decision, **detail):
        super().__init__(decision)
        self.decision = decision
        self.detail = detail


# --------------------------------------------------------------------------- #
# Deterministic lab crypto
# --------------------------------------------------------------------------- #
def digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


class _HexMarker:
    """Wrap bytes so canonical JSON keeps a distinguishable type marker."""

    def __init__(self, data: bytes):
        self.data = data


def _jsonable(obj):
    if isinstance(obj, bytes):
        return _HexMarker(obj.hex())
    if isinstance(obj, (list, tuple)):
        return [_jsonable(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _jsonable(value) for key, value in obj.items()}
    if isinstance(obj, set):
        return sorted(_jsonable(item) for item in obj)
    return obj


class _MarkerEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, _HexMarker):
            return {'__hex__': obj.data}
        return super().default(obj)


def canonical(obj) -> bytes:
    return json.dumps(_jsonable(obj), sort_keys=True,
                      separators=(',', ':'), ensure_ascii=False,
                      cls=_MarkerEncoder).encode('utf-8')


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hmac.new(key, nonce + counter.to_bytes(8, 'big'),
                            hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b))


def aead_seal(key: bytes, plaintext: bytes, aad: bytes,
              rng: random.Random) -> dict:
    """Encrypt-then-MAC AEAD with an HMAC-SHA256 counter-mode stream."""
    nonce = rng.randbytes(16)
    ciphertext = _xor(plaintext, _keystream(key, nonce, len(plaintext)))
    tag = hmac.new(key, nonce + len(aad).to_bytes(8, 'big') + aad + ciphertext,
                   hashlib.sha256).digest()
    return {'nonce': nonce, 'ciphertext': ciphertext, 'tag': tag, 'aad': aad}


def aead_open(key: bytes, sealed: dict) -> bytes:
    nonce = sealed['nonce']
    aad = sealed['aad']
    ciphertext = sealed['ciphertext']
    expected = hmac.new(
        key, nonce + len(aad).to_bytes(8, 'big') + aad + ciphertext,
        hashlib.sha256).digest()
    if not hmac.compare_digest(expected, sealed['tag']):
        raise ErasureViolation('ciphertext_authentication_failed')
    return _xor(ciphertext, _keystream(key, nonce, len(ciphertext)))


# ----- GF(2^8) Shamir secret sharing --------------------------------------- #
_FIELD_EXP = [0] * 512
_FIELD_LOG = [0] * 256


def _init_field():
    x = 1
    for i in range(255):
        _FIELD_EXP[i] = x
        _FIELD_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _FIELD_EXP[i] = _FIELD_EXP[i - 255]


_init_field()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _FIELD_EXP[_FIELD_LOG[a] + _FIELD_LOG[b]]


def _gf_div(a: int, b: int) -> int:
    if b == 0:
        raise ZeroDivisionError
    if a == 0:
        return 0
    return _FIELD_EXP[(_FIELD_LOG[a] - _FIELD_LOG[b]) % 255]


def _poly_eval(coeffs: list[int], x: int) -> int:
    result = 0
    for coeff in reversed(coeffs):
        result = _gf_mul(result, x) ^ coeff
    return result


def split_secret(secret: bytes, threshold: int, share_count: int,
                 rng: random.Random) -> list[dict]:
    if not 1 <= threshold <= share_count <= 255:
        raise ErasureViolation('invalid_share_threshold')
    shares = [{'index': i + 1, 'data': bytearray()} for i in range(share_count)]
    for byte in secret:
        coeffs = [byte] + [rng.randrange(256) for _ in range(threshold - 1)]
        for share in shares:
            share['data'].append(_poly_eval(coeffs, share['index']))
    return [{'index': s['index'], 'data': bytes(s['data'])} for s in shares]


def recover_secret(presented: list[dict]) -> bytes:
    if not presented:
        raise ErasureViolation('quorum_not_met')
    indices = [s['index'] for s in presented]
    if len(set(indices)) != len(indices):
        raise ErasureViolation('duplicate_share_index')
    length = len(presented[0]['data'])
    secret = bytearray()
    for pos in range(length):
        value = 0
        for s in presented:
            numerator = denominator = 1
            for other in presented:
                if other is s:
                    continue
                numerator = _gf_mul(numerator, other['index'])
                denominator = _gf_mul(denominator, other['index'] ^ s['index'])
            lagrange = _gf_div(numerator, denominator)
            value ^= _gf_mul(s['data'][pos], lagrange)
        secret.append(value)
    return bytes(secret)


# --------------------------------------------------------------------------- #
# Records and bundles
# --------------------------------------------------------------------------- #
@dataclass
class PersonalRecord:
    rid: str
    customer: str
    field: str
    payload: bytes
    signature: bytes = b''

    def to_dict(self) -> dict:
        return {'rid': self.rid, 'customer': self.customer, 'field': self.field,
                'payload': self.payload.hex(),
                'signature': self.signature.hex()}

    @classmethod
    def from_dict(cls, data: dict) -> 'PersonalRecord':
        return cls(data['rid'], data['customer'], data['field'],
                   bytes.fromhex(data['payload']),
                   bytes.fromhex(data.get('signature', '')))


def record_digest(record: PersonalRecord) -> bytes:
    body = canonical({'rid': record.rid, 'customer': record.customer,
                      'field': record.field, 'payload': record.payload.hex()})
    return digest(body)


def sign_record(record: PersonalRecord, signing_key: bytes = NOTARY_KEY) -> bytes:
    return hmac.new(signing_key, canonical({
        'rid': record.rid, 'customer': record.customer,
        'field': record.field, 'payload': record.payload.hex(),
    }), hashlib.sha256).digest()


def verify_record(record: PersonalRecord,
                  signing_key: bytes = NOTARY_KEY) -> bool:
    if not record.signature:
        return False
    return hmac.compare_digest(sign_record(record, signing_key),
                               record.signature)


def bundle_records(records: list[PersonalRecord]) -> bytes:
    return canonical([r.to_dict() for r in records])


def parse_bundle(data: bytes) -> list[PersonalRecord]:
    parsed = json.loads(data.decode('utf-8'))
    if not isinstance(parsed, list):
        raise ErasureViolation('unparseable_bundle')
    return [PersonalRecord.from_dict(item) for item in parsed]


def sealed_dumps(sealed: dict) -> bytes:
    return canonical(sealed)


def sealed_loads(data: bytes) -> dict:
    parsed = json.loads(data.decode('utf-8'))
    if not isinstance(parsed, dict) or set(parsed) != {
            'nonce', 'ciphertext', 'tag', 'aad'}:
        raise ErasureViolation('unparseable_envelope')
    try:
        aad = parsed['aad']
        if isinstance(aad, dict) and '__hex__' in aad:
            aad = bytes.fromhex(aad['__hex__'])
        return {'nonce': bytes.fromhex(parsed['nonce']['__hex__']),
                'ciphertext': bytes.fromhex(
                    parsed['ciphertext']['__hex__']),
                'tag': bytes.fromhex(parsed['tag']['__hex__']),
                'aad': aad}
    except (KeyError, TypeError, ValueError):
        raise ErasureViolation('unparseable_envelope')


# --------------------------------------------------------------------------- #
# Page-addressed media and storage fabric
# --------------------------------------------------------------------------- #
@dataclass
class OverwriteProof:
    seq: int
    media: str
    page: int
    page_offset: int
    length: int
    pattern_digest: bytes
    blob_id: str

    def to_dict(self) -> dict:
        return {'seq': self.seq, 'media': self.media, 'page': self.page,
                'page_offset': self.page_offset, 'length': self.length,
                'pattern_digest': self.pattern_digest.hex(),
                'blob_id': self.blob_id}


@dataclass
class Media:
    name: str
    page_size: int = 1024
    pages: dict = field(default_factory=dict)
    mirror_names: list = field(default_factory=list)
    offline: bool = False
    fault_pages: set = field(default_factory=set)
    faults_armed: bool = True
    high_water: int = 0

    def read(self, offset: int, length: int) -> bytes:
        out = bytearray()
        for pos in range(offset, offset + length):
            page, within = divmod(pos, self.page_size)
            out.append(self.pages.get(page, b'\x00' * self.page_size)[within])
        return bytes(out)

    def write(self, offset: int, data: bytes) -> None:
        for pos, byte in enumerate(data):
            absolute = offset + pos
            page, within = divmod(absolute, self.page_size)
            block = bytearray(self.pages.get(page, b'\x00' * self.page_size))
            block[within] = byte
            self.pages[page] = bytes(block)
        self.high_water = max(self.high_water, offset + len(data))


@dataclass
class Blob:
    blob_id: str
    media: str
    offset: int
    length: int
    uid_generation: int
    rids: list
    encryption: str                      # 'plain' | 'aead'
    key_id: Optional[str] = None
    state: str = 'live'                  # 'live' | 'superseded'
    note: str = ''


class StorageFabric:
    """Locations, blobs, mirrors and physical page overwrite evidence."""

    def __init__(self, lab: 'ErasureLaboratory'):
        self.lab = lab
        self.media: dict[str, Media] = {}
        self.blobs: dict[str, Blob] = {}

    def add_media(self, name: str, page_size: int = 1024,
                  mirrors: Optional[list[str]] = None) -> Media:
        media = Media(name=name, page_size=page_size,
                      mirror_names=list(mirrors or []))
        self.media[name] = media
        for mirror in media.mirror_names:
            self.media[mirror] = Media(name=mirror, page_size=page_size)
        return media

    def _write_everywhere(self, media_name: str, offset: int, data: bytes) -> None:
        host = self.media[media_name]
        if not host.offline:
            host.write(offset, data)
        for mirror_name in host.mirror_names:
            mirror = self.media[mirror_name]
            if not mirror.offline:
                mirror.write(offset, data)

    def _allocate(self, media_name: str, length: int) -> int:
        offset = self.media[media_name].high_water
        if offset % self.media[media_name].page_size:
            offset += self.media[media_name].page_size - (
                offset % self.media[media_name].page_size)
        return offset

    def put_plain_blob(self, blob_id: str, media_name: str,
                       data: bytes, uid_generation: int,
                       rids: list[str]) -> Blob:
        offset = self._allocate(media_name, len(data))
        self._write_everywhere(media_name, offset, data)
        blob = Blob(blob_id, media_name, offset, len(data), uid_generation,
                    list(rids), 'plain')
        self.blobs[blob_id] = blob
        return blob

    def put_encrypted_blob(self, blob_id: str, media_name: str,
                           sealed: dict, key_id: str,
                           uid_generation: int, rids: list[str]) -> Blob:
        data = sealed_dumps(sealed)
        offset = self._allocate(media_name, len(data))
        self._write_everywhere(media_name, offset, data)
        blob = Blob(blob_id, media_name, offset, len(data), uid_generation,
                    list(rids), 'aead', key_id=key_id)
        self.blobs[blob_id] = blob
        return blob

    def read_blob_bytes(self, blob: Blob, media_name: Optional[str] = None):
        target = self.media[media_name or blob.media]
        if target.offline:
            return None
        return target.read(blob.offset, blob.length)

    def overwrite_blob(self, blob: Blob, pattern: bytes) -> dict:
        """Physically overwrite a blob's extent on the host and every mirror."""
        overwritten, failed, skipped = [], [], []
        targets = [blob.media] + list(self.media[blob.media].mirror_names)
        for media_name in targets:
            media = self.media[media_name]
            if media.offline:
                skipped.append(media_name)
                continue
            touched_pages = sorted({
                (pos // media.page_size)
                for pos in range(blob.offset, blob.offset + blob.length)
            })
            for page in touched_pages:
                page_start = page * media.page_size
                start = max(blob.offset, page_start)
                end = min(blob.offset + blob.length,
                          page_start + media.page_size)
                if media.faults_armed and page in media.fault_pages:
                    failed.append({'media': media_name, 'page': page,
                                   'blob_id': blob.blob_id})
                    continue
                fill = (pattern * ((end - start) // len(pattern) + 1))[:end - start]
                media.write(start, fill)
                proof = OverwriteProof(
                    seq=self.lab.next_proof_seq(), media=media_name, page=page,
                    page_offset=start - page_start, length=end - start,
                    pattern_digest=digest(fill), blob_id=blob.blob_id)
                media_overwrites = self.lab.overwrite_proofs.setdefault(
                    media_name, [])
                media_overwrites.append(proof.to_dict())
                overwritten.append(proof.to_dict())
        return {'overwritten': overwritten, 'failed': failed,
                'skipped_mirrors': skipped}

    def reattach(self, media_name: str) -> None:
        self.media[media_name].offline = False

    def locations(self) -> list[str]:
        return sorted(self.media)

    def iter_location_blobs(self, uid_generation: int):
        """Yield (location, blob, raw_bytes) for every attached location."""
        for blob in self.blobs.values():
            if blob.uid_generation != uid_generation:
                continue
            hosts = [blob.media] + list(self.media[blob.media].mirror_names)
            for media_name in hosts:
                media = self.media[media_name]
                if media.offline:
                    continue
                raw = media.read(blob.offset, blob.length)
                yield media_name, blob, raw

    def raw_digest_hits(self, record: PersonalRecord,
                        uid_generation: int) -> list[str]:
        """Locations whose raw pages still expose any encoding of a record.

        Plaintext blobs store canonical JSON (hex-encoded payloads); encrypted
        blobs do not leak plaintext, which is why key destruction is itself a
        valid disposition.
        """
        needles = [record.payload, record.payload.hex().encode('utf-8')]
        hits = []
        for blob in self.blobs.values():
            if blob.uid_generation != uid_generation \
                    or record.rid not in blob.rids or blob.encryption != 'plain':
                continue
            hosts = [blob.media] + list(self.media[blob.media].mirror_names)
            for media_name in hosts:
                media = self.media[media_name]
                if media.offline:
                    continue
                blob_bytes = media.read(blob.offset, blob.length)
                if any(needle in blob_bytes for needle in needles):
                    hits.append(f'{media_name}/{blob.blob_id}')
        return sorted(set(hits))


# --------------------------------------------------------------------------- #
# Data keys and custodian shares
# --------------------------------------------------------------------------- #
@dataclass
class DataKey:
    key_id: str
    generation: int
    material: Optional[bytes]
    status: str = 'active'              # 'active' | 'destroyed'
    threshold: int = 0
    issued_shares: dict = field(default_factory=dict)   # custodian -> share
    presented: dict = field(default_factory=dict)
    lineage: list = field(default_factory=list)


class KeyStore:
    def __init__(self, lab: 'ErasureLaboratory'):
        self.lab = lab
        self.keys: dict[str, DataKey] = {}

    def create_key(self, key_id: str, generation: int) -> DataKey:
        material = self.lab.rng.randbytes(32)
        key = DataKey(key_id=key_id, generation=generation, material=material)
        key.lineage.append({'event': 'created', 'key_id': key_id,
                            'generation': generation,
                            'key_digest': digest(material).hex()})
        self.keys[key_id] = key
        return key

    def split(self, key_id: str, threshold: int, custodians: list[str]) -> None:
        key = self.keys[key_id]
        pieces = split_secret(key.material, threshold, len(custodians),
                              self.lab.rng)
        key.threshold = threshold
        key.issued_shares = {
            custodian: piece for custodian, piece in zip(custodians, pieces)
        }
        key.lineage.append({
            'event': 'shares_minted', 'threshold': threshold,
            'custodians': list(custodians),
            'share_digests': {c: digest(s['data']).hex()
                              for c, s in key.issued_shares.items()},
        })

    def present_share(self, key_id: str, custodian: str) -> dict:
        key = self.keys.get(key_id)
        if key is None:
            return {'decision': 'unknown_key'}
        if key.status == 'destroyed':
            return {'decision': 'late_share_rejected', 'key_id': key_id,
                    'custodian': custodian}
        share = key.issued_shares.get(custodian)
        if share is None:
            return {'decision': 'unknown_custodian'}
        key.presented[custodian] = share
        return {'decision': 'share_accepted', 'key_id': key_id,
                'custodian': custodian,
                'quorum': len(key.presented), 'threshold': key.threshold}

    def can_unlock(self, key_id: str) -> bool:
        key = self.keys[key_id]
        return key.status == 'active' and len(key.presented) >= key.threshold

    def recover_material(self, key_id: str) -> bytes:
        key = self.keys.get(key_id)
        if key is None or key.status != 'active':
            raise ErasureViolation('key_unavailable')
        if len(key.presented) < key.threshold:
            raise ErasureViolation('quorum_not_met')
        return recover_secret(list(key.presented.values()))

    def destroy(self, key_id: str, reason: str, case_id: str) -> dict:
        key = self.keys[key_id]
        destroyed = {
            'key_id': key_id, 'generation': key.generation,
            'key_digest': digest(key.material).hex() if key.material else None,
            'custodian_shares': sorted(key.issued_shares),
            'share_digests': {c: digest(s['data']).hex()
                              for c, s in key.issued_shares.items()},
        }
        key.material = None
        key.status = 'destroyed'
        key.issued_shares = {}
        key.presented = {}
        key.lineage.append({'event': 'destroyed', 'reason': reason,
                            'case_id': case_id,
                            'destroyed_digest': digest(
                                canonical(destroyed)).hex()})
        return destroyed

    def transfer_custody(self, key_id: str, custodian: str,
                         case_id: str) -> None:
        key = self.keys[key_id]
        key.lineage.append({'event': 'custody_transferred',
                            'custodian': custodian, 'case_id': case_id})


# --------------------------------------------------------------------------- #
# Hold orders and erasure requests
# --------------------------------------------------------------------------- #
@dataclass
class HoldOrder:
    hold_id: str
    customer: str
    rids: list[str]
    valid_until: int
    active: bool = True

    def covers(self, rid: str, now: int) -> bool:
        return self.active and rid in self.rids and now <= self.valid_until


@dataclass
class ErasureRequest:
    request_id: str
    requester: str
    permission_token: str
    resource: str
    uid: str
    generation: int
    field_scope: list[str]
    external_locations: list[str]
    ack_deadline: int

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            'request_id', 'requester', 'permission_token', 'resource', 'uid',
            'generation', 'field_scope', 'external_locations',
            'ack_deadline')}


@dataclass
class LedgerEntry:
    seq: int
    case_id: str
    event: str
    payload: dict
    prev_hash: bytes
    entry_hash: bytes

    def to_dict(self) -> dict:
        return {'seq': self.seq, 'case_id': self.case_id, 'event': self.event,
                'payload': self.payload,
                'prev_hash': self.prev_hash.hex(),
                'entry_hash': self.entry_hash.hex()}


class EvidenceLedger:
    """Append-only, tamper-evident evidence chain.

    The chain starts with a genesis anchor so rejected requests (which are
    recorded before a full ErasureCase exists) still bind into one unbroken
    hash sequence.
    """

    GENESIS = b'crdevolve-erasure-evidence-genesis'

    def __init__(self):
        self.entries: list[LedgerEntry] = []
        genesis_hash = digest(self.GENESIS)
        # The genesis entry's own hash equals its content hash; subsequent
        # entries chain from it.
        self.entries.append(LedgerEntry(
            seq=0, case_id='', event='genesis', payload={},
            prev_hash=genesis_hash, entry_hash=genesis_hash))

    def append(self, case_id: str, event: str, payload: dict) -> LedgerEntry:
        prev_hash = self.entries[-1].entry_hash
        body = canonical({'case_id': case_id, 'event': event,
                          'payload': payload})
        entry = LedgerEntry(seq=len(self.entries), case_id=case_id,
                            event=event, payload=payload, prev_hash=prev_hash,
                            entry_hash=digest(prev_hash + body))
        self.entries.append(entry)
        return entry

    def verify(self) -> dict:
        expected_prev = self.entries[0].entry_hash
        for entry in self.entries[1:]:
            body = canonical({'case_id': entry.case_id, 'event': entry.event,
                              'payload': entry.payload})
            expected_hash = digest(expected_prev + body)
            if entry.prev_hash != expected_prev \
                    or entry.entry_hash != expected_hash:
                return {'verified': False, 'broken_at_seq': entry.seq}
            expected_prev = entry.entry_hash
        return {'verified': True, 'entries': len(self.entries) - 1}
    def events(self, case_id: str) -> list[LedgerEntry]:
        return [e for e in self.entries
                if e.case_id == case_id and e.event != 'genesis']


# --------------------------------------------------------------------------- #
# Erasure case and laboratory
# --------------------------------------------------------------------------- #
@dataclass
class ErasureCase:
    case_id: str
    strategy: str
    request: ErasureRequest
    material_generation: str
    state: str = 'opened'
    unwrapped: Optional[list[PersonalRecord]] = None
    receipts: dict = field(default_factory=dict)
    certificates: dict = field(default_factory=dict)
    notifications: list = field(default_factory=list)
    recovery_reports: list = field(default_factory=list)
    remediation_reports: list = field(default_factory=list)
    destroyed_objects: list = field(default_factory=list)
    script: list = field(default_factory=list)
    blocked_reason: Optional[str] = None


class ErasureLaboratory:
    """State machine binding requests, blocks, keys, holds and receipts."""

    def __init__(self, seed: int = 20261126):
        self.seed = seed
        self.rng = random.Random(seed)
        self.clock = 0
        self.fabric = StorageFabric(self)
        self.keys = KeyStore(self)
        self.ledger = EvidenceLedger()
        self.holds: dict[str, HoldOrder] = {}
        self.authority: dict[tuple, str] = {}
        self.resources: dict[str, dict] = {}
        self.records: dict[str, PersonalRecord] = {}
        self.cases: dict[str, ErasureCase] = {}
        self.overwrite_proofs: dict[str, list[OverwriteProof]] = {}
        self._proof_seq = 0

    def tick(self) -> int:
        self.clock += 1
        return self.clock

    def next_proof_seq(self) -> int:
        self._proof_seq += 1
        return self._proof_seq

    # ----- world administration ------------------------------------------- #
    def grant(self, subject: str, resource: str, action: str) -> None:
        self.authority[(subject, resource, action)] = 'granted'

    def register_resource(self, name: str, uid: str, generation: int,
                          status: str = 'live') -> None:
        self.resources[name] = {'uid': uid, 'generation': generation,
                                'status': status}

    def add_hold(self, hold: HoldOrder) -> None:
        self.holds[hold.hold_id] = hold

    def add_record(self, record: PersonalRecord) -> PersonalRecord:
        record.signature = sign_record(record)
        self.records[record.rid] = record
        return record

    def _log(self, case: ErasureCase, event: str, payload: dict) -> dict:
        entry = self.ledger.append(case.case_id, event, payload)
        result = dict(payload)
        result.setdefault('decision', event)
        result['entry_seq'] = entry.seq
        result['entry_hash'] = entry.entry_hash.hex()
        return result

    def _record_action(self, case: ErasureCase, op: str, kwargs: dict,
                       result: dict) -> dict:
        recorded = dict(kwargs)
        recorded.setdefault('case_id', case.case_id)
        case.script.append({'op': op, 'kwargs': recorded,
                            'decision': result['decision']})
        return result

    # ----- request opening and binding ------------------------------------ #
    def open_erasure_request(self, *, case_id: str, strategy: str,
                             request_id: str, requester: str,
                             permission_token: str, resource: str, uid: str,
                             generation: int, field_scope: list[str],
                             external_locations: list[str],
                             ack_deadline: int) -> dict:
        self.tick()
        kwargs = dict(case_id=case_id, strategy=strategy, request_id=request_id,
                      requester=requester, permission_token=permission_token,
                      resource=resource, uid=uid, generation=generation,
                      field_scope=list(field_scope),
                      external_locations=list(external_locations),
                      ack_deadline=ack_deadline)
        request = ErasureRequest(request_id, requester, permission_token,
                                 resource, uid, generation, list(field_scope),
                                 sorted(external_locations), ack_deadline)
        if strategy not in ('crypto_shred', 'rewrite_media'):
            return {'decision': 'unknown_disposition'}
        if self.authority.get((requester, resource, 'erasure')) != 'granted' \
                or permission_token != f'token:{requester}:{resource}':
            return self._deny(case_id, strategy, request, kwargs,
                              'authority_denied')
        current = self.resources.get(resource)
        if current is None or current['uid'] != uid \
                or current['generation'] != generation:
            return self._deny(case_id, strategy, request, kwargs,
                              'uid_generation_mismatch')
        if not field_scope:
            return self._deny(case_id, strategy, request, kwargs,
                              'empty_field_scope')
        scope_records = [self.records.get(rid) for rid in field_scope]
        if any(r is None for r in scope_records):
            return self._deny(case_id, strategy, request, kwargs,
                              'unknown_field_scope')
        if any(r.customer != requester for r in scope_records):
            return self._deny(case_id, strategy, request, kwargs,
                              'scope_outside_requester')
        for hold in self.holds.values():
            if hold.customer != requester and any(
                    hold.covers(rid, self.clock) for rid in field_scope):
                return self._deny(case_id, strategy, request, kwargs,
                                  'hold_scope_conflict')
        known = set(self.fabric.locations())
        declared = set(request.external_locations)
        if not known <= declared:
            return self._deny(case_id, strategy, request, kwargs,
                              'undeclared_copy_location',
                              missing=sorted(known - declared))
        if ack_deadline < self.clock:
            return self._deny(case_id, strategy, request, kwargs,
                              'ack_deadline_in_the_past',
                              now=self.clock, deadline=ack_deadline)
        material_generation = f'{uid}#gen{generation}#' + digest(
            canonical(request.to_dict())).hex()[:16]
        case = ErasureCase(case_id, strategy, request, material_generation)
        self.cases[case_id] = case
        result = self._log(case, 'request_opened', {
            'decision': 'request_opened', 'request': request.to_dict(),
            'strategy': strategy, 'material_generation': material_generation})
        return self._record_action(case, 'open_erasure_request', kwargs, result)

    def _deny(self, case_id, strategy, request, kwargs, decision, **extra):
        probe = ErasureCase(case_id, strategy, request,
                            material_generation='rejected')
        probe.state = 'rejected'
        self.cases.setdefault(case_id, probe)
        clean = {'decision': decision, 'request': request.to_dict(), **extra}
        entry = self.ledger.append(case_id, f'request_{decision}', clean)
        payload = dict(clean)
        payload['entry_seq'] = entry.seq
        payload['entry_hash'] = entry.entry_hash.hex()
        probe.script.append({'op': 'open_erasure_request', 'kwargs': kwargs,
                             'decision': decision})
        return payload

    # ----- shared block workflow ------------------------------------------ #
    def present_custodian_share(self, case_id: str, key_id: str,
                                custodian: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        result = self.keys.present_share(key_id, custodian)
        result = self._log(case, 'custodian_share', result)
        return self._record_action(case, 'present_custodian_share',
                                   dict(key_id=key_id, custodian=custodian),
                                   result)

    def unlock_shared_block(self, case_id: str, blob_id: str = 'block-z') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        blob = self.fabric.blobs[blob_id]
        key_id = blob.key_id
        if not self.keys.can_unlock(key_id):
            result = self._log(case, 'unlock_blocked', {
                'decision': 'quorum_pending', 'key_id': key_id,
                'presented': len(self.keys.keys[key_id].presented),
                'threshold': self.keys.keys[key_id].threshold})
            return self._record_action(case, 'unlock_shared_block',
                                       dict(blob_id=blob_id), result)
        material = self.keys.recover_material(key_id)
        sealed = sealed_loads(self.fabric.read_blob_bytes(blob))
        plaintext = aead_open(material, sealed)
        records = parse_bundle(plaintext)
        case.unwrapped = records
        case.state = 'block_unwrapped'
        result = self._log(case, 'block_unwrapped', {
            'decision': 'block_unwrapped', 'blob_id': blob_id,
            'key_id': key_id, 'rids': [r.rid for r in records],
            'bundle_digest': digest(plaintext).hex()})
        return self._record_action(case, 'unlock_shared_block',
                                   dict(blob_id=blob_id), result)

    def _held_customer(self, case: ErasureCase) -> str:
        customers = {hold.customer for hold in self.holds.values()
                     if hold.customer != case.request.requester and hold.active}
        if len(customers) != 1:
            raise ErasureViolation('ambiguous_held_customer')
        return next(iter(customers))

    def verify_held_records(self, case_id: str, customer: Optional[str] = None) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        if customer is None:
            customer = self._held_customer(case)
        if case.unwrapped is None:
            raise ErasureViolation('block_not_unwrapped')
        held = [r for r in case.unwrapped if r.customer == customer]
        invalid = [r.rid for r in held if not verify_record(r)]
        active_holds = [h.hold_id for h in self.holds.values()
                        if h.customer == customer and h.active]
        if invalid:
            case.blocked_reason = 'held_record_verification_failed'
            result = self._log(case, 'held_records_failed', {
                'decision': 'held_record_verification_failed',
                'customer': customer, 'invalid_rids': invalid,
                'active_holds': active_holds})
            return self._record_action(case, 'verify_held_records',
                                       dict(customer=customer), result)
        case.state = 'held_records_verified'
        result = self._log(case, 'held_records_verified', {
            'decision': 'held_records_verified', 'customer': customer,
            'rids': [r.rid for r in held],
            'record_digests': {r.rid: record_digest(r).hex() for r in held},
            'active_holds': active_holds})
        return self._record_action(case, 'verify_held_records',
                                   dict(customer=customer), result)

    def guard_bulk_erase(self, case_id: str, blob_id: str = 'block-z') -> dict:
        """A whole-block wipe is forbidden while another customer is held."""
        self.tick()
        case = self._require_open_case(case_id)
        blob = self.fabric.blobs[blob_id]
        protected = []
        for rid in blob.rids:
            record = self.records[rid]
            if record.customer == case.request.requester:
                continue
            if any(h.covers(rid, self.clock) for h in self.holds.values()
                   if h.customer == record.customer):
                protected.append(rid)
        decision = ('hold_order_blocks_bulk_erase' if protected
                    else 'bulk_erase_allowed')
        result = self._log(case, 'bulk_erase_guard', {
            'decision': decision, 'blob_id': blob_id,
            'protected_rids': protected})
        return self._record_action(case, 'guard_bulk_erase',
                                   dict(blob_id=blob_id), result)

    # ----- disposition 1: cryptographic shredding ------------------------- #
    def repack_held_records(self, case_id: str,
                            new_key_id: str = 'dek-seal-b') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        self._require_strategy(case, 'crypto_shred')
        if case.state != 'held_records_verified':
            raise ErasureViolation('held_records_not_verified')
        held = [r for r in case.unwrapped
                if r.customer == self._held_customer(case)]
        new_key = self.keys.create_key(new_key_id,
                                       generation=case.request.generation)
        self.keys.split(new_key_id, 2, ['custodian-b1', 'custodian-b2'])
        sealed = aead_seal(new_key.material, bundle_records(held),
                           canonical({'case_id': case_id,
                                      'material_generation':
                                          case.material_generation}),
                           self.rng)
        if 'media-seal' not in self.fabric.media:
            self.fabric.add_media('media-seal')
        blob = self.fabric.put_encrypted_blob(
            'seal-vault-b', 'media-seal', sealed, new_key_id,
            case.request.generation, [r.rid for r in held])
        new_key.lineage.append({
            'event': 'rewrap', 'case_id': case_id,
            'source_key': 'dek-z-old', 'vault_blob': blob.blob_id,
            'rids': [r.rid for r in held],
            'material_generation': case.material_generation})
        case.state = 'held_repacked'
        result = self._log(case, 'held_records_repacked', {
            'decision': 'held_records_repacked', 'new_key_id': new_key_id,
            'vault_blob': blob.blob_id, 'rids': [r.rid for r in held],
            'ciphertext_digest': digest(canonical(sealed)).hex()})
        return self._record_action(case, 'repack_held_records',
                                   dict(new_key_id=new_key_id), result)

    def crypto_shred_shared_block(self, case_id: str,
                                  key_id: str = 'dek-z-old') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        self._require_strategy(case, 'crypto_shred')
        if case.state != 'held_repacked':
            raise ErasureViolation('held_records_not_repacked')
        destroyed = self.keys.destroy(key_id, 'erasure_case', case_id)
        case.destroyed_objects.append({'kind': 'data_key', **destroyed})
        case.state = 'key_destroyed'
        result = self._log(case, 'shared_key_destroyed', {
            'decision': 'shared_key_destroyed', 'destroyed': destroyed,
            'blob_id': 'block-z',
            'residual_ciphertext_locations':
                ['media-backup', 'media-offsite']})
        return self._record_action(case, 'crypto_shred_shared_block',
                                   dict(key_id=key_id), result)

    # ----- disposition 2: controlled media rewrite ------------------------ #
    def migrate_held_records(self, case_id: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        self._require_strategy(case, 'rewrite_media')
        if case.state != 'held_records_verified':
            raise ErasureViolation('held_records_not_verified')
        held = [r for r in case.unwrapped
                if r.customer == self._held_customer(case)]
        original_bytes = bundle_records(held)
        key = self.keys.keys['dek-z-old']
        sealed = aead_seal(key.material, original_bytes,
                           canonical({'case_id': case_id, 'format': 'original',
                                      'material_generation':
                                          case.material_generation}),
                           self.rng)
        if 'media-archive' not in self.fabric.media:
            self.fabric.add_media('media-archive')
        blob = self.fabric.put_encrypted_blob(
            'archive-b-migrated', 'media-archive', sealed, 'dek-z-old',
            case.request.generation, [r.rid for r in held])
        self.keys.transfer_custody('dek-z-old', self._held_customer(case),
                                   case_id)
        case.state = 'held_migrated'
        result = self._log(case, 'held_records_migrated', {
            'decision': 'held_records_migrated', 'archive_blob': blob.blob_id,
            'retained_key_id': 'dek-z-old',
            'original_bundle_digest': digest(original_bytes).hex(),
            'signature_chain_preserved': True,
            'rids': [r.rid for r in held]})
        return self._record_action(case, 'migrate_held_records', {}, result)

    def overwrite_shared_block_media(self, case_id: str,
                                     blob_id: str = 'block-z') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        self._require_strategy(case, 'rewrite_media')
        if case.state != 'held_migrated':
            raise ErasureViolation('held_records_not_migrated')
        blob = self.fabric.blobs[blob_id]
        pattern = self.rng.randbytes(64)
        outcome = self.fabric.overwrite_blob(blob, pattern)
        if outcome['failed']:
            case.blocked_reason = 'overwrite_failed'
            result = self._log(case, 'media_overwrite_failed', {
                'decision': 'overwrite_failed', **outcome,
                'pattern_digest': digest(pattern).hex()})
            return self._record_action(case,
                                       'overwrite_shared_block_media',
                                       dict(blob_id=blob_id), result)
        if outcome['skipped_mirrors']:
            case.blocked_reason = 'offline_copy_unverified'
            result = self._log(case, 'media_overwrite_incomplete', {
                'decision': 'offline_copy_unverified', **outcome,
                'pattern_digest': digest(pattern).hex()})
            return self._record_action(case,
                                       'overwrite_shared_block_media',
                                       dict(blob_id=blob_id), result)
        case.destroyed_objects.append(
            {'kind': 'physical_pages', 'blob_id': blob_id,
             'overwrite_proofs': outcome['overwritten']})
        blob.state = 'superseded'
        case.state = 'media_rewritten'
        result = self._log(case, 'media_rewritten', {
            'decision': 'media_rewritten', **outcome,
            'pattern_digest': digest(pattern).hex()})
        return self._record_action(case, 'overwrite_shared_block_media',
                                   dict(blob_id=blob_id), result)

    def retry_media_overwrite(self, case_id: str,
                              blob_id: str = 'block-z') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        blob = self.fabric.blobs[blob_id]
        pattern = self.rng.randbytes(64)
        outcome = self.fabric.overwrite_blob(blob, pattern)
        if outcome['failed'] or outcome['skipped_mirrors']:
            result = self._log(case, 'media_retry_failed', {
                'decision': 'overwrite_failed' if outcome['failed']
                else 'offline_copy_unverified', **outcome})
            return self._record_action(case, 'retry_media_overwrite',
                                       dict(blob_id=blob_id), result)
        case.destroyed_objects.append(
            {'kind': 'physical_pages', 'blob_id': blob_id,
             'overwrite_proofs': outcome['overwritten'], 'retry': True})
        blob.state = 'superseded'
        case.state = 'media_rewritten'
        case.blocked_reason = None
        result = self._log(case, 'media_rewritten_retry', {
            'decision': 'media_rewritten', **outcome})
        return self._record_action(case, 'retry_media_overwrite',
                                   dict(blob_id=blob_id), result)

    # ----- plaintext copies: split, never bulk-wipe ----------------------- #
    def erase_requester_plaintext(self, case_id: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        requester = case.request.requester
        scope = set(case.request.field_scope)
        all_proofs, split_blobs = [], []
        for blob_id, blob in list(self.fabric.blobs.items()):
            if blob.encryption != 'plain' or blob.state != 'live' \
                    or blob.uid_generation != case.request.generation:
                continue
            raw = self.fabric.read_blob_bytes(blob)
            records = parse_bundle(raw)
            if not any(r.rid in scope for r in records):
                continue
            pattern = self.rng.randbytes(64)
            outcome = self.fabric.overwrite_blob(blob, pattern)
            all_proofs.extend(outcome['overwritten'])
            if outcome['failed'] or outcome['skipped_mirrors']:
                result = self._log(case, 'plaintext_erase_failed', {
                    'decision': 'overwrite_failed' if outcome['failed']
                    else 'offline_copy_unverified', 'blob_id': blob_id,
                    **outcome})
                return self._record_action(case,
                                           'erase_requester_plaintext', {},
                                           result)
            kept = [r for r in records if r.rid not in scope]
            new_data = bundle_records(kept)
            new_blob = self.fabric.put_plain_blob(
                blob_id + '-split', blob.media, new_data,
                case.request.generation, [r.rid for r in kept])
            blob.state = 'superseded'
            split_blobs.append({'from': blob_id, 'to': new_blob.blob_id,
                                'removed_rids': sorted(scope),
                                'kept_rids': [r.rid for r in kept]})
        case.destroyed_objects.append(
            {'kind': 'physical_pages', 'blob_id': 'plaintext_locations',
             'overwrite_proofs': all_proofs})
        result = self._log(case, 'plaintext_copies_split', {
            'decision': 'plaintext_copies_split',
            'split_blobs': split_blobs,
            'overwrite_count': len(all_proofs)})
        return self._record_action(case, 'erase_requester_plaintext', {},
                                   result)

    # ----- external receipts ---------------------------------------------- #
    def record_external_receipt(self, case_id: str, location: str,
                                material_generation: Optional[str] = None,
                                status: str = 'ok') -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        if material_generation is None:
            material_generation = case.material_generation
        if material_generation != case.material_generation:
            result = self._log(case, 'receipt_rejected', {
                'decision': 'receipt_generation_mismatch', 'location': location,
                'expected': case.material_generation,
                'received': material_generation})
            return self._record_action(case, 'record_external_receipt',
                                       dict(location=location,
                                            material_generation=
                                                material_generation,
                                            status=status), result)
        if self.clock > case.request.ack_deadline:
            result = self._log(case, 'receipt_rejected', {
                'decision': 'receipt_deadline_breach', 'location': location,
                'now': self.clock, 'deadline': case.request.ack_deadline})
            return self._record_action(case, 'record_external_receipt',
                                       dict(location=location, status=status),
                                       result)
        receipt = {'location': location, 'status': status,
                   'material_generation': material_generation,
                   'received_at_tick': self.clock,
                   'receipt_digest': digest(canonical({
                       'location': location, 'status': status,
                       'material_generation': material_generation})).hex()}
        case.receipts[location] = receipt
        result = self._log(case, 'external_receipt_recorded', {
            'decision': 'external_receipt_recorded', **receipt})
        return self._record_action(case, 'record_external_receipt',
                                   dict(location=location,
                                        material_generation=
                                        material_generation, status=status),
                                   result)

    # ----- recovery testing ------------------------------------------------ #
    def run_recovery_test(self, case_id: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        gen = case.request.generation
        requester = case.request.requester
        recoverable: dict[str, list[str]] = {}
        for location, blob, raw in self.fabric.iter_location_blobs(gen):
            records = self._recover_records(blob, raw)
            for record in records:
                recoverable.setdefault(record.rid, []).append(
                    f'{location}/{blob.blob_id}')
        raw_hits = {}
        for rid in case.request.field_scope:
            hits = self.fabric.raw_digest_hits(self.records[rid], gen)
            if hits:
                raw_hits[rid] = hits
        held_customers = {
            self.records[rid].customer
            for hold in self.holds.values()
            for rid in hold.rids
            if hold.active and self._in_generation(self.records[rid], gen)}
        a_rids = [r.rid for r in self.records.values()
                  if r.customer == requester and self._in_generation(r, gen)]
        b_records = [r for r in self.records.values()
                     if r.customer in held_customers
                     and self._in_generation(r, gen)]
        a_recoverable = sorted({rid for rid in a_rids
                                if rid in recoverable or rid in raw_hits})
        b_found = {rid: locs for rid, locs in recoverable.items()
                   if self.records[rid].customer in held_customers}
        b_verified = all(
            rid in b_found and verify_record(self.records[rid])
            for rid in [r.rid for r in b_records])
        report = {
            'decision': 'recovery_test_completed',
            'material_generation': case.material_generation,
            'scanned_locations': sorted({
                loc for loc, _, _ in self.fabric.iter_location_blobs(gen)}),
            'recoverable_rids': {k: sorted(v) for k, v in
                                 recoverable.items()},
            'raw_digest_hits': raw_hits,
            'requester_still_recoverable': a_recoverable,
            'requester_erasure_verified': not a_recoverable,
            'held_customer_verified': b_verified,
            'held_customer_rids': sorted(b_found),
        }
        result = self._log(case, 'recovery_test', report)
        case.recovery_reports.append(result)
        return self._record_action(case, 'run_recovery_test', {}, result)

    def _in_generation(self, record: PersonalRecord, gen: int) -> bool:
        return any(blob.uid_generation == gen and record.rid in blob.rids
                   for blob in self.fabric.blobs.values())

    def _recover_records(self, blob: Blob, raw: bytes) -> list[PersonalRecord]:
        if blob.encryption == 'plain':
            try:
                return parse_bundle(raw)
            except (ValueError, UnicodeDecodeError, ErasureViolation):
                return []
        key = self.keys.keys.get(blob.key_id)
        if key is None or key.status == 'destroyed' or key.material is None:
            return []
        try:
            sealed = sealed_loads(raw)
            return parse_bundle(aead_open(key.material, sealed))
        except (ValueError, UnicodeDecodeError, ErasureViolation):
            return []

    # ----- certificates ---------------------------------------------------- #
    def issue_erasure_certificates(self, case_id: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        held_customer = self._held_customer(case)
        if case.blocked_reason:
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': case.blocked_reason})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        if not case.recovery_reports:
            raise ErasureViolation('recovery_test_required')
        latest = case.recovery_reports[-1]
        if not latest['requester_erasure_verified']:
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': 'requester_still_recoverable',
                'rids': latest['requester_still_recoverable']})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        if not latest['held_customer_verified']:
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': 'held_customer_unverified'})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        missing = [loc for loc in case.request.external_locations
                   if loc not in case.receipts]
        if missing:
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': 'external_receipt_missing', 'locations': missing})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        if case.strategy == 'rewrite_media' and case.state != 'media_rewritten':
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': 'media_rewrite_incomplete'})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        if case.strategy == 'crypto_shred' and case.state != 'key_destroyed':
            result = self._log(case, 'certificate_blocked', {
                'decision': 'certificate_blocked',
                'reason': 'key_not_destroyed'})
            return self._record_action(case, 'issue_erasure_certificates', {},
                                       result)
        erasure_cert = {
            'cert_type': 'erasure_certificate',
            'case_id': case_id,
            'request_id': case.request.request_id,
            'requester': case.request.requester,
            'resource': case.request.resource, 'uid': case.request.uid,
            'generation': case.request.generation,
            'field_scope': list(case.request.field_scope),
            'strategy': case.strategy,
            'material_generation': case.material_generation,
            'destroyed_objects': case.destroyed_objects,
            'receipts': [case.receipts[l] for l in
                         sorted(case.receipts)],
            'recovery_report_seq': latest['entry_seq'],
            'issued_at_tick': self.clock,
        }
        erasure_cert['cert_hash'] = hmac.new(
            AUDITOR_KEY, canonical(erasure_cert),
            hashlib.sha256).hexdigest()
        if case.strategy == 'crypto_shred':
            held_cert = {
                'cert_type': 'seal_certificate',
                'case_id': case_id, 'customer': held_customer,
                'new_key_id': 'dek-seal-b', 'vault_blob': 'seal-vault-b',
                'key_chain': self.keys.keys['dek-seal-b'].lineage,
                'material_generation': case.material_generation,
                'rids': latest['held_customer_rids'],
                'issued_at_tick': self.clock}
        else:
            held_cert = {
                'cert_type': 'migration_certificate',
                'case_id': case_id, 'customer': held_customer,
                'retained_key_id': 'dek-z-old',
                'archive_blob': 'archive-b-migrated',
                'key_chain': self.keys.keys['dek-z-old'].lineage,
                'original_format_preserved': True,
                'material_generation': case.material_generation,
                'rids': latest['held_customer_rids'],
                'issued_at_tick': self.clock}
        held_cert['cert_hash'] = hmac.new(
            AUDITOR_KEY, canonical(held_cert), hashlib.sha256).hexdigest()
        case.certificates = {'erasure': erasure_cert, 'held': held_cert}
        case.state = 'certified'
        recipients = [case.request.requester, held_customer, 'auditor']
        case.notifications.append({'tick': self.clock,
                                   'recipients': list(recipients),
                                   'cert_hashes': [erasure_cert['cert_hash'],
                                                   held_cert['cert_hash']]})
        result = self._log(case, 'certificates_issued', {
            'decision': 'certificates_issued',
            'erasure_certificate': erasure_cert,
            'held_certificate': held_cert,
            'recipients': recipients})
        return self._record_action(case, 'issue_erasure_certificates', {},
                                   result)

    # ----- post-certificate discovery and remediation --------------------- #
    def reattach_backup(self, case_id: str, media_name: str) -> dict:
        self.tick()
        case = self._require_open_case(case_id)
        self.fabric.reattach(media_name)
        result = self._log(case, 'backup_reattached', {
            'decision': 'backup_reattached', 'media': media_name})
        return self._record_action(case, 'reattach_backup',
                                   dict(media_name=media_name), result)

    def discover_missed_copy(self, case_id: str, blob_id: str) -> dict:
        """A missed copy can only be remediated, never used to rewrite history."""
        self.tick()
        case = self._require_open_case(case_id)
        blob = self.fabric.blobs[blob_id]
        scope = set(case.request.field_scope)
        before = self._snapshot_certificates(case)
        if case.strategy == 'crypto_shred':
            key = self.keys.keys[blob.key_id]
            if key.status == 'destroyed':
                disposition = 'inert_ciphertext_no_active_key'
                proofs = []
            else:
                outcome = self.fabric.overwrite_blob(
                    blob, self.rng.randbytes(64))
                proofs = outcome['overwritten']
                disposition = 'physical_overwrite'
        else:
            outcome = self.fabric.overwrite_blob(blob,
                                                 self.rng.randbytes(64))
            proofs = outcome['overwritten']
            disposition = 'physical_overwrite'
        report = self.run_recovery_test(case_id)
        remediation = {
            'remediation_id': f'rem-{len(case.remediation_reports) + 1}',
            'case_id': case_id, 'missed_blob': blob_id,
            'disposition': disposition, 'overwrite_proofs': proofs,
            'recovery_after': {
                'requester_erasure_verified':
                    report['requester_erasure_verified'],
                'requester_still_recoverable':
                    report['requester_still_recoverable']},
            'original_erasure_cert_hash':
                case.certificates.get('erasure', {}).get('cert_hash'),
            'material_generation': case.material_generation,
            'tick': self.clock}
        case.remediation_reports.append(remediation)
        recipients = list(case.notifications[-1]['recipients']) \
            if case.notifications else ['auditor']
        case.notifications.append({'tick': self.clock,
                                   'recipients': recipients,
                                   'remediation_id':
                                       remediation['remediation_id']})
        after = self._snapshot_certificates(case)
        result = self._log(case, 'missed_copy_remediated', {
            'decision': 'missed_copy_remediated', 'remediation': remediation,
            'notified_recipients': recipients,
            'original_reports_unchanged': before == after})
        return self._record_action(case, 'discover_missed_copy',
                                   dict(blob_id=blob_id), result)

    @staticmethod
    def _snapshot_certificates(case: ErasureCase):
        return canonical(case.certificates)

    # ----- evidence export and replay ------------------------------------- #
    def export_case(self, case_id: str) -> dict:
        case = self.cases[case_id]
        return {
            'seed': self.seed,
            'request': case.request.to_dict(),
            'strategy': case.strategy,
            'material_generation': case.material_generation,
            'state': case.state,
            'key_lineage': {k: v.lineage for k, v in self.keys.keys.items()},
            'holds': {h: v.__dict__ for h, v in self.holds.items()},
            'receipts': case.receipts,
            'destroyed_objects': case.destroyed_objects,
            'overwrite_proofs': {m: list(proofs) for m, proofs in
                                 self.overwrite_proofs.items()},
            'recovery_reports': case.recovery_reports,
            'certificates': case.certificates,
            'remediation_reports': case.remediation_reports,
            'notifications': case.notifications,
            'ledger': [e.to_dict() for e in self.ledger.events(case_id)],
            'script': case.script,
        }

    def run_script(self, script: list[dict]) -> list[dict]:
        decisions = []
        for step in script:
            method = getattr(self, step['op'])
            decisions.append(method(**step['kwargs']))
        return decisions

    # ----- internals ------------------------------------------------------- #
    def _require_open_case(self, case_id: str) -> ErasureCase:
        case = self.cases.get(case_id)
        if case is None or case.state == 'rejected':
            raise ErasureViolation('unknown_case')
        return case

    @staticmethod
    def _require_strategy(case: ErasureCase, strategy: str) -> None:
        if case.strategy != strategy:
            raise ErasureViolation('strategy_mismatch')


# --------------------------------------------------------------------------- #
# Reference world: resource R / uid u1, A's four records, B's seven held
# records, shared backup block Z sealed under one old data key with a mirror.
# --------------------------------------------------------------------------- #
def build_shared_block_world(seed: int = 20261126, *,
                             tamper_b_in_z: bool = False,
                             fault_pages: Optional[dict] = None,
                             ack_deadline: int = 200) -> ErasureLaboratory:
    lab = ErasureLaboratory(seed)
    lab.grant('customer-A', 'R', 'erasure')
    lab.register_resource('R', 'u1', generation=1)

    lab.fabric.add_media('media-primary')
    lab.fabric.add_media('media-checkpoint')
    lab.fabric.add_media('media-effects')
    lab.fabric.add_media('media-backup', mirrors=['media-offsite'])
    # Seal-vault and archive media are provisioned on demand by the
    # disposition workflow, so they cannot be declared as copy locations yet.

    records = []
    for i in range(1, 5):
        records.append(lab.add_record(PersonalRecord(
            rid=f'a-{i}', customer='customer-A', field=f'private-{i}',
            payload=f'A-personal-record-{i}'.encode())))
    for i in range(1, 8):
        records.append(lab.add_record(PersonalRecord(
            rid=f'b-{i}', customer='customer-B', field=f'held-{i}',
            payload=f'B-preserved-record-{i}'.encode())))
    lab.add_hold(HoldOrder(
        hold_id='hold-B-001', customer='customer-B',
        rids=[f'b-{i}' for i in range(1, 8)], valid_until=10_000))

    old_key = lab.keys.create_key('dek-z-old', generation=1)
    lab.keys.split('dek-z-old', 2,
                   ['custodian-1', 'custodian-2', 'custodian-3'])

    full_bundle = bundle_records(records)
    rids = [r.rid for r in records]
    lab.fabric.put_plain_blob('blob-primary', 'media-primary', full_bundle,
                              uid_generation=1, rids=rids)
    lab.fabric.put_plain_blob('blob-checkpoint', 'media-checkpoint',
                              full_bundle, uid_generation=1, rids=rids)
    lab.fabric.put_plain_blob('blob-effects', 'media-effects', full_bundle,
                              uid_generation=1, rids=rids)

    z_bundle = full_bundle
    if tamper_b_in_z:
        tampered = [PersonalRecord(**r.__dict__) for r in records]
        target = next(r for r in tampered if r.rid == 'b-3')
        target.payload = bytes([target.payload[0] ^ 0x01]) + target.payload[1:]
        target.signature = b''
        z_bundle = bundle_records(tampered)
    sealed_z = aead_seal(old_key.material, z_bundle,
                         canonical({'block': 'Z', 'generation': 1}), lab.rng)
    lab.fabric.put_encrypted_blob('block-z', 'media-backup', sealed_z,
                                  'dek-z-old', uid_generation=1, rids=rids)
    # Keep an untouched serialization of block Z so tests can model a backup
    # tape that was detached before the erasure window and re-imported later.
    lab.z_original_envelope = sealed_dumps(sealed_z)
    lab.z_original_rids = list(rids)

    if fault_pages:
        for media_name, pages in fault_pages.items():
            lab.fabric.media[media_name].fault_pages = set(pages)

    # The offsite mirror is taken offline after the block has been mirrored.
    lab.fabric.media['media-offsite'].offline = True
    lab.ack_deadline = ack_deadline
    return lab


def open_standard_request(lab: ErasureLaboratory, case_id: str,
                          strategy: str, *,
                          ack_deadline: Optional[int] = None,
                          external_locations: Optional[list[str]] = None,
                          **overrides) -> dict:
    locations = external_locations or [
        'media-primary', 'media-checkpoint', 'media-effects',
        'media-backup', 'media-offsite']
    params = dict(case_id=case_id, strategy=strategy,
                  request_id=f'req-{case_id}', requester='customer-A',
                  permission_token='token:customer-A:R', resource='R',
                  uid='u1', generation=1,
                  field_scope=[f'a-{i}' for i in range(1, 5)],
                  external_locations=locations,
                  ack_deadline=(getattr(lab, 'ack_deadline', 200)
                                if ack_deadline is None else ack_deadline))
    params.update(overrides)
    return lab.open_erasure_request(**params)
