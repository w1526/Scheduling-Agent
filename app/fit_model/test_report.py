"""Create a self-contained Chinese report from a pytest JUnit XML result.

Uses only the Python standard library. Rendering never changes the source XML.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
from html import escape
import json
import math
import os
from pathlib import Path
import re
from urllib.parse import quote
import xml.etree.ElementTree as ET


SHANGHAI = timezone(timedelta(hours=8))
STATES = {"passed": "通过", "failed": "失败", "error": "执行错误", "skipped": "跳过"}
MODULES = {
    "test_dispatch_reachability": ("急单与赶路", "当前位置、到达时间、出发准备，以及多人任务能否按时到场。"),
    "test_service_timing": ("迟到与超时", "迟到后保留完整服务时长，检查下一任务冲突及下班前返院。"),
    "test_workflow": ("排班、冲突与确认", "多人抢单、任务锁定、明确同意、取消重排，以及服务和反馈全流程。"),
    "test_cpsat": ("两种排班算法对照", "对照精确网格与 CP-SAT 的结果，检查约束、监督和求解状态。"),
    "test_fit": ("技能适配与老人意愿", "人员资质、任务准入、偏好、授权及履约证据是否被正确使用。"),
    "test_intake": ("登记与需求审核", "人员登记、需求提交、资料审核、版本冲突和重启后恢复。"),
    "test_worker_profiles": ("护理人员档案", "联系方式、必填资料、附件照片、档案修改和数据保存。"),
    "test_independent": ("证据与独立核验", "证据更正、时区、90 天边界、重复服务和未知条件的处理。"),
}

# These labels explain the checked behavior, rather than inventing assertions
# or real-world observations not present in the XML.
LABELS = {
    "test_original_0831_at_base_cannot_reach_0835_and_reports_0900": "08:31 仍在养老院：拒绝 08:35 急单，提示最早 09:00",
    "test_missing_midshift_position_is_not_fabricated_from_0800": "班中缺少当前位置时，不假定护工已在 08:00 出发",
    "test_reachable_later_window_is_still_assigned": "较晚的可达服务时段仍能正常分配",
    "test_already_at_destination_can_take_urgent_task": "已经到达任务地点的护工可以接急单",
    "test_in_transit_uses_destination_eta_and_preparation": "在途护工按目的地、预计到达和准备时间判断可达性",
    "test_reachable_transit_and_later_window_remain_feasible": "在途护工到达后可承接较晚任务",
    "test_overdue_transit_is_not_assumed_to_have_arrived": "预计到达已超时但未更新位置时，不默认已到达",
    "test_future_departure_readiness_is_respected": "尚未准备完毕时，不允许提前出发接单",
    "test_current_location_without_route_is_not_zero_travel": "缺少当前位置到任务地点的路线时，不按零耗时处理",
    "test_time_passing_before_commit_requires_a_fresh_physical_check": "确认期间时间推进后，正式锁定前重新检查可达性",
    "test_location_change_invalidates_old_proposal": "护工位置改变后，旧排班建议失效",
    "test_actual_start_cannot_teleport_from_a_recent_base_report": "刚上报仍在养老院时，禁止瞬间到任务地点开工",
    "test_service_start_and_finish_update_persistent_location": "服务开始和结束自动更新位置，重启后仍保留",
    "test_dispatch_report_rejects_unverified_future_or_invalid_facts": "位置上报拒绝未核实、未来发生或格式错误的事实",
    "test_reports_are_versioned_idempotent_and_do_not_overwrite_newer_positions": "位置上报有版本和防重复保护，旧消息不覆盖新位置",
    "test_every_person_in_a_two_worker_task_must_be_reachable": "双人服务必须两名护工都能按时到场",
    "test_an_intermediate_visit_can_repair_nonmetric_position_route": "存在可行的中间访问路线时，保留合理排班",
    "test_worker_profile_rereview_preserves_last_physical_location": "重新审核人员档案时保留已核实的当前位置",
    "test_late_start_preserves_plan_and_reserves_full_observed_duration": "迟到后保留原计划，并为实际完整服务时长占用人员",
    "test_early_start_window_overrun_or_late_return_cannot_start": "提前开工、超出服务时窗或无法按时返院时阻止开始",
    "test_late_start_requires_current_admission_even_for_backdated_observation": "补记较早开始时间也必须满足当前准入条件",
    "test_late_start_conflicting_with_next_route_requires_cancel_or_replan": "迟到影响下一任务赶路时，必须先取消或重排冲突安排",
    "test_actual_finish_is_retained_and_conflicting_next_service_is_blocked": "保留真实延迟结束时间，并阻止冲突的下一次服务",
    "test_recorded_finish_outside_window_and_shift_is_an_explicit_exception": "超出服务时窗或班次的实际结束被记录为待处理异常",
    "test_late_start_pause_can_resume_before_extended_end": "迟到后的暂停服务可在延长后的结束时间前恢复",
    "test_unfinished_overdue_service_does_not_release_people_at_forecast_end": "服务超时未结束时，不按原预计结束时间释放护工",
    "test_business_constraints_match": "两种算法对硬条件的判断一致",
    "test_supervision_matches": "两种算法对监督人员的判断一致",
    "test_random_small_schedules_match": "随机小规模任务中两种算法结果一致",
    "test_stability_and_locked_match": "两种算法对已锁定任务和重排稳定性的处理一致",
    "test_document_expected_result": "CP-SAT 结果与设计算例的预期一致",
    "test_limits_do_not_claim_optimal": "达到求解限制时不虚报已经证明最优",
    "test_invalid_locked_is_infeasible": "存在无效的已锁定安排时报告不可行",
    "test_cpsat_matches_independent_assignment_oracle": "CP-SAT 结果与独立枚举核验一致",
    "test_intermediate_visit_can_repair_nonmetric_route": "中间访问可以形成可行路线时，不错误排除任务",
    "test_travel_and_load_break_score_ties": "适配分相同时用赶路时间和负荷区分方案",
    "test_explicit_backend_and_missing_dependency": "明确选择算法，并正确处理算法依赖缺失",
    "test_cpsat_lifecycle": "CP-SAT 下完整业务流程仍满足约束",
    "test_document_t1": "单任务适配结果与设计算例一致",
    "test_task_gate": "任务未确认、版本错误或条件不全时限制准入",
    "test_admission": "按授权、护工意愿、老人接受及保护条件判断准入",
    "test_block_and_missing_both_visible": "阻止条件与缺失资料同时可见",
    "test_invalid_authorization": "拒绝过期、冲突或缺少凭据的授权",
    "test_professional_gate": "专业服务执行专业资质门槛",
    "test_a_mapping": "不同职业与等级正确映射资格分数",
    "test_multiple_certificates_max": "多个证书按规则取适用分数",
    "test_a_unknown": "未知资格不被当成已核实资格",
    "test_p_all_unknown_and_no_dimension_deletion": "偏好全部未知时保留各评价维度",
    "test_p_no_dimensions": "没有可用偏好维度时明确标记原因",
    "test_duplicate_preference_and_execution_rule": "重复偏好和执行规则按约定处理",
    "test_conflicting_preferences": "冲突偏好被识别并保留说明",
    "test_adaptable_style": "可调整的服务风格按规则评价",
    "test_hard_preference": "明确的硬性偏好会限制候选人",
    "test_source_separation": "本人、代理等不同反馈来源分别使用",
    "test_one_side_missing": "一方反馈缺失时不补造另一方证据",
    "test_no_history": "没有服务历史时仍给出明确状态",
    "test_corrections_and_late_record": "更正和补录历史按有效版本计算",
    "test_fulfillment_exclusions": "外部原因、待审核、过期或不适用历史不误计入履约",
    "test_multiple_roles": "同一任务不同岗位分别评价候选人",
    "test_ties": "同分候选按既定规则处理",
    "test_empty_reasons": "没有可用候选时给出原因",
    "test_replay_immutable_and_concurrent": "并发回放不改写历史快照",
    "test_question_budget": "补充询问遵守数量预算",
    "test_recompute": "补充证据后可以重新计算适配",
    "test_preference_raw_text_not_returned": "适配结果不直接返回偏好原文",
    "test_unconfirmed_hard_preference": "未确认的硬性偏好不被当成确定条件",
    "test_invalid_revision_does_not_restore_old_evidence": "无效修订不恢复已失效的旧证据",
    "test_answer": "偏好回答和识别不可靠时分别标记状态",
    "test_http": "单任务适配的 HTTP 接口正常工作",
    "test_role_count_must_be_explicit_positive_integer": "岗位人数必须明确填写为正整数",
    "test_supervision_values_need_confirmation": "监督范围和方式等资料必须经过确认",
    "test_history_revision_order_uses_instants_across_timezones": "不同时区的历史修订按真实时间排序",
    "test_history_scope_correction_retracts_previous_record": "修改历史适用范围时撤回原记录的作用",
    "test_ninety_day_window_boundary": "履约历史正确处理 90 天统计边界",
    "test_duplicate_service_not_counted_twice": "同一次服务的重复记录只统计一次",
    "test_all_target_preference_keeps_missing_target_unknown": "覆盖多个对象的偏好中，缺失对象仍标记为未知",
    "test_unknown_expression_never_uses_proxy_history": "本人表达状态未知时不混用代理历史",
    "test_evaluation_preserves_caller_input": "适配计算不修改调用方提交的原始资料",
    "test_unknown_source_hard_condition_cannot_pass": "来源未知的硬条件不能自动通过",
    "test_long_care_prioritizes_interaction_after_known_language": "长期照护在语言已知后按规则优先考虑互动",
    "test_http_audit_recompute_and_optional_questions": "HTTP 审计、重新计算及可选补充问题正常工作",
    "test_submit_before_setup_stays_pending_and_is_idempotent": "站点未配置时申请保持待审核，重复提交不重复建档",
    "test_full_intake_to_schedule_confirmation_and_restart": "登记、审核、排班、确认到重启恢复的流程连通",
    "test_return_edit_resubmit_keeps_identity_and_history": "退回修改后重新提交保留身份与历史",
    "test_unverified_worker_cannot_be_approved": "人员资料未核实完整时不能审核通过",
    "test_task_review_requires_verified_demands_and_proxy_basis": "需求审核要求核实服务内容及代理依据",
    "test_worker_approved_after_task_is_added_as_pending": "新审核通过的人员对已有任务仍需单独核实准入",
    "test_review_version_conflicts_and_duplicate_approval_are_atomic": "审核版本冲突和重复通过不产生半完成数据",
    "test_expired_availability_and_impossible_task_window_rejected": "拒绝过期可用时段及无法容纳服务的任务时窗",
    "test_short_review_validity_does_not_create_partial_resource": "审核有效期不足时不生成不完整的人员资源",
    "test_additions_preserve_existing_snapshot_and_invalidate_drafts": "新增资料保留既有记录，并使旧草案失效",
    "test_admission_requires_explicit_attestation_and_block_is_not_positive_evidence": "任务准入要求明确核实，阻止状态不作正向证据",
    "test_review_cannot_be_performed_by_recorder": "记录员不能越权执行资料审核",
    "test_setup_cannot_overwrite_initialized_site": "首次设置入口不能覆盖已初始化站点",
    "test_snapshot_import_cannot_drop_approved_intake": "导入快照不能删除已审核通过的登记资料",
    "test_invalid_phone_rejected_on_server": "服务器拒绝格式错误的手机号",
    "test_missing_profile_fields_rejected": "人员档案缺少必填字段时拒绝提交",
    "test_registration_without_photos_or_schedule_and_unverified_traits": "正确处理未上传照片、未排时段及尚未核实的个人特点",
    "test_institution_and_emergency_contact_validation": "核验所属机构和紧急联系人资料",
    "test_photo_storage_history_and_restart": "照片、修改历史和重启后数据一致",
    "test_invalid_or_oversized_photo_rejected": "拒绝无效格式及过大的照片附件",
    "test_nonexistent_attachment_is_rejected": "不存在的附件不能关联到档案",
    "test_approved_profile_edit_keeps_snapshot_until_review": "已通过档案修改后，审核前继续保留原生效资料",
    "test_old_database_profile_migrated_without_overwrite": "旧数据库档案迁移不覆盖已有资料",
    "test_profile_reapproval_does_not_change_committed_worker": "重新审核档案不改动已正式锁定的任务人员",
    "test_document_global_solution": "多任务排班结果与设计算例一致",
    "test_hard_conditions_prevent_full_coverage": "不可用、授权过期、缺路线等硬条件阻止不合规排班",
    "test_timeout_is_not_proof_no_workers": "算法超时不被解释成没有可用护工",
    "test_optimal_can_have_zero_coverage": "最优状态与实际安排数量分别报告",
    "test_actual_adjacent_travel": "按相邻任务地点计算真实任务间赶路",
    "test_ledger_outside_horizon_counts_in_week": "本次排班范围之外的工作仍计入周工时",
    "test_multirole_requires_complete_supervision": "多岗位任务要求完整配置监督人员",
    "test_no_self_supervision_or_reused_person": "禁止自己监督自己或重复占用同一人员",
    "test_supervisor_can_explicitly_dual_role": "明确允许时监督人员可以兼任适用岗位",
    "test_remote_supervision_fails_closed": "不符合要求的远程监督不能自动通过",
    "test_day_split_is_shanghai_not_host_timezone": "日工时按上海时区划分日期",
    "test_commit_requires_every_confirmation": "老人和所有相关人员都明确同意后才能锁定",
    "test_backup_or_no_reply_not_consent": "候补或未回复不能视为同意",
    "test_explicit_decline_updates_admission_without_changing_R": "明确拒绝会更新准入，保留原履约评分",
    "test_stale_snapshot_cannot_commit": "资料版本已变化的旧草案不能锁定",
    "test_expired_confirmation_and_proposal": "过期确认和过期建议不能继续使用",
    "test_commit_idempotency_and_changed_payload": "重复锁定不重复创建任务，变更请求被识别",
    "test_two_operators_cannot_double_book": "两个操作员同时锁定时不能重复占用人员",
    "test_replan_atomic_replacement_and_stability": "局部重排整体替换成功，尽量保留不受影响安排",
    "test_cancel_releases_future_commitment": "取消未来任务后释放相应资源",
    "test_notification_failure_does_not_cancel_commit": "通知发送失败不撤销已经正式锁定的安排",
    "test_current_revocation_prevents_service_start": "当前授权已撤回时不能开始服务",
    "test_no_automatic_success_after_finish": "记录结束不自动判定履约成功",
    "test_end_to_end_feedback_recompute_keeps_old_snapshot": "服务反馈后重算候选，同时保留旧快照",
    "test_external_and_pending_never_count_failure": "外部原因和待审核状态不误计为履约失败",
    "test_missing_reply_does_not_become_yes": "缺失的反馈不自动变成肯定回答",
    "test_feedback_revision_replaces_without_duplicate_count": "反馈修订替换旧版本，不重复计数",
    "test_wrong_pair_and_unauthorized_proxy_rejected": "拒绝错误服务人员配对和无授权代理反馈",
    "test_multiplayer_statistics_sequences_remain_separate": "多人服务中各人的统计序列分别保留",
    "test_no_role_claim_from_payload": "不能通过请求内容自行宣称操作权限",
    "test_recorder_cannot_attribute_fault": "记录员不能越权作出责任归因",
    "test_service_event_idempotent": "重复提交服务事件不重复执行",
    "test_actual_times_do_not_erase_confirmed_plan": "实际开始结束时间不覆盖原已确认计划",
    "test_http_full_lifecycle_and_security": "HTTP 接口的完整流程和权限检查正常",
    "test_priority_before_fit_score": "排班优先级先于适配分数考虑",
    "test_replan_stability_before_fit_score": "重排时优先维持稳定性，再比较适配分数",
    "test_feasible_is_distinct_from_proved_optimal": "区分已找到可行方案和已经证明最优",
    "test_missing_required_business_context_fails_closed": "必要业务资料缺失时不能继续自动安排",
    "test_transaction_failure_rolls_back_all_assignments": "事务失败后回滚全部安排，避免部分锁定",
    "test_missing_published_event_does_not_change_score": "未发布的履约事件不改变适配评分",
    "test_retracted_review_removes_prior_effect": "撤回履约审核后移除原评分影响",
    "test_assisted_self_is_not_proxy": "协助本人作答不混同于代理人作答",
    "test_valid_proxy_uses_separate_sequence": "有效代理的反馈按独立序列统计",
    "test_pause_resume_rechecks_revocation": "暂停后恢复服务时重新检查授权撤回",
    "test_grid_keeps_latest_boundary_and_does_not_round_duration": "网格排班保留最晚边界且不缩短服务时长",
    "test_supervisor_refusal_not_reused_on_next_draft": "监督人员拒绝后不在新草案中重复使用",
    "test_legacy_fit_api_works_without_key_in_full_mode": "全系统模式仍可使用原适配接口",
    "test_keyless_local_api_rejects_external_browser_requests": "本地免密接口拒绝外部网页请求",
    "test_revoked_frozen_assignment_requires_explicit_handling": "已锁定安排的授权撤回后要求显式处理",
    "test_live_example_follows_client_local_date": "演示资料使用客户端本地日期",
    "test_frozen_plan_must_still_pass_module01": "已锁定方案仍须通过当前任务准入检查",
    "test_exact_search_matches_independent_small_assignment_oracle": "精确网格结果与独立的小规模枚举核验一致",
}

VARIANTS = {
    "EXACT_GRID": "精确网格算法", "CP_SAT": "CP-SAT 算法",
    "none": "正常资料", "unavailable": "护工无可用时段", "expired": "授权过期",
    "expired_auth": "授权过期", "path": "路线缺失", "unknown_path": "路线未知",
    "daily": "日工时超限", "weekly": "周工时超限", "continuous": "连续工作超限",
    "work_limit": "工时超限", "payment": "支付条件未核实", "equipment": "设备条件未核实",
    "refusal": "护工拒绝", "zero": "零时长", "fractional": "非整分钟时长", "empty": "空任务",
    "normal": "正常监督", "missing": "监督缺失", "dual": "监督兼岗", "remote": "远程监督",
    "BASELINE": "首次排班", "REPLAN": "局部重排", "BACKUP": "候补回复", "UNKNOWN": "未明确回复",
    "EXTERNAL_CAUSE": "外部原因", "PENDING_REVIEW": "待审核", "NOT_DUE": "尚未到期",
    "identity_verified": "身份未核实", "details_verified": "资料未核实",
    "qualification_verified": "资质未核实", "ledger_verified": "时段台账未核实",
    "gender": "性别缺失", "base_location": "出发地点缺失", "languages": "语言缺失",
    "personality": "性格缺失", "habits": "习惯缺失", "experience_years": "工作年限缺失",
    "svg": "不允许的图片格式", "invalid": "无效图片", "oversized": "照片过大",
    "missing_scope": "适用范围缺失", "truncated_candidates": "候选资料不完整",
    "missing_ledger": "台账缺失", "invalid_rule": "规则错误", "unsupported_structure": "不支持的资料结构",
    "requirements": "任务要求变化", "items": "服务项目变化",
}


# 提取 XML 标签的本地名称。供 read_result 调用。
def local_tag(element):
    return element.tag.rsplit("}", 1)[-1]


# 把统计字段转换为非负有限数值。供 read_result 调用。
def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else 0.0
    except (ValueError, TypeError):
        return 0.0


# 将测试名与参数变体整理成展示标题。供 read_result 调用。
def describe(name):
    base, _, variant = name.partition("[")
    variant = variant.removesuffix("]")
    title = LABELS.get(base, "新增自动化检查")
    if base == "test_cpsat_lifecycle" and variant in LABELS:
        return "CP-SAT · " + LABELS[variant], ""
    if variant in VARIANTS:
        variant = VARIANTS[variant]
    elif re.fullmatch(r"changes\d+", variant):
        variant = "位置输入校验变体 " + str(int(variant[7:]) + 1)
    elif variant.isdigit() and any(t in base for t in ("random", "oracle")):
        variant = "独立样本 " + str(int(variant) + 1)
    return title, variant


# 读取测试结果文件并汇总各用例状态及耗时。供 write_report 调用。
def read_result(source: Path, exit_code: int | None = None):
    raw = source.read_bytes()
    root = ET.fromstring(raw)
    cases = []
    for node in root.iter():
        if local_tag(node) != "testcase":
            continue
        children = list(node)
        tags = {local_tag(c) for c in children}
        state = next((s for s, tag in (("error", "error"), ("failed", "failure"), ("skipped", "skipped")) if tag in tags), "passed")
        name = node.get("name", "未命名检查")
        module = next((m for m in MODULES if m in node.get("classname", "").split(".")), "other")
        title, variant = describe(name)
        problems = [c for c in children if local_tag(c) in ("error", "failure", "skipped")]
        reason = "\n\n".join("\n".join(p for p in (c.get("message", ""), (c.text or "").strip()) if p) for c in problems)
        logs = "\n\n".join(local_tag(c) + "\n" + (c.text or "").strip() for c in children if local_tag(c) in ("system-out", "system-err") and (c.text or "").strip())
        cases.append(dict(id=f"T{len(cases) + 1:03}", module=module, title=title, variant=variant, state=state,
                          seconds=number(node.get("time")), name=name, classname=node.get("classname", ""), reason=reason, logs=logs))
    suites = [n for n in root.iter() if local_tag(n) == "testsuite" and not any(local_tag(c) == "testsuite" for c in n)]
    counts = dict(Counter(c["state"] for c in cases))
    counts = {s: counts.get(s, 0) for s in STATES}
    warnings = []
    declared = {k: sum(int(number(s.get(k))) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    if suites and any(s.get("tests") is not None for s in suites) and declared["tests"] != len(cases):
        warnings.append(f"XML 声明 {declared['tests']} 项，实际明细 {len(cases)} 项；请核对原始结果。")
    for declared_key, state in (("failures", "failed"), ("errors", "error"), ("skipped", "skipped")):
        if suites and any(s.get(declared_key) is not None for s in suites) and declared[declared_key] != counts[state]:
            warnings.append(f"XML 的{STATES[state]}汇总与明细不一致，请核对原始结果。")
    if exit_code not in (None, 0, 1):
        meaning = {2: "测试被中断或收集失败", 3: "测试工具发生内部错误", 4: "测试命令或参数错误", 5: "没有收集到测试"}.get(exit_code, "测试进程异常退出")
        warnings.append(f"{meaning}（退出码 {exit_code}），当前 XML 可能只包含部分结果。")
    elif exit_code == 1 and not (counts["failed"] or counts["error"]):
        warnings.append("测试进程报告未通过，但 XML 中没有失败明细；请核对运行日志。")
    if not cases:
        warnings.append("本次未得到测试用例明细，不能判定全部通过。")
    timestamps = [s.get("timestamp") for s in suites if s.get("timestamp")]
    started = timestamps[0] if timestamps else "未记录"
    try:
        moment = datetime.fromisoformat(started.replace("Z", "+00:00"))
        started = moment.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S") + "（上海时间）" if moment.tzinfo else moment.strftime("%Y-%m-%d %H:%M:%S") + "（XML 未记录时区）"
    except ValueError:
        pass
    seconds = sum(number(s.get("time")) for s in suites) if suites else sum(c["seconds"] for c in cases)
    status = "failed" if counts["failed"] or counts["error"] else "review" if warnings else "partial" if counts["skipped"] else "passed"
    return dict(source=str(source.resolve()), sha256=hashlib.sha256(raw).hexdigest(), started=started, seconds=seconds,
                total=len(cases), counts=counts, status=status, warnings=warnings, exit_code=exit_code, cases=cases,
                generated_at=datetime.now(SHANGHAI).isoformat(timespec="seconds"))


CSS = r"""
:root{--ink:#183341;--muted:#637783;--line:#dfe8eb;--green:#158369;--red:#bc3746;--amber:#a66b17;--blue:#285baf}
*{box-sizing:border-box}body{margin:0;background:#f3f6f7;color:var(--ink);font:15px/1.65 'Segoe UI','Microsoft YaHei',sans-serif}a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}button,input,select{font:inherit}button,a,input,select,summary{touch-action:manipulation}button{cursor:pointer}button:focus-visible,a:focus-visible,summary:focus-visible{outline:3px solid #81b4ec;outline-offset:3px}header{background:#153744;color:white;padding:24px max(24px,calc((100vw - 1160px)/2)) 32px}nav{display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;color:#c6dce3;font-size:13px}nav a{color:#dbedf5}nav .links{display:flex;gap:20px;flex-wrap:wrap}.brand{letter-spacing:1px}main{max-width:1208px;margin:0 auto;padding:24px}.hero{display:flex;gap:32px;align-items:center;justify-content:space-between;margin-top:28px}.eyebrow{color:#b8d8e0;font-size:13px}.hero h1{font-size:32px;line-height:1.4;margin:7px 0 12px;font-weight:650}.hero p{margin:8px 0;color:#c6dce3;max-width:760px}.hero .badge{display:inline-block;padding:3px 11px;background:#1c574e;border:1px solid #4f8e7d;border-radius:18px;color:#d7f6e8;font-size:13px}.hero .badge.failed{background:#6b3441;border-color:#ba7684;color:#ffe4e9}.hero .badge.review,.hero .badge.partial{background:#66522f;border-color:#b19b6e;color:#fff3d6}.ring{position:relative;flex:0 0 154px;width:154px;height:154px}.ring svg{width:154px;height:154px;transform:rotate(-90deg)}.ring .label{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}.ring strong{font-size:30px;line-height:1.25}.ring span{color:#c6dce3;font-size:12px}.stats{display:grid;grid-template-columns:repeat(5,1fr);gap:14px;margin-bottom:26px}.stat{background:white;border:1px solid var(--line);border-radius:12px;padding:18px 20px}.stat strong{display:block;font-size:30px;font-weight:650;line-height:1.3;margin-top:5px}.stat span{font-size:13px;color:var(--muted)}.stat.passed strong{color:var(--green)}.stat.failed strong,.stat.error strong{color:var(--red)}.stat.skipped strong{color:var(--amber)}.section-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:24px 0 12px}h2{font-size:21px;margin:0;font-weight:650}.muted{color:var(--muted);font-size:13px}.modules{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}.module{text-align:left;border:1px solid var(--line);background:white;border-radius:12px;padding:18px;display:flex;flex-direction:column;gap:8px;color:var(--ink)}.module:hover{border-color:#80ada6;box-shadow:0 3px 14px #1537440c}.module .top{display:flex;justify-content:space-between;gap:8px}.module strong{font-size:16px}.module .score{font-weight:600;white-space:nowrap;color:var(--green);font-size:14px}.module .score.failed,.module .score.error{color:var(--red)}.module .score.skipped{color:var(--amber)}.module p{font-size:12px;color:var(--muted);line-height:1.7;margin:0;flex:1}.module .hint{font-size:11px;color:var(--muted)}.bar{height:5px;background:#edf2f3;border-radius:5px;overflow:hidden;display:flex}.bar i{display:block;height:100%}.bar .passed{background:#248f77}.bar .failed{background:#c44e5a}.bar .error{background:#a74279}.bar .skipped{background:#d1a34e}.panel{background:white;border:1px solid var(--line);border-radius:12px;padding:20px;margin:20px 0}.scope{display:flex;justify-content:space-between;gap:20px;align-items:center}.scope strong{font-size:15px}.scope p{font-size:13px;color:var(--muted);margin:5px 0 0}.button,button.secondary{border:1px solid #becfd8;border-radius:7px;padding:8px 13px;background:white;color:var(--blue);display:inline-block;white-space:nowrap}.notice{border-left:4px solid #c38a32;background:#fff7e9}.notice p{margin:5px 0}.issues{border-left:4px solid var(--red)}.issues h2{color:var(--red)}.issues a{display:block;padding:8px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin:15px 0}.toolbar input{min-width:190px;flex:1}.toolbar input,.toolbar select{padding:9px 12px;border:1px solid #c7d6dd;border-radius:7px;background:white;color:var(--ink)}.toolbar select{max-width:100%}.result-meta{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:13px}.case{border-top:1px solid var(--line)}.case[hidden]{display:none}.case summary{list-style:none;display:grid;grid-template-columns:76px 1fr 75px;gap:14px;padding:14px 2px;cursor:pointer;align-items:start}.case summary::-webkit-details-marker{display:none}.case summary::after{content:none}.case summary:hover .case-title{color:var(--blue)}.chip{display:inline-block;border-radius:5px;background:#eaf5f0;color:#116a54;font-size:12px;text-align:center;padding:3px 6px}.chip.failed,.chip.error{background:#fbecef;color:#a6283c}.chip.skipped{background:#fff3df;color:#8f5911}.case-title{font-weight:550;line-height:1.6}.variant{display:block;color:var(--muted);font-size:12px;margin-top:4px;overflow-wrap:anywhere}.duration{color:var(--muted);font-size:12px;text-align:right;white-space:nowrap;padding-top:4px}.duration::after{content:' ＋';color:#6f929e}.case[open] .duration::after{content:' −'}.case-content{margin:0 0 16px 90px;padding:14px 18px;background:#f6f9fa;border-radius:8px;font-size:13px;overflow-wrap:anywhere}.case-content p{margin:5px 0}.case-content code{font-size:12px}.case-content pre{margin:10px 0 0;max-height:440px;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;font:12px/1.65 Consolas,monospace;background:#fff;padding:12px;border:1px solid var(--line);border-radius:6px}.case-content .reason{color:#9f2b3e}.empty{text-align:center;color:var(--muted);padding:28px}.evidence p{font-size:13px;color:var(--muted);overflow-wrap:anywhere;margin:6px 0}.evidence a{margin-right:18px}.foot{font-size:12px;color:var(--muted);margin:24px 0;text-align:center}.print{margin-left:auto}button{transition:box-shadow .15s}html{scroll-behavior:smooth}[hidden]{display:none!important}
@media(max-width:1000px){.modules{grid-template-columns:repeat(2,1fr)}}
@media(max-width:600px){header{padding:20px}.hero{gap:12px;align-items:flex-start}.hero h1{font-size:25px}.ring{flex-basis:98px;width:98px;height:98px}.ring svg{width:98px;height:98px}.ring strong{font-size:22px}.ring span{font-size:10px}.hero p{font-size:12px}main{padding:16px}.stats{gap:8px;grid-template-columns:repeat(3,1fr)}.stat{padding:12px}.stat strong{font-size:24px}.modules{gap:10px}.module{padding:13px}.module .top{flex-direction:column;gap:2px}.module strong{font-size:14px}.scope{align-items:flex-start;flex-direction:column;gap:12px}.panel{padding:16px}.case summary{grid-template-columns:64px 1fr 55px;gap:8px}.case-content{margin-left:0;padding:12px}.toolbar input{width:100%;min-width:0;flex-basis:100%}.toolbar select{flex:1;min-width:0}.case-title{font-size:13px}.duration{font-size:11px}.print{margin-left:0}}
@media print{body{background:white}header{background:white;color:#123}header nav,.toolbar,.print,.button{display:none}.hero p,.hero .eyebrow{color:#456}.ring{display:none}main{padding:0}.panel,.stat,.module{break-inside:avoid}.case[hidden]{display:block!important}.case-content{display:block}.case summary{break-inside:avoid}.modules{grid-template-columns:repeat(2,1fr)}a{color:#123}.hero .badge{color:#123;background:white}.foot{display:none}}
"""

JS = r"""
const rows = [...document.querySelectorAll('.case')];
const query = document.getElementById('query'), state = document.getElementById('state'), moduleFilter = document.getElementById('module');
function filter(){
  const q=query.value.trim().toLocaleLowerCase(); let count=0;
  rows.forEach(row=>{
    const matchesState=!state.value || (state.value==='problem' ? ['failed','error'].includes(row.dataset.state) : row.dataset.state===state.value);
    row.hidden=!(matchesState && (!moduleFilter.value || row.dataset.module===moduleFilter.value) && (!q || row.textContent.toLocaleLowerCase().includes(q)));
    if(!row.hidden) count++;
  });
  document.getElementById('visible-count').textContent=`显示 ${count} / ${rows.length} 项`;
  document.getElementById('empty').hidden=count!==0;
}
[query,state,moduleFilter].forEach(el=>el.addEventListener(el===query?'input':'change',filter));
document.querySelectorAll('[data-filter-module]').forEach(button=>button.addEventListener('click',()=>{
  moduleFilter.value=button.dataset.filterModule;state.value='';query.value='';filter();document.getElementById('details').scrollIntoView();
}));
document.getElementById('only-problems').addEventListener('click',()=>{state.value='problem';moduleFilter.value='';query.value='';filter();});
document.getElementById('reset').addEventListener('click',()=>{state.value='';moduleFilter.value='';query.value='';filter();});
document.getElementById('expand').addEventListener('click',()=>rows.filter(r=>!r.hidden).forEach(r=>r.open=true));
document.getElementById('collapse').addEventListener('click',()=>rows.forEach(r=>r.open=false));
document.getElementById('print').addEventListener('click',()=>window.print());
document.querySelectorAll('.issue-link').forEach(link=>link.addEventListener('click',()=>{
  state.value='';moduleFilter.value='';query.value='';filter();const row=document.getElementById(link.hash.slice(1));if(row)row.open=true;
}));
filter();
"""


# 生成报告中指向相关文件的相对链接。供 render 调用。
def relative_link(destination: Path, output: Path):
    return quote(os.path.relpath(destination.resolve(), output.parent.resolve()).replace(os.sep, "/"), safe="/.:~-_")


# 将测试结果渲染成离线 HTML 页面。供 write_report 调用。
def render(report, output: Path):
    esc = escape
    source = Path(report["source"])
    bundle = next((p for p in source.parents if (p / "文档导航.html").is_file() and (p / "app").is_dir()), None)
    nav = []
    scenario = None
    if bundle:
        for path, label in ((bundle / "文档导航.html", "全部资料"), (bundle / "文档/03_测试与验收报告", "历次报告")):
            if path.exists():
                nav.append(f'<a href="{relative_link(path, output)}">{label}</a>')
        scenario = bundle / "trash/20261106/reports/02_交大场景_完整测试报告.html"
    counts = report["counts"]
    total = report["total"]
    ratio = 100 * counts["passed"] / total if total else 0
    title = {"passed": "本次自动检查全部通过", "failed": "本次测试有待处理的问题", "review": "本次执行结果需要核对", "partial": "已执行检查通过，部分用例跳过"}[report["status"]]
    badge = {"passed": "全部通过", "failed": "未全部通过", "review": "需要核对", "partial": "部分未执行"}[report["status"]]
    pass_text = f"{ratio:.1f}".removesuffix(".0") + "%" if total else "—"
    circumference = 2 * math.pi * 62
    sections = [f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>自动化测试结果 · {counts['passed']}/{total} 通过</title><style>{CSS}</style></head><body>
<header><nav><span class="brand">养老护理排班系统 / 测试结果</span><span class="links">{''.join(nav)}</span></nav>
<div class="hero"><div><span class="badge {report['status']}">{badge}</span><h1>{title}</h1>
<p>{total} 项自动化检查，覆盖 {len(set(c['module'] for c in report['cases']))} 类测试。按下方场景查看结果，点击具体用例可展开详情。</p>
<p class="eyebrow">测试开始：{esc(report['started'])}<br>整轮耗时：{report['seconds']:.2f} 秒</p></div>
<div class="ring" role="img" aria-label="通过率 {pass_text}"><svg viewBox="0 0 154 154" aria-hidden="true"><circle cx="77" cy="77" r="62" fill="none" stroke="#335761" stroke-width="10"/><circle cx="77" cy="77" r="62" fill="none" stroke="#6bd3ae" stroke-width="10" stroke-linecap="round" stroke-dasharray="{circumference * ratio / 100:.3f} {circumference:.3f}"/></svg><div class="label"><strong>{pass_text}</strong><span>通过 / 全部检查</span></div></div></div></header><main>
<section class="stats" aria-label="结果汇总"><div class="stat"><span>测试总数</span><strong data-count="total">{total}</strong></div>''']
    for state in STATES:
        sections.append(f'<div class="stat {state}"><span>{STATES[state]}</span><strong data-count="{state}">{counts[state]}</strong></div>')
    sections.append('</section>')
    if report["warnings"]:
        sections.append('<section class="panel notice"><strong>本次执行提示</strong>' + ''.join('<p>' + esc(w) + '</p>' for w in report['warnings']) + '</section>')
    problems = [c for c in report["cases"] if c["state"] in ("failed", "error")]
    if problems:
        sections.append('<section class="panel issues"><h2>优先查看这些问题</h2><p class="muted">点击展开对应的实际错误信息；通过用例不会被误标为失败。</p>')
        for c in problems:
            message = c['reason'].splitlines()[0] if c['reason'] else "原始 XML 未提供错误原因，请查看运行终端。"
            sections.append(f'<a class="issue-link" href="#{c["id"]}">{c["id"]} · {esc(c["title"])}<br><span class="muted">{esc(message[:260])}</span></a>')
        sections.append('</section>')
    sections.append('<div class="section-head"><h2>这次检查了哪些场景</h2><span class="muted">点击场景卡片，筛选下方测试明细</span></div><section class="modules" aria-label="测试场景">')
    modules = dict(MODULES)
    if any(c['module'] == 'other' for c in report['cases']):
        modules['other'] = ("其他自动检查", "未归入现有场景的新用例；可展开查看原始名称和执行结果。")
    for key, (label, description) in modules.items():
        subset = [c for c in report["cases"] if c['module'] == key]
        if not subset:
            continue
        tally = Counter(c['state'] for c in subset)
        score_state = next((s for s in ('error', 'failed', 'skipped') if tally[s]), 'passed')
        bars = ''.join(f'<i class="{s}" style="width:{tally[s] / len(subset) * 100:.4f}%"></i>' for s in STATES if tally[s])
        summary = ' / '.join(f'{tally[s]} {STATES[s]}' for s in STATES if tally[s])
        sections.append(f'<button type="button" class="module" data-filter-module="{key}"><span class="top"><strong>{label}</strong><span class="score {score_state}">{tally["passed"]}/{len(subset)} 通过</span></span><p>{description}</p><span class="bar" aria-hidden="true">{bars}</span><span class="hint">{summary} · 点击查看</span></button>')
    sections.append('</section>')
    if scenario and scenario.is_file():
        sections.append(f'<section class="panel scope"><div><strong>想看“护工一天怎么跑、任务怎么安排”？</strong><p>本页是这次代码自动复测；交大周边 08:00—18:00 的模拟路线、任务和时间线在场景报告中。该报告保留原测试日期及当时发现的问题。</p></div><a class="button" href="{relative_link(scenario, output)}">查看交大一天模拟 →</a></section>')
    sections.append('''<section id="details" class="panel"><div class="section-head"><h2>逐项测试明细</h2><button type="button" class="secondary" id="only-problems">只看失败 / 错误</button></div>
<div class="toolbar"><input type="search" id="query" aria-label="搜索测试" placeholder="搜索场景、用例或错误原因，如：迟到、赶路、冲突"><select id="state" aria-label="结果状态"><option value="">全部结果</option><option value="passed">通过</option><option value="problem">失败 / 执行错误</option><option value="failed">失败</option><option value="error">执行错误</option><option value="skipped">跳过</option></select><select id="module" aria-label="场景分类"><option value="">全部场景</option>''')
    for key, (label, _) in modules.items():
        if any(c['module'] == key for c in report['cases']):
            sections.append(f'<option value="{key}">{label}</option>')
    sections.append('''</select><button type="button" class="secondary" id="reset">重置</button></div><div class="result-meta"><span class="muted" id="visible-count" aria-live="polite"></span><span><button type="button" class="secondary" id="expand">展开当前项</button> <button type="button" class="secondary" id="collapse">收起</button></span></div><div id="cases">''')
    priority = {'error': 0, 'failed': 1, 'skipped': 2, 'passed': 3}
    # 为 sorted 提供用例状态优先级，决定报告的展示顺序。
    for c in sorted(report['cases'], key=lambda c: priority[c['state']]):
        opened = ' open' if c['state'] in ('failed', 'error') else ''
        variant = '<span class="variant">' + esc(c['variant']) + '</span>' if c['variant'] else ''
        details = f'<p><strong>场景：</strong>{modules[c["module"]][0]}</p><p><strong>原始用例：</strong><code>{esc(c["classname"])}.{esc(c["name"])}</code></p>'
        if c['reason']:
            details += f'<p class="reason"><strong>{"跳过原因" if c["state"] == "skipped" else "实际错误信息"}</strong></p><pre>{esc(c["reason"])}</pre>'
        else:
            explanation = '本用例中的自动断言均成立。' if c['state'] == 'passed' else '原始 XML 没有记录原因，请结合测试运行终端查看。'
            details += '<p>' + explanation + '</p>'
        if c['logs']:
            details += '<p><strong>执行日志</strong></p><pre>' + esc(c['logs']) + '</pre>'
        sections.append(f'<details class="case" id="{c["id"]}" data-state="{c["state"]}" data-module="{c["module"]}"{opened}><summary><span class="chip {c["state"]}">{STATES[c["state"]]}</span><span><span class="case-title">{esc(c["title"])}</span>{variant}</span><span class="duration">{c["seconds"]:.3f}s</span></summary><div class="case-content"><p class="muted">用例编号 {c["id"]}</p>{details}</div></details>')
    sections.append('</div><p class="empty" id="empty" hidden>没有符合当前筛选条件的用例。可点击“重置”查看全部结果。</p></section>')
    xml_link = relative_link(source, output)
    sections.append(f'''<section class="panel evidence"><div class="section-head"><h2>结果来源与保存</h2><button type="button" class="secondary print" id="print">打印 / 保存为 PDF</button></div><p><a href="{xml_link}">查看原始 results.xml</a>本网页可离线打开，无需启动系统。</p><p>数据来自本轮 XML 的逐项结果；参数不同的同一场景会分别计数。通过表示该用例断言成立，不代表所有现实情况都已覆盖。</p><p>原始文件：{esc(str(source))}</p><p>SHA-256：{report['sha256']}</p><p>网页生成时间：{esc(report['generated_at'])}</p></section><p class="foot">养老护理排班系统 · 自动化复测报告 · 本次原始 XML 保持不变</p></main><script>{JS}</script></body></html>''')
    return ''.join(sections)


# 读取测试结果并写出报告及可选最新副本。供 test_report.main 调用。
def write_report(source: Path, output: Path, latest: Path | None = None, exit_code: int | None = None):
    report = read_result(source, exit_code)
    for path in dict.fromkeys(p for p in (output, latest) if p is not None):
        if path.resolve() == source.resolve():
            raise ValueError("网页输出不能覆盖原始 XML")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render(report, path), encoding="utf-8")
    summary = {k: v for k, v in report.items() if k != 'cases'}
    summary['modules'] = {key: dict(title=MODULES.get(key, ('其他自动检查', ''))[0], total=sum(c['module'] == key for c in report['cases']),
                                  counts=dict(Counter(c['state'] for c in report['cases'] if c['module'] == key)))
                          for key in dict.fromkeys(c['module'] for c in report['cases'])}
    output.with_name('测试结果摘要.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


# 解析报告生成命令的输入与输出参数。由本模块的命令行入口调用。
def main():
    parser = argparse.ArgumentParser(description="把 pytest 的 XML 结果转换成可离线查看的中文网页")
    parser.add_argument('xml', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--latest', type=Path)
    parser.add_argument('--pytest-exit-code', type=int)
    args = parser.parse_args()
    output = args.output or args.xml.with_name('测试结果.html')
    try:
        report = write_report(args.xml, output, args.latest, args.pytest_exit_code)
    except (OSError, ET.ParseError, ValueError) as error:
        parser.exit(2, f"生成测试网页失败：{error}\n")
    print(f"已生成中文测试报告：{output.resolve()}")
    print(f"检查 {report['total']} 项，通过 {report['counts']['passed']}，失败 {report['counts']['failed']}，执行错误 {report['counts']['error']}，跳过 {report['counts']['skipped']}。")


if __name__ == '__main__':
    main()
