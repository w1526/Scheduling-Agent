"""Deterministic rules. Inputs are confirmed business facts, never inferred care plans."""
from copy import deepcopy
from datetime import datetime, timedelta
from hashlib import sha256
import json
import math
from .care_skills import ORDINARY_WALK, profile_skill_value
from .languages import normalize_language, normalize_languages, is_credential_requirement

RULE_VERSION = "admission-1.0"
LANGUAGE_RULE_VERSION = "admission-1.1-language"
SCORE_VERSION = "fit-draft-20261021"
DIMENSIONS = {"LANGUAGE", "INTERACTION_STYLE", "GENDER", "INTEREST", "SMOKING"}
WEIGHTS = {"A": .30, "P": .25, "R": .30, "L": .15}


class InputError(ValueError):
    pass


# 解析必须带时区的业务时间。供 valid、check_shape 调用。
def timestamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("timezone required")
        return result
    except (ValueError, TypeError, AttributeError) as exc:
        raise InputError(f"Invalid timezone-aware timestamp: {value!r}") from exc


# 生成键顺序稳定的 JSON 文本供存储和比较。供 check_shape、evaluate 调用。
def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


# 检查证据来源、核实状态及时间有效性。供 admission、qualification 调用。
def valid(record, as_of):
    """Evidence is usable only with provenance, verification and temporal validity."""
    if not isinstance(record, dict) or record.get("status") != "VERIFIED" or not record.get("evidence_ref"):
        return False
    required = ("occurred_at", "recorded_at", "valid_from", "valid_until", "version")
    if any(record.get(k) is None for k in required):
        return False
    return (timestamp(record["occurred_at"]) <= as_of
            and timestamp(record["recorded_at"]) <= as_of
            and timestamp(record["valid_from"]) <= as_of < timestamp(record["valid_until"]))


# 校验匹配请求及任务人员字段的结构。供 evaluate 调用。
def check_shape(payload):
    if not isinstance(payload, dict):
        raise InputError("Request must be an object")
    for key in ("request_id", "snapshot_id", "as_of", "task", "workers"):
        if key not in payload:
            raise InputError(f"Missing envelope field: {key}")
    timestamp(payload["as_of"])
    if not isinstance(payload["task"], dict) or not isinstance(payload["workers"], list):
        raise InputError("task must be an object and workers a list")
    if payload.get("rule_version", RULE_VERSION) != RULE_VERSION or payload.get("score_version", SCORE_VERSION) != SCORE_VERSION:
        raise InputError("Unsupported rule_version or score_version")
    ids = [w.get("worker_id") for w in payload["workers"] if isinstance(w, dict)]
    if len(ids) != len(payload["workers"]) or any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
        raise InputError("Workers require unique nonempty worker_id strings")
    canonical(payload)
    for key in ("request_id", "snapshot_id"):
        if not isinstance(payload[key], str) or not payload[key].strip():
            raise InputError(f"{key} must be a nonempty string")
    # 检查记录集合中各元素的数据结构。供 check_shape 调用。
    def records(value, name):
        if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
            raise InputError(f"{name} must be a list of objects")
    records(payload.get("feedback", []), "feedback")
    records(payload.get("fulfillment", []), "fulfillment")
    for w in payload["workers"]:
        records(w.get("certificates", []), "certificates")
        for key in ("admission", "traits"):
            if not isinstance(w.get(key, {}), dict):
                raise InputError(f"worker.{key} must be an object")
        for facts in w.get("admission", {}).values():
            if not isinstance(facts, dict):
                raise InputError("role admission must be an object")
            for key in ("capabilities", "professional", "language"):
                if not isinstance(facts.get(key, {}), dict):
                    raise InputError(f"{key} facts must be an object")
        language_evidence=w.get('language_evidence',{})
        if not isinstance(language_evidence,dict):raise InputError('language_evidence must be an object')
        if 'values' in language_evidence and (not isinstance(language_evidence['values'],list) or any(not isinstance(value,str) or not value.strip() for value in language_evidence['values'])):
            raise InputError('language_evidence values must be a list of language labels')
    for role in payload["task"].get("roles", []) or []:
        if not isinstance(role, dict):
            raise InputError("role must be an object")
        for key in ("preferences", "hard_preferences"):
            records(role.get(key, []), key)
        for pref in role.get("preferences", []) + role.get("hard_preferences", []):
            if "targets" in pref and (not isinstance(pref["targets"], list) or any(not isinstance(t, str) for t in pref["targets"])):
                raise InputError("preference targets must be a list of strings")


# 列出任务资料中妨碍匹配的问题。供 evaluate、validate 调用。
def task_issues(task):
    issues = []
    for key in ("task_id", "plan_version", "elder_id", "service_type", "items", "time_window", "duration_minutes", "location", "confirmed_by", "confirmed_at", "roles"):
        if not task.get(key):
            issues.append(f"MISSING_{key.upper()}")
    if task.get("status") != "CONFIRMED":
        issues.append("PLAN_NOT_CONFIRMED")
    if task.get("current_plan_version") != task.get("plan_version"):
        issues.append("STALE_PLAN_VERSION")
    roles = task.get("roles", [])
    if not isinstance(roles, list):
        raise InputError("roles must be a list")
    seen = set()
    for role in roles:
        if not isinstance(role, dict):
            raise InputError("role must be an object")
        rid = role.get("role_id")
        if not rid or rid in seen:
            issues.append("MISSING_OR_DUPLICATE_ROLE_ID")
        seen.add(rid)
        if type(role.get("count")) is not int or role["count"] <= 0:
            issues.append(f"{rid}:INVALID_ROLE_COUNT")
        for key in ("capabilities", "professional_requirements", "allow_supervised", "requirements_confirmed"):
            if key not in role or role[key] is None:
                issues.append(f"{rid}:MISSING_{key.upper()}")
        if role.get("requirements_confirmed") is not True:
            issues.append(f"{rid}:REQUIREMENTS_UNCONFIRMED")
        if type(role.get("allow_supervised")) is not bool:
            issues.append(f"{rid}:INVALID_ALLOW_SUPERVISED")
        for key in ("capabilities", "professional_requirements", "language_requirements"):
            if key in role and not isinstance(role[key], list):
                raise InputError(f"{key} must be a list (explicit [] means no requirements)")
            if isinstance(role.get(key), list) and any(not isinstance(v, str) or not v for v in role[key]):
                raise InputError(f"{key} entries must be nonempty strings")
        if any(is_credential_requirement(value) for value in role.get('language_requirements',[])):
            raise InputError('语言等级或证书要求请填写在必要资格要求中，不能作为基本沟通语言')
        supervision = role.get("supervision")
        if role.get("allow_supervised") is True and (not isinstance(supervision, dict)
                or any(not isinstance(supervision.get(k), str) or not supervision[k].strip() for k in ("scope", "mode"))
                or type(supervision.get("role_exclusivity")) is not bool):
            issues.append(f"{rid}:SUPERVISION_UNCONFIRMED")
        if role.get("unresolved_necessary_conditions"):
            issues.append(f"{rid}:NECESSARY_CONDITIONS_UNCONFIRMED")
    if task.get("time_window"):
        window = task["time_window"]
        if not isinstance(window, dict) or not window.get("start") or not window.get("end"):
            issues.append("INVALID_TIME_WINDOW")
        else:
            start, end = timestamp(window["start"]), timestamp(window["end"])
            duration = task.get("duration_minutes")
            if not isinstance(duration, (int, float)) or isinstance(duration, bool) or not math.isfinite(duration) or duration <= 0 or end <= start or timedelta(minutes=duration) > end - start:
                issues.append("INVALID_DURATION_OR_WINDOW")
    return issues


# 检查证据是否适用于当前任务、方案版本和角色。供 admission、preference_set 调用。
def scoped(record, task, role):
    return (record.get("task_id") == task["task_id"] and record.get("plan_version") == task["plan_version"]
            and record.get("role_id") == role["role_id"])


# 整理角色准入所用的核实事实和可自动判定项。供 admission、evaluate 调用。
def admission_facts(worker, task, role):
    """Reuse reviewed skills for intake tasks; never manufacture consent records."""
    facts = deepcopy(worker.get('admission', {}).get(role['role_id'], {}))
    automatic = task.get('admission_policy') == 'REVIEWED_PROFILE'
    if automatic:
        profile = worker.get('reviewed_profile', {})
        record = dict(profile, task_id=task['task_id'], plan_version=task['plan_version'], role_id=role['role_id'])
        if profile.get('worker_id') != worker['worker_id']:
            record = {}
        if record.get('valid_until') and timestamp(record['valid_until']) < timestamp(task['time_window']['end']):
            record['status'] = 'EXPIRED_BEFORE_SERVICE_END'
        facts.setdefault('authorization', dict(record, value='INDEPENDENT'))
        capabilities = facts.setdefault('capabilities', {})
        skill_record = dict(profile.get('care_skill_review', {}), task_id=task['task_id'],
                            plan_version=task['plan_version'], role_id=role['role_id'])
        if skill_record.get('valid_until') and timestamp(skill_record['valid_until']) < timestamp(task['time_window']['end']):
            skill_record['status'] = 'EXPIRED_BEFORE_SERVICE_END'
        for requirement in role.get('capabilities', []):
            if task.get('skill_matching'):
                value = profile_skill_value(profile, requirement)
                evidence_for_skill = record if requirement == ORDINARY_WALK else skill_record
                if value is False and record:
                    capabilities[requirement] = dict(evidence_for_skill, value=False)
                elif value is True and record:
                    capabilities.setdefault(requirement, dict(evidence_for_skill, value=True))
            else:
                capabilities.setdefault(requirement, dict(record, value=requirement in profile.get('skills', [])))
        language=worker.get('language_evidence',{})
        if language.get('worker_id')==worker['worker_id'] and isinstance(language.get('values'),list):
            language_record=dict(language,task_id=task['task_id'],plan_version=task['plan_version'],role_id=role['role_id'])
            if language_record.get('valid_until') and timestamp(language_record['valid_until'])<timestamp(task['time_window']['end']):
                language_record['status']='EXPIRED_BEFORE_SERVICE_END'
            available=normalize_languages(language['values'])
            for requirement in role.get('language_requirements',[]):
                if normalize_language(requirement) in available:
                    facts.setdefault('language',{}).setdefault(requirement,dict(language_record,value=True))
    return facts, automatic


# 逐项判断护工能否承担角色并返回原因与依据。供 evaluate、required_pairs 调用。
def admission(worker, task, role, as_of):
    blocked, pending, refs = [], [], []
    if task.get('required_worker_id') and task['required_worker_id'] != worker['worker_id']:
        blocked.append('REQUIRED_WORKER_MISMATCH')
    rid = role["role_id"]
    facts, automatic = admission_facts(worker, task, role)
    for name in ("willingness", "protection", "elder_acceptance"):
        # Specific consent is collected against the resulting proposal. Explicit
        # refusals/restrictions still take precedence over automatic eligibility.
        if automatic and name not in facts:
            continue
        record = facts.get(name, {})
        if not valid(record, as_of) or not scoped(record, task, role):
            pending.append(f"{name.upper()}_UNVERIFIED")
            continue
        refs.append(record["evidence_ref"])
        value = record.get("value")
        if value is False and name != "protection" or value is True and name == "protection":
            blocked.append(f"{name.upper()}_BLOCKED")
        elif type(value) is not bool:
            pending.append(f"{name.upper()}_UNKNOWN")
    for category, requirements in (("capabilities", role.get("capabilities", [])), ("professional", role.get("professional_requirements", [])), ("language",role.get("language_requirements",[]))):
        for requirement in requirements:
            rec = facts.get(category, {}).get(requirement, {})
            if not valid(rec, as_of) or not scoped(rec, task, role):
                pending.append(f"{category.upper()}:{requirement}:UNVERIFIED")
            else:
                refs.append(rec["evidence_ref"])
                if rec.get("value") is False:
                    blocked.append(f"{category.upper()}:{requirement}:NOT_MET")
                elif rec.get("value") is not True:
                    pending.append(f"{category.upper()}:{requirement}:UNKNOWN")
    auth = facts.get("authorization", {})
    mode = None
    if not valid(auth, as_of) or not scoped(auth, task, role):
        pending.append("AUTHORIZATION_UNVERIFIED")
    else:
        refs.append(auth["evidence_ref"])
        mode = auth.get("value")
        if mode == "DENIED" or mode == "SUPERVISED" and not role.get("allow_supervised"):
            blocked.append("AUTHORIZATION_NOT_PERMITTED")
        elif mode not in ("INDEPENDENT", "SUPERVISED"):
            pending.append("AUTHORIZATION_UNKNOWN")
    for condition in role.get("hard_preferences", []):
        if (not valid(condition, as_of) or not scoped(condition, task, role)
                or not preference_source_confirmed(task, condition, as_of)
                or condition.get("dimension_id") not in DIMENSIONS
                or condition.get("operator") not in ("ANY", "ALL") or not condition.get("targets")):
            pending.append("HARD_PREFERENCE_UNCONFIRMED")
            continue
        state, _ = compare(condition, worker, as_of)
        refs.append(condition["evidence_ref"])
        if _: refs.append(_)
        if state == "MISMATCH":
            blocked.append(f"HARD_PREFERENCE:{condition['dimension_id']}:NOT_MET")
        elif state == "UNKNOWN":
            pending.append(f"HARD_PREFERENCE:{condition['dimension_id']}:UNKNOWN")
    state = "BLOCKED" if blocked else "PENDING" if pending else mode
    return state, sorted(blocked + pending), refs, deepcopy(role.get("supervision", {})) if state == "SUPERVISED" else {}


# 计算护工承担指定角色的资质分和证据。供 evaluate 调用。
def qualification(worker, role, as_of):
    values, refs, warnings = [], [], []
    for cert in worker.get("certificates", []):
        if not valid(cert, as_of) or role["role_id"] not in cert.get("roles", []):
            warnings.append("UNVERIFIED")
            continue
        profession, level = cert.get("occupation"), cert.get("level")
        if profession not in ("养老护理员", "长期照护师"):
            continue
        if type(level) is not int or level not in (1, 2, 3, 4, 5) or profession == "长期照护师" and level in (1, 2):
            warnings.append("UNMAPPED")
            continue
        values.append({1: 1., 2: .9, 3: .8, 4: .65, 5: .5}[level])
        refs.append(cert["evidence_ref"])
    if values:
        return max(values), "VERIFIED", refs, warnings
    none = worker.get("no_care_certificate", {})
    state = "CONFIRMED_NONE" if valid(none, as_of) and none.get("value") is True else "UNKNOWN"
    if state == "CONFIRMED_NONE":
        refs.append(none["evidence_ref"])
    return .2, ("UNMAPPED" if "UNMAPPED" in warnings else "UNVERIFIED" if warnings else state), refs, warnings


# 判断偏好是否有当前有效的确认来源。供 admission、preference_set 调用。
def preference_source_confirmed(task, pref, as_of):
    if task.get('review_mode') == 'DECISION_ONLY' and pref.get('source') == 'REVIEWED_REQUEST':
        review = task.get('request_review', {})
        return valid(review, as_of) and review.get('value') is True and review.get('evidence_ref') == pref.get('evidence_ref')
    mode = feedback_mode(task, as_of)
    return mode in ('SELF', 'PROXY') and pref.get('source') == mode


# 整理可用于比较的偏好维度及其依据。供 evaluate 调用。
def preference_set(task, role, as_of):
    dimensions, unmapped, issues, refs = {}, [], [], []
    for pref in role.get("preferences", []):
        if pref.get("kind") == "EXECUTION_RULE":
            continue
        if pref.get("kind") != "SOFT":
            issues.append("PREFERENCE_KIND_REQUIRES_CONFIRMATION")
            continue
        if not valid(pref, as_of) or not scoped(pref, task, role):
            continue
        source = pref.get("source")
        mode = feedback_mode(task, as_of)
        if not preference_source_confirmed(task, pref, as_of):
            continue
        refs.append(pref["evidence_ref"])
        dim = pref.get("dimension_id")
        if dim not in DIMENSIONS or pref.get("operator") not in ("ANY", "ALL") or not pref.get("targets"):
            unmapped.append(pref["evidence_ref"])
            continue
        prior = dimensions.get(dim)
        if prior and (set(prior["targets"]) != set(pref["targets"]) or prior["operator"] != pref["operator"]):
            issues.append(f"CONFLICTING_PREFERENCE:{dim}")
        dimensions[dim] = pref
    return dimensions, unmapped, issues, refs


# 比较偏好目标和护工特征。供 admission、preference_score 调用。
def compare(pref, worker, as_of):
    rec = worker.get("traits", {}).get(pref["dimension_id"], {})
    if not valid(rec, as_of) or not isinstance(rec.get("values"), list):
        return "UNKNOWN", rec.get("evidence_ref")
    if any(not isinstance(v, str) for v in rec["values"]) or not isinstance(rec.get("adaptable_values", []), list):
        return "UNKNOWN", rec.get("evidence_ref")
    values = set(rec["values"]) | set(rec.get("adaptable_values", []))
    targets = set(pref["targets"])
    matches = targets <= values if pref.get("operator") == "ALL" else bool(targets & values)
    if matches:
        return "MATCH", rec["evidence_ref"]
    return ("MISMATCH" if rec.get("complete") is True else "UNKNOWN"), rec["evidence_ref"]


# 汇总各偏好维度的匹配程度。供 evaluate 调用。
def preference_score(worker, role, dimensions, unmapped, as_of):
    details = []
    for dim, pref in sorted(dimensions.items()):
        state, ref = compare(pref, worker, as_of)
        details.append({"dimension_id": dim, "state": state, "score": {"MATCH": 1., "MISMATCH": 0., "UNKNOWN": .5}[state], "evidence_ref": ref})
    m = len(details)
    matched = sum(d["state"] == "MATCH" for d in details)
    unknown = sum(d["state"] == "UNKNOWN" for d in details)
    state = ("UNKNOWN" if unknown == m else "PARTIAL" if unknown else "COMPLETE") if m else ("UNMAPPED_ONLY" if unmapped else "NO_PREFERENCE" if role.get("preference_collection_status") == "NO_PREFERENCE" else "NOT_COLLECTED")
    return ((matched + .5 * unknown) / m if m else .5), state, {
        "dimensions": sorted(dimensions), "m": m, "matched": matched, "mismatched": m - matched - unknown, "unknown": unknown,
        "coverage": (m - unknown) / m if m else None, "lower": matched / m if m else None,
        "upper": (matched + unknown) / m if m else None, "unmapped_count": len(unmapped), "details": details}


# 判定应采用本人还是代理的反馈身份。供 preference_source_confirmed、preference_set 调用。
def feedback_mode(task, as_of):
    rec = task.get("expression", {})
    if valid(rec, as_of):
        if rec.get("value") == "CAN_EXPRESS":
            return "SELF"
        proxy = task.get("proxy", {})
        if rec.get("value") == "CANNOT_EXPRESS" and valid(proxy, as_of) and proxy.get("value") is True and proxy.get("identity") and proxy.get("basis"):
            return "PROXY"
    return "UNKNOWN"


# 整理可用于匹配的历史服务证据。供 historical_scores、_effective_evidence 调用。
def history(records, task, worker, as_of, kind):
    """Select latest known correction first, then validate; invalid correction cannot revive old data."""
    latest = {}
    for rec in records:
        if not rec.get("recorded_at") or timestamp(rec["recorded_at"]) > as_of:
            continue
        if not rec.get("service_id") or type(rec.get("version")) is not int:
            continue
        # 06 assigns a stable sequence per actual participant in a multi-person service.
        # Legacy imports retain the original globally unique service-id contract.
        sequence = rec.get("sequence_id", rec["service_id"])
        key = (sequence, rec.get("source"), rec.get("question_id")) if kind == "feedback" else (sequence,)
        old = latest.get(key)
        if old is None or (rec["version"], timestamp(rec["recorded_at"])) > (old["version"], timestamp(old["recorded_at"])):
            latest[key] = rec
        elif (rec["version"], timestamp(rec["recorded_at"])) == (old["version"], timestamp(old["recorded_at"])) and rec != old:
            raise InputError("Conflicting history revision")
    result = []
    for rec in latest.values():
        if rec.get("worker_id") != worker["worker_id"] or rec.get("service_type") != task["service_type"]:
            continue
        if kind == "feedback" and rec.get("elder_id") != task["elder_id"]:
            continue
        if not valid(rec, as_of) or not as_of - timedelta(days=90) <= timestamp(rec["occurred_at"]) <= as_of:
            continue
        if kind == "feedback":
            if rec.get("completed") is not True or rec.get("question_id") != "CONTINUE_SERVICE" or rec.get("question_version") != "1" or rec.get("answer") not in ("YES", "NO"):
                continue
            if rec.get("source") == "PROXY" and not (rec.get("proxy_eligible") is True and rec.get("proxy_identity") and rec.get("proxy_basis")):
                continue
        elif rec.get("outcome") not in ("SUCCESS", "ATTRIBUTABLE_FAILURE") or rec.get("settled") is not True:
            continue
        result.append(rec)
    return result


# 计算历史服务记录对应的匹配分数。供 evaluate 调用。
def historical_scores(payload, worker, as_of):
    task = payload["task"]
    mode = feedback_mode(task, as_of)
    feedback = history(payload.get("feedback", []), task, worker, as_of, "feedback")
    sequences = {s: [r for r in feedback if r.get("source") == s] for s in ("SELF", "PROXY", "WORKER")}
    selected = sequences.get(mode, [])
    worker_seq = sequences["WORKER"]
    # 供 historical_scores 对肯定答复比例做平滑估计。
    q = lambda seq: (sum(r["answer"] == "YES" for r in seq) + 1) / (len(seq) + 2)
    fulfill = history(payload.get("fulfillment", []), task, worker, as_of, "fulfillment")
    l = (sum(r["outcome"] == "SUCCESS" for r in fulfill) + 1) / (len(fulfill) + 2)
    refs = [r["evidence_ref"] for r in selected + worker_seq + fulfill]
    counts = {"elder": len(selected), "worker_pair": len(worker_seq), "L": len(fulfill), "self": len(sequences["SELF"]), "proxy": len(sequences["PROXY"])}
    return min(q(selected), q(worker_seq)), l, mode, counts, refs, {"elder": q(selected), "worker": q(worker_seq)}


# 校验任务并对各角色的候选护工执行准入判断和匹配评分。供 RunStore.save、replay 调用。
def evaluate(payload):
    check_shape(payload)
    payload = deepcopy(payload)
    as_of, task = timestamp(payload["as_of"]), payload["task"]
    digest = sha256(canonical(payload).encode()).hexdigest()
    result = {"run_id": "fit-" + digest[:24], "input_hash": digest, "request_id": payload["request_id"],
              "snapshot_id": payload["snapshot_id"], "as_of": payload["as_of"], "rule_version": LANGUAGE_RULE_VERSION if any(role.get('language_requirements') for role in (task.get('roles') or [])) else RULE_VERSION,
              "score_version": SCORE_VERSION, "prototype_parameters": True,
              "task": {k: deepcopy(task[k]) for k in ("task_id", "plan_version", "elder_id", "service_type", "items", "time_window", "duration_minutes", "location") if k in task},
              "status": "EVALUATED", "issues": [], "roles": [], "dispatch_feasibility": "NOT_CHECKED"}
    issues = task_issues(task)
    if task.get("confirmed_at") and timestamp(task["confirmed_at"]) > as_of:
        issues.append("PLAN_CONFIRMATION_AFTER_SNAPSHOT")
    if issues:
        result.update(status="NEEDS_CONFIRMATION", issues=issues)
        return result
    for role in task["roles"]:
        dims, unmapped, pref_issues, pref_refs = preference_set(task, role, as_of)
        group = {"role_id": role["role_id"], "count": role["count"],
                 "requirements": {k: deepcopy(role[k]) for k in ("capabilities", "professional_requirements", "language_requirements", "allow_supervised", "supervision") if k in role},
                 "independent": [], "supervised": [], "pending": [], "blocked": [], "issues": pref_issues}
        # 为 sorted 提供护工编号，使候选人遍历顺序稳定。
        for worker in sorted(payload["workers"], key=lambda w: w["worker_id"]):
            state, reasons, refs, conditions = admission(worker, task, role, as_of)
            if pref_issues:
                reasons += pref_issues
                if state != "BLOCKED":
                    state = "PENDING"
            candidate = {"task_id": task["task_id"], "plan_version": task["plan_version"], "role_id": role["role_id"],
                         "worker_id": worker["worker_id"], "admission": state, "reason_codes": reasons, "conditions": conditions,
                         "total": None, "scores": None, "dispatch_feasibility": "NOT_CHECKED", "evidence_refs": refs,
                         "worker_version": worker.get("version"), "warnings": []}
            facts, automatic = admission_facts(worker, task, role)
            versions = {}
            for key, rec in facts.items():
                entries = rec.items() if key in ("capabilities", "professional", "language") else [(key, rec)]
                for name, record in entries:
                    if isinstance(record, dict):
                        versions[f"{key}:{name}" if key in ("capabilities", "professional", "language") else key] = {
                            "evidence_ref": record.get("evidence_ref"), "version": record.get("version"),
                            "valid_until": record.get("valid_until")}
            candidate["admission_evidence_versions"] = versions
            candidate['confirmation_required'] = automatic
            if state in ("INDEPENDENT", "SUPERVISED"):
                a, ast, ar, aw = qualification(worker, role, as_of)
                p, pst, pe = preference_score(worker, role, dims, unmapped, as_of)
                r, l, mode, counts, hr, qs = historical_scores(payload, worker, as_of)
                scores = dict(A=a, P=p, R=r, L=l)
                total = 100 * sum(WEIGHTS[k] * v for k, v in scores.items())
                warnings = aw + (["HAS_UNMAPPED"] if unmapped else [])
                if pst != "COMPLETE": warnings.append("P_" + pst)
                if not counts["elder"] or not counts["worker_pair"]: warnings.append("RELATIONSHIP_FEEDBACK_MISSING")
                if not counts["L"]: warnings.append("FULFILLMENT_EVIDENCE_MISSING")
                if mode == "UNKNOWN": warnings.append("FEEDBACK_SOURCE_UNCONFIRMED")
                candidate.update(scores=scores, total=total, total_display=f"{total:.2f}",
                                 evidence_status={"A": ast, "P": pst, "R": "PRIOR_ONLY" if not counts["elder"] and not counts["worker_pair"] else "PARTIAL" if not counts["elder"] or not counts["worker_pair"] else "OBSERVED", "L": "OBSERVED" if counts["L"] else "PRIOR_ONLY"},
                                 preference_evidence=pe, preference_version=role.get("preference_version"),
                                 elder_feedback_mode=mode, relationship_q=qs, sample_counts=counts, warnings=sorted(set(warnings)),
                                 evidence_refs=sorted(set(refs + ar + hr + pref_refs + [d["evidence_ref"] for d in pe["details"] if d["evidence_ref"]])))
                candidate["explanation"] = (f"护工{worker['worker_id']}在当前快照下"
                    + ("满足独立承担条件" if state == "INDEPENDENT" else "仅满足带教条件")
                    + f"，适配证据分{total:.2f}；偏好证据状态{pst}，关系有效样本{counts['elder']}/{counts['worker_pair']}，履约样本{counts['L']}。时间与资源可派性尚未核验。")
                if automatic:
                    candidate['explanation'] += '已复用审核资料判断候选资格；具体人员与时间须在安排确认中由双方接受后才能锁定。'
                    if role.get('language_requirements'):candidate['explanation'] += '沟通语言（'+'、'.join(role['language_requirements'])+'）已依据有效审核记录匹配。'
            else:
                candidate["explanation"] = "本次不可推荐，未计算分数；原因：" + "；".join(reasons)
            group[{"INDEPENDENT": "independent", "SUPERVISED": "supervised", "PENDING": "pending", "BLOCKED": "blocked"}[state]].append(candidate)
        for key in ("independent", "supervised"):
            # 供 sort 按总分降序排列候选人，同分时按护工编号排序。
            group[key].sort(key=lambda c: (-c["total"], c["worker_id"]))
        group["empty_reason"] = None if group["independent"] or group["supervised"] else "NO_WORKERS" if not payload["workers"] else "EXPLICIT_BLOCKS_PRESENT" if group["blocked"] else "ALL_PENDING"
        result["roles"].append(group)
    return result
