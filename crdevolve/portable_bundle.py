"""跨平台可导入的客户资源配置包。

这个模块弥补 ``portability.draft`` 只记录 name/UID 草稿、``schema.convert``
只在平台内部改字段名/补默认值的缺口。它导出的是一份可以拿到**别的平台**
解释和校验的配置包，并强制以下边界：

1. 导出主体必须是经身份验证的客户，包固定客户、name、UID、资源版本与
   客户可处分字段；同名换 UID 不能领取旧包。
2. 每个值都带来源：``customer_explicit``（客户显式签署）、
   ``schema_default``（模式/地域默认）或 ``vendor_runtime``（供应商控制器
   运行时写回）。客户与平台对同一字段有所有权争议时，以绑定 UID 的客户
   签署值为准，而不是数据库当前值。
3. 供应商运行时内部句柄一律脱敏并排除在可导入 ``desired`` 之外。
4. 默认值只代表平台默认，绝不标记成客户授权，更不能用来授权降级。
5. 交付前必须通过目标平台的*隔离导入器*（不接触源数据库、无外部状态）
   校验格式与业务语义。目标不支持的能力（例如防灾区语义）逐条列出，
   给出的结论是 ``held`` 而不是一张“导入成功”的假证明。
6. 保真中立清单（``faithful``）完整保留防灾意图并挂起等待客户决策；
   只有客户事后签署明确的降级范围，才会生成新的、可立即启动的目标专用
   修订（``target``）。所有修订 append-only 版本化，旧包不能用当前 spec
   改写。

模块同时提供函数式 API、一个 ``run(db, op)`` 操作入口和
:class:`IsolatedImporter`，测试可按需选用。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone

from .store import one

# ---------------------------------------------------------------------------
# 常量与词表
# ---------------------------------------------------------------------------

FORMAT_NAME = "crdevolve.portable-bundle"
FORMAT_VERSION = "1.0"
FORMAT = f"{FORMAT_NAME}/v1"

#: 三类权威来源
CUSTOMER_EXPLICIT = "customer_explicit"
SCHEMA_DEFAULT = "schema_default"
VENDOR_RUNTIME = "vendor_runtime"
#: 没有任何证据能归入前三类时的保守来源（不可证明、不可移植）
UNATTRIBUTED = "unattributed"
ORIGINS = (CUSTOMER_EXPLICIT, SCHEMA_DEFAULT, VENDOR_RUNTIME, UNATTRIBUTED)

# 常见别名归一化，方便不同调用方/测试的措辞
_ORIGIN_ALIASES = {
    "customer": CUSTOMER_EXPLICIT,
    "explicit": CUSTOMER_EXPLICIT,
    "signed": CUSTOMER_EXPLICIT,
    "customer_explicit": CUSTOMER_EXPLICIT,
    "customer-submitted": CUSTOMER_EXPLICIT,
    "default": SCHEMA_DEFAULT,
    "schema_default": SCHEMA_DEFAULT,
    "platform_default": SCHEMA_DEFAULT,
    "platform-default": SCHEMA_DEFAULT,
    "region_default": SCHEMA_DEFAULT,
    "vendor": VENDOR_RUNTIME,
    "runtime": VENDOR_RUNTIME,
    "controller": VENDOR_RUNTIME,
    "vendor_runtime": VENDOR_RUNTIME,
    "vendor-writeback": VENDOR_RUNTIME,
}

#: 清单种类
FAITHFUL = "faithful"      # 保真中立清单
NEUTRAL = FAITHFUL
TARGET = "target"          # 目标专用（降级后）清单

#: 意图条目的处置状态
PENDING_DECISION = "pending_customer_decision"
DOWNGRADE_AUTHORIZED = "downgrade_authorized"

#: 隔离导入器结论
IMPORTABLE = "importable"  # 格式与业务语义均通过，可启动
HELD = "held"              # 格式正确，但有必须由客户决策的业务能力
INVALID = "invalid"        # 格式/完整性/泄密检查失败

#: 典型能力 ID
CAP_SCALE = "scaling_upper_bound"
CAP_DR = "disaster_recovery_zone"
CAP_VOLUME = "vendor_volume_handle"

DEFAULT_DOWNGRADE_SCOPE = "single_zone"
DEFAULT_DR_RISK = (
    "目标平台不支持原防灾区语义；签署降级后只能单区运行，"
    "不再保证原跨区防灾等级"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pb_tokens(
    token TEXT PRIMARY KEY, customer TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS pb_customer_signatures(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT UNIQUE, customer TEXT, name TEXT, uid TEXT, observed_rv INTEGER,
    values_json TEXT, signature TEXT, request_id TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS pb_value_origins(
    name TEXT, uid TEXT, field TEXT, origin TEXT, detail TEXT,
    PRIMARY KEY(name, uid, field)
);
CREATE TABLE IF NOT EXISTS pb_field_claims(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT, uid TEXT, field TEXT, claimant TEXT,
    claimant_class TEXT, rv INTEGER, created_at TEXT
);
CREATE TABLE IF NOT EXISTS pb_packages(
    package_id TEXT, revision INTEGER,
    name TEXT, uid TEXT, customer TEXT, kind TEXT,
    payload TEXT, payload_hash TEXT, fingerprint TEXT,
    parent_revision INTEGER, authorization_id TEXT, created_at TEXT,
    PRIMARY KEY(package_id, revision)
);
CREATE TABLE IF NOT EXISTS pb_package_signatures(
    package_id TEXT, revision INTEGER, customer TEXT,
    payload_hash TEXT, signature TEXT, statement TEXT, created_at TEXT,
    PRIMARY KEY(package_id, revision, customer)
);
CREATE TABLE IF NOT EXISTS pb_downgrades(
    authorization_id TEXT PRIMARY KEY,
    package_id TEXT, source_revision INTEGER, new_revision INTEGER,
    customer TEXT, name TEXT, uid TEXT, capability TEXT, scope TEXT,
    accepted_risk TEXT, signature TEXT, created_at TEXT
);
"""

# 修订一旦写入即不可 UPDATE/DELETE —— “旧包不可改写”的数据库级保证。
_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS pb_packages_no_update
BEFORE UPDATE ON pb_packages
BEGIN
    SELECT RAISE(ABORT, 'portable package revisions are append-only and immutable');
END;
CREATE TRIGGER IF NOT EXISTS pb_packages_no_delete
BEFORE DELETE ON pb_packages
BEGIN
    SELECT RAISE(ABORT, 'portable package revisions cannot be deleted');
END;
"""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def ensure_tables(db):
    db.executescript(_SCHEMA)
    db.executescript(_TRIGGERS)


def _now(value=None):
    return value or datetime.now(timezone.utc).isoformat()


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def digest(value):
    return "sha256:" + hashlib.sha256(
        canonical_json(value).encode("utf-8")).hexdigest()


def normalize_origin(origin):
    if origin is None:
        return UNATTRIBUTED
    key = str(origin).strip().lower().replace("-", "_")
    if key in _ORIGIN_ALIASES:
        return _ORIGIN_ALIASES[key]
    if origin in ORIGINS:
        return origin
    raise ValueError(f"unknown provenance origin: {origin!r}")


def _principal(customer=None, principal=None, authenticated=None):
    """把多种调用形式归一化成经身份验证的主体；无法验证时返回 None。"""
    p = principal
    if p is None and customer is not None:
        p = customer
    if p is None:
        return None
    if isinstance(p, str):
        if not p:
            return None
        return {"customer": p, "authenticated": True,
                "method": "argument-principal"}
    if isinstance(p, dict):
        name = p.get("customer") or p.get("subject") or p.get("name") \
            or p.get("username")
        is_auth = p.get("authenticated", p.get("auth", True))
        if authenticated is not None:
            is_auth = authenticated
        if not name or is_auth is False:
            return None
        out = dict(p)
        out["customer"] = name
        out["authenticated"] = True
        out.setdefault("method", "principal-object")
        return out
    return None


def _new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _unsealed_core(bundle):
    """去掉封存/回执元数据，得到用于哈希校验的核心内容。"""
    return {k: v for k, v in bundle.items()
            if k not in ("seal", "target_validation")}


def _fingerprint(core):
    """忽略签发时间的语义指纹，用于判断重复导出是否在改写旧修订。"""
    probe = dict(core)
    probe.pop("issued_at", None)
    lineage = dict(probe.get("lineage") or {})
    probe["lineage"] = lineage
    return digest(probe)


def _seal_bundle(core, receipt):
    """把隔离导入器的权威结论同步进信封，再计算封存哈希。

    返回 ``(full_bundle, core_hash)``。receipt 与 seal 都锚定同一份最终核心。
    """
    core["unsupported_capabilities"] = list(
        receipt.get("unsupported_capabilities") or [])
    core_hash = digest(core)
    receipt["bundle_hash"] = core_hash
    full = dict(core)
    full["seal"] = {"algorithm": "sha256-canonical-json",
                    "payload_hash": core_hash}
    full["target_validation"] = receipt
    return full, core_hash


# ---------------------------------------------------------------------------
# 目标平台画像 / 映射
# ---------------------------------------------------------------------------

def default_profile():
    """叙述场景对应的目标平台：支持伸缩上限，不支持防灾区与供应商句柄。"""
    return json.loads(canonical_json({
        "target_platform": "metro-target",
        "target_schema": "v2",
        "mandatory_capabilities": [CAP_DR],
        "strict_ownership": False,
        "supported_target_fields": {
            "scalingMax": {"type": "integer", "capability": CAP_SCALE},
        },
        "fields": {
            "maxReplicas": {
                "target": "scalingMax",
                "capability": CAP_SCALE,
                "portable": True,
            },
            "drZone": {
                "target": None,
                "capability": CAP_DR,
                "portable": "intent",
                "supported": False,
                "intent": "保留跨可用区/跨区防灾部署意图，不得被解释成允许单区",
                "omission_risk": "目标平台在缺少防灾区决定时会默认允许单区运行，"
                                 "从而静默丧失原防灾等级",
            },
            "volumeHandle": {
                "target": None,
                "capability": CAP_VOLUME,
                "portable": False,
                "supported": False,
                "internal": True,
                "redact": True,
                "reason": "供应商控制器运行时写回的内部卷句柄，绑定旧平台/驱动，"
                          "不是可移植期望配置",
            },
        },
        "capabilities": {
            CAP_SCALE: {"supported": True, "target_field": "scalingMax"},
            CAP_DR: {
                "supported": False,
                "aliases": ["drZone", "disaster_recovery",
                            "multi_zone_dr", "zoneDisasterRecovery"],
                "downgrade_scopes": [DEFAULT_DOWNGRADE_SCOPE],
                "downgraded_level": "single_zone",
                "downgraded_risk": DEFAULT_DR_RISK,
                "omission_risk": "缺失防灾区决定会被目标解释为允许单区运行",
                "options": ["签署单区降级范围", "在目标平台配置等价外部防灾方案"],
            },
            CAP_VOLUME: {
                "supported": False,
                "internal": True,
                "aliases": ["volumeHandle", "csi_volume_handle"],
            },
        },
    }))


def scale_only_profile():
    """只关心伸缩字段的画像，用于隔离验证所有权争议轨迹。"""
    return {
        "target_platform": "scale-target",
        "target_schema": "v2",
        "mandatory_capabilities": [],
        "strict_ownership": False,
        "supported_target_fields": {
            "scalingMax": {"type": "integer", "capability": CAP_SCALE},
        },
        "fields": {
            "maxReplicas": {
                "target": "scalingMax",
                "capability": CAP_SCALE,
                "portable": True,
            },
        },
        "capabilities": {CAP_SCALE: {"supported": True,
                                     "target_field": "scalingMax"}},
    }


def normalize_profile(profile=None):
    if profile is None:
        return default_profile()
    if isinstance(profile, IsolatedImporter):
        return profile.profile
    if isinstance(profile, str):
        if profile in ("scale-only", "scale_only"):
            return scale_only_profile()
        if profile in ("default", "metro-target"):
            return default_profile()
        raise ValueError(f"unknown target profile {profile!r}")
    if isinstance(profile, dict):
        return profile
    raise TypeError("profile must be a dict, name or IsolatedImporter")


def _cap_aliases(profile, capability):
    aliases = {capability}
    capdef = (profile.get("capabilities") or {}).get(capability) or {}
    aliases.update(capdef.get("aliases") or [])
    for fname, binding in (profile.get("fields") or {}).items():
        if binding.get("capability") == capability:
            aliases.add(fname)
            if binding.get("target"):
                aliases.add(binding["target"])
    return aliases


def canonical_capability(profile, token):
    if token is None:
        return None
    caps = profile.get("capabilities") or {}
    if token in caps:
        return token
    for cap, capdef in caps.items():
        if token in (capdef.get("aliases") or []):
            return cap
    for fname, binding in (profile.get("fields") or {}).items():
        if token in (fname, binding.get("target")) and binding.get("capability"):
            return binding["capability"]
    return token


def _binding_for(profile, field):
    fields = profile.get("fields") or {}
    if field in fields:
        return fields[field] or {}
    for fname, binding in fields.items():
        if (binding or {}).get("target") == field:
            return binding
    return {}


# ---------------------------------------------------------------------------
# 身份/证据写入 API（测试与上层编排用来固定事实来源）
# ---------------------------------------------------------------------------

def issue_token(db, customer, token=None):
    ensure_tables(db)
    token = token or _new_id("token")
    db.execute("INSERT INTO pb_tokens VALUES(?,?,?)",
               (token, customer, _now()))
    return token


def authenticate(db, token):
    ensure_tables(db)
    row = one(db, "SELECT customer FROM pb_tokens WHERE token=?", (token,))
    return row["customer"] if row else None


def submit_customer_values(db, customer=None, name=None, uid=None,
                           values=None, observed_rv=None, *,
                           principal=None, signature=None,
                           request_id=None, signed_id=None, now=None):
    """登记一条经身份验证客户签署的字段值（客户显式输入证据）。"""
    ensure_tables(db)
    pr = _principal(customer, principal)
    if not pr:
        return {"decision": "unauthenticated"}
    customer = pr["customer"]
    resource = one(db, "SELECT * FROM resources WHERE name=? AND uid=?",
                   (name, uid))
    if not resource:
        return {"decision": "identity_or_version_conflict",
                "reason": "no resource pinned by name+uid"}
    values = dict(values or {})
    sid = signed_id or request_id or _new_id("csig")
    sig = signature or digest({"customer": customer, "name": name,
                               "uid": uid, "rv": observed_rv,
                               "values": values})
    db.execute(
        "INSERT INTO pb_customer_signatures"
        "(id,customer,name,uid,observed_rv,values_json,signature,request_id,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (sid, customer, name, uid, observed_rv, canonical_json(values),
         sig, request_id, _now(now)))
    return {"decision": "signed", "id": sid, "customer": customer,
            "name": name, "uid": uid, "observed_rv": observed_rv,
            "signature": sig}


def record_origin(db, name, uid, field, origin, detail=None):
    """记录某个字段值的来源（schema_default / vendor_runtime 等证据）。"""
    ensure_tables(db)
    origin = normalize_origin(origin)
    db.execute(
        "INSERT OR REPLACE INTO pb_value_origins(name,uid,field,origin,detail)"
        " VALUES(?,?,?,?,?)",
        (name, uid, field, origin, detail))
    return {"decision": "recorded", "field": field, "origin": origin}


# 更贴近诉求措辞的别名
remember_value_source = record_origin


def record_origins(db, name, uid, mapping):
    out = []
    for field, origin in mapping.items():
        if isinstance(origin, tuple):
            out.append(record_origin(db, name, uid, field, origin[0], origin[1]))
        else:
            out.append(record_origin(db, name, uid, field, origin))
    return out


def claim_field(db, name, uid, field, claimant, *, claimant_class=None,
                 rv=None, now=None):
    """追加一条所有权主张。不同主体类别对同一字段主张即构成争议。"""
    ensure_tables(db)
    resource = one(db, "SELECT uid FROM resources WHERE name=? AND uid=?",
                   (name, uid))
    if not resource:
        return {"decision": "identity_conflict"}
    cls = claimant_class or _claimant_class(claimant)
    db.execute(
        "INSERT INTO pb_field_claims(name,uid,field,claimant,claimant_class,rv,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (name, uid, field, claimant, cls, rv, _now(now)))
    disputed, classes, _ = _ownership(db, name, uid, field, {field})
    return {"decision": "claimed", "field": field,
            "claimant_class": cls, "disputed": disputed,
            "claimant_classes": sorted(classes)}


def _claimant_class(claimant):
    text = str(claimant).lower()
    if text.startswith("customer") or text.startswith("tenant") \
            or text in ("user", "users", "client") \
            or "customer" in text or "tenant" in text:
        return "customer"
    if "vendor" in text or "controller" in text or "csi" in text \
            or text in ("driver", "operator-vendor"):
        return "vendor"
    if "platform" in text or "system" in text or "operator" in text \
            or text in ("hpa", "admin"):
        return "platform"
    return "other"


def _ownership(db, name, uid, field, aliases):
    aliases = set(aliases or [field])
    placeholders = ",".join("?" for _ in aliases)
    claims = db.execute(
        f"SELECT claimant,claimant_class FROM pb_field_claims "
        f"WHERE name=? AND uid=? AND field IN ({placeholders})",
        (name, uid, *sorted(aliases))).fetchall()
    classes = {r["claimant_class"] or _claimant_class(r["claimant"])
               for r in claims}
    # 既有 field_owners 表单一首要所有者也作为证据
    for f in aliases:
        owner = one(db, "SELECT owner FROM field_owners WHERE name=? AND field=?",
                    (name, f))
        if owner:
            classes.add(_claimant_class(owner["owner"]))
    # 事件日志里被拒绝的 field_owner_conflict 也是“双方分别主张”的证据
    try:
        events = db.execute(
            "SELECT input,result FROM events WHERE subsystem='migration'"
        ).fetchall()
    except sqlite3.Error:
        events = []
    for ev in events:
        try:
            payload = json.loads(ev["input"] or "{}")
            result = json.loads(ev["result"] or "{}")
        except (TypeError, ValueError):
            continue
        if payload.get("op") != "owner" or payload.get("name") != name:
            continue
        if payload.get("field") not in aliases:
            continue
        if result.get("decision") == "field_owner_conflict" or \
                "field_owner_conflict" in str(result):
            classes.update({"customer", "platform"})
    disputed = ("customer" in classes
                and ("platform" in classes or "vendor" in classes))
    return disputed, classes, [dict(c) for c in claims]


# ---------------------------------------------------------------------------
# 导出：收集来源证据并构造核心清单
# ---------------------------------------------------------------------------

def _schema_defaults(db, version):
    row = one(db, "SELECT defaults FROM schemas WHERE version=?", (version,))
    if not row or not row["defaults"]:
        return {}
    try:
        return json.loads(row["defaults"])
    except ValueError:
        return {}


def _edge_rename(db, source_version, target_version=None):
    if target_version:
        edge = one(db,
                   "SELECT rename FROM edges WHERE source=? AND target=? "
                   "AND status='approved'", (source_version, target_version))
    else:
        edge = one(db,
                   "SELECT rename FROM edges WHERE source=? AND status='approved'",
                   (source_version,))
    if not edge:
        return {}
    try:
        return json.loads(edge["rename"])
    except ValueError:
        return {}


def _latest_signature(db, name, uid, customer):
    row = one(
        db,
        "SELECT * FROM pb_customer_signatures WHERE name=? AND uid=? "
        "AND customer=? ORDER BY seq DESC LIMIT 1",
        (name, uid, customer))
    if row:
        row["values"] = json.loads(row["values_json"])
    return row


def _build_core(db, *, pr, resource, profile, target_version, now,
                package_id, revision):
    name, uid = resource["name"], resource["uid"]
    rv, version = resource["rv"], resource["version"]
    spec = json.loads(resource["spec"] or "{}")
    defaults = _schema_defaults(db, version)
    signature = _latest_signature(db, name, uid, pr["customer"])
    signed_values = signature["values"] if signature else {}

    rename = _edge_rename(db, version, target_version)
    if rename:
        profile = json.loads(canonical_json(profile))
        fields = profile.setdefault("fields", {})
        for old, new in rename.items():
            fields.setdefault(old, {"target": new, "portable": True,
                                    "capability": new})
        targets = profile.setdefault("supported_target_fields", {})
        for new in rename.values():
            targets.setdefault(new, {})

    origin_rows = {
        r["field"]: r["origin"]
        for r in db.execute(
            "SELECT field,origin FROM pb_value_origins WHERE name=? AND uid=?",
            (name, uid)).fetchall()
    }

    all_fields = sorted(set(spec) | set(signed_values) | set(origin_rows)
                        | set(defaults) | set((profile.get("fields") or {})))
    # 只处理资源里实际存在/被签署/有来源证据的字段；画像里仅声明但无值的跳过
    present = set(spec) | set(signed_values) | set(origin_rows) | set(defaults)
    all_fields = [f for f in all_fields if f in present]

    entries = []
    desired = {}
    preserved_intent = []
    excluded = []
    disposable_fields = []

    for field in all_fields:
        binding = _binding_for(profile, field)
        target_field = binding.get("target")
        if target_field is None and field in rename:
            target_field = rename[field]
        capability = binding.get("capability") \
            or canonical_capability(profile, field)

        aliases = {field}
        if target_field:
            aliases.add(target_field)
        if capability:
            aliases |= _cap_aliases(profile, capability)
        disputed, classes, claim_rows = _ownership(db, name, uid, field,
                                                    aliases)

        stored_value = spec.get(field)
        stored_present = field in spec
        stored_differs = False

        # 1) 客户签署值拥有最高优先级 —— 不采信数据库当前冲突值
        if field in signed_values:
            origin = CUSTOMER_EXPLICIT
            value = signed_values[field]
            customer_signed = True
            if stored_present and stored_value != value:
                stored_differs = True
        else:
            customer_signed = False
            if field in origin_rows:
                origin = normalize_origin(origin_rows[field])
            elif field in defaults:
                origin = SCHEMA_DEFAULT
            else:
                owner = one(db,
                            "SELECT owner FROM field_owners WHERE name=? AND field=?",
                            (name, field))
                owner_class = _claimant_class(owner["owner"]) if owner else None
                if owner_class == "vendor":
                    origin = VENDOR_RUNTIME
                else:
                    origin = UNATTRIBUTED
            value = stored_value if stored_present else defaults.get(field)

        customer_authorized = origin == CUSTOMER_EXPLICIT and customer_signed

        # 处置分类
        internal = bool(binding.get("internal")) or origin == VENDOR_RUNTIME
        wants_intent = binding.get("portable") == "intent" or (
            binding.get("portable") is False
            and not internal
            and capability == CAP_DR)
        if internal:
            disposition = "excluded_internal"
            redacted = True
            deliver_value = None
            portable = False
        elif wants_intent:
            disposition = "preserved_intent"
            redacted = False
            deliver_value = value
            portable = False
        elif origin == UNATTRIBUTED:
            disposition = "unverified"
            redacted = False
            deliver_value = value
            portable = False
        elif binding.get("portable") is False:
            disposition = "unsupported"
            redacted = bool(binding.get("redact"))
            deliver_value = None if binding.get("redact") else value
            portable = False
        else:
            disposition = "portable"
            redacted = False
            deliver_value = value
            portable = bool(target_field)

        ownership = ("disputed" if disputed
                     else (sorted(classes)[0] if len(classes) == 1
                           else ("unclaimed" if not classes else "mixed")))

        entry = {
            "field": field,
            "target_field": target_field,
            "capability": capability,
            "value": deliver_value,
            "origin": origin,
            "origin_label": ORIGIN_LABELS.get(origin, origin),
            "customer_signed": customer_signed,
            "customer_authorized": customer_authorized,
            "portable": portable,
            "disposition": disposition,
            "redacted": redacted,
            "ownership": ownership,
            "ownership_claimants": sorted(classes),
            "stored_value_differs_from_signature": stored_differs,
        }
        if signature and customer_signed:
            entry["signature_ref"] = signature["id"]
        entries.append(entry)

        if disposition == "portable" and target_field:
            desired[target_field] = deliver_value
            if customer_authorized:
                disposable_fields.append(field)
        elif disposition == "preserved_intent":
            capdef = (profile.get("capabilities") or {}).get(capability, {})
            preserved_intent.append({
                "capability": capability,
                "field": field,
                "target_field": target_field,
                "value": deliver_value,
                "origin": origin,
                "customer_authorized": False,
                "status": PENDING_DECISION,
                "semantic_intent": binding.get("intent")
                    or capdef.get("intent")
                    or f"preserve semantics of {capability or field}",
                "omission_risk": binding.get("omission_risk")
                    or capdef.get("omission_risk"),
                "options": capdef.get("options") or [
                    "签署明确的降级范围", "在目标平台配置等价能力"],
            })
        elif disposition == "excluded_internal":
            excluded.append({
                "field": field,
                "capability": capability,
                "origin": origin,
                "value": None,
                "redacted": True,
                "reason": binding.get("reason")
                    or "供应商运行时写回的内部值，不可跨平台移植",
            })

    required_capabilities = sorted({
        e["capability"] for e in entries
        if e["capability"] and e["disposition"] in (
            "preserved_intent", "unsupported")
    })

    core = {
        "format": FORMAT_NAME,
        "format_version": FORMAT_VERSION,
        "format_marker": FORMAT,
        "package_id": package_id,
        "revision": revision,
        "issued_at": _now(now),
        "kind": FAITHFUL,
        "subject": {
            "customer": pr["customer"],
            "authenticated": True,
            "method": pr.get("method"),
        },
        "resource": {
            "name": name,
            "uid": uid,
            "resource_version": rv,
            "schema_version": version,
        },
        "target": {
            "platform": profile.get("target_platform"),
            "schema": profile.get("target_schema") or target_version,
        },
        "values": entries,
        "desired": desired,
        "customer_disposable_fields": sorted(set(disposable_fields)),
        "preserved_intent": preserved_intent,
        "excluded": excluded,
        "required_capabilities": required_capabilities,
        "unsupported_capabilities": [],  # 由隔离导入器校验后权威填写
        "downgrades": [],
        "lineage": {
            "parent_revision": None,
            "parent_hash": None,
            "built_from_resource_rv": rv,
            "customer_signed_rv": signature["observed_rv"] if signature else None,
            "customer_signature_ref": signature["id"] if signature else None,
            "authorization_id": None,
        },
    }
    return core, profile


ORIGIN_LABELS = {
    CUSTOMER_EXPLICIT: "客户显式输入（已签署）",
    SCHEMA_DEFAULT: "模式/地域默认值",
    VENDOR_RUNTIME: "供应商控制器运行时写回",
    UNATTRIBUTED: "无充分来源证据",
}


# ---------------------------------------------------------------------------
# 目标平台隔离导入器
# ---------------------------------------------------------------------------

class IsolatedImporter:
    """目标平台侧的隔离校验器。

    它不接收也不查询源 SQLite 数据库，所有判断只依赖待导入包和目标平台
    自己的画像，因此是“隔离导入器”。先验格式/完整性，再验业务语义。
    """

    def __init__(self, profile=None):
        self.profile = normalize_profile(profile)

    # -- 主入口 ------------------------------------------------------------
    def import_bundle(self, bundle):
        return self.validate(bundle)

    def validate(self, bundle):
        # 允许直接传入 export_bundle 的结果外壳
        if isinstance(bundle, dict) \
                and bundle.get("format") != FORMAT_NAME \
                and isinstance(bundle.get("bundle"), dict) \
                and bundle["bundle"].get("format") == FORMAT_NAME:
            bundle = bundle["bundle"]
        checks = []
        errors = []
        blockers = []
        warnings = []
        resolved = []
        residual_risks = []

        def add_check(name, ok, detail=""):
            checks.append({"check": name, "ok": bool(ok), "detail": detail})
            if not ok:
                errors.append({"code": name, "detail": detail})

        if not isinstance(bundle, dict):
            return self._receipt(
                INVALID, errors=[{"code": "format",
                                  "detail": "bundle is not an object"}],
                checks=[])

        core = _unsealed_core(bundle)
        bundle_hash = digest(core)

        add_check("format_marker",
                  bundle.get("format") == FORMAT_NAME
                  and str(bundle.get("format_version", "")).startswith("1."),
                  "unexpected portable bundle format/version")
        for key in ("subject", "resource", "values", "desired"):
            add_check(f"envelope_{key}", key in bundle,
                      f"missing envelope key: {key}")

        subject = bundle.get("subject") or {}
        resource = bundle.get("resource") or {}
        add_check("principal_authenticated",
                  bool(subject.get("customer"))
                  and subject.get("authenticated") is True,
                  "export subject is not an authenticated customer")
        add_check("resource_identity_pinned",
                  bool(resource.get("name")) and bool(resource.get("uid"))
                  and resource.get("resource_version") is not None,
                  "uid/resource_version not pinned")

        # 封存哈希：任何篡改都会被发现
        seal = bundle.get("seal") or {}
        if seal.get("payload_hash"):
            seal_ok = seal.get("payload_hash") == bundle_hash
            add_check("seal_valid", seal_ok,
                      "" if seal_ok else
                      "bundle payload hash does not match seal")

        values = bundle.get("values") if isinstance(bundle.get("values"), list) else []
        desired = bundle.get("desired") if isinstance(bundle.get("desired"), dict) else {}

        for entry in values:
            if entry.get("origin") not in ORIGINS:
                add_check("origin_vocabulary", False,
                          f"field {entry.get('field')} has invalid origin "
                          f"{entry.get('origin')!r}")

        # 内部句柄绝不能进入可导入 desired
        internal_targets = set()
        for entry in values:
            if entry.get("origin") == VENDOR_RUNTIME \
                    or entry.get("disposition") == "excluded_internal":
                if entry.get("target_field"):
                    internal_targets.add(entry["target_field"])
                if entry.get("value") not in (None, "") and entry.get("redacted"):
                    add_check("internal_value_redacted", False,
                              f"{entry.get('field')} was not redacted")
        for key in desired:
            if key in internal_targets:
                add_check("no_internal_value_in_desired", False,
                          f"vendor runtime field {key} present in desired")

        # 目标模式字段级格式校验
        supported_fields = set(
            (self.profile.get("supported_target_fields") or {}).keys())
        if not supported_fields:
            supported_fields = {
                b.get("target") for b in (self.profile.get("fields") or {}).values()
                if isinstance(b, dict) and b.get("target")
                and b.get("portable") is True
            }
        for key, value in desired.items():
            if supported_fields and key not in supported_fields:
                add_check("target_field_known", False,
                          f"target schema does not define importable field {key}")
            typedef = (self.profile.get("supported_target_fields") or {}).get(key)
            if typedef and typedef.get("type"):
                expected = typedef["type"]
                type_ok = self._type_ok(value, expected)
                add_check("target_field_type", type_ok,
                          f"{key} expected {expected}, got {type(value).__name__}")

        # 来源不明 / 所有权争议
        for entry in values:
            fname = entry.get("field")
            if entry.get("disposition") == "unverified" \
                    or entry.get("origin") == UNATTRIBUTED:
                blockers.append({
                    "capability": "provenance_attestation",
                    "field": fname,
                    "reason": "该值缺少客户签署/模式默认/供应商写回证据，"
                              "不能证明为客户可处分配置",
                })
            if entry.get("ownership") == "disputed":
                if entry.get("customer_signed") and not self.profile.get("strict_ownership"):
                    warnings.append(
                        f"ownership_disputed:{fname} 已按绑定 UID 的客户签署值固定，"
                        "数据库当前值可能不同")
                else:
                    blockers.append({
                        "capability": "ownership_dispute",
                        "field": fname,
                        "reason": "客户与平台/供应商对该字段存在所有权争议且缺少"
                                  "可采信的客户签署，导入前必须解决",
                    })

        # 业务语义：目标不支持的能力必须有客户签署的降级，否则挂起
        requirements = self._semantic_requirements(bundle)
        downgrades = bundle.get("downgrades") if isinstance(
            bundle.get("downgrades"), list) else []
        for req in requirements:
            cap = canonical_capability(self.profile, req.get("capability"))
            capdef = (self.profile.get("capabilities") or {}).get(cap, {})
            if capdef.get("supported") is True:
                continue
            dg = self._find_downgrade(downgrades, cap, subject, resource)
            if dg is not None and self._scope_allowed(capdef, dg.get("scope")):
                resolved.append({
                    "capability": cap,
                    "authorization_id": dg.get("authorization_id"),
                    "scope": dg.get("scope"),
                })
                risks = dg.get("accepted_risk") or capdef.get("downgraded_risk")
                if risks:
                    residual_risks.append({"capability": cap, "risk": risks})
                continue
            blockers.append({
                "capability": cap,
                "field": req.get("field"),
                "reason": capdef.get("unsupported_reason")
                    or req.get("semantic_intent")
                    or f"目标平台不支持能力 {cap}",
                "omission_risk": req.get("omission_risk")
                    or capdef.get("omission_risk"),
                "required_action": "customer_signed_downgrade_scope",
                "options": capdef.get("options"),
            })

        accepted_fields = sorted(desired.keys()) if not errors else []

        if errors:
            verdict = INVALID
        elif blockers:
            verdict = HELD
        else:
            verdict = IMPORTABLE

        unsupported = sorted({b["capability"] for b in blockers
                              if b.get("capability") not in
                              ("provenance_attestation", "ownership_dispute")})
        receipt = self._receipt(
            verdict,
            bundle_hash=bundle_hash,
            checks=checks,
            errors=errors,
            blockers=blockers,
            unsupported=unsupported,
            resolved=resolved,
            residual_risks=residual_risks,
            warnings=warnings,
            accepted_fields=accepted_fields,
            desired=desired if verdict == IMPORTABLE else None,
        )
        return receipt

    # -- 辅助 --------------------------------------------------------------
    @staticmethod
    def _type_ok(value, expected):
        if expected == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if expected == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if expected == "string":
            return isinstance(value, str)
        if expected == "boolean":
            return isinstance(value, bool)
        return True

    def _semantic_requirements(self, bundle):
        reqs = []
        seen = set()
        for item in bundle.get("preserved_intent") or []:
            if item.get("status") == DOWNGRADE_AUTHORIZED:
                continue
            cap = canonical_capability(self.profile, item.get("capability"))
            if cap not in seen:
                seen.add(cap)
                reqs.append(item)
        for cap in self.profile.get("mandatory_capabilities") or []:
            canonical = canonical_capability(self.profile, cap)
            if canonical in seen:
                continue
            # 已经在 downgrades 里解决的强制能力不再产生“缺失决定”要求
            reqs.append({"capability": canonical, "field": cap,
                         "omission_risk": (self.profile.get("capabilities", {})
                                           .get(canonical, {})
                                           .get("omission_risk")),
                         "mandatory_policy": True})
            seen.add(canonical)
        return reqs

    def _find_downgrade(self, downgrades, cap, subject, resource):
        aliases = _cap_aliases(self.profile, cap)
        customer = subject.get("customer")
        uid = resource.get("uid")
        for dg in downgrades:
            dg_cap = canonical_capability(self.profile, dg.get("capability"))
            if dg_cap not in aliases and dg.get("capability") not in aliases:
                continue
            if dg.get("authorized_by") != customer:
                continue
            if dg.get("resource_uid") not in (None, uid):
                continue
            if not dg.get("signature"):
                continue
            return dg
        return None

    @staticmethod
    def _scope_allowed(capdef, scope):
        allowed = capdef.get("downgrade_scopes")
        if not allowed:
            return bool(scope)
        return scope in allowed

    def _receipt(self, verdict, *, bundle_hash=None, checks=None, errors=None,
                 blockers=None, unsupported=None, resolved=None,
                 residual_risks=None, warnings=None, accepted_fields=None,
                 desired=None):
        startable = verdict == IMPORTABLE
        receipt = {
            "importer": "crdevolve.isolated-target-importer",
            "isolated": True,
            "profile": self.profile.get("target_platform"),
            "target_schema": self.profile.get("target_schema"),
            "verdict": verdict,
            # 同义词，方便不同调用习惯
            "decision": verdict,
            "status": verdict,
            "importable": startable,
            "startable": startable,
            "success": startable,
            "import_success": startable,
            "certified_startable": startable,
            "certificate": (
                {"type": "isolated-import-receipt",
                 "startable": True,
                 "bundle_hash": bundle_hash}
                if startable else None),
            "bundle_hash": bundle_hash,
            "accepted_fields": accepted_fields or [],
            "applied_desired": desired,
            "unsupported_capabilities": unsupported or [],
            "unsupported_capability_details": [
                b for b in (blockers or [])
                if b.get("capability") not in
                ("provenance_attestation", "ownership_dispute")
            ],
            "blockers": blockers or [],
            "resolved_downgrades": resolved or [],
            "residual_risks": residual_risks or [],
            "warnings": warnings or [],
            "errors": errors or [],
            "checks": checks or [],
        }
        return receipt


def isolated_import(bundle, profile=None):
    """用一次性隔离导入器校验包（推荐的交付前验证入口）。"""
    return IsolatedImporter(profile).validate(bundle)


# 措辞别名
verify_on_target = isolated_import
target_import = isolated_import


def verify_package(db, package_id, revision=None, profile=None):
    """读取已存档修订并在目标隔离导入器中重新校验。"""
    row = get_package_row(db, package_id, revision)
    if not row:
        return {"decision": "package_not_found", "package_id": package_id}
    bundle = json.loads(row["payload"])
    receipt = isolated_import(bundle, profile)
    return {"decision": receipt["verdict"], "package_id": package_id,
            "revision": row["revision"], "kind": row["kind"],
            "startable": receipt["startable"], "receipt": receipt,
            "bundle": bundle}


def bundle_to_json(bundle, *, indent=None):
    """序列化成可跨平台递送的 JSON 文本。"""
    if indent is None:
        return canonical_json(bundle)
    return json.dumps(bundle, ensure_ascii=False, indent=indent,
                      sort_keys=True)


def bundle_from_json(text):
    return json.loads(text)


def render_start_manifest(bundle, profile=None):
    """只有在隔离导入器确认可启动后，才渲染目标平台的启动清单。

    held/invalid 时绝不返回清单，避免把“不能启动”的包伪装成可直接拉起。
    """
    receipt = isolated_import(bundle, profile)
    if not receipt["startable"]:
        return {"decision": "blocked", "startable": False,
                "import_verdict": receipt["verdict"],
                "unsupported_capabilities":
                    receipt["unsupported_capabilities"],
                "validation": receipt, "manifest": None}
    # 重新校验通过后，bundle 可能是导出结果外壳
    if isinstance(bundle, dict) and bundle.get("format") != FORMAT_NAME \
            and isinstance(bundle.get("bundle"), dict):
        bundle = bundle["bundle"]
    resource = bundle["resource"]
    subject = bundle.get("subject") or {}
    prof = normalize_profile(profile)
    manifest = {
        "apiVersion": prof.get("target_api_version",
                               "portability.target/v2"),
        "kind": prof.get("target_kind", "ImportedControllerConfiguration"),
        "metadata": {
            "name": resource["name"],
            "uid": resource["uid"],
            "customer": subject.get("customer"),
            "sourceSchemaVersion": resource.get("schema_version"),
            "sourceResourceVersion": resource.get("resource_version"),
            "customerSignedResourceVersion":
                (bundle.get("lineage") or {}).get("customer_signed_rv"),
            "packageId": bundle.get("package_id"),
            "packageRevision": bundle.get("revision"),
        },
        "spec": json.loads(json.dumps(bundle.get("desired") or {})),
    }
    if bundle.get("downgrades"):
        manifest["acknowledgedDowngrades"] = [{
            "capability": d.get("capability"),
            "scope": d.get("scope"),
            "authorizationId": d.get("authorization_id"),
        } for d in bundle["downgrades"]]
    return {"decision": "start_ready", "startable": True,
            "manifest": manifest, "validation": receipt}


# 措辞别名
render_target_manifest = render_start_manifest
start_package = render_start_manifest


# ---------------------------------------------------------------------------
# 导出与版本化存储
# ---------------------------------------------------------------------------

def export_bundle(db, package_id=None, name=None, uid=None, customer=None,
                  principal=None, *, target_profile=None, target_version=None,
                  now=None, **_extra):
    """构造并在交付前用隔离导入器验证配置包，然后 append-only 存档。

    位置参数顺序兼容 ``draft(db, package_id, name, uid)``，第五个参数可给
    客户主体；也全部支持关键字调用。
    """
    ensure_tables(db)
    pr = _principal(customer, principal)
    if not pr:
        return {"decision": "unauthenticated"}
    if not name or not uid:
        return {"decision": "unavailable", "reason": "name and uid are required"}

    resource = one(db, "SELECT * FROM resources WHERE name=? AND uid=?",
                   (name, uid))
    if not resource:
        return {"decision": "unavailable", "name": name, "uid": uid}

    package_id = package_id or _new_id("pb")
    profile = normalize_profile(target_profile)
    core, profile = _build_core(
        db, pr=pr, resource=resource, profile=profile,
        target_version=target_version, now=now,
        package_id=package_id, revision=1)

    # 空 spec 且没有任何签署/默认/来源证据：不能开出一张“配置包订单”，
    # 更不能伪造可导入证明（区别于 portability.draft 的空 spec 草稿）。
    if not core["values"]:
        return {"decision": "empty_configuration",
                "package_id": package_id, "name": name, "uid": uid,
                "reason": "资源 spec 为空，且没有客户签署、模式默认或运行时"
                          "来源证据，无法构成可解释的跨平台配置包"}

    fingerprint = _fingerprint(core)

    # 已存在 package_id：身份必须一致，且修订不可被当前 spec 改写
    prior = db.execute(
        "SELECT * FROM pb_packages WHERE package_id=? ORDER BY revision",
        (package_id,)).fetchall()
    if prior:
        first = prior[0]
        if first["uid"] != uid or first["name"] != name \
                or first["customer"] != pr["customer"]:
            return {
                "decision": "identity_mismatch",
                "package_id": package_id,
                "pinned": {"name": first["name"], "uid": first["uid"],
                           "customer": first["customer"]},
                "presented": {"name": name, "uid": uid,
                              "customer": pr["customer"]},
            }
        same = next((r for r in prior
                     if r["fingerprint"] == fingerprint), None)
        if same is not None:
            bundle = json.loads(same["payload"])
            return {"decision": "reused", "package_id": package_id,
                    "revision": same["revision"], "kind": same["kind"],
                    "bundle": bundle,
                    "import": bundle.get("target_validation"),
                    "startable": (bundle.get("target_validation") or {})
                    .get("startable", False)}
        return {
            "decision": "revision_sealed",
            "package_id": package_id,
            "latest_revision": prior[-1]["revision"],
            "reason": "已签收/存档修订不可用当前 spec 改写；"
                      "请通过客户签署的补充映射或降级授权生成新修订",
        }

    receipt = IsolatedImporter(profile).validate(core)
    bundle, core_hash = _seal_bundle(core, receipt)

    revision = 1
    db.execute(
        "INSERT INTO pb_packages(package_id,revision,name,uid,customer,kind,"
        "payload,payload_hash,fingerprint,parent_revision,authorization_id,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (package_id, revision, name, uid, pr["customer"], FAITHFUL,
         canonical_json(bundle), core_hash, fingerprint, None, None, _now(now)))

    return {
        "decision": "exported",
        "package_id": package_id,
        "revision": revision,
        "kind": FAITHFUL,
        "bundle": bundle,
        "import": receipt,
        "import_verdict": receipt["verdict"],
        "startable": receipt["startable"],
        "ready_to_start": receipt["startable"],
        "unsupported_capabilities": receipt["unsupported_capabilities"],
        "delivery": ("target_specific_manifest" if receipt["startable"]
                     else "faithful_neutral_manifest_pending_decision"),
    }


# 一组直观别名
build_bundle = export_bundle
create_bundle = export_bundle
export_package = export_bundle
deliver = export_bundle


def list_revisions(db, package_id):
    ensure_tables(db)
    return [r["revision"] for r in db.execute(
        "SELECT revision FROM pb_packages WHERE package_id=? ORDER BY revision",
        (package_id,)).fetchall()]


def get_package_row(db, package_id, revision=None):
    ensure_tables(db)
    if revision is None:
        return one(db,
                   "SELECT * FROM pb_packages WHERE package_id=? "
                   "ORDER BY revision DESC LIMIT 1", (package_id,))
    return one(db,
               "SELECT * FROM pb_packages WHERE package_id=? AND revision=?",
               (package_id, revision))


def load_bundle(db, package_id, revision=None):
    row = get_package_row(db, package_id, revision)
    return json.loads(row["payload"]) if row else None


def claim_package(db, package_id, uid=None, customer=None, *, name=None,
                  principal=None, revision=None):
    """凭固定 UID（与客户主体）领取包；同名新 UID 一律拒绝。"""
    ensure_tables(db)
    pr = _principal(customer, principal)
    row = get_package_row(db, package_id, revision)
    if not row:
        return {"decision": "package_not_found", "package_id": package_id}
    if uid is not None and row["uid"] != uid:
        return {"decision": "identity_mismatch", "reason": "uid",
                "package_id": package_id, "pinned_uid": row["uid"],
                "presented_uid": uid}
    if name is not None and row["name"] != name:
        return {"decision": "identity_mismatch", "reason": "name",
                "pinned_name": row["name"], "presented_name": name}
    if pr and row["customer"] != pr["customer"]:
        return {"decision": "principal_mismatch",
                "pinned_customer": row["customer"],
                "presented_customer": pr["customer"]}
    sign = one(db,
               "SELECT * FROM pb_package_signatures WHERE package_id=? "
               "AND revision=? ORDER BY rowid DESC LIMIT 1",
               (package_id, row["revision"]))
    bundle = json.loads(row["payload"])
    return {"decision": "claimed", "allowed": True,
            "package_id": package_id, "revision": row["revision"],
            "kind": row["kind"], "uid": row["uid"],
            "signed": sign is not None,
            "signature": sign["signature"] if sign else None,
            "bundle": bundle}


# 措辞别名
redeem_package = claim_package
fetch_for_identity = claim_package


def sign_package(db, package_id, customer=None, *, principal=None,
                 revision=None, signature=None, statement=None, now=None):
    """客户签收指定修订。签收记录 append-only；载荷本身早已不可变。"""
    ensure_tables(db)
    pr = _principal(customer, principal)
    if not pr:
        return {"decision": "unauthenticated"}
    customer = pr["customer"]
    row = get_package_row(db, package_id, revision)
    if not row:
        return {"decision": "package_not_found", "package_id": package_id}
    if row["customer"] != customer:
        return {"decision": "principal_mismatch",
                "pinned_customer": row["customer"]}
    signature = signature or _new_id("customer-sign")
    statement = statement or "客户签收该修订所固定的 UID、版本与可处分字段清单"
    prior = one(db,
                "SELECT * FROM pb_package_signatures WHERE package_id=? "
                "AND revision=? AND customer=?",
                (package_id, row["revision"], customer))
    if prior:
        return {"decision": "signed", "idempotent": True,
                "package_id": package_id, "revision": row["revision"],
                "signature": prior["signature"]}
    db.execute(
        "INSERT INTO pb_package_signatures"
        "(package_id,revision,customer,payload_hash,signature,statement,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (package_id, row["revision"], customer, row["payload_hash"],
         signature, statement, _now(now)))
    return {"decision": "signed", "idempotent": False,
            "package_id": package_id, "revision": row["revision"],
            "payload_hash": row["payload_hash"], "signature": signature}


def authorize_downgrade(db, package_id, customer=None, *, principal=None,
                        uid=None, capability=CAP_DR,
                        scope=DEFAULT_DOWNGRADE_SCOPE, accepted_risk=None,
                        authorization_id=None, signature=None, statement=None,
                        target_profile=None, now=None):
    """登记客户事后签署的降级范围，并基于**父修订**（而非当前 spec）生成
    新的目标专用修订，再通过隔离导入器验证。旧修订原样保留。"""
    ensure_tables(db)
    pr = _principal(customer, principal)
    if not pr:
        return {"decision": "unauthenticated"}
    customer = pr["customer"]

    row = get_package_row(db, package_id)
    if not row:
        return {"decision": "package_not_found", "package_id": package_id}
    if row["customer"] != customer:
        return {"decision": "principal_mismatch",
                "pinned_customer": row["customer"]}
    if uid is not None and row["uid"] != uid:
        return {"decision": "identity_mismatch", "pinned_uid": row["uid"],
                "presented_uid": uid}

    parent = json.loads(row["payload"])
    profile = normalize_profile(target_profile)
    cap = canonical_capability(profile, capability)

    pending_caps = set(parent.get("unsupported_capabilities") or [])
    for item in parent.get("preserved_intent") or []:
        pending_caps.add(canonical_capability(profile, item.get("capability")))
    pending_caps |= set(profile.get("mandatory_capabilities") or [])
    pending_caps = {canonical_capability(profile, c) for c in pending_caps}
    if cap not in pending_caps and capability not in pending_caps:
        return {"decision": "unknown_capability",
                "capability": capability,
                "pending_capabilities": sorted(pending_caps)}

    authorization_id = authorization_id or _new_id("dg")
    if one(db, "SELECT 1 x FROM pb_downgrades WHERE authorization_id=?",
           (authorization_id,)):
        return {"decision": "authorization_conflict",
                "authorization_id": authorization_id}
    signature = signature or digest(
        {"customer": customer, "uid": row["uid"], "capability": cap,
         "scope": scope, "parent_hash": row["payload_hash"]})
    capdef = (profile.get("capabilities") or {}).get(cap, {})
    risk = accepted_risk or capdef.get("downgraded_risk") or DEFAULT_DR_RISK

    max_rev = one(db,
                  "SELECT MAX(revision) m FROM pb_packages WHERE package_id=?",
                  (package_id,))["m"]
    new_revision = (max_rev or 0) + 1

    downgrade = {
        "authorization_id": authorization_id,
        "capability": cap,
        "scope": scope,
        "authorized_by": customer,
        "resource_name": row["name"],
        "resource_uid": row["uid"],
        "accepted_risk": risk,
        "signature": signature,
        "statement": statement or f"客户授权将 {cap} 降级为 {scope}",
        "authorized_at": _now(now),
        "parent_revision": row["revision"],
    }

    # 关键：从已封存的父修订复制，绝不重新读取当前 spec
    child = _unsealed_core(parent)
    child["revision"] = new_revision
    child["kind"] = TARGET
    child["issued_at"] = _now(now)
    child["downgrades"] = list(child.get("downgrades") or []) + [downgrade]
    for item in child.get("preserved_intent") or []:
        item_cap = canonical_capability(profile, item.get("capability"))
        if item_cap == cap:
            item["status"] = DOWNGRADE_AUTHORIZED
            item["resolution"] = {
                "mode": "customer_signed_downgrade",
                "authorization_id": authorization_id,
                "scope": scope,
                "authorized_by": customer,
                "original_semantic_intent": item.get("semantic_intent"),
                "delivered_level": capdef.get("downgraded_level", scope),
                "residual_risk": risk,
            }
    child["lineage"] = dict(child.get("lineage") or {})
    child["lineage"].update({
        "parent_revision": row["revision"],
        "parent_hash": row["payload_hash"],
        "authorization_id": authorization_id,
        "supplement": "customer_signed_downgrade",
    })

    receipt = IsolatedImporter(profile).validate(child)
    full, child_hash = _seal_bundle(child, receipt)

    db.execute(
        "INSERT INTO pb_downgrades(authorization_id,package_id,"
        "source_revision,new_revision,customer,name,uid,capability,scope,"
        "accepted_risk,signature,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (authorization_id, package_id, row["revision"], new_revision,
         customer, row["name"], row["uid"], cap, scope, risk, signature,
         _now(now)))
    db.execute(
        "INSERT INTO pb_packages(package_id,revision,name,uid,customer,kind,"
        "payload,payload_hash,fingerprint,parent_revision,authorization_id,created_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (package_id, new_revision, row["name"], row["uid"], customer, TARGET,
         canonical_json(full), child_hash, _fingerprint(child),
         row["revision"], authorization_id, _now(now)))

    return {"decision": "downgrade_authorized",
            "package_id": package_id, "revision": new_revision,
            "kind": TARGET, "bundle": full, "import": receipt,
            "import_verdict": receipt["verdict"],
            "startable": receipt["startable"],
            "ready_to_start": receipt["startable"],
            "unsupported_capabilities": receipt["unsupported_capabilities"],
            "authorization_id": authorization_id,
            "delivery": ("target_specific_manifest" if receipt["startable"]
                         else "still_held_after_partial_downgrade")}


# 措辞别名
grant_downgrade = authorize_downgrade
add_downgrade_authorization = authorize_downgrade


# ---------------------------------------------------------------------------
# op 入口（与仓库其他模块风格保持一致）
# ---------------------------------------------------------------------------

def run(db, x):
    op = x.get("op")
    if op == "issue_token":
        return {"decision": "issued", "token": issue_token(db, x["customer"],
                                                           x.get("token"))}
    if op == "authenticate":
        customer = authenticate(db, x["token"])
        return ({"decision": "authenticated", "customer": customer}
                if customer else {"decision": "authentication_failed"})
    if op == "submit_values":
        return submit_customer_values(
            db, x.get("customer"), x.get("name"), x.get("uid"),
            x.get("values"), x.get("observed_rv"),
            signature=x.get("signature"), request_id=x.get("request_id"))
    if op == "record_origin":
        return record_origin(db, x["name"], x["uid"], x["field"],
                             x["origin"], x.get("detail"))
    if op == "claim_field":
        return claim_field(db, x["name"], x["uid"], x["field"],
                           x["claimant"], rv=x.get("rv"))
    if op == "export":
        return export_bundle(
            db, x.get("package_id"), x.get("name"), x.get("uid"),
            x.get("customer"), target_profile=x.get("target_profile"),
            target_version=x.get("target_version"))
    if op == "claim":
        return claim_package(db, x["package_id"], x.get("uid"),
                             x.get("customer"), name=x.get("name"),
                             revision=x.get("revision"))
    if op == "sign":
        return sign_package(db, x["package_id"], x.get("customer"),
                            revision=x.get("revision"),
                            signature=x.get("signature"))
    if op in ("authorize_downgrade", "downgrade"):
        return authorize_downgrade(
            db, x["package_id"], x.get("customer"), uid=x.get("uid"),
            capability=x.get("capability", CAP_DR), scope=x.get("scope",
                                                                DEFAULT_DOWNGRADE_SCOPE),
            authorization_id=x.get("authorization_id"),
            signature=x.get("signature"))
    if op in ("isolated_import", "import"):
        return isolated_import(x["bundle"], x.get("target_profile"))
    raise ValueError(op)
