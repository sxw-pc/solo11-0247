"""按客户真实损失与合同履约处理迁转停服赔偿。

旧的 :func:`crdevolve.service_credit.draft` 只统计控制器中 ``status='failed'``
的检查点并乘固定费率。检查点状态既可能“失败但业务无损”（租户甲），也可能
“``converted`` 但新默认值把生产任务导向无数据副本地域而真实停服”（租户乙）。

本模块把赔偿资格绑定到完整证据链：

    签约租户 -> 对象 UID -> 约定服务窗口 -> 客户已提交任务 -> 真实交付结果

设计要点
--------
* 检查点状态（failed/converted）与计算商“已启动/已计费”回执都只是证据，
  绝不直接充当赔偿计数；任务只有在存在绑定 task/UID 的成功交付回执时才算完成。
* 三种时间基准（客户日志、控制器事件、计算商账单）先对齐到合同时钟再计算，
  不按原始字符串、单一状态或“最长一段时间”取数。
* 同一逻辑任务（同名对象换 UID 后的核实重提）只赔偿一次；旧 UID 检查点的
  迟到成功重试属于控制器内部事件，不产生第二次赔偿。
* 金额按归因分开：计算商已实收的无效任务费（可追偿）、客户自己的重复提交费
  （客户自担）、平台服务费，不允许合并成一张总额草稿互相抵消。
* 两种合法补救选择：客户自行转移（现金赔偿较高、交付客户自负）与平台购买经
  客户确认的替代计算窗口（任务由平台替代履行完成、替代采购款抵扣现金赔偿）。
* 已签出的信用票据与对计算商的追偿债权分表分账；信用签出后追偿权由平台持有。
  月末关账后，迟到回单/退票只能在未关闭期间以更正分录处理。

所有金额均为整数（合同记账本位的最小货币单位）。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .store import one

# ---------------------------------------------------------------------------
# 合同与时间基准
# ---------------------------------------------------------------------------

#: 合同时钟默认 UTC+8。
CONTRACT_UTC_OFFSET_MINUTES = 8 * 60

DEFAULT_TERMS = {
    "contract_utc_offset_minutes": CONTRACT_UTC_OFFSET_MINUTES,
    # 各证据来源时钟相对 UTC 的偏移（分钟）。可被 case 覆盖/补充。
    "basis_offsets": {
        "customer": 8 * 60,     # 客户日志：UTC+8 挂钟
        "controller": 0,        # 控制器事件：UTC
        "billing": -4 * 60,     # 计算商账单：供应商所在地 UTC-4
    },
    # 每错过一个约定窗口的停服信用额。
    "missed_window_credit": 100,
    # 窗口内发生但很快恢复的短中断赔偿额。
    "short_window_credit": 40,
    # 多短算“短窗口”（对齐后分钟数，含边界）。
    "short_max_minutes": 30,
}

DELIVERED_OUTCOMES = {"delivered", "succeeded", "completed", "ok"}
HEALTHY_ATTEMPT_OUTCOMES = {"ok", "success", "succeeded", "delivered"}

#: 这些来源的“成功回执”只证明资源申请/计算启动本身，绝不证明客户任务按约完成。
EXTERNAL_NON_DELIVERY_SOURCES = {
    "reconcile", "reconcile_ack", "effect_receipt", "external_effect",
    "checkpoint", "migration_checkpoint", "converted",
    "compute_started", "compute_bill", "billing_receipt",
}


def _tz(offset_minutes):
    return timezone(timedelta(minutes=int(offset_minutes)))


def to_epoch_minutes(text, utc_offset_minutes=0):
    """把某时间基准下的 naive ``YYYY-MM-DD HH:MM`` 读数换算成绝对分钟轴。"""
    dt = datetime.strptime(text, "%Y-%m-%d %H:%M")
    dt = dt.replace(tzinfo=_tz(utc_offset_minutes))
    return int(dt.timestamp() // 60)


def contract_wall(epoch_minute, contract_offset_minutes=CONTRACT_UTC_OFFSET_MINUTES):
    """绝对分钟轴 -> 合同时钟挂钟字符串。"""
    dt = datetime.fromtimestamp(epoch_minute * 60, tz=timezone.utc).astimezone(
        _tz(contract_offset_minutes)
    )
    return dt.strftime("%Y-%m-%d %H:%M")


def align_time(text, source_offset_minutes=0,
               contract_offset_minutes=CONTRACT_UTC_OFFSET_MINUTES):
    """对齐单个时间读数，返回绝对分钟与合同时钟时间。"""
    epoch = to_epoch_minutes(text, source_offset_minutes)
    return {
        "epoch_minute": epoch,
        "contract_time": contract_wall(epoch, contract_offset_minutes),
        "source_offset_minutes": source_offset_minutes,
    }


def _record_offset(record, basis_offsets):
    if record.get("utc_offset_minutes") is not None:
        return int(record["utc_offset_minutes"])
    return int(basis_offsets.get(record.get("basis"), 0))


def record_epoch(record, basis_offsets):
    """读取证据记录时间并对齐到绝对分钟轴（接受直接给 epoch）。"""
    if record.get("epoch_minute") is not None:
        return int(record["epoch_minute"])
    return to_epoch_minutes(record["at"], _record_offset(record, basis_offsets))


# ---------------------------------------------------------------------------
# 赔偿结算（纯函数核心：输入普通 dict/list，输出可 JSON 化报告）
# ---------------------------------------------------------------------------

def settle_case(case):
    """按客户真实损失结算一个事故案例。

    case 结构（除 tenant 外均可选，场景构造器见 :func:`jia_case` 等）::

        {
          "case_id": "...", "tenant": "tenant-yi",
          "signed_tenant": "tenant-yi",
          "terms": {...覆盖 DEFAULT_TERMS},
          "basis_offsets": {...},
          "windows": [{"id","start","deadline","end"}],   # 合同时钟
          "checkpoints": [{"batch","object","uid","status","at","basis"}],
          "uid_transitions": [{"object","old_uid","new_uid","at","basis"}],
          "resource_uids": [{"object","uid"}],
          "customer_requests": [{"request_id","task"}],
          "tasks": [{"id","object","uid","window","at","basis",
                     "logical","resubmission_of","customer_request"}],
          "attempts": [{"id","task","at","basis","outcome"}],
          "completions": [{"id","task","attempt","uid","at","basis",
                           "completer","outcome"}],
          "charges": [{"id","task","attempt","provider","category",
                       "amount","collected","paid_by","at","basis"}],
          "causes": ["converted_default_region_without_replica", ...],
          "election": "cash" | "alternative",
          "alternative": {"window_id","cost","confirmed_by_customer",
                          "completions":[...]},
          "advance_overcharge": true
        }
    """
    terms = dict(DEFAULT_TERMS)
    terms.update(case.get("terms") or {})
    contract_offset = int(terms["contract_utc_offset_minutes"])
    basis_offsets = dict(terms.get("basis_offsets") or {})
    basis_offsets.update(case.get("basis_offsets") or {})

    def ep(record):
        return record_epoch(record, basis_offsets)

    tenant = case.get("tenant")
    signed_tenant = case.get("signed_tenant", terms.get("signed_tenant", tenant))
    election = case.get("election", "cash")
    report = {
        "case_id": case.get("case_id"),
        "tenant": tenant,
        "election": election,
        "currency_unit": terms.get("currency_unit", "minor_integer"),
    }

    # 资格 0：必须是签约租户本人。
    if signed_tenant != tenant:
        report.update({
            "decision": "not_party_to_contract",
            "eligible": False,
            "reason": "tenant_does_not_match_signed_contract",
        })
        return report

    # 补救选择：替代计算必须先经客户确认，否则不构成平台补救。
    alternative = case.get("alternative") or None
    alt_completions = []
    if election == "alternative":
        if not alternative or not alternative.get("confirmed_by_customer"):
            report.update({
                "decision": "alternative_not_confirmed",
                "eligible": False,
                "reason": "alternative_compute_window_needs_customer_confirmation",
            })
            return report
        for c in alternative.get("completions", []):
            item = dict(c)
            item.setdefault("completer", "platform_alternative")
            item["via"] = "alternative_window"
            item["alternative_window"] = alternative.get("window_id")
            alt_completions.append(item)

    # ---- 约定服务窗口（合同时钟） ----------------------------------------
    windows = {}
    for w in case.get("windows", []):
        item = dict(w)
        item["start_epoch"] = ep({"at": w["start"],
                                  "utc_offset_minutes": contract_offset})
        deadline = w.get("deadline", w.get("end"))
        item["deadline_epoch"] = ep({"at": deadline,
                                     "utc_offset_minutes": contract_offset})
        item["end_epoch"] = ep({"at": w.get("end", deadline),
                                "utc_offset_minutes": contract_offset})
        windows[w["id"]] = item

    tasks = {t["id"]: dict(t) for t in case.get("tasks", [])}

    # ---- UID 证据索引：同名对象 -> 已知 UID 集合 + 换 UID 记录 ------------
    uids_by_object = {}
    for cp in case.get("checkpoints", []):
        uids_by_object.setdefault(cp.get("object") or cp.get("name"), set()).add(cp["uid"])
    for r in case.get("resource_uids", []):
        uids_by_object.setdefault(r["object"], set()).add(r["uid"])
    transitions = []
    for tr in case.get("uid_transitions", []):
        item = dict(tr)
        item["epoch"] = ep(tr)
        transitions.append(item)
        uids_by_object.setdefault(tr["object"], set()).update(
            [tr.get("old_uid"), tr.get("new_uid")]
        )

    # ---- 真实交付结果：只有成功交付回执才算“任务完成” --------------------
    completions = list(case.get("completions", [])) + alt_completions
    deliveries = {}
    completion_findings = []
    for c in completions:
        # reconcile 副作用回执 / checkpoint / 计算商 started 回执不是客户交付。
        source = str(c.get("source") or c.get("evidence") or "").strip().lower()
        if c.get("external_receipt") or source in EXTERNAL_NON_DELIVERY_SOURCES:
            completion_findings.append({
                "task": c.get("task"),
                "completion_id": c.get("id"),
                "decision": "external_receipt_is_not_customer_delivery",
                "source": source or "external_receipt",
            })
            continue
        if c.get("outcome", "delivered") not in DELIVERED_OUTCOMES:
            continue
        cid_task = c.get("task")
        task = tasks.get(cid_task)
        if c.get("uid") and task and c["uid"] != task.get("uid"):
            completion_findings.append({
                "task": cid_task,
                "completion_id": c.get("id"),
                "decision": "uid_mismatch_ignored",
            })
            continue
        item = dict(c)
        item["epoch"] = ep(c)
        item["contract_time"] = contract_wall(item["epoch"], contract_offset)
        old = deliveries.get(cid_task)
        if old is None or item["epoch"] < old["epoch"]:
            deliveries[cid_task] = item

    # ---- 逐任务：UID/窗口绑定与完成时点 ----------------------------------
    task_views = []
    for tid, task in tasks.items():
        window = windows.get(task.get("window"))
        delivery = deliveries.get(tid)
        uid_known = task.get("uid") in uids_by_object.get(task.get("object"), set())
        if delivery:
            if window:
                timely = delivery["epoch"] <= window["deadline_epoch"]
            else:
                timely = False
            status = "completed_on_time" if timely else "completed_late"
        else:
            timely = False
            status = "not_completed"
        task_views.append({
            "task_id": tid,
            "logical": task.get("logical") or tid,
            "object": task.get("object"),
            "uid": task.get("uid"),
            "window": task.get("window"),
            "uid_bound_to_evidence": uid_known,
            "submitted_contract_time": (
                contract_wall(ep(task), contract_offset) if task.get("at") else None
            ),
            "status": status,
            "timely": timely,
            "completer": delivery.get("completer") if delivery else None,
            "completed_at": delivery["contract_time"] if delivery else None,
            "completion_ref": delivery.get("id") if delivery else None,
            "attempt_ref": delivery.get("attempt") if delivery else None,
            "completed_via": delivery.get("via") if delivery else None,
            "alternative_window": (
                delivery.get("alternative_window") if delivery else None
            ),
        })
    view_by_task = {v["task_id"]: v for v in task_views}

    completed_tasks = [v for v in task_views if v["status"] != "not_completed"]

    # ---- 逻辑任务归并：resubmission_of / logical，防止换 UID 重复赔偿 ----
    parent = {tid: t.get("resubmission_of") for tid, t in tasks.items()}

    def root_of(tid):
        seen = set()
        cur = tid
        while parent.get(cur):
            if cur in seen:  # 防御环
                break
            seen.add(cur)
            cur = parent[cur]
        return cur

    groups = {}
    for tid, task in tasks.items():
        key = task.get("logical") or root_of(tid)
        groups.setdefault(key, []).append(tid)

    # 核实客户究竟用哪个 request_id 重提了哪一次任务。
    customer_requests = {r["request_id"]: r for r in case.get("customer_requests", [])}
    resubmission_findings = []
    for tid, task in tasks.items():
        prior = task.get("resubmission_of")
        if not prior:
            continue
        rid = task.get("customer_request")
        req = customer_requests.get(rid) if rid else None
        verified = bool(req and req.get("task", tid) == tid)
        resubmission_findings.append({
            "new_task": tid,
            "resubmission_of": prior,
            "customer_request": rid,
            "verified_against_customer_log": verified,
            "operative": verified,
        })

    attempts_by_task = {}
    for a in case.get("attempts", []):
        item = dict(a)
        item["epoch"] = ep(a)
        item["failed"] = a.get("outcome") not in HEALTHY_ATTEMPT_OUTCOMES
        attempts_by_task.setdefault(a["task"], []).append(item)

    # ---- 检查点证据裁定：状态本身不产生赔偿 ------------------------------
    checkpoint_findings = _checkpoint_findings(
        case.get("checkpoints", []), tasks, task_views, groups,
        transitions, ep, contract_offset,
    )

    platform_cause = bool(case.get("causes")) or bool(
        case.get("checkpoints") or transitions
    )

    # ---- 每个逻辑任务 × 窗口，最多产生一个损失事件 ------------------------
    events = []
    for logical, tids in groups.items():
        group_attempts = [a for tid in tids for a in attempts_by_task.get(tid, [])]
        failed_attempts = [a for a in group_attempts if a["failed"]]
        group_deliveries = [deliveries[tid] for tid in tids if tid in deliveries]
        restored_epoch = min((d["epoch"] for d in group_deliveries), default=None)
        first_failure_epoch = min(
            (a["epoch"] for a in failed_attempts), default=None
        )
        duration = None
        if first_failure_epoch is not None and restored_epoch is not None:
            duration = restored_epoch - first_failure_epoch

        window_ids = []
        for tid in tids:
            wid = tasks[tid].get("window")
            if wid and wid not in window_ids:
                window_ids.append(wid)

        uid_bound = all(view_by_task[tid]["uid_bound_to_evidence"] for tid in tids)

        for wid in window_ids or [None]:
            member_tids = [tid for tid in tids if tasks[tid].get("window") == wid] if wid else tids
            on_time = any(view_by_task[tid]["timely"] for tid in member_tids)
            had_failure = bool(failed_attempts)
            window = windows.get(wid) if wid else None

            event = None
            if not on_time and (had_failure or window is not None) and platform_cause and uid_bound:
                event = {
                    "kind": "window_missed",
                    "logical": logical,
                    "window": wid,
                    "tasks": member_tids,
                    "credit": int(terms["missed_window_credit"]),
                    "first_customer_failure": (
                        contract_wall(first_failure_epoch, contract_offset)
                        if first_failure_epoch is not None else None
                    ),
                    "restored_at": (
                        contract_wall(restored_epoch, contract_offset)
                        if restored_epoch is not None else None
                    ),
                    "outage_minutes_to_completion": duration,
                    "basis": "missed_agreed_window_not_checkpoint_status",
                }
            elif (on_time and had_failure and restored_epoch is not None
                  and duration is not None
                  and duration <= int(terms["short_max_minutes"])
                  and platform_cause and uid_bound):
                event = {
                    "kind": "short_window_lost",
                    "logical": logical,
                    "window": wid,
                    "tasks": member_tids,
                    "credit": int(terms["short_window_credit"]),
                    "first_customer_failure": contract_wall(
                        first_failure_epoch, contract_offset
                    ),
                    "restored_at": contract_wall(restored_epoch, contract_offset),
                    "outage_minutes_to_completion": duration,
                    "basis": "verified_short_customer_impact",
                }
            if event:
                events.append(event)

    outage_credit_gross = sum(e["credit"] for e in events)

    # ---- 费用分别归因；账单不能赔偿正常完成的任务 -------------------------
    charges = _attribute_charges(
        case.get("charges", []), tasks, windows, deliveries, ep,
    )
    invalid_by_provider = {}
    for ch in charges:
        if ch["included_in_recovery"]:
            invalid_by_provider.setdefault(ch["provider"], 0)
            invalid_by_provider[ch["provider"]] += ch["amount"]
    overcharge_total = sum(invalid_by_provider.values())
    duplicate_total = sum(
        ch["amount"] for ch in charges if ch["category"] == "customer_duplicate"
    )
    service_fee_total = sum(
        ch["amount"] for ch in charges if ch["category"] == "platform_service"
    )
    healthy_excluded_total = sum(
        ch["amount"] for ch in charges if ch.get("excluded_reason") == "task_completed_normally"
    )

    # ---- 补救选择：替代采购款抵扣停服现金赔偿，但不抵扣第三方追偿款 -------
    alt_cost = int((alternative or {}).get("cost", 0)) if election == "alternative" else 0
    alt_offset = min(alt_cost, outage_credit_gross) if election == "alternative" else 0
    outage_credit_cash = outage_credit_gross - alt_offset

    advance_overcharge = bool(case.get("advance_overcharge", True))

    obligations = []

    def owe(creditor, debtor, amount, kind, **extra):
        amount = int(amount)
        if amount <= 0:
            return
        row = {
            "creditor": creditor,
            "debtor": debtor,
            "amount": amount,
            "kind": kind,
        }
        row.update(extra)
        obligations.append(row)

    eligible = bool(events) or overcharge_total > 0
    if not eligible:
        decision = "no_customer_loss"
    else:
        decision = "remedy_settled"

    if eligible:
        # 平台对客户的停服信用（替代履行抵扣后为现金部分）。
        owe("customer", "platform", outage_credit_cash, "sla_outage_credit_cash",
            gross_outage_credit=outage_credit_gross,
            alternative_performance_offset=alt_offset)
        if election == "alternative":
            owe("alternative_vendor", "platform", alt_cost,
                "alternative_compute_window_purchase",
                window_id=alternative.get("window_id"),
                customer_confirmed=True)
        if overcharge_total:
            if advance_overcharge:
                # 平台先把无效任务费作为信用垫付给客户，随后代位向计算商追偿。
                owe("customer", "platform", overcharge_total,
                    "invalid_compute_fee_advance")
                for provider, amount in invalid_by_provider.items():
                    owe("platform", provider, amount,
                        "compute_refund_recovery",
                        recovery_holder="platform")
            else:
                for provider, amount in invalid_by_provider.items():
                    owe("customer", provider, amount,
                        "invalid_compute_fee_refund",
                        recovery_holder="customer")

    # ---- 历史已实收/已支付事实（不与未结应收应付混同） --------------------
    historical_payments = []
    for ch in charges:
        if not ch.get("collected"):
            continue
        if ch["category"] == "platform_service":
            payer, payee = ch.get("paid_by", "customer"), "platform"
        else:
            payer, payee = ch.get("paid_by", "customer"), ch["provider"]
        historical_payments.append({
            "charge_id": ch["id"],
            "payer": payer,
            "payee": payee,
            "amount": ch["amount"],
            "category": ch["category"],
        })

    party_positions = _party_positions(
        obligations, historical_payments, duplicate_total,
    )

    completed_ids = [v["task_id"] for v in completed_tasks]
    actually_completed_logical = sorted({
        view_by_task[tid]["logical"] for tid in completed_ids
    })

    report.update({
        "decision": decision,
        "eligible": eligible,
        "eligibility_chain": {
            "signed_tenant_match": signed_tenant == tenant,
            "object_uid_evidence": bool(uids_by_object),
            "agreed_windows": [w["id"] for w in case.get("windows", [])],
            "submitted_tasks": list(tasks),
            "actually_completed_tasks": completed_ids,
            "platform_cause_evidence": platform_cause,
        },
        "events": events,
        "missed_windows": [e["window"] for e in events if e["kind"] == "window_missed"],
        "short_windows": [e["window"] for e in events if e["kind"] == "short_window_lost"],
        "outage_credit": {
            "gross": outage_credit_gross,
            "alternative_performance_offset": alt_offset,
            "cash_after_offset": outage_credit_cash,
        },
        "completed_tasks": completed_tasks,
        "actually_completed_logical_deliveries": actually_completed_logical,
        "completion_findings": completion_findings,
        "resubmission_findings": resubmission_findings,
        "checkpoint_findings": checkpoint_findings,
        "charges": charges,
        "attribution": {
            "compute_invalid_collected_recoverable": overcharge_total,
            "by_provider": invalid_by_provider,
            "customer_duplicate_own_cost": duplicate_total,
            "platform_service_fee": service_fee_total,
            "billed_but_completed_normally_excluded": healthy_excluded_total,
        },
        "customer_credit": {
            "sla_cash": outage_credit_cash,
            "overcharge_advance": overcharge_total if advance_overcharge else 0,
            "cash_total": outage_credit_cash
            + (overcharge_total if advance_overcharge else 0),
            "recovery_holder_after_issuance": "platform" if advance_overcharge else "customer",
        },
        "obligations": obligations,
        "party_positions": party_positions,
        "historical_payments": historical_payments,
        "answers": {
            "when_task_completes": (
                "仅有绑定 task_id 与对象 UID 的成功交付回执时；checkpoint=converted "
                "或 compute=started/billed 均不算完成"
            ),
            "alternative_compute_offsets_cash": (
                "yes: 经客户确认的替代窗口采购额抵扣停服信用现金部分(以停服信用毛额为限)，"
                "不抵扣计算商无效费追偿垫付款"
            ) if election == "alternative" else "not_elected",
            "recovery_holder_when_refund_late": (
                "信用签出并垫付无效费后由平台持有对计算商的追偿权；"
                "退款迟到/退票不改变持有人，也不回减客户已签出信用"
            ),
        },
    })
    return report


def _checkpoint_findings(checkpoints, tasks, task_views, groups,
                         transitions, ep, contract_offset):
    """说明每条检查点为什么不直接决定赔偿。"""
    findings = []
    view_by_task = {v["task_id"]: v for v in task_views}
    for cp in checkpoints:
        obj = cp.get("object") or cp.get("name")
        matching = [
            tid for tid, t in tasks.items()
            if t.get("object") == obj and t.get("uid") == cp.get("uid")
        ]
        statuses = [view_by_task[tid]["status"] for tid in matching]
        transition = next(
            (tr for tr in transitions
             if tr["object"] == obj and tr.get("old_uid") == cp.get("uid")),
            None,
        )
        # 旧 UID 已被同名对象的新 UID 替代，且新 UID 任务已实际完成：
        # 旧检查点（无论 failed 还是迟到 converted）都只是内部轨迹。
        superseded_recovered = False
        if transition:
            superseded_recovered = any(
                v["uid"] == transition.get("new_uid")
                and v["status"] != "not_completed"
                for v in task_views
                if v["object"] == obj
            )
        if transition and superseded_recovered:
            ruling = "superseded_uid_internal_retry_not_a_second_loss"
        elif cp.get("status") == "failed" and matching and all(
            s == "completed_on_time" for s in statuses
        ):
            ruling = "lossless_internal_failure_no_credit"
        elif cp.get("status") == "converted" and any(
            s in ("completed_late", "not_completed") for s in statuses
        ):
            ruling = "converted_but_real_customer_loss_still_eligible"
        elif not matching:
            ruling = "no_bound_customer_task_evidence_only"
        else:
            ruling = "evidence_not_counter"
        item = {
            "batch": cp.get("batch"),
            "object": obj,
            "uid": cp.get("uid"),
            "checkpoint_status": cp.get("status"),
            "bound_tasks": matching,
            "ruling": ruling,
        }
        if cp.get("at"):
            item["contract_time"] = contract_wall(ep(cp), contract_offset)
        findings.append(item)
    return findings


def _attribute_charges(charges, tasks, windows, deliveries, ep):
    """逐笔归因，并剔除“账单看似无效、任务其实正常完成”的费用。"""
    rows_out = []
    for ch in charges:
        item = dict(ch)
        item["epoch"] = ep(ch) if ch.get("at") else None
        item.pop("at", None)
        item["included_in_recovery"] = False
        item["excluded_reason"] = None
        category = ch.get("category")
        task = tasks.get(ch.get("task"))

        if category == "compute_invalid":
            healthy = False
            # 同一计费 attempt 已有成功交付 -> 这笔计算确实产出了结果。
            if ch.get("attempt"):
                healthy = any(
                    d.get("attempt") == ch["attempt"] for d in deliveries.values()
                )
            # 或者绑定任务在约定窗口内准时完成（且没有专门指向失败 attempt）。
            if not healthy and task is not None and not ch.get("attempt"):
                window = windows.get(task.get("window"))
                d = deliveries.get(task["id"])
                if d and window and d["epoch"] <= window["deadline_epoch"]:
                    healthy = True
            if healthy:
                item["excluded_reason"] = "task_completed_normally"
            elif not ch.get("collected"):
                item["excluded_reason"] = "not_actually_collected_memo_only"
            else:
                item["included_in_recovery"] = True
        # customer_duplicate / platform_service 只做归因，绝不进入追偿总额。
        rows_out.append(item)
    return rows_out


def _party_positions(obligations, historical_payments, duplicate_self_cost):
    parties = {}

    def bucket(party):
        return parties.setdefault(party, {
            "receivable": 0,
            "payable": 0,
            "pending_net_receivable": 0,
            "historical_paid": 0,
            "historical_received": 0,
        })

    # 无论是否产生义务，客户与平台都要有明确（可能为零）的应收应付位。
    bucket("customer")
    bucket("platform")
    for o in obligations:
        bucket(o["creditor"])["receivable"] += o["amount"]
        bucket(o["debtor"])["payable"] += o["amount"]
    for p in parties.values():
        p["pending_net_receivable"] = p["receivable"] - p["payable"]

    for pay in historical_payments:
        bucket(pay["payer"])["historical_paid"] += pay["amount"]
        bucket(pay["payee"])["historical_received"] += pay["amount"]

    # 客户自己的重复提交费是自担成本备注（已含在 historical_paid 中），
    # 单独显式列示，避免被错误并入平台赔偿。
    if duplicate_self_cost:
        c = bucket("customer")
        c["customer_duplicate_self_cost"] = duplicate_self_cost
    return parties


def render_summary(report):
    """生成验收输出：实际完成任务 + 逐方应收应付。"""
    lines = []
    lines.append(
        f"[{report.get('case_id')}] tenant={report.get('tenant')} "
        f"decision={report.get('decision')} election={report.get('election')}"
    )
    lines.append(
        "  completed_tasks="
        + json.dumps(report.get("completed_tasks", []), ensure_ascii=False)
    )
    lines.append(
        "  completed_logical="
        + json.dumps(
            report.get("actually_completed_logical_deliveries", []),
            ensure_ascii=False,
        )
    )
    lines.append(
        "  missed_windows="
        + json.dumps(report.get("missed_windows", []), ensure_ascii=False)
        + f" outage_credit={report.get('outage_credit')}"
    )
    lines.append(
        "  customer_credit="
        + json.dumps(report.get("customer_credit"), ensure_ascii=False)
    )
    lines.append("  obligations(creditor -> debtor amount kind):")
    for o in report.get("obligations", []):
        lines.append(
            f"    {o['creditor']} <- {o['debtor']} : {o['amount']} {o['kind']}"
        )
    lines.append("  party_positions="
                 + json.dumps(report.get("party_positions", {}), ensure_ascii=False))
    lines.append("  attribution="
                 + json.dumps(report.get("attribution", {}), ensure_ascii=False))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SQLite 台账：信用票据 / 追偿债权 / 关账 / 迟到回单 / 退票 / 更正分录
# ---------------------------------------------------------------------------

REMEDY_SCHEMA = """
CREATE TABLE IF NOT EXISTS remedy_drafts(
  id TEXT PRIMARY KEY, case_id TEXT, tenant TEXT, settlement TEXT,
  cash_total INTEGER, payload TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS remedy_settlements(
  id TEXT PRIMARY KEY, tenant TEXT, election TEXT, period TEXT, report TEXT);
CREATE TABLE IF NOT EXISTS remedy_credit_notes(
  id TEXT PRIMARY KEY, case_id TEXT, tenant TEXT, amount INTEGER,
  components TEXT, election TEXT, status TEXT, period TEXT);
CREATE TABLE IF NOT EXISTS remedy_recovery_claims(
  id TEXT PRIMARY KEY, case_id TEXT, obligor TEXT, holder TEXT,
  amount INTEGER, status TEXT, credit_note_id TEXT);
CREATE TABLE IF NOT EXISTS remedy_periods(
  period TEXT PRIMARY KEY, status TEXT, closed_at TEXT);
CREATE TABLE IF NOT EXISTS remedy_entries(
  id TEXT PRIMARY KEY, journal_id TEXT, case_id TEXT, period TEXT,
  kind TEXT, corrects TEXT, account TEXT, party TEXT, counterparty TEXT,
  ref TEXT, debit INTEGER, credit INTEGER, memo TEXT);
CREATE TABLE IF NOT EXISTS remedy_refund_receipts(
  id TEXT PRIMARY KEY, claim_id TEXT, amount INTEGER,
  business_period TEXT, posting_period TEXT, contract_time TEXT,
  journal_id TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS remedy_dishonors(
  id TEXT PRIMARY KEY, receipt_id TEXT, claim_id TEXT, amount INTEGER,
  posting_period TEXT, journal_id TEXT, status TEXT);
"""


def ensure_tables(db):
    db.executescript(REMEDY_SCHEMA)


def draft(db, draft_id, case):
    """与仓库其他 ``draft`` 入口一致的赔偿草稿：按真实损失结算并持久化。

    草稿不是已签出的信用票据；签出/记账见 :func:`book_remedy`。
    同一 draft_id 幂等返回。甲场景会得到 ``settlement=no_customer_loss``、
    ``amount=0`` 的草稿，而不是按 failed 计数得到正数。
    """
    ensure_tables(db)
    old = one(db, "SELECT * FROM remedy_drafts WHERE id=?", (draft_id,))
    if old:
        return {"decision": "reused", "draft_id": draft_id,
                "settlement": old["settlement"], "amount": old["cash_total"]}
    report = settle_case(case)
    if report.get("decision") == "not_party_to_contract":
        return {"decision": "unavailable",
                "reason": "tenant_does_not_match_signed_contract"}
    amount = int(report.get("customer_credit", {}).get("cash_total", 0))
    db.execute(
        "INSERT INTO remedy_drafts VALUES(?,?,?,?,?,?,?)",
        (draft_id, report.get("case_id"), report.get("tenant"),
         report.get("decision"), amount,
         json.dumps(report, ensure_ascii=False, sort_keys=True), "draft"),
    )
    return {"decision": "drafted", "draft_id": draft_id,
            "settlement": report.get("decision"), "amount": amount}


def close_period(db, period, closed_at=None):
    """月末关账。关账后该期间拒绝一切普通过账。"""
    ensure_tables(db)
    db.execute(
        "INSERT INTO remedy_periods(period,status,closed_at) VALUES(?,?,?) "
        "ON CONFLICT(period) DO UPDATE SET status='closed', closed_at=excluded.closed_at",
        (period, "closed", closed_at),
    )
    return {"decision": "period_closed", "period": period}


def _is_closed(db, period):
    row = one(db, "SELECT status FROM remedy_periods WHERE period=?", (period,))
    return bool(row and row["status"] == "closed")


def _post_journal(db, *, period, legs, case_id=None, kind="normal",
                  corrects=None, journal_id=None, memo=None):
    """过一张借贷平衡的记账凭证；期间已关账则拒绝。"""
    ensure_tables(db)
    if _is_closed(db, period):
        return {"decision": "period_closed", "period": period}
    total_d = sum(int(l.get("debit", 0)) for l in legs)
    total_c = sum(int(l.get("credit", 0)) for l in legs)
    if total_d != total_c:
        raise ValueError(f"unbalanced journal: {total_d} != {total_c}")
    journal_id = journal_id or f"J-{abs(hash((period, kind, total_d, len(legs)))) % 10**10}"
    for i, leg in enumerate(legs):
        entry_id = leg.get("id") or f"{journal_id}-{i + 1}"
        db.execute(
            "INSERT INTO remedy_entries(id,journal_id,case_id,period,kind,corrects,"
            "account,party,counterparty,ref,debit,credit,memo) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry_id, journal_id, case_id, period, kind, corrects,
                leg["account"], leg.get("party"), leg.get("counterparty"),
                leg.get("ref"), int(leg.get("debit", 0)),
                int(leg.get("credit", 0)), memo,
            ),
        )
    return {"decision": "posted", "journal_id": journal_id, "period": period,
            "kind": kind, "amount": total_d}


def book_remedy(db, report, *, credit_note_id, period, case_id=None,
                claim_id="RC-compute"):
    """把结算报告签出为信用票据，并把追偿债权单独入账。

    信用票据金额 = 客户现金应收（停服现金信用 + 无效费垫付款）。
    对计算商的追偿权在签出垫付后由平台持有，走独立 claim/科目，不与票据抵消。
    """
    ensure_tables(db)
    old = one(db, "SELECT * FROM remedy_credit_notes WHERE id=?", (credit_note_id,))
    if old:
        return {"decision": "reused", "credit_note_id": credit_note_id,
                "amount": old["amount"]}
    if report.get("decision") != "remedy_settled":
        return {"decision": "unavailable", "reason": report.get("decision")}
    if _is_closed(db, period):
        return {"decision": "period_closed", "period": period}

    case_id = case_id or report.get("case_id") or credit_note_id
    credit = report["customer_credit"]
    cash_total = int(credit["cash_total"])
    overcharge = int(credit["overcharge_advance"])
    sla_cash = int(credit["sla_cash"])
    alt = report.get("outage_credit", {})
    alt_cost = 0
    alt_payable = 0
    for o in report.get("obligations", []):
        if o["kind"] == "alternative_compute_window_purchase":
            alt_cost = o["amount"]
    if alt_cost:
        alt_payable = alt_cost

    db.execute(
        "INSERT INTO remedy_settlements VALUES(?,?,?,?,?)",
        (case_id, report.get("tenant"), report.get("election"), period,
         json.dumps(report, ensure_ascii=False, sort_keys=True)),
    )
    components = {
        "sla_outage_credit_cash": sla_cash,
        "outage_gross": alt.get("gross"),
        "alternative_performance_offset": alt.get("alternative_performance_offset", 0),
        "invalid_compute_fee_advance": overcharge,
    }
    db.execute(
        "INSERT INTO remedy_credit_notes VALUES(?,?,?,?,?,?,?,?)",
        (credit_note_id, case_id, report.get("tenant"), cash_total,
         json.dumps(components, ensure_ascii=False), report.get("election"),
         "issued", period),
    )

    journals = []
    # 停服赔偿：平台费用 / 客户信用票据。
    if sla_cash:
        journals.append(_post_journal(
            db, period=period, case_id=case_id, journal_id=f"J-{credit_note_id}-SLA",
            memo="SLA outage credit (cash after any alt offset)",
            legs=[
                {"account": "sla_credit_expense", "party": "platform",
                 "debit": sla_cash},
                {"account": "customer_credit_note_payable", "party": "customer",
                 "credit": sla_cash},
            ],
        ))
    # 替代计算采购：平台费用 / 替代供应商应付。
    if alt_payable:
        journals.append(_post_journal(
            db, period=period, case_id=case_id, journal_id=f"J-{credit_note_id}-ALT",
            memo="customer-confirmed alternative compute window",
            legs=[
                {"account": "alternative_remedy_expense", "party": "platform",
                 "debit": alt_payable},
                {"account": "alternative_vendor_payable", "party": "alternative_vendor",
                 "credit": alt_payable},
            ],
        ))
    # 无效计算费垫付：平台取得追偿债权 / 客户信用票据。
    claims = []
    if overcharge:
        providers = report.get("attribution", {}).get("by_provider", {})
        if not providers:
            providers = {"compute_provider": overcharge}
        for idx, (provider, amount) in enumerate(providers.items()):
            cid = claim_id if len(providers) == 1 else f"{claim_id}-{idx + 1}"
            db.execute(
                "INSERT INTO remedy_recovery_claims VALUES(?,?,?,?,?,?,?)",
                (cid, case_id, provider, "platform", int(amount),
                 "pending", credit_note_id),
            )
            claims.append(cid)
            journals.append(_post_journal(
                db, period=period, case_id=case_id,
                journal_id=f"J-{cid}-ACCRUAL",
                memo=f"subrogated recovery claim against {provider}",
                legs=[
                    {"id": f"{cid}-accrual", "account": "recovery_receivable",
                     "party": "platform", "counterparty": provider, "ref": cid,
                     "debit": int(amount)},
                    {"account": "customer_credit_note_payable", "party": "customer",
                     "credit": int(amount)},
                ],
            ))
    return {
        "decision": "booked",
        "credit_note_id": credit_note_id,
        "credit_note_amount": cash_total,
        "recovery_claims": claims,
        "journals": [j.get("journal_id") for j in journals],
        "period": period,
    }


def record_refund_receipt(db, *, receipt_id, claim_id, amount, posting_period,
                          business_period=None, business_at=None,
                          source_offset_minutes=None):
    """登记计算商退款回单。

    若回单业务归属期 ``business_period`` 已关账，则不得改动该期，只能把这张
    迟到回单作为 *更正分录* 过入未关闭的 ``posting_period``，并注明被更正的
    原追偿债权计提分录。
    """
    ensure_tables(db)
    old = one(db, "SELECT * FROM remedy_refund_receipts WHERE id=?", (receipt_id,))
    if old:
        return {"decision": "reused", "receipt_id": receipt_id,
                "status": old["status"]}
    claim = one(db, "SELECT * FROM remedy_recovery_claims WHERE id=?", (claim_id,))
    if not claim:
        return {"decision": "unavailable", "reason": "unknown_claim"}
    if _is_closed(db, posting_period):
        return {"decision": "period_closed", "period": posting_period}

    late_correction = bool(business_period and _is_closed(db, business_period))
    kind = "late_receipt_correction" if late_correction else "normal"
    corrects = f"{claim_id}-accrual" if late_correction else None
    contract_time = None
    if business_at:
        off = source_offset_minutes if source_offset_minutes is not None else 0
        aligned = align_time(business_at, off)
        contract_time = aligned["contract_time"]

    posted = _post_journal(
        db, period=posting_period, kind=kind, corrects=corrects,
        journal_id=f"J-{receipt_id}",
        memo=("late refund receipt via correcting entry" if late_correction
              else "refund receipt"),
        legs=[
            {"account": "cash", "party": "platform", "debit": int(amount)},
            {"account": "recovery_receivable", "party": "platform",
             "counterparty": claim["obligor"], "ref": claim_id,
             "credit": int(amount)},
        ],
    )
    if posted["decision"] != "posted":
        return posted

    new_status = "refunded" if int(amount) >= int(claim["amount"]) else "partial"
    db.execute("UPDATE remedy_recovery_claims SET status=? WHERE id=?",
               (new_status, claim_id))
    db.execute(
        "INSERT INTO remedy_refund_receipts VALUES(?,?,?,?,?,?,?,?)",
        (receipt_id, claim_id, int(amount), business_period, posting_period,
         contract_time, f"J-{receipt_id}", "received"),
    )
    return {
        "decision": "late_refund_correction" if late_correction else "refund_recorded",
        "receipt_id": receipt_id,
        "claim_id": claim_id,
        "claim_status": new_status,
        "kind": kind,
        "corrects": corrects,
        "posting_period": posting_period,
        "contract_time": contract_time,
    }


def dishonor_refund(db, *, dishonor_id, receipt_id, posting_period):
    """处理计算商退款“退票”：冲回退款，追偿债权仍由平台持有。

    退票同样只能在未关闭期间以更正/冲回分录处理；已签出的客户信用票据不受影响。
    """
    ensure_tables(db)
    old = one(db, "SELECT * FROM remedy_dishonors WHERE id=?", (dishonor_id,))
    if old:
        return {"decision": "reused", "dishonor_id": dishonor_id}
    receipt = one(db, "SELECT * FROM remedy_refund_receipts WHERE id=?", (receipt_id,))
    if not receipt:
        return {"decision": "unavailable", "reason": "unknown_receipt"}
    if receipt["status"] == "dishonored":
        return {"decision": "already_dishonored", "receipt_id": receipt_id}
    if _is_closed(db, posting_period):
        return {"decision": "period_closed", "period": posting_period}

    claim = one(db, "SELECT * FROM remedy_recovery_claims WHERE id=?",
                (receipt["claim_id"],))
    amount = int(receipt["amount"])
    posted = _post_journal(
        db, period=posting_period, kind="dishonor_correction",
        corrects=receipt["journal_id"], journal_id=f"J-{dishonor_id}",
        memo="refund instrument dishonoured; recovery claim reinstated",
        legs=[
            {"account": "recovery_receivable", "party": "platform",
             "counterparty": claim["obligor"] if claim else None,
             "ref": receipt["claim_id"], "debit": amount},
            {"account": "cash", "party": "platform", "credit": amount},
        ],
    )
    if posted["decision"] != "posted":
        return posted

    db.execute("UPDATE remedy_refund_receipts SET status='dishonored' WHERE id=?",
               (receipt_id,))
    db.execute("UPDATE remedy_recovery_claims SET status='dishonored' WHERE id=?",
               (receipt["claim_id"],))
    db.execute("INSERT INTO remedy_dishonors VALUES(?,?,?,?,?,?,?)",
               (dishonor_id, receipt_id, receipt["claim_id"], amount,
                posting_period, f"J-{dishonor_id}", "dishonored"))
    note = None
    if claim:
        note = one(db, "SELECT * FROM remedy_credit_notes WHERE id=?",
                   (claim["credit_note_id"],))
    return {
        "decision": "dishonored",
        "dishonor_id": dishonor_id,
        "claim_id": receipt["claim_id"],
        "recovery_holder": claim["holder"] if claim else None,
        "claim_status": "dishonored",
        "customer_credit_note_unchanged": bool(note and note["status"] == "issued"),
        "customer_credit_note_amount": note["amount"] if note else None,
        "posting_period": posting_period,
        "kind": "dishonor_correction",
        "corrects": receipt["journal_id"],
    }


def correction_entries(db, period=None):
    """列出更正/冲回分录（可按过账期间过滤）。"""
    ensure_tables(db)
    if period:
        rows = db.execute(
            "SELECT * FROM remedy_entries WHERE period=? AND kind!='normal' "
            "ORDER BY rowid", (period,)
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM remedy_entries WHERE kind!='normal' ORDER BY rowid"
        ).fetchall()
    return [dict(r) for r in rows]


def ledger_balances(db):
    """按 (科目, 平台对手方) 汇总借/贷/净借方余额，用于退票后的追偿权核对。"""
    ensure_tables(db)
    rows = db.execute(
        "SELECT account, party, counterparty, ref, "
        "COALESCE(SUM(debit),0) AS debit_total, "
        "COALESCE(SUM(credit),0) AS credit_total, "
        "COALESCE(SUM(debit-credit),0) AS net_debit "
        "FROM remedy_entries GROUP BY account, COALESCE(counterparty,''), ref "
        "ORDER BY account, ref"
    ).fetchall()
    return [dict(r) for r in rows]


def credit_note(db, note_id):
    ensure_tables(db)
    row = one(db, "SELECT * FROM remedy_credit_notes WHERE id=?", (note_id,))
    return dict(row) if row else None


def recovery_claim(db, claim_id):
    ensure_tables(db)
    row = one(db, "SELECT * FROM remedy_recovery_claims WHERE id=?", (claim_id,))
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# 六条验收轨迹的规范场景数据（测试与演示共用）
# ---------------------------------------------------------------------------

def jia_case():
    """轨迹 1：甲 —— 检查点 failed，但旧控制器持续服务，业务请求无一失败。"""
    return {
        "case_id": "traj-1-jia-lossless-failure",
        "tenant": "tenant-jia",
        "windows": [
            {"id": "J-W1", "start": "2026-10-12 09:00",
             "deadline": "2026-10-12 11:00", "end": "2026-10-12 11:00"},
        ],
        "checkpoints": [
            {"batch": "b-jia", "object": "svc-jia", "uid": "uid-jia",
             "status": "failed", "at": "2026-10-12 02:05", "basis": "controller"},
        ],
        "causes": ["checkpoint_failed_but_legacy_controller_serving"],
        "tasks": [
            {"id": "J-T1", "object": "svc-jia", "uid": "uid-jia", "window": "J-W1",
             "at": "2026-10-12 08:50", "basis": "customer"},
        ],
        "attempts": [
            {"id": "J-A1", "task": "J-T1", "at": "2026-10-12 10:02",
             "basis": "customer", "outcome": "ok"},
        ],
        "completions": [
            {"id": "J-D1", "task": "J-T1", "attempt": "J-A1", "uid": "uid-jia",
             "at": "2026-10-12 10:20", "basis": "customer",
             "completer": "customer_legacy_path", "outcome": "delivered"},
        ],
        "charges": [],
        "election": "cash",
    }


def yi_case(election="cash"):
    """轨迹 2/5：乙 —— converted 却被新默认路由到无副本地域，连失三窗口。"""
    windows = [
        {"id": "Y-W1", "start": "2026-10-12 09:00",
         "deadline": "2026-10-12 11:00", "end": "2026-10-12 11:00"},
        {"id": "Y-W2", "start": "2026-10-13 09:00",
         "deadline": "2026-10-13 11:00", "end": "2026-10-13 11:00"},
        {"id": "Y-W3", "start": "2026-10-14 09:00",
         "deadline": "2026-10-14 11:00", "end": "2026-10-14 11:00"},
    ]
    tasks, attempts, completions, charges = [], [], [], []
    for i, day in enumerate(("2026-10-12", "2026-10-13", "2026-10-14"), start=1):
        wid = f"Y-W{i}"
        tasks.append({"id": f"Y-T{i}", "object": "batch/orders", "uid": "uid-yi",
                      "window": wid, "at": f"{day} 08:50", "basis": "customer"})
        # 计算商启动的任务被错误默认地域坑掉，没有任何交付结果。
        attempts.append({"id": f"Y-RUN{i}", "task": f"Y-T{i}",
                         "at": f"{day} 10:05", "basis": "customer",
                         "outcome": "misrouted_region_without_replica"})
        charges.append({"id": f"Y-CH-INV{i}", "task": f"Y-T{i}",
                        "attempt": f"Y-RUN{i}", "provider": "compute_provider",
                        "category": "compute_invalid", "amount": 80,
                        "collected": True,
                        "at": {"1": "2026-10-11 21:10",
                               "2": "2026-10-12 21:10",
                               "3": "2026-10-13 21:10"}[str(i)],
                        "basis": "billing"})
        if election == "cash":
            # 乙自行转移任务后，当天下午才补交完成 -> 原窗口仍算错过。
            attempts.append({"id": f"Y-SELF{i}", "task": f"Y-T{i}",
                             "at": f"{day} 14:00", "basis": "customer",
                             "outcome": "ok"})
            completions.append({"id": f"Y-D{i}", "task": f"Y-T{i}",
                                "attempt": f"Y-SELF{i}", "uid": "uid-yi",
                                "at": f"{day} 15:20", "basis": "customer",
                                "completer": "customer_self_transfer",
                                "outcome": "delivered"})

    # 乙自己的重复提交：两笔，客户自担，不进赔偿/追偿。
    for i in (1, 2):
        charges.append({"id": f"Y-CH-DUP{i}", "task": "Y-T1",
                        "provider": "compute_provider",
                        "category": "customer_duplicate", "amount": 30,
                        "collected": True, "paid_by": "customer"})
    # 平台服务费单独归因。
    charges.append({"id": "Y-CH-SVC", "provider": "platform",
                    "category": "platform_service", "amount": 150,
                    "collected": True, "paid_by": "customer"})
    # 账单里同样“started/billed”的一笔，但任务准时正常完成 -> 不能赔。
    tasks.append({"id": "Y-TOK", "object": "batch/heartbeat", "uid": "uid-yi-ok",
                  "window": "Y-W1", "at": "2026-10-12 08:40", "basis": "customer"})
    attempts.append({"id": "Y-AOK", "task": "Y-TOK",
                     "at": "2026-10-12 09:20", "basis": "customer", "outcome": "ok"})
    completions.append({"id": "Y-DOK", "task": "Y-TOK", "attempt": "Y-AOK",
                        "uid": "uid-yi-ok", "at": "2026-10-12 09:40",
                        "basis": "customer", "completer": "customer",
                        "outcome": "delivered"})
    charges.append({"id": "Y-CH-HEALTHY", "task": "Y-TOK", "attempt": "Y-AOK",
                    "provider": "compute_provider",
                    "category": "compute_invalid", "amount": 50,
                    "collected": True, "at": "2026-10-11 21:30",
                    "basis": "billing"})

    case = {
        "case_id": (
            "traj-2-yi-lossy-converted-cash"
            if election == "cash"
            else "traj-5-yi-alternative-compute"
        ),
        "tenant": "tenant-yi",
        "windows": windows,
        "checkpoints": [
            {"batch": "b-yi", "object": "batch/orders", "uid": "uid-yi",
             "status": "converted", "at": "2026-10-12 02:00",
             "basis": "controller"},
        ],
        "resource_uids": [
            {"object": "batch/heartbeat", "uid": "uid-yi-ok"},
        ],
        "causes": [
            "converted_checkpoint",
            "new_default_region_has_no_data_replica",
        ],
        "tasks": tasks,
        "attempts": attempts,
        "completions": completions,
        "charges": charges,
        "election": election,
    }
    if election == "alternative":
        case["alternative"] = {
            "window_id": "Y-ALT-1",
            "cost": 200,
            "confirmed_by_customer": True,
            "completions": [
                {"id": f"Y-ALT-D{i}", "task": f"Y-T{i}", "uid": "uid-yi",
                 # 替代窗口在三个约定窗口之后才补交：原窗口仍 missed。
                 "at": f"2026-10-16 {9 + i:02d}:00",
                 "basis": "customer", "outcome": "delivered"}
                for i in range(1, 4)
            ],
        }
    return case


def bing_case():
    """轨迹 3：丙 —— 同名对象窗口内换 UID 重建，核实唯一重提，只赔一个短窗口。"""
    return {
        "case_id": "traj-3-bing-uid-rebuild-retry",
        "tenant": "tenant-bing",
        "windows": [
            {"id": "B-W1", "start": "2026-10-15 09:00",
             "deadline": "2026-10-15 10:00", "end": "2026-10-15 10:00"},
        ],
        "checkpoints": [
            # 旧 UID 检查点先 failed。
            {"batch": "b-bing", "object": "report/daily", "uid": "uid-bing-old",
             "status": "failed", "at": "2026-10-15 01:05", "basis": "controller"},
            # 同一旧 UID 的检查点后来重试 converted（控制器内部迟到成功）。
            {"batch": "b-bing", "object": "report/daily", "uid": "uid-bing-old",
             "status": "converted", "at": "2026-10-15 01:40",
             "basis": "controller"},
        ],
        "uid_transitions": [
            {"object": "report/daily", "old_uid": "uid-bing-old",
             "new_uid": "uid-bing-new",
             "at": "2026-10-15 01:10", "basis": "controller"},
        ],
        "causes": ["same_name_object_rebuilt_with_new_uid_inside_window"],
        "customer_requests": [
            {"request_id": "req-bing-resubmit-7788", "task": "B-T2"},
        ],
        "tasks": [
            {"id": "B-T1", "object": "report/daily", "uid": "uid-bing-old",
             "window": "B-W1", "logical": "B-LOGICAL-1",
             "at": "2026-10-15 08:50", "basis": "customer"},
            # 客户日志核实过的唯一一次重提，落到新 UID。
            {"id": "B-T2", "object": "report/daily", "uid": "uid-bing-new",
             "window": "B-W1", "logical": "B-LOGICAL-1",
             "resubmission_of": "B-T1",
             "customer_request": "req-bing-resubmit-7788",
             "at": "2026-10-15 09:14", "basis": "customer"},
        ],
        "attempts": [
            {"id": "B-A1", "task": "B-T1",
             "at": "2026-10-15 09:12", "basis": "customer", "outcome": "failed"},
            {"id": "B-A2", "task": "B-T2",
             "at": "2026-10-15 09:20", "basis": "customer", "outcome": "ok"},
        ],
        "completions": [
            {"id": "B-D2", "task": "B-T2", "attempt": "B-A2", "uid": "uid-bing-new",
             "at": "2026-10-15 09:28", "basis": "customer",
             "completer": "customer_verified_resubmission",
             "outcome": "delivered"},
        ],
        "charges": [],
        "election": "cash",
    }


def time_basis_probes():
    """轨迹 4：同一物理时刻在三种时间基准下的读数。"""
    return [
        {"label": "customer_utc+8", "text": "2026-10-12 09:20", "offset": 8 * 60},
        {"label": "controller_utc", "text": "2026-10-12 01:20", "offset": 0},
        {"label": "billing_utc-4", "text": "2026-10-11 21:20", "offset": -4 * 60},
    ]


def demo():
    """离线跑一遍六条轨迹（含台账关账/迟到回单/退票），返回可序列化摘要。"""
    from .store import connect

    reports = {
        "jia": settle_case(jia_case()),
        "yi_cash": settle_case(yi_case("cash")),
        "bing": settle_case(bing_case()),
        "yi_alternative": settle_case(yi_case("alternative")),
    }
    db = connect(":memory:")
    book = book_remedy(
        db, reports["yi_cash"], credit_note_id="CN-YI-202610",
        claim_id="RC-YI-240", period="2026-10",
    )
    close_period(db, "2026-10", closed_at="2026-10-31 23:59")
    late = record_refund_receipt(
        db, receipt_id="RCPT-YI-1", claim_id="RC-YI-240", amount=240,
        business_period="2026-10", posting_period="2026-11",
        business_at="2026-10-31 10:10", source_offset_minutes=-4 * 60,
    )
    dishonor = dishonor_refund(
        db, dishonor_id="DISH-YI-1", receipt_id="RCPT-YI-1",
        posting_period="2026-11",
    )
    out = {
        "time_basis_alignment": [
            {**p, "aligned": align_time(p["text"], p["offset"])}
            for p in time_basis_probes()
        ],
        "reports": reports,
        "booking": book,
        "late_receipt": late,
        "dishonor": dishonor,
        "november_correction_entries": correction_entries(db, "2026-11"),
    }
    db.close()
    return out


if __name__ == "__main__":  # pragma: no cover - 手工演示入口
    print(json.dumps(demo(), ensure_ascii=True, indent=2, default=str))
