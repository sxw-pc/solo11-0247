"""跨平台可导入资源配置包的六条轨迹验证。

六条轨迹（与任务要求一一对应）：

1. ``test_01`` 同名换 UID：新 UID 不能领取/续写旧包，来源证据按 UID 绑定。
2. ``test_02`` 字段所有权争议：数据库最后值不是客户签署值时，以客户签署为准。
3. ``test_03`` 默认防灾区：来源是 schema_default，不是客户授权，防灾意图完整保留。
4. ``test_04`` 内部卷句柄：vendor_runtime 值脱敏、排除，绝不进入可导入配置。
5. ``test_05`` 目标不支持：隔离导入器列出具体能力，held 且不发“导入成功”证明。
6. ``test_06`` 客户后补降级授权：生成可启动的 target 新修订，旧修订不可改写。

另外补充主体鉴权、schema 默认值自动推导、与 schema.convert 的对比以及
op 入口等不变量测试。运行：

    python -B -m unittest discover -s tests -v
"""
import json
import sqlite3
import unittest

from crdevolve.store import connect
from crdevolve.schema import convert
from crdevolve import portable_bundle as pb

NAME = "search-controller"
CUSTOMER = "tenant-a"
OLD_UID = "uid-old-7f3a"
NEW_UID = "uid-new-9c02"
ZONE = "cn-east1-dr-a"
HANDLE = "vendor-csi://vol-8f21c0e2d9b4"
SIGNED_SCALE = 10
STORED_SCALE = 12  # 版本冲突后数据库里的平台最后写入值


def full_spec(scale=STORED_SCALE):
    return {"maxReplicas": scale, "drZone": ZONE, "volumeHandle": HANDLE}


def entry(bundle, field):
    return next(e for e in bundle["values"] if e["field"] == field)


class BundleHarness(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")

    def tearDown(self):
        self.db.close()

    def insert_resource(self, uid=OLD_UID, rv=3, spec=None, version="v1"):
        self.db.execute(
            "INSERT INTO resources(name,uid,version,rv,spec,status)"
            " VALUES(?,?,?,?,?,?)",
            (NAME, uid, version, rv,
             json.dumps(full_spec() if spec is None else spec), "live"))

    def seed_full_evidence(self, uid=OLD_UID):
        """客户签署伸缩值、双方争夺该字段、其余两类来源各自登记。"""
        pb.submit_customer_values(
            self.db, CUSTOMER, NAME, uid,
            {"maxReplicas": SIGNED_SCALE}, observed_rv=1,
            signature="tenant-signed-scale-10")
        pb.claim_field(self.db, NAME, uid, "maxReplicas",
                       f"customer:{CUSTOMER}")
        pb.claim_field(self.db, NAME, uid, "maxReplicas",
                       "platform:regional-hpa")
        pb.record_origins(self.db, NAME, uid, {
            "drZone": (pb.SCHEMA_DEFAULT, "region cn-east1 default DR zone"),
            "volumeHandle": (pb.VENDOR_RUNTIME, "csi attach status write-back"),
        })

    def export_full(self, package_id="pkg-full", uid=OLD_UID, **kw):
        return pb.export_bundle(self.db, package_id, NAME, uid, CUSTOMER, **kw)


class Trajectory1IdentityTest(BundleHarness):
    """轨迹一：同名换 UID，不能接着领取旧包。"""

    def test_01_same_name_new_uid_cannot_claim_or_inherit_package(self):
        self.insert_resource(uid=OLD_UID, rv=1, spec={"maxReplicas": 8})
        pb.submit_customer_values(
            self.db, CUSTOMER, NAME, OLD_UID, {"maxReplicas": 8},
            observed_rv=1)
        out = self.export_full("pkg-uid", uid=OLD_UID)
        self.assertEqual(out["decision"], "exported")

        # 旧 UID 正常领取
        ok = pb.claim_package(self.db, "pkg-uid", uid=OLD_UID,
                              customer=CUSTOMER)
        self.assertEqual(ok["decision"], "claimed")

        # 资源被删除后用同名 + 新 UID 重建（resources.name 是主键）
        self.db.execute("UPDATE resources SET uid=?, rv=1 WHERE name=?",
                        (NEW_UID, NAME))

        # 新 UID 领取旧包 -> 身份冲突
        denied = pb.claim_package(self.db, "pkg-uid", uid=NEW_UID,
                                  customer=CUSTOMER)
        self.assertEqual(denied["decision"], "identity_mismatch")
        self.assertEqual(denied["pinned_uid"], OLD_UID)

        # 用同一个 package_id、新 UID 导出/续写也被拒绝
        rewrite = pb.export_bundle(self.db, "pkg-uid", NAME, NEW_UID, CUSTOMER)
        self.assertEqual(rewrite["decision"], "identity_mismatch")

        # 旧包钉住的仍是旧 UID，未被新 UID 顶掉
        row = pb.get_package_row(self.db, "pkg-uid", 1)
        self.assertEqual(row["uid"], OLD_UID)

        # 旧 UID 依旧可以领取，证明包没有被“同名”劫持
        self.assertEqual(
            pb.claim_package(self.db, "pkg-uid", uid=OLD_UID)["decision"],
            "claimed")

        # 为新 UID 另开的新包不能继承绑定旧 UID 的客户签署/来源
        new_pkg = pb.export_bundle(self.db, "pkg-new-uid", NAME, NEW_UID,
                                   CUSTOMER, target_profile=pb.scale_only_profile())
        self.assertEqual(new_pkg["decision"], "exported")
        scale = entry(new_pkg["bundle"], "maxReplicas")
        self.assertFalse(scale["customer_signed"])
        self.assertNotEqual(scale["origin"], pb.CUSTOMER_EXPLICIT)

        # 客户主体不同也不能领取
        other = pb.claim_package(self.db, "pkg-uid", uid=OLD_UID,
                                 customer="tenant-intruder")
        self.assertEqual(other["decision"], "principal_mismatch")


class Trajectory2OwnershipDisputeTest(BundleHarness):
    """轨迹二：字段所有权争议时，以客户签署值而非数据库最后值导出。"""

    def test_02_disputed_scale_field_uses_customer_signed_value(self):
        # rv1 客户提交 10 并签署
        self.insert_resource(uid=OLD_UID, rv=1,
                             spec={"maxReplicas": SIGNED_SCALE})
        pb.submit_customer_values(
            self.db, CUSTOMER, NAME, OLD_UID,
            {"maxReplicas": SIGNED_SCALE}, observed_rv=1,
            signature="tenant-signed-scale-10")
        # 客户与平台分别主张同一字段
        pb.claim_field(self.db, NAME, OLD_UID, "maxReplicas",
                      f"customer:{CUSTOMER}")
        verdict = pb.claim_field(self.db, NAME, OLD_UID, "maxReplicas",
                                 "platform:regional-hpa", rv=3)
        self.assertTrue(verdict["disputed"])

        # 版本冲突后平台最后写入 12，数据库当前值不再是客户签署值
        self.db.execute("UPDATE resources SET spec=?, rv=3 WHERE name=?",
                        (json.dumps({"maxReplicas": STORED_SCALE}), NAME))

        out = pb.export_bundle(
            self.db, "pkg-dispute", NAME, OLD_UID, CUSTOMER,
            target_profile=pb.scale_only_profile())
        self.assertEqual(out["decision"], "exported")
        bundle = out["bundle"]

        scale = entry(bundle, "maxReplicas")
        self.assertEqual(scale["origin"], pb.CUSTOMER_EXPLICIT)
        self.assertTrue(scale["customer_signed"])
        self.assertTrue(scale["customer_authorized"])
        self.assertEqual(scale["ownership"], "disputed")
        self.assertTrue(scale["stored_value_differs_from_signature"])
        # 包内固定的是客户签署的 10，而不是数据库里的 12
        self.assertEqual(scale["value"], SIGNED_SCALE)
        self.assertEqual(bundle["desired"]["scalingMax"], SIGNED_SCALE)
        self.assertNotEqual(bundle["desired"]["scalingMax"], STORED_SCALE)
        self.assertIn("maxReplicas", bundle["customer_disposable_fields"])

        # 目标平台业务校验：伸缩能力受支持，争议以客户签署锚定 -> 可导入，
        # 但保留 ownership_disputed 警告
        imp = out["import"]
        self.assertEqual(imp["verdict"], pb.IMPORTABLE)
        self.assertTrue(imp["startable"])
        self.assertIn("scalingMax", imp["accepted_fields"])
        self.assertTrue(any("ownership_disputed" in w for w in imp["warnings"]))

        # 持久化后的完整包（带 seal）再次隔离导入，完整性与结论一致
        reloaded = pb.load_bundle(self.db, "pkg-dispute", 1)
        again = pb.isolated_import(reloaded, pb.scale_only_profile())
        self.assertEqual(again["verdict"], pb.IMPORTABLE)
        seal_check = next(c for c in again["checks"] if c["check"] == "seal_valid")
        self.assertTrue(seal_check["ok"])

        # 严格所有权画像下，未决争议本身可以被目标拒绝（平台可选策略）
        strict = dict(pb.scale_only_profile(), strict_ownership=True)
        strict_imp = pb.isolated_import(bundle, strict)
        self.assertEqual(strict_imp["verdict"], pb.HELD)
        self.assertIn("ownership_dispute",
                      [b["capability"] for b in strict_imp["blockers"]])

    def test_02b_detects_conflict_recorded_through_migration_events(self):
        """通过既有 migration owner 操作产生的 field_owner_conflict 事件也要识别。"""
        from crdevolve.store import execute
        execute(self.db, "schema", {
            "request_id": "sch", "op": "register", "version": "v1",
            "required": ["maxReplicas"], "defaults": {}, "revision": 1})
        execute(self.db, "migration", {
            "request_id": "sub", "op": "submit", "name": NAME, "uid": OLD_UID,
            "version": "v1", "rv": 1, "spec": {"maxReplicas": 10}})
        execute(self.db, "migration", {
            "request_id": "own1", "op": "owner", "name": NAME, "uid": OLD_UID,
            "field": "maxReplicas", "owner": "customer"})
        conflict = execute(self.db, "migration", {
            "request_id": "own2", "op": "owner", "name": NAME, "uid": OLD_UID,
            "field": "maxReplicas", "owner": "platform"})
        self.assertEqual(conflict["decision"], "field_owner_conflict")
        pb.submit_customer_values(
            self.db, CUSTOMER, NAME, OLD_UID, {"maxReplicas": 10})

        out = pb.export_bundle(
            self.db, "pkg-ev", NAME, OLD_UID, CUSTOMER,
            target_profile=pb.scale_only_profile())
        self.assertEqual(entry(out["bundle"], "maxReplicas")["ownership"],
                         "disputed")


class Trajectory3DefaultDrTest(BundleHarness):
    """轨迹三：平台为地域填的默认防灾区，来源必须是 schema_default。"""

    def test_03_default_dr_zone_is_labeled_and_intent_fully_preserved(self):
        self.insert_resource()
        self.seed_full_evidence()
        out = self.export_full("pkg-dr")
        bundle = out["bundle"]

        dr = entry(bundle, "drZone")
        self.assertEqual(dr["origin"], pb.SCHEMA_DEFAULT)
        self.assertFalse(dr["customer_authorized"])
        self.assertFalse(dr["customer_signed"])
        self.assertEqual(dr["value"], ZONE)  # 当前值被完整保留用于理解意图

        # 防灾意图作为待决策能力完整保留，状态是等待客户决定
        intents = bundle["preserved_intent"]
        dr_intent = next(i for i in intents
                         if i["capability"] == pb.CAP_DR)
        self.assertEqual(dr_intent["status"], pb.PENDING_DECISION)
        self.assertEqual(dr_intent["origin"], pb.SCHEMA_DEFAULT)
        self.assertEqual(dr_intent["value"], ZONE)
        self.assertFalse(dr_intent["customer_authorized"])
        self.assertTrue(dr_intent["semantic_intent"])
        self.assertTrue(dr_intent["omission_risk"])

        # 不能把防灾区塞进目标并不存在的字段里“假装已转换”
        self.assertNotIn("drZone", bundle["desired"])
        self.assertNotIn("dr", {k.lower() for k in bundle["desired"]})
        # 默认值不是客户可处分/已授权字段
        self.assertNotIn("drZone", bundle["customer_disposable_fields"])
        self.assertEqual(bundle["customer_disposable_fields"], ["maxReplicas"])
        # 此时没有任何客户降级授权
        self.assertEqual(bundle["downgrades"], [])

        # 保真清单不能渲染出可启动的目标启动清单（不能假启动）
        start = pb.render_start_manifest(bundle)
        self.assertEqual(start["decision"], "blocked")
        self.assertFalse(start["startable"])
        self.assertIsNone(start["manifest"])
        self.assertIn(pb.CAP_DR, start["unsupported_capabilities"])

    def test_03b_dr_default_derived_from_schema_defaults_without_ledger(self):
        """即使没有手工来源台账，也能从 schemas.defaults 判定为 schema_default。"""
        self.db.execute(
            "INSERT INTO schemas(version,required,defaults,revision,status)"
            " VALUES(?,?,?,?,?)",
            ("v1", json.dumps(["maxReplicas"]),
             json.dumps({"drZone": ZONE}), 1, "active"))
        self.insert_resource(spec={"maxReplicas": 10, "drZone": ZONE})
        out = self.export_full("pkg-dr-default")
        self.assertEqual(entry(out["bundle"], "drZone")["origin"],
                         pb.SCHEMA_DEFAULT)


class Trajectory4VolumeHandleTest(BundleHarness):
    """轨迹四：供应商运行时写回的内部卷句柄不得作为可移植配置交付。"""

    def test_04_vendor_volume_handle_redacted_and_never_leaks(self):
        self.insert_resource()
        self.seed_full_evidence()
        out = self.export_full("pkg-vol")
        bundle = out["bundle"]

        vol = entry(bundle, "volumeHandle")
        self.assertEqual(vol["origin"], pb.VENDOR_RUNTIME)
        self.assertEqual(vol["disposition"], "excluded_internal")
        self.assertFalse(vol["portable"])
        self.assertTrue(vol["redacted"])
        self.assertIsNone(vol["value"])

        excluded_fields = {x["field"] for x in bundle["excluded"]}
        self.assertIn("volumeHandle", excluded_fields)

        # 不进入可导入 desired，也没有任何目标字段承载它
        self.assertNotIn("volumeHandle", bundle["desired"])
        self.assertFalse(any(
            e["origin"] == pb.VENDOR_RUNTIME and e["portable"]
            for e in bundle["values"]))

        # 最强的泄密断言：整个序列化交付物里都找不到真实句柄串
        serialized = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(HANDLE, serialized)
        self.assertNotIn("vol-8f21c0e2d9b4", serialized)
        stored = pb.get_package_row(self.db, "pkg-vol", 1)["payload"]
        self.assertNotIn(HANDLE, stored)

    def test_04b_importer_rejects_internal_value_smuggled_into_desired(self):
        core = {
            "format": pb.FORMAT_NAME, "format_version": pb.FORMAT_VERSION,
            "subject": {"customer": CUSTOMER, "authenticated": True},
            "resource": {"name": NAME, "uid": OLD_UID,
                          "resource_version": 3},
            "values": [{
                "field": "volumeHandle", "target_field": "volHandle",
                "origin": pb.VENDOR_RUNTIME,
                "disposition": "excluded_internal", "value": None,
            }],
            # 有人试图把句柄通过目标字段夹带进来
            "desired": {"volHandle": HANDLE},
        }
        receipt = pb.isolated_import(core)
        self.assertEqual(receipt["verdict"], pb.INVALID)
        codes = [e["code"] for e in receipt["errors"]]
        self.assertIn("no_internal_value_in_desired", codes)
        self.assertFalse(receipt["success"])


class Trajectory5TargetUnsupportedTest(BundleHarness):
    """轨迹五：目标隔离导入器必须给出具体不可迁移能力，不能假报成功。"""

    def _register_conversion_path(self):
        self.db.execute(
            "INSERT INTO schemas(version,required,defaults,revision,status)"
            " VALUES(?,?,?,?,?)",
            ("v1", json.dumps(["maxReplicas"]),
             json.dumps({"drZone": ZONE}), 1, "active"))
        self.db.execute(
            "INSERT INTO schemas(version,required,defaults,revision,status)"
            " VALUES(?,?,?,?,?)",
            ("v2", json.dumps(["scalingMax"]), "{}", 1, "draft"))
        self.db.execute(
            "INSERT INTO edges(id,source,target,rename,status)"
            " VALUES(?,?,?,?,?)",
            ("edge-12", "v1", "v2",
             json.dumps({"maxReplicas": "scalingMax"}), "approved"))

    def test_05_isolated_importer_lists_unsupported_capability_truthfully(self):
        self._register_conversion_path()
        self.insert_resource()
        self.seed_full_evidence()

        # 本地 schema.convert 确实返回非空 —— 但这不能作为可导入/业务安全证明
        converted = convert(self.db, "v1", "v2", full_spec())
        self.assertIsNotNone(converted)
        self.assertTrue(converted)
        self.assertEqual(converted["scalingMax"], STORED_SCALE)

        out = self.export_full("pkg-target")
        receipt = out["import"]

        # 交付前已由隔离导入器验证；结论是挂起而非成功
        self.assertEqual(receipt["importer"],
                         "crdevolve.isolated-target-importer")
        self.assertTrue(receipt["isolated"])
        self.assertEqual(receipt["verdict"], pb.HELD)
        self.assertFalse(receipt["startable"])
        self.assertFalse(receipt["importable"])
        self.assertFalse(receipt["success"])
        self.assertFalse(receipt["import_success"])
        self.assertIsNone(receipt["certificate"])  # 没有“导入成功”证明

        # 具体列出无法迁移的能力，而不是笼统失败
        self.assertIn(pb.CAP_DR, receipt["unsupported_capabilities"])
        self.assertIn(pb.CAP_DR,
                      out["bundle"]["unsupported_capabilities"])
        detail = next(d for d in receipt["unsupported_capability_details"]
                      if d["capability"] == pb.CAP_DR)
        self.assertTrue(detail["reason"])
        self.assertTrue(detail["omission_risk"])
        self.assertEqual(detail["required_action"],
                         "customer_signed_downgrade_scope")
        # 内部卷句柄属于“排除项”，不是待客户决策的可迁移能力
        self.assertNotIn(pb.CAP_VOLUME, receipt["unsupported_capabilities"])

        # 顶层导出结果同样不得声称可启动；当前只能交付保真中立清单
        self.assertEqual(out["kind"], pb.FAITHFUL)
        self.assertFalse(out["startable"])
        self.assertEqual(
            out["delivery"],
            "faithful_neutral_manifest_pending_decision")

    def test_05b_naive_converted_json_is_semantically_rejected(self):
        """只按 convert 改名 + 投影目标字段得到的“能被目标接受的 JSON”，
        在业务语义校验下会因缺少防灾区决定而被挂起（防止静默单区降级）。"""
        self._register_conversion_path()
        converted = convert(self.db, "v1", "v2", full_spec())
        naive_desired = {"scalingMax": converted["scalingMax"]}  # 投影到 v2 字段
        naive_envelope = {
            "format": pb.FORMAT_NAME, "format_version": pb.FORMAT_VERSION,
            "subject": {"customer": CUSTOMER, "authenticated": True},
            "resource": {"name": NAME, "uid": OLD_UID, "resource_version": 3},
            "values": [],  # 朴素 JSON 没有来源/意图台账
            "desired": naive_desired,
        }
        # JSON 格式本身合法、目标字段也存在
        receipt = pb.isolated_import(naive_envelope)
        self.assertEqual(receipt["verdict"], pb.HELD)
        self.assertIn(pb.CAP_DR, receipt["unsupported_capabilities"])
        self.assertFalse(receipt["certified_startable"])

    def test_05c_malformed_or_tampered_bundle_is_invalid(self):
        bad = pb.isolated_import({"hello": "world"})
        self.assertEqual(bad["verdict"], pb.INVALID)
        self.assertFalse(bad["success"])

        self.insert_resource(spec={"maxReplicas": 10})
        out = pb.export_bundle(self.db, "pkg-tamper", NAME, OLD_UID, CUSTOMER,
                               target_profile=pb.scale_only_profile())
        bundle = out["bundle"]
        bundle["desired"]["scalingMax"] = 999  # 篡改封存内容
        receipt = pb.isolated_import(bundle, pb.scale_only_profile())
        self.assertEqual(receipt["verdict"], pb.INVALID)
        self.assertTrue(any(c["check"] == "seal_valid" and not c["ok"]
                            for c in receipt["checks"]))


class Trajectory6LateDowngradeTest(BundleHarness):
    """轨迹六：客户后补降级授权 -> 可启动的新修订；旧包永不被改写。"""

    def _export_and_sign_v1(self, package_id="pkg-dg"):
        self.insert_resource()
        self.seed_full_evidence()
        out = self.export_full(package_id)
        self.assertEqual(out["import_verdict"], pb.HELD)
        signed = pb.sign_package(self.db, package_id, CUSTOMER,
                                 signature="tenant-sign-v1")
        self.assertEqual(signed["decision"], "signed")
        return out

    def test_06_late_signed_downgrade_upgrades_with_new_immutable_revision(self):
        out = self._export_and_sign_v1()
        original_v1_payload = pb.get_package_row(self.db, "pkg-dg", 1)["payload"]
        original_v1_hash = out["bundle"]["seal"]["payload_hash"]

        # 客户事后补签单区降级范围
        dg = pb.authorize_downgrade(
            self.db, "pkg-dg", CUSTOMER, uid=OLD_UID,
            capability=pb.CAP_DR, scope="single_zone",
            authorization_id="downgrade-1", signature="tenant-downgrade-sign")
        self.assertEqual(dg["decision"], "downgrade_authorized")
        self.assertEqual(dg["revision"], 2)
        self.assertEqual(dg["kind"], pb.TARGET)

        # 目标隔离导入器现在给出可启动证明，并保留残余风险
        receipt = dg["import"]
        self.assertEqual(receipt["verdict"], pb.IMPORTABLE)
        self.assertTrue(receipt["startable"])
        self.assertTrue(receipt["certified_startable"])
        self.assertIsNotNone(receipt["certificate"])
        self.assertEqual(receipt["unsupported_capabilities"], [])
        self.assertTrue(receipt["residual_risks"])
        self.assertIn("单区", receipt["residual_risks"][0]["risk"])

        rev2 = dg["bundle"]
        self.assertEqual(rev2["unsupported_capabilities"], [])
        start = pb.render_start_manifest(rev2)
        self.assertEqual(start["decision"], "start_ready")
        self.assertTrue(start["startable"])
        target_manifest = start["manifest"]
        self.assertEqual(target_manifest["spec"], {"scalingMax": SIGNED_SCALE})
        self.assertEqual(target_manifest["metadata"]["uid"], OLD_UID)
        self.assertEqual(target_manifest["metadata"]["packageRevision"], 2)
        self.assertEqual(
            target_manifest["acknowledgedDowngrades"][0]["capability"],
            pb.CAP_DR)

        # 跨平台递送：序列化为 JSON 文本，在“目标侧”进程外解析后仍可导入
        wire = pb.bundle_to_json(rev2)
        self.assertIsInstance(wire, str)
        remote = pb.bundle_from_json(wire)
        remote_receipt = pb.IsolatedImporter().import_bundle(remote)
        self.assertEqual(remote_receipt["verdict"], pb.IMPORTABLE)
        self.assertTrue(remote_receipt["startable"])

        self.assertEqual(rev2["desired"]["scalingMax"], SIGNED_SCALE)
        dg_entry = rev2["downgrades"][0]
        self.assertEqual(dg_entry["capability"], pb.CAP_DR)
        self.assertEqual(dg_entry["scope"], "single_zone")
        self.assertEqual(dg_entry["authorized_by"], CUSTOMER)
        self.assertEqual(dg_entry["signature"], "tenant-downgrade-sign")
        dr_intent = next(i for i in rev2["preserved_intent"]
                         if i["capability"] == pb.CAP_DR)
        self.assertEqual(dr_intent["status"], pb.DOWNGRADE_AUTHORIZED)
        self.assertIn("resolution", dr_intent)
        # 新修订仍明确不再保证原防灾等级
        self.assertTrue(dr_intent["resolution"]["residual_risk"])

        # 版本链：只有 1、2 两个修订，且子修订指向父哈希
        self.assertEqual(pb.list_revisions(self.db, "pkg-dg"), [1, 2])
        self.assertEqual(rev2["lineage"]["parent_revision"], 1)
        self.assertEqual(rev2["lineage"]["parent_hash"], original_v1_hash)

        # 从数据库重新读取并在隔离导入器复核：v1 held、v2 importable
        self.assertEqual(
            pb.verify_package(self.db, "pkg-dg", 1)["decision"], pb.HELD)
        self.assertTrue(
            pb.verify_package(self.db, "pkg-dg", 2)["startable"])

        # 旧包 v1 原封不动：仍是保真中立、held、无降级授权
        v1_row = pb.get_package_row(self.db, "pkg-dg", 1)
        self.assertEqual(v1_row["payload"], original_v1_payload)
        v1 = json.loads(v1_row["payload"])
        self.assertEqual(v1["kind"], pb.FAITHFUL)
        self.assertEqual(v1["target_validation"]["verdict"], pb.HELD)
        self.assertEqual(v1["downgrades"], [])
        self.assertEqual(
            next(i for i in v1["preserved_intent"]
                 if i["capability"] == pb.CAP_DR)["status"],
            pb.PENDING_DECISION)

        # 当前 spec 再怎么漂移，也不能改写旧修订，且升级仍源自父修订
        self.db.execute(
            "UPDATE resources SET spec=?, rv=9 WHERE name=?",
            (json.dumps({"maxReplicas": 999,
                         "drZone": "another-zone",
                         "volumeHandle": HANDLE}), NAME))
        rewrite = pb.export_bundle(self.db, "pkg-dg", NAME, OLD_UID, CUSTOMER)
        self.assertEqual(rewrite["decision"], "revision_sealed")
        self.assertEqual(
            pb.get_package_row(self.db, "pkg-dg", 1)["payload"],
            original_v1_payload)
        rev2_reloaded = pb.load_bundle(self.db, "pkg-dg", 2)
        self.assertEqual(rev2_reloaded["desired"]["scalingMax"], SIGNED_SCALE)

        # 数据库级 append-only：直接 UPDATE/DELETE 修订行也被触发器拒绝
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "UPDATE pb_packages SET kind=? WHERE package_id=? AND revision=1",
                (pb.TARGET, "pkg-dg"))
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "DELETE FROM pb_packages WHERE package_id='pkg-dg'")

        # 同名新 UID 不能领取含降级授权的任何修订
        denied = pb.claim_package(self.db, "pkg-dg", uid=NEW_UID, revision=2)
        self.assertEqual(denied["decision"], "identity_mismatch")

        # 其他客户不能替该包签署降级
        attacker = pb.authorize_downgrade(
            self.db, "pkg-dg", "tenant-attacker",
            authorization_id="dg-bad")
        self.assertEqual(attacker["decision"], "principal_mismatch")

    def test_06b_cannot_authorize_unrelated_or_anonymous_downgrade(self):
        self._export_and_sign_v1("pkg-dg2")
        anon = pb.authorize_downgrade(self.db, "pkg-dg2", None)
        self.assertEqual(anon["decision"], "unauthenticated")
        weird = pb.authorize_downgrade(
            self.db, "pkg-dg2", CUSTOMER,
            capability="quantum_dr", authorization_id="dg-x")
        self.assertEqual(weird["decision"], "unknown_capability")


class PrincipalAndDispatchTest(BundleHarness):
    def test_export_requires_authenticated_principal(self):
        self.insert_resource(spec={"maxReplicas": 1})
        self.assertEqual(
            pb.export_bundle(self.db, "p0", NAME, OLD_UID, None)["decision"],
            "unauthenticated")
        self.assertEqual(
            pb.export_bundle(
                self.db, "p0", NAME, OLD_UID,
                principal={"customer": CUSTOMER,
                            "authenticated": False})["decision"],
            "unauthenticated")

    def test_empty_spec_cannot_open_certified_bundle(self):
        # 直接呼应“连空 spec 也可开单”的批评：空 spec 且无任何证据时，
        # portable_bundle 不出包、不存档，而不是发一张空洞/成功证明。
        self.db.execute(
            "INSERT INTO resources VALUES(?,?,?,?,?,?)",
            ("empty-controller", "uid-e", "v1", 1, "{}", "live"))
        out = pb.export_bundle(self.db, "pkg-empty", "empty-controller",
                               "uid-e", CUSTOMER)
        self.assertEqual(out["decision"], "empty_configuration")
        self.assertIsNone(pb.get_package_row(self.db, "pkg-empty", 1))

    def test_token_authentication_roundtrip(self):
        token = pb.issue_token(self.db, CUSTOMER, token="tok-1")
        self.assertEqual(pb.authenticate(self.db, token), CUSTOMER)
        self.assertIsNone(pb.authenticate(self.db, "nope"))

    def test_run_dispatch_end_to_end(self):
        self.insert_resource(spec={"maxReplicas": 5})
        r1 = pb.run(self.db, {
            "op": "submit_values", "customer": CUSTOMER, "name": NAME,
            "uid": OLD_UID, "values": {"maxReplicas": 5}})
        self.assertEqual(r1["decision"], "signed")
        r2 = pb.run(self.db, {
            "op": "export", "package_id": "via-run", "customer": CUSTOMER,
            "name": NAME, "uid": OLD_UID,
            "target_profile": pb.scale_only_profile()})
        self.assertEqual(r2["decision"], "exported")
        r3 = pb.run(self.db, {"op": "sign", "package_id": "via-run",
                              "customer": CUSTOMER})
        self.assertEqual(r3["decision"], "signed")
        r4 = pb.run(self.db, {"op": "claim", "package_id": "via-run",
                              "uid": OLD_UID})
        self.assertEqual(r4["decision"], "claimed")


if __name__ == "__main__":
    unittest.main()
