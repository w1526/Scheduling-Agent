"""Synthetic T1 data from the design document; no real personal information."""
import json
from pathlib import Path


# 构造带来源和有效期的示例证据。供 build_example.scoped、example 调用。
def evidence(ref, **extra):
    return dict(evidence_ref=ref, status="VERIFIED", version=1,
                occurred_at="2026-10-01T09:00:00+08:00", recorded_at="2026-10-01T10:00:00+08:00",
                valid_from="2026-10-01T00:00:00+08:00", valid_until="2027-01-01T00:00:00+08:00", **extra)


# 给示例证据绑定任务与角色。供 example 调用。
def scoped(ref, **extra):
    return evidence(ref, task_id="T1", plan_version=3, role_id="care", **extra)


# 构造匹配计算的样例输入。供 site_example 调用。
def example():
    role = dict(role_id="care", count=1, requirements_confirmed=True, capabilities=["LIFE_CARE"],
                professional_requirements=[], allow_supervised=True,
                supervision={"scope": "全程生活照护", "mode": "ON_SITE", "role_exclusivity": True},
                preference_version="P-questions-draft-20261021", preferences=[
                    scoped("PREF_LANG", kind="SOFT", source="SELF", dimension_id="LANGUAGE", targets=["SHANGHAINESE"], operator="ANY"),
                    scoped("PREF_STYLE", kind="SOFT", source="SELF", dimension_id="INTERACTION_STYLE", targets=["QUIET"], operator="ANY")])
    task = dict(task_id="T1", plan_version=3, current_plan_version=3, elder_id="E1", service_type="LIFE_CARE",
                items=["生活照护与陪伴"], time_window={"start": "2026-10-24T09:00:00+08:00", "end": "2026-10-24T12:00:00+08:00"},
                duration_minutes=60, location="演示地址", status="CONFIRMED", confirmed_by="DEMO_OPERATOR",
                confirmed_at="2026-10-20T09:00:00+08:00", expression=evidence("EXPRESSION", value="CAN_EXPRESS"), roles=[role])
    workers = []
    for wid, level, occupation in [("LI", 4, "养老护理员"), ("ZHAO", 5, "长期照护师"), ("WU", None, None)]:
        facts = {name: scoped(wid + name, value=value) for name, value in
                 [("willingness", True), ("protection", False), ("elder_acceptance", True), ("authorization", "INDEPENDENT")]}
        facts["capabilities"] = {"LIFE_CARE": scoped(wid + "CAP", value=True)}
        worker = dict(worker_id=wid, version=1, admission={"care": facts}, certificates=[], traits={
            "LANGUAGE": evidence(wid + "LANG", values=["MANDARIN"] if wid == "ZHAO" else ["SHANGHAINESE"], complete=True)})
        if wid != "WU": worker["traits"]["INTERACTION_STYLE"] = evidence(wid + "STYLE", values=["QUIET"], complete=True)
        if level: worker["certificates"] = [evidence(wid + "CERT", level=level, occupation=occupation, roles=["care"])]
        else: worker["no_care_certificate"] = evidence("WU_NONE", value=True)
        workers.append(worker)
    feedback, fulfillment = [], []
    for source in ("SELF", "WORKER"):
        for i in range(8):
            feedback.append(evidence(f"FB_{source}_{i}", service_id=f"LI_{i}", worker_id="LI", elder_id="E1", service_type="LIFE_CARE",
                                     source=source, question_id="CONTINUE_SERVICE", question_version="1", completed=True, answer="YES" if i < 7 else "NO"))
    for wid, n in [("LI", 8), ("ZHAO", 8), ("WU", 2)]:
        for i in range(n):
            fulfillment.append(evidence(f"FUL_{wid}_{i}", service_id=f"{wid}_{i}", worker_id=wid, service_type="LIFE_CARE", settled=True,
                                        outcome="ATTRIBUTABLE_FAILURE" if i == 7 else "SUCCESS"))
    return dict(request_id="demo-T1-1", snapshot_id="demo-snapshot-1", as_of="2026-10-23T10:00:00+08:00", task=task,
                workers=workers, feedback=feedback, fulfillment=fulfillment)


if __name__ == "__main__":
    Path(__file__).with_name("t1.json").write_text(json.dumps(example(), ensure_ascii=False, indent=2), encoding="utf-8")
