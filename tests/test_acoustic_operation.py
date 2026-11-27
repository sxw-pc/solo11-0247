import math
import unittest

from crdevolve.store import connect, one, rows
from crdevolve.noise_sensor import sample as legacy_sample
from crdevolve.night_operation import provisional_run
from crdevolve import acoustic_operation as ac


class AcousticOperationTest(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        ac.register_permit(self.db, "site-a", day_limit_db=85, night_limit_db=75,
                           tone_correction_db=6, night_start=22, night_end=6,
                           min_coverage=0.5, rack_limit_c=45, min_redundancy=1)
        ac.register_instrument(self.db, "slm-1", calibrated_until=10000)
        ac.register_point(self.db, "p-north", "site-a", "fence-north")
        ac.register_fan(self.db, "fan-1", "site-a", "base-v1")

    def tearDown(self):
        self.db.close()

    def sample(self, sid, db_a, at, duration=1.0, tone="none", rpm=3000,
               background=30, instrument="slm-1", recorded_at=None,
               point="p-north", fan="fan-1"):
        return ac.record_sample(self.db, sid, "site-a", point, db_a, background,
                                at, duration, tone, fan, rpm, instrument,
                                recorded_at=recorded_at)

    def telemetry(self, tid, at, rpm, temp_c, redundancy=2, load=0.8,
                  rack="rack-1", fan="fan-1"):
        return ac.record_telemetry(self.db, tid, fan, at, rpm, rack, temp_c,
                                   load, redundancy)

    def test_provisional_average_passes_but_energy_leq_denies_night_run(self):
        # 旧系统：先记 40，再记 100，算术平均 70，仍放行
        legacy_sample(self.db, "s1", "site-a", 40, 22)
        self.assertTrue(provisional_run(self.db, "site-a"))
        legacy_sample(self.db, "s2", "site-a", 100, 23)
        self.assertTrue(provisional_run(self.db, "site-a"))

        # 同一对事件按真实时长与声能计算：夜间保护时段的正式许可必须改变
        self.sample("n1", 40, 22, rpm=1200)
        self.sample("n2", 100, 23, rpm=3000)
        self.telemetry("t1", 22, 3000, 40)
        self.telemetry("t2", 23, 3000, 41)
        result = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 22, 24, "a1")
        self.assertEqual(result["decision"], "denied")
        self.assertEqual(result["reason"], "noise_exceeded")
        expected = 10 * math.log10((10 ** 4 + 10 ** 10) / 2)
        self.assertAlmostEqual(result["leq"], expected, places=6)
        self.assertGreater(result["leq"], 75)

    def test_hood_retest_permits_night_run_without_customer_delay(self):
        # 高负载触发的 100 分贝事件与住户投诉
        self.sample("before-1", 70, 22)
        self.sample("before-2", 100, 23)
        self.telemetry("tb1", 22, 3000, 40)
        self.telemetry("tb2", 23, 3000, 41)
        before = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 22, 24, "a-before")
        self.assertEqual(before["reason"], "noise_exceeded")
        ac.file_complaint(self.db, "cmp1", "site-a", "p-north", 24,
                          "continuous roar outside bedroom window")

        self.assertEqual(ac.propose_plan(self.db, "p-hood", "site-a", "hood")["decision"], "proposed")
        self.assertEqual(ac.report_construction(self.db, "c-hood", "fan-1", "hood",
                                                "complete", 30)["decision"], "duct_uncertain")
        ac.signoff(self.db, "sg-t", "c-hood", "field-lab", "independent_temperature", 31)
        ac.signoff(self.db, "sg-a", "c-hood", "field-lab", "independent_acoustic", 31)
        # 隔音罩增加排风阻力：风机提速补偿，真实温升仍在机柜限值内
        self.telemetry("tc1", 31, 3200, 42)
        self.telemetry("tc2", 32, 3200, 43)
        ack = ac.acknowledge_construction(self.db, "c-hood", "hood-v1", 32, evidence_start=31)
        self.assertEqual(ack["decision"], "acknowledged")
        self.assertEqual(ack["observed"], "complete")

        # 次夜邻界复测：罩后声级合格，机柜温度合格
        self.sample("re-1", 68, 46, rpm=3200)
        self.sample("re-2", 66, 47, rpm=3200)
        self.telemetry("tr1", 46, 3200, 42)
        self.telemetry("tr2", 47, 3200, 42)
        result = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 46, 48, "a-hood")
        self.assertEqual(result["decision"], "permitted")
        self.assertLess(result["leq"], 75)
        self.assertLessEqual(result["max_temp_c"], 45)

        # 独立复测必须签收，缺签收时方案不能关闭
        self.assertEqual(ac.close_plan(self.db, "p-hood", cost_bearer="platform",
                                       maintenance_risk="x")["decision"], "retest_signoff_missing")
        ac.signoff(self.db, "sg-retest", "a-hood", "independent-acoustic-lab",
                   "independent_retest", 48)

        # 住户投诉处理必须签收
        self.assertEqual(ac.close_complaint(self.db, "cmp1")["decision"], "signoff_missing")
        ac.signoff(self.db, "sg-res", "cmp1", "resident-li", "resident", 49)
        self.assertEqual(ac.close_complaint(self.db, "cmp1")["decision"], "closed")

        # 施工费与新的维护风险由平台承担
        self.assertEqual(ac.close_plan(self.db, "p-hood", cost_bearer="customer",
                                       maintenance_risk="x")["decision"], "cost_bearer_invalid")
        self.assertEqual(ac.close_plan(self.db, "p-hood", cost_bearer="platform",
                                       maintenance_risk="")["decision"], "maintenance_risk_missing")
        closed = ac.close_plan(self.db, "p-hood", cost_bearer="platform",
                               maintenance_risk="quarterly hood seal inspection")
        self.assertEqual(closed["decision"], "closed")
        plan = one(self.db, "SELECT * FROM acoustic_plans WHERE id='p-hood'")
        self.assertEqual(plan["cost_bearer"], "platform")
        self.assertTrue(plan["maintenance_risk"])
        # 客户批作业按时完成：没有任何客户影响记录
        self.assertEqual(rows(self.db, "SELECT * FROM acoustic_impacts"), [])

    def test_shift_plan_lowers_night_level_with_customer_credit(self):
        self.assertEqual(ac.propose_plan(self.db, "p-shift", "site-a", "shift")["decision"], "proposed")
        # 合同允许范围内把批作业移到白天：结果延后 8 小时，约定减免 500
        moved = ac.record_impact(self.db, "i1", "p-shift", "cust-a", "batch-1",
                                 30, 38, 500, "accepted")
        self.assertEqual(moved["decision"], "recorded")
        # 夜间风机降速，邻界声级下降且机柜不过温
        self.sample("sh-1", 60, 22, rpm=1500)
        self.sample("sh-2", 58, 23, rpm=1500)
        self.telemetry("ts1", 22, 1500, 40, load=0.4)
        self.telemetry("ts2", 23, 1500, 40, load=0.4)
        result = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 22, 24, "a-shift")
        self.assertEqual(result["decision"], "permitted")
        self.assertLess(result["leq"], 60)
        self.assertEqual(ac.close_plan(self.db, "p-shift")["decision"], "closed")
        impact = one(self.db, "SELECT * FROM acoustic_impacts WHERE id='i1'")
        self.assertEqual(impact["actual_due"] - impact["original_due"], 8)
        self.assertEqual(impact["credit"], 500)

    def test_uncalibrated_instrument_sample_cannot_support_permit(self):
        ac.register_instrument(self.db, "slm-old", calibrated_until=100)
        r = self.sample("old-1", 70, 150, instrument="slm-old")
        self.assertEqual(r["decision"], "instrument_uncalibrated")
        row = one(self.db, "SELECT * FROM acoustic_samples WHERE id='old-1'")
        self.assertEqual(row["status"], "invalid_calibration")
        a = ac.assess(self.db, "a-cal", "site-a", "p-north", "day", 150, 152)
        self.assertEqual(a["decision"], "insufficient_coverage")

    def test_unclassified_tone_blocks_formal_assessment(self):
        self.sample("u1", 70, 22, tone="unknown")
        a = ac.assess(self.db, "a-unknown", "site-a", "p-north", "night", 22, 24)
        self.assertEqual(a["decision"], "tone_unclassified")

    def test_pure_tone_misjudgment_overturns_declaration(self):
        # 纯音误判为无：未加许可修正时刚好合格并发出合规声明
        self.sample("tone-1", 72, 22)
        self.sample("tone-2", 72, 23)
        self.telemetry("tt1", 22, 3000, 40)
        self.telemetry("tt2", 23, 3000, 40)
        first = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 22, 24, "a-tone")
        self.assertEqual(first["decision"], "permitted")
        ac.declare(self.db, "d1", "site-a", 22, 24, "compliant", "a-tone")

        # 重新判定为突出纯音，按场地许可附加修正后超标
        ac.reclassify_tone(self.db, "tone-1", "prominent")
        ac.reclassify_tone(self.db, "tone-2", "prominent")
        second = ac.assess(self.db, "a-tone-2", "site-a", "p-north", "night", 22, 24)
        self.assertEqual(second["decision"], "exceeded")
        self.assertAlmostEqual(second["leq"], 78.0, places=6)

        # 更正必须送达许可方和受影响客户；原声明留原件
        self.assertEqual(ac.correct_declaration(self.db, "k0", "d1", "tone reclassified",
                                                "exceeded", ["cust-a"], 30)["decision"],
                         "notification_incomplete")
        corrected = ac.correct_declaration(self.db, "k1", "d1", "tone reclassified prominent",
                                           "exceeded", ["licensor", "cust-a"], 30)
        self.assertEqual(corrected["decision"], "corrected")
        original = one(self.db, "SELECT * FROM acoustic_declarations WHERE id='d1'")
        self.assertEqual(original["decision"], "compliant")
        self.assertEqual(original["status"], "overturned")
        fix = one(self.db, "SELECT * FROM acoustic_corrections WHERE id='k1'")
        self.assertEqual(fix["corrected"], "exceeded")
        self.assertIn("licensor", fix["notified"])
        self.assertIn("cust-a", fix["notified"])

    def test_moved_resident_point_cannot_be_averaged_across_generations(self):
        ac.register_point(self.db, "p-res", "site-a", "bedroom-window")
        self.sample("m1", 70, 22, point="p-res")
        self.sample("m2", 70, 23, point="p-res")
        ac.move_point(self.db, "p-res", "bedroom-window-relocated", 24)
        self.sample("m3", 60, 25, point="p-res")
        self.sample("m4", 60, 26, point="p-res")
        mixed = ac.assess(self.db, "a-mixed", "site-a", "p-res", "night", 22, 28)
        self.assertEqual(mixed["decision"], "point_moved")
        after = ac.assess(self.db, "a-after", "site-a", "p-res", "night", 25, 27)
        self.assertEqual(after["decision"], "compliant")
        self.assertAlmostEqual(after["leq"], 60.0, places=6)

    def test_partial_construction_during_outage_requires_independent_evidence(self):
        # 测量端断网期间施工队装上部分隔音罩，控制端不知风道是否改变
        self.assertEqual(ac.report_construction(self.db, "c1", "fan-1", "hood",
                                                "partial", 96)["decision"], "duct_uncertain")
        # 重启后不得直接按旧风机曲线继续满载
        self.assertEqual(ac.restart_fan(self.db, "fan-1")["decision"], "duct_state_unknown")
        self.assertEqual(ac.night_permit(self.db, "site-a", "p-north", "fan-1",
                                         96, 98, "a-outage")["decision"], "duct_state_unknown")

        # 真实样本在案；事后补报一张低噪声样本不得充当证据
        self.sample("real-1", 60, 96, recorded_at=96)
        self.sample("real-2", 60, 97, recorded_at=97)
        backfilled = self.sample("late-1", 50, 96, recorded_at=300)
        self.assertTrue(backfilled["backfilled"])
        # 风道不明期间机柜实际过热
        self.telemetry("to1", 96, 3000, 55)
        self.telemetry("to2", 97, 3000, 56)
        ac.signoff(self.db, "sg-t", "c1", "field-lab", "independent_temperature", 98)
        ac.signoff(self.db, "sg-a", "c1", "field-lab", "independent_acoustic", 98)
        # 现场温度证据显示超限，不能认回施工状态
        self.assertEqual(ac.acknowledge_construction(self.db, "c1", "hood-partial-v1", 98,
                                                     evidence_start=96)["decision"],
                         "thermal_limit_exceeded")

        # 降速并核实风道后，近期独立证据合格，认回已发生的局部施工
        self.telemetry("to3", 98, 2000, 41)
        self.telemetry("to4", 99, 2000, 41)
        ack = ac.acknowledge_construction(self.db, "c1", "hood-partial-v1", 100,
                                          evidence_start=98)
        self.assertEqual(ack["decision"], "acknowledged")
        self.assertEqual(ack["observed"], "partial")
        resumed = ac.restart_fan(self.db, "fan-1")
        self.assertEqual(resumed["decision"], "resumed")
        self.assertEqual(resumed["curve"], "hood-partial-v1")

        # 过热时段依旧被拒，补报的低噪声样本掩盖不了实际高温
        self.sample("real-3", 58, 98, recorded_at=98)
        self.sample("real-4", 58, 99, recorded_at=99)
        hot = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 96, 98, "a-hot")
        self.assertEqual(hot["decision"], "denied")
        self.assertEqual(hot["reason"], "cooling_risk")
        assessment = one(self.db, "SELECT * FROM acoustic_assessments WHERE id='a-hot'")
        self.assertEqual(assessment["samples"], 2)
        ok = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 98, 100, "a-ok")
        self.assertEqual(ok["decision"], "permitted")

    def test_noise_pass_cannot_be_bought_with_rack_overtemperature(self):
        # 风机降速让噪声合格，但同一时段机柜过温：许可仍须拒绝
        self.sample("cool-1", 58, 22, rpm=900)
        self.sample("cool-2", 57, 23, rpm=900)
        self.telemetry("th1", 22, 900, 51)
        self.telemetry("th2", 23, 900, 52)
        result = ac.night_permit(self.db, "site-a", "p-north", "fan-1", 22, 24, "a-slow")
        self.assertEqual(result["decision"], "denied")
        self.assertEqual(result["reason"], "cooling_risk")
        self.assertEqual(one(self.db, "SELECT decision FROM acoustic_assessments"
                             " WHERE id='a-slow'")["decision"], "compliant")

    def test_customer_refusal_blocks_shift_and_missing_credit_is_rejected(self):
        ac.propose_plan(self.db, "p-shift", "site-a", "shift")
        refused = ac.record_impact(self.db, "i1", "p-shift", "cust-a", "batch-1",
                                   30, 30, 0, "refused")
        self.assertEqual(refused["decision"], "recorded")
        # 客户拒绝移时：没有已接受的移时，方案不能关闭
        self.assertEqual(ac.close_plan(self.db, "p-shift")["decision"], "customer_refused")
        self.assertEqual(one(self.db, "SELECT status FROM acoustic_plans"
                             " WHERE id='p-shift'")["status"], "proposed")
        # 结果实际延后却不给约定减免：拒绝记录
        no_credit = ac.record_impact(self.db, "i2", "p-shift", "cust-b", "batch-2",
                                     30, 38, 0, "accepted")
        self.assertEqual(no_credit["decision"], "credit_missing")


if __name__ == "__main__":
    unittest.main()
