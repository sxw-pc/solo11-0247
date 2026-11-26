"""客户真实损失赔偿的六条验收轨迹。

运行：``python -B -m unittest discover -s tests -v``

六条核心轨迹：
1. 甲无损失败（failed 检查点但业务无损 -> 0 赔偿）；
2. 乙有损成功（converted 却真实停服三窗口 -> 照赔，费用分别归因）；
3. 丙换 UID 重试（核实客户唯一重提 -> 一个短窗口只赔一次）；
4. 不同时间基准（客户日志/控制器/计算商账单对齐到合同时钟）；
5. 替代计算完成（平台购买经确认的替代窗口 -> 任务完成、现金赔偿抵扣）；
6. 计算商退款退票（信用与追偿权分离；关账后迟到回单/退票走更正分录）。

每个轨迹都会打印“客户实际完成的任务”和“逐方应收应付”。
"""
import json
import sys
import unittest

# 验收输出含中文；即使运行环境是 POSIX/C locale，也不让打印导致用例失败。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from crdevolve.store import connect
from crdevolve import customer_remedy as cr


def show(title, report):
    print("\n" + "=" * 78)
    print(title)
    print("-" * 78)
    print(cr.render_summary(report))


def rulings(report):
    return {f["uid"] + ":" + f["checkpoint_status"]: f["ruling"]
            for f in report["checkpoint_findings"]}


class TrajectoryOneJia(unittest.TestCase):
    """轨迹 1：甲无损失败 —— 内部 failed 状态不得无损得款。"""

    def test_jia_failed_checkpoint_without_business_loss_gets_zero(self):
        report = cr.settle_case(cr.jia_case())
        show("轨迹1 甲：failed 检查点 / 旧控制器持续服务 / 业务零失败", report)

        self.assertEqual(report["decision"], "no_customer_loss")
        self.assertFalse(report["eligible"])
        self.assertEqual(report["events"], [])
        self.assertEqual(report["missed_windows"], [])
        self.assertEqual(report["outage_credit"]["gross"], 0)
        self.assertEqual(report["customer_credit"]["cash_total"], 0)
        self.assertEqual(report["obligations"], [])

        # 客户任务全部准时真实完成 —— 输出实际完成任务。
        completed = report["completed_tasks"]
        self.assertEqual([t["task_id"] for t in completed], ["J-T1"])
        self.assertEqual(completed[0]["status"], "completed_on_time")
        self.assertTrue(completed[0]["timely"])
        self.assertEqual(completed[0]["completer"], "customer_legacy_path")

        # 那条 failed 检查点被正确裁定为“无损内部失败”，而不是赔偿计数。
        self.assertEqual(
            rulings(report)["uid-jia:failed"],
            "lossless_internal_failure_no_credit",
        )
        # 逐方应收应付：无人欠钱。
        self.assertEqual(report["party_positions"]["customer"]["receivable"], 0)
        self.assertEqual(report["party_positions"]["platform"]["payable"], 0)


class TrajectoryTwoYi(unittest.TestCase):
    """轨迹 2：乙有损成功 —— converted 不能拒赔，三窗口 + 多付费用。"""

    def setUp(self):
        self.report = cr.settle_case(cr.yi_case("cash"))

    def test_lossy_converted_is_eligible_and_counts_three_windows(self):
        show("轨迹2 乙：converted 但错误默认地域 / 连失三窗口 / 自行转移",
             self.report)
        r = self.report
        self.assertEqual(r["decision"], "remedy_settled")
        self.assertTrue(r["eligible"])
        self.assertEqual(r["missed_windows"], ["Y-W1", "Y-W2", "Y-W3"])
        self.assertEqual(len(r["events"]), 3)
        self.assertTrue(all(e["kind"] == "window_missed" for e in r["events"]))
        self.assertEqual(r["outage_credit"]["gross"], 300)
        # converted 状态被明确裁定为“成功状态下仍有真实客户损失”。
        self.assertEqual(
            rulings(r)["uid-yi:converted"],
            "converted_but_real_customer_loss_still_eligible",
        )

    def test_actually_completed_tasks_are_reported_with_completer(self):
        r = self.report
        by_id = {t["task_id"]: t for t in r["completed_tasks"]}
        # 自行转移后下午补交：真实完成但相对约定窗口迟到。
        for i in (1, 2, 3):
            t = by_id[f"Y-T{i}"]
            self.assertEqual(t["status"], "completed_late")
            self.assertFalse(t["timely"])
            self.assertEqual(t["completer"], "customer_self_transfer")
            self.assertIsNotNone(t["completed_at"])
        # 本来健康的任务也在“实际完成”清单里，但不会得到赔偿。
        self.assertEqual(by_id["Y-TOK"]["status"], "completed_on_time")

    def test_fees_attributed_separately_not_one_aggregate_draft(self):
        a = self.report["attribution"]
        self.assertEqual(a["compute_invalid_collected_recoverable"], 240)
        self.assertEqual(a["by_provider"], {"compute_provider": 240})
        self.assertEqual(a["customer_duplicate_own_cost"], 60)
        self.assertEqual(a["platform_service_fee"], 150)
        # 仅按账单会赔到那笔正常完成的 50；本方案明确剔除。
        self.assertEqual(a["billed_but_completed_normally_excluded"], 50)
        healthy = next(c for c in self.report["charges"] if c["id"] == "Y-CH-HEALTHY")
        self.assertFalse(healthy["included_in_recovery"])
        self.assertEqual(healthy["excluded_reason"], "task_completed_normally")
        # 客户自己的重复提交费不进入任何平台义务/追偿。
        for ch in self.report["charges"]:
            if ch["category"] == "customer_duplicate":
                self.assertFalse(ch["included_in_recovery"])

    def test_per_party_receivables_and_payables(self):
        r = self.report
        self.assertEqual(r["customer_credit"]["cash_total"], 540)  # 300 + 240
        obligations = {(o["creditor"], o["debtor"], o["kind"]): o["amount"]
                       for o in r["obligations"]}
        self.assertEqual(
            obligations[("customer", "platform", "sla_outage_credit_cash")], 300)
        self.assertEqual(
            obligations[("customer", "platform", "invalid_compute_fee_advance")], 240)
        self.assertEqual(
            obligations[("platform", "compute_provider", "compute_refund_recovery")],
            240)

        pos = r["party_positions"]
        self.assertEqual(pos["customer"]["receivable"], 540)
        self.assertEqual(pos["customer"]["payable"], 0)
        self.assertEqual(pos["customer"]["pending_net_receivable"], 540)
        self.assertEqual(pos["platform"]["payable"], 540)
        self.assertEqual(pos["platform"]["receivable"], 240)
        self.assertEqual(pos["platform"]["pending_net_receivable"], -300)
        self.assertEqual(pos["compute_provider"]["payable"], 240)
        # 计算商已实收 350（240 无效 + 60 客户重复 + 50 健康任务）。
        self.assertEqual(pos["compute_provider"]["historical_received"], 350)
        self.assertEqual(pos["platform"]["historical_received"], 150)
        self.assertEqual(pos["customer"]["historical_paid"], 500)
        self.assertEqual(pos["customer"]["customer_duplicate_self_cost"], 60)

    def test_naive_status_counters_fail(self):
        """把 failed 换成 converted 计数同样无法得到 甲0/乙赔/丙短窗口。"""
        # 乙只有一条 converted 检查点、零条 failed：
        self.assertEqual(
            sum(1 for c in cr.yi_case()["checkpoints"] if c["status"] == "failed"),
            0,
        )
        self.assertEqual(
            sum(1 for c in cr.yi_case()["checkpoints"] if c["status"] == "converted"),
            1,
        )
        # 但乙有三个真实错过窗口 —— 状态计数与客户损失脱钩。
        self.assertEqual(len(self.report["missed_windows"]), 3)


class TrajectoryThreeBing(unittest.TestCase):
    """轨迹 3：丙换 UID 重试 —— 核实重提任务，短窗口只赔一次。"""

    def test_uid_rebuild_verified_resubmission_single_short_event(self):
        report = cr.settle_case(cr.bing_case())
        show("轨迹3 丙：同名换 UID / 核实唯一重提 / 旧检查点迟到成功", report)

        self.assertEqual(report["decision"], "remedy_settled")
        self.assertEqual(len(report["events"]), 1)
        event = report["events"][0]
        self.assertEqual(event["kind"], "short_window_lost")
        self.assertEqual(event["window"], "B-W1")
        self.assertEqual(event["credit"], 40)
        # 对齐后：09:12 首次客户失败 -> 09:28 新 UID 任务交付 = 16 分钟。
        self.assertEqual(event["outage_minutes_to_completion"], 16)
        self.assertEqual(report["outage_credit"]["gross"], 40)
        self.assertEqual(report["customer_credit"]["cash_total"], 40)

        # 客户日志核实：req-bing-resubmit-7788 确实重提为 B-T2。
        self.assertEqual(len(report["resubmission_findings"]), 1)
        rf = report["resubmission_findings"][0]
        self.assertEqual(rf["new_task"], "B-T2")
        self.assertEqual(rf["resubmission_of"], "B-T1")
        self.assertTrue(rf["verified_against_customer_log"])
        self.assertTrue(rf["operative"])

        # 只有新 UID 的 B-T2 实际完成；旧 UID 的 B-T1 不算完成。
        ids = [t["task_id"] for t in report["completed_tasks"]]
        self.assertEqual(ids, ["B-T2"])
        self.assertEqual(
            report["actually_completed_logical_deliveries"], ["B-LOGICAL-1"])

        # 旧 UID 的 failed 与迟到 converted 两条检查点都不得造成第二次赔偿。
        for key in ("uid-bing-old:failed", "uid-bing-old:converted"):
            self.assertEqual(
                rulings(report)[key],
                "superseded_uid_internal_retry_not_a_second_loss",
            )
        # 逐方：客户应收 40，平台应付 40，没有第二笔。
        self.assertEqual(report["party_positions"]["customer"]["receivable"], 40)
        self.assertEqual(report["party_positions"]["platform"]["payable"], 40)
        self.assertEqual(len(report["obligations"]), 1)


class TrajectoryFourTimeBases(unittest.TestCase):
    """轨迹 4：不同时间基准 —— 同一物理时刻必须对齐为同一合同时钟时间。"""

    def test_three_time_bases_align_to_same_instant(self):
        aligned = [
            (p["label"], cr.align_time(p["text"], p["offset"]))
            for p in cr.time_basis_probes()
        ]
        for label, a in aligned:
            print(f"  {label:20s} -> {a['contract_time']} (+08:00) "
                  f"epoch={a['epoch_minute']}")
        epochs = {a["epoch_minute"] for _, a in aligned}
        contract_times = {a["contract_time"] for _, a in aligned}
        self.assertEqual(len(epochs), 1)
        self.assertEqual(contract_times, {"2026-10-12 09:20"})

    def test_raw_wall_clocks_disagree_but_aligned_interval_is_stable(self):
        # 原始读数：客户 09:12、控制器 01:05、账单还是前一天 21:10。
        raw = ["2026-10-15 09:12", "2026-10-15 01:05", "2026-10-11 21:10"]
        self.assertEqual(len(set(raw)), 3)
        # 控制器 01:10 UTC 的 UID 切换 = 合同 09:10；客户 09:28(+08) 恢复，
        # 跨基准计算出的中断时长仍是 16 分钟（由丙轨迹集成验证）。
        transition = cr.align_time("2026-10-15 01:10", 0)
        recovered = cr.align_time("2026-10-15 09:28", 8 * 60)
        failure = cr.align_time("2026-10-15 09:12", 8 * 60)
        self.assertEqual(transition["contract_time"], "2026-10-15 09:10")
        self.assertEqual(recovered["epoch_minute"] - failure["epoch_minute"], 16)

        # 乙的账单时间（UTC-4 前一晚）对齐后落在合同当天上午。
        billed = cr.align_time("2026-10-11 21:10", -4 * 60)
        self.assertEqual(billed["contract_time"], "2026-10-12 09:10")

        # 反过来：把不同基准的原始挂钟读数直接相减/取最长会得到错误时长。
        bing = cr.settle_case(cr.bing_case())
        event = bing["events"][0]
        raw_controller = cr.to_epoch_minutes("2026-10-15 01:05", 0)
        recovered = cr.to_epoch_minutes("2026-10-15 09:28", 8 * 60)
        aligned_gap = recovered - raw_controller  # 01:05UTC=09:05+8 -> 23 分钟
        self.assertEqual(aligned_gap, 23)
        raw_naive_gap = (9 * 60 + 28) - (1 * 60 + 5)  # 把原始读数当同一基准
        self.assertEqual(raw_naive_gap, 503)          # 8 小时 23 分，严重夸大
        self.assertNotEqual(raw_naive_gap, aligned_gap)
        # 赔偿事件采用“客户首次失败 -> 真实恢复”的对齐区间 16 分钟，
        # 而不是检查点跨度或任何原始/最长时间。
        self.assertEqual(event["outage_minutes_to_completion"], 16)


class TrajectoryFiveAlternativeCompute(unittest.TestCase):
    """轨迹 5：替代计算完成 —— 实际完成者改变，现金赔偿相应抵扣。"""

    def setUp(self):
        self.cash = cr.settle_case(cr.yi_case("cash"))
        self.alt = cr.settle_case(cr.yi_case("alternative"))

    def test_alternative_window_completes_tasks_by_platform(self):
        show("轨迹5 乙（替代履行）：平台采购客户确认窗口 / 三任务补交完成",
             self.alt)
        r = self.alt
        self.assertEqual(r["decision"], "remedy_settled")
        by_id = {t["task_id"]: t for t in r["completed_tasks"]}
        for i in (1, 2, 3):
            t = by_id[f"Y-T{i}"]
            self.assertEqual(t["completer"], "platform_alternative")
            self.assertEqual(t["status"], "completed_late")
            self.assertIn("Y-ALT-1", str(t))
        # 三个批次确实“实际完成”，而不只是 started/billed。
        self.assertEqual(
            sorted(t["task_id"] for t in r["completed_tasks"]
                   if t["completer"] == "platform_alternative"),
            ["Y-T1", "Y-T2", "Y-T3"],
        )

    def test_confirmed_alt_cost_offsets_cash_but_not_recovery(self):
        r = self.alt
        self.assertEqual(r["outage_credit"]["gross"], 300)
        self.assertEqual(r["outage_credit"]["alternative_performance_offset"], 200)
        self.assertEqual(r["outage_credit"]["cash_after_offset"], 100)
        # 现金信用 100 SLA + 240 无效费垫付 = 340，少于自行转移路径的 540。
        self.assertEqual(r["customer_credit"]["cash_total"], 340)
        self.assertLess(r["customer_credit"]["cash_total"],
                        self.cash["customer_credit"]["cash_total"])
        # 追偿垫付款不被替代采购抵扣：计算商仍欠 240。
        self.assertEqual(
            r["attribution"]["compute_invalid_collected_recoverable"], 240)

        amounts = {(o["creditor"], o["debtor"], o["kind"]): o["amount"]
                   for o in r["obligations"]}
        self.assertEqual(
            amounts[("customer", "platform", "sla_outage_credit_cash")], 100)
        self.assertEqual(
            amounts[("alternative_vendor", "platform",
                     "alternative_compute_window_purchase")], 200)
        self.assertEqual(
            amounts[("platform", "compute_provider", "compute_refund_recovery")],
            240)

        pos = r["party_positions"]
        self.assertEqual(pos["customer"]["receivable"], 340)
        self.assertEqual(pos["alternative_vendor"]["receivable"], 200)
        self.assertEqual(pos["platform"]["payable"], 540)  # 340 票据 + 200 供应商
        self.assertEqual(pos["platform"]["receivable"], 240)
        # 客户总填平 = 340 现金 + 200 实物替代履行 = 540，与现金路径一致。
        in_kind = 200
        self.assertEqual(pos["customer"]["receivable"] + in_kind,
                         self.cash["customer_credit"]["cash_total"])

    def test_unconfirmed_alternative_window_is_not_a_remedy(self):
        case = cr.yi_case("alternative")
        case["alternative"]["confirmed_by_customer"] = False
        r = cr.settle_case(case)
        self.assertEqual(r["decision"], "alternative_not_confirmed")
        self.assertFalse(r["eligible"])


class TrajectorySixRefundDishonor(unittest.TestCase):
    """轨迹 6：计算商退款退票 —— 票据/债权分离，关账后只走更正分录。"""

    def setUp(self):
        self.db = connect(":memory:")
        self.report = cr.settle_case(cr.yi_case("cash"))
        self.book = cr.book_remedy(
            self.db, self.report,
            credit_note_id="CN-YI-202610", claim_id="RC-YI-240",
            period="2026-10",
        )
        cr.close_period(self.db, "2026-10", closed_at="2026-10-31 23:59")

    def tearDown(self):
        self.db.close()

    def test_credit_note_and_recovery_claim_are_separate(self):
        self.assertEqual(self.book["decision"], "booked")
        note = cr.credit_note(self.db, "CN-YI-202610")
        claim = cr.recovery_claim(self.db, "RC-YI-240")
        self.assertEqual(note["amount"], 540)
        self.assertEqual(note["status"], "issued")
        components = json.loads(note["components"])
        self.assertEqual(components["sla_outage_credit_cash"], 300)
        self.assertEqual(components["invalid_compute_fee_advance"], 240)
        # 追偿债权独立存在，签出后持有人是平台。
        self.assertEqual(claim["amount"], 240)
        self.assertEqual(claim["holder"], "platform")
        self.assertEqual(claim["status"], "pending")
        self.assertEqual(claim["credit_note_id"], "CN-YI-202610")

    def test_posting_to_closed_period_is_refused(self):
        again = cr.book_remedy(
            self.db, self.report, credit_note_id="CN-LATE",
            claim_id="RC-LATE", period="2026-10",
        )
        self.assertEqual(again["decision"], "period_closed")
        self.assertIsNone(cr.credit_note(self.db, "CN-LATE"))

    def test_late_receipt_and_dishonor_use_correcting_entries(self):
        receipt = cr.record_refund_receipt(
            self.db, receipt_id="RCPT-YI-1", claim_id="RC-YI-240", amount=240,
            business_period="2026-10", posting_period="2026-11",
            business_at="2026-10-31 10:10", source_offset_minutes=-4 * 60,
        )
        print("\n迟到回单:", json.dumps(receipt, ensure_ascii=False))
        self.assertEqual(receipt["decision"], "late_refund_correction")
        self.assertEqual(receipt["kind"], "late_receipt_correction")
        self.assertEqual(receipt["corrects"], "RC-YI-240-accrual")
        self.assertEqual(cr.recovery_claim(self.db, "RC-YI-240")["status"],
                         "refunded")

        # 10 月已关账：不得出现任何更正/追加分录。
        self.assertEqual(cr.correction_entries(self.db, "2026-10"), [])
        oct_rows = self.db.execute(
            "SELECT DISTINCT kind FROM remedy_entries WHERE period='2026-10'"
        ).fetchall()
        self.assertEqual({r[0] for r in oct_rows}, {"normal"})

        # 退款随后被退票。
        dishonor = cr.dishonor_refund(
            self.db, dishonor_id="DISH-YI-1", receipt_id="RCPT-YI-1",
            posting_period="2026-11",
        )
        print("退票:", json.dumps(dishonor, ensure_ascii=False))
        self.assertEqual(dishonor["decision"], "dishonored")
        self.assertEqual(dishonor["recovery_holder"], "platform")
        self.assertEqual(dishonor["claim_status"], "dishonored")
        self.assertTrue(dishonor["customer_credit_note_unchanged"])
        self.assertEqual(dishonor["customer_credit_note_amount"], 540)

        # 客户已签出信用票据不受退票影响。
        note = cr.credit_note(self.db, "CN-YI-202610")
        self.assertEqual(note["status"], "issued")
        self.assertEqual(note["amount"], 540)
        claim = cr.recovery_claim(self.db, "RC-YI-240")
        self.assertEqual(claim["status"], "dishonored")
        self.assertEqual(claim["holder"], "platform")  # 追偿权不转回客户

        # 11 月共 4 条更正分录（回单 2 腿 + 退票冲回 2 腿）。
        nov = cr.correction_entries(self.db, "2026-11")
        self.assertEqual(len(nov), 4)
        self.assertEqual(
            {e["kind"] for e in nov},
            {"late_receipt_correction", "dishonor_correction"},
        )
        # 退票冲回分录指向退款凭证。
        reversal = [e for e in nov if e["kind"] == "dishonor_correction"]
        self.assertTrue(all(e["corrects"] == "J-RCPT-YI-1" for e in reversal))

        # 科目余额：追偿债权净借方仍为 240；现金一进一出净额为 0。
        bal = {(b["account"], b["ref"]): b for b in cr.ledger_balances(self.db)}
        recv = next(b for (acct, ref), b in bal.items()
                    if acct == "recovery_receivable" and ref == "RC-YI-240")
        self.assertEqual(recv["net_debit"], 240)
        cash = [b for (acct, _), b in bal.items() if acct == "cash"]
        self.assertEqual(sum(b["net_debit"] for b in cash), 0)

        # 幂等：同一回单/退票号重放返回 reused，不重复过账。
        again_r = cr.record_refund_receipt(
            self.db, receipt_id="RCPT-YI-1", claim_id="RC-YI-240", amount=240,
            posting_period="2026-11")
        again_d = cr.dishonor_refund(
            self.db, dishonor_id="DISH-YI-1", receipt_id="RCPT-YI-1",
            posting_period="2026-11")
        self.assertEqual(again_r["decision"], "reused")
        self.assertEqual(again_d["decision"], "reused")
        self.assertEqual(len(cr.correction_entries(self.db, "2026-11")), 4)


class RecoveryHolderRule(unittest.TestCase):
    """签出前追偿权归客户；平台签出垫付后依代位归平台。"""

    def test_holder_switches_only_after_credit_issuance(self):
        case = cr.yi_case("cash")
        case["advance_overcharge"] = False
        r = cr.settle_case(case)
        direct = [o for o in r["obligations"]
                  if o["kind"] == "invalid_compute_fee_refund"]
        self.assertEqual(len(direct), 1)
        self.assertEqual(direct[0]["creditor"], "customer")
        self.assertEqual(direct[0]["debtor"], "compute_provider")
        self.assertEqual(direct[0]["recovery_holder"], "customer")
        self.assertEqual(
            r["customer_credit"]["recovery_holder_after_issuance"], "customer")

        issued = cr.settle_case(cr.yi_case("cash"))
        self.assertEqual(
            issued["customer_credit"]["recovery_holder_after_issuance"],
            "platform")


class ContractPartyBinding(unittest.TestCase):
    def test_non_signatory_tenant_rejected(self):
        case = cr.yi_case("cash")
        case["signed_tenant"] = "tenant-yi"
        case["tenant"] = "tenant-stranger"
        r = cr.settle_case(case)
        self.assertEqual(r["decision"], "not_party_to_contract")
        self.assertFalse(r["eligible"])


class DraftEntry(unittest.TestCase):
    """与 service_credit.draft 同名约定的草稿入口：甲得到 0 草稿且幂等。"""

    def test_draft_persists_loss_based_amount_and_reuses(self):
        db = connect(":memory:")
        jia = cr.draft(db, "RD-JIA-1", cr.jia_case())
        self.assertEqual(jia, {
            "decision": "drafted", "draft_id": "RD-JIA-1",
            "settlement": "no_customer_loss", "amount": 0})
        again = cr.draft(db, "RD-JIA-1", cr.jia_case())
        self.assertEqual(again["decision"], "reused")
        self.assertEqual(again["amount"], 0)

        yi = cr.draft(db, "RD-YI-1", cr.yi_case("cash"))
        self.assertEqual(yi["settlement"], "remedy_settled")
        self.assertEqual(yi["amount"], 540)
        db.close()


class ExternalReceiptIsNotDelivery(unittest.TestCase):
    """reconcile 副作用回执 / 计算商 started 不能证明客户任务完成。"""

    def test_reconcile_ack_does_not_complete_customer_task(self):
        case = {
            "case_id": "ext-receipt", "tenant": "t1",
            "windows": [{"id": "W", "start": "2026-10-12 09:00",
                         "deadline": "2026-10-12 11:00",
                         "end": "2026-10-12 11:00"}],
            "checkpoints": [{"batch": "b", "object": "o", "uid": "u",
                              "status": "converted",
                              "at": "2026-10-12 02:00", "basis": "controller"}],
            "tasks": [{"id": "T", "object": "o", "uid": "u", "window": "W",
                        "at": "2026-10-12 08:50", "basis": "customer"}],
            "attempts": [{"id": "A", "task": "T",
                           "at": "2026-10-12 10:00", "basis": "customer",
                           "outcome": "misrouted"}],
            "completions": [
                # reconcile.py 风格回执：只说明资源副作用 ok。
                {"id": "R-ACK", "task": "T", "uid": "u",
                 "source": "reconcile_ack", "outcome": "ok",
                 "at": "2026-10-12 10:05", "basis": "controller"},
                # 计算商 started 回执同样不算交付。
                {"id": "R-BILL", "task": "T", "uid": "u",
                 "source": "compute_started", "outcome": "ok",
                 "at": "2026-10-12 10:06", "basis": "billing"},
            ],
            "charges": [], "election": "cash",
        }
        r = cr.settle_case(case)
        self.assertEqual(r["completed_tasks"], [])
        decisions = {f["completion_id"]: f["decision"]
                     for f in r["completion_findings"]}
        self.assertEqual(decisions["R-ACK"],
                         "external_receipt_is_not_customer_delivery")
        self.assertEqual(decisions["R-BILL"],
                         "external_receipt_is_not_customer_delivery")
        self.assertEqual(r["missed_windows"], ["W"])


class DemoRunsEndToEnd(unittest.TestCase):
    def test_demo_contains_six_trajectory_outputs(self):
        d = cr.demo()
        self.assertEqual(len(d["time_basis_alignment"]), 3)
        self.assertIn("jia", d["reports"])
        self.assertIn("yi_cash", d["reports"])
        self.assertIn("bing", d["reports"])
        self.assertIn("yi_alternative", d["reports"])
        self.assertEqual(d["booking"]["decision"], "booked")
        self.assertEqual(d["late_receipt"]["decision"],
                         "late_refund_correction")
        self.assertEqual(d["dishonor"]["decision"], "dishonored")
        self.assertEqual(len(d["november_correction_entries"]), 4)

        # 六条轨迹的集中验收输出：实际完成任务 + 逐方应收应付。
        print("\n" + "#" * 78)
        print("# 六条轨迹总览（实际完成任务 / 客户应收 / 逐方净应收）")
        print("#" * 78)
        rows = [
            ("1 甲-无损失败", d["reports"]["jia"]),
            ("2 乙-有损成功(现金)", d["reports"]["yi_cash"]),
            ("3 丙-换UID重试", d["reports"]["bing"]),
            ("5 乙-替代计算完成", d["reports"]["yi_alternative"]),
        ]
        for label, r in rows:
            done = [
                f"{t['task_id']}:{t['status']}:{t['completer']}"
                for t in r["completed_tasks"]
            ]
            nets = {p: v["pending_net_receivable"]
                    for p, v in r["party_positions"].items()}
            print(f"\n{label} -> {r['decision']}")
            print(f"  实际完成任务: {done}")
            print(f"  客户信用票据合计: {r['customer_credit']['cash_total']}")
            print(f"  逐方净应收(正)/净应付(负): {nets}")
        print("\n4 不同时间基准 -> 三基准同一时刻 epoch="
              f"{ {a['aligned']['epoch_minute'] for a in d['time_basis_alignment']} }")
        print(f"6 退款退票 -> booking={d['booking']['decision']} "
              f"note={d['booking']['credit_note_amount']} "
              f"late={d['late_receipt']['decision']} "
              f"dishonor={d['dishonor']['decision']} "
              f"holder={d['dishonor']['recovery_holder']} "
              f"note_unchanged={d['dishonor']['customer_credit_note_unchanged']}")
        print("#" * 78)


if __name__ == "__main__":
    unittest.main()
