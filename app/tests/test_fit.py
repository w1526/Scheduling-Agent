from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import pytest
from examples.build_example import example, evidence, scoped
from fit_model.engine import evaluate, InputError
from fit_model.storage import RunStore
from fit_model.server import handler
from fit_model.questions import select_questions, record_answer


@pytest.fixture
def p(): return example()


def group(p): return evaluate(p)["roles"][0]


def candidate(p, wid="LI"):
    return next(c for values in group(p).values() if isinstance(values, list) for c in values if isinstance(c, dict) and c.get("worker_id") == wid)


def test_document_t1(p):
    candidates = group(p)["independent"]
    assert [c["worker_id"] for c in candidates] == ["LI", "ZHAO", "WU"]
    assert [c["total"] for c in candidates] == pytest.approx([80.5, 54.5, 51])
    assert candidates[2]["preference_evidence"]["coverage"] == .5
    assert (candidates[2]["preference_evidence"]["lower"], candidates[2]["preference_evidence"]["upper"]) == (.5, 1)
    assert candidates[2]["scores"]["A"] == .2
    assert "assignments" not in json.dumps(evaluate(p))


@pytest.mark.parametrize("change,issue", [("draft", "PLAN_NOT_CONFIRMED"), ("version", "STALE_PLAN_VERSION"), ("role", "care:MISSING_CAPABILITIES"), ("duration", "INVALID_DURATION_OR_WINDOW"), ("future", "PLAN_CONFIRMATION_AFTER_SNAPSHOT")])
def test_task_gate(p, change, issue):
    if change == "draft": p["task"]["status"] = "DRAFT"
    if change == "version": p["task"]["current_plan_version"] = 4
    if change == "role": del p["task"]["roles"][0]["capabilities"]
    if change == "duration": p["task"]["duration_minutes"] = -1
    if change == "future": p["task"]["confirmed_at"] = "2026-10-25T00:00:00+08:00"
    r = evaluate(p)
    assert r["status"] == "NEEDS_CONFIRMATION" and issue in r["issues"] and not r["roles"]


@pytest.mark.parametrize("name,value,state", [("authorization", "SUPERVISED", "SUPERVISED"), ("authorization", "DENIED", "BLOCKED"), ("willingness", False, "BLOCKED"), ("elder_acceptance", False, "BLOCKED"), ("protection", True, "BLOCKED"), ("willingness", None, "PENDING")])
def test_admission(p, name, value, state):
    p["workers"][0]["admission"]["care"][name]["value"] = value
    c = candidate(p)
    assert c["admission"] == state
    if state in ("BLOCKED", "PENDING"): assert c["total"] is None
    else: assert c["conditions"] and len(group(p)["independent"]) == 2


def test_block_and_missing_both_visible(p):
    facts = p["workers"][0]["admission"]["care"]
    facts["willingness"]["value"] = False
    del facts["capabilities"]
    c = candidate(p)
    assert c["admission"] == "BLOCKED" and len(c["reason_codes"]) == 2


@pytest.mark.parametrize("field,value", [("valid_until", "2026-10-23T10:00:00+08:00"), ("recorded_at", "2026-10-24T00:00:00+08:00"), ("occurred_at", "2026-10-24T00:00:00+08:00"), ("status", "CONFLICT"), ("evidence_ref", ""), ("plan_version", 2)])
def test_invalid_authorization(p, field, value):
    p["workers"][0]["admission"]["care"]["authorization"][field] = value
    assert candidate(p)["admission"] == "PENDING"


def test_professional_gate(p):
    p["task"]["roles"][0]["professional_requirements"] = ["NURSE"]
    assert candidate(p)["admission"] == "PENDING"
    p["workers"][0]["admission"]["care"]["professional"] = {"NURSE": scoped("N", value=False)}
    assert candidate(p)["admission"] == "BLOCKED"


@pytest.mark.parametrize("occupation,level,score,state", [("养老护理员",1,1,"VERIFIED"),("养老护理员",5,.5,"VERIFIED"),("长期照护师",1,.2,"UNMAPPED"),("长期照护师",2,.2,"UNMAPPED"),("长期照护师",3,.8,"VERIFIED")])
def test_a_mapping(p, occupation, level, score, state):
    p["workers"][0]["certificates"][0].update(occupation=occupation, level=level)
    c = candidate(p)
    assert c["scores"]["A"] == score and c["evidence_status"]["A"] == state


def test_multiple_certificates_max(p):
    p["workers"][0]["certificates"].append(evidence("SECOND", occupation="养老护理员", level=1, roles=["care"]))
    assert candidate(p)["scores"]["A"] == 1


def test_a_unknown(p):
    del p["workers"][2]["no_care_certificate"]
    c = candidate(p, "WU")
    assert c["scores"]["A"] == .2 and c["evidence_status"]["A"] == "UNKNOWN"


def test_p_all_unknown_and_no_dimension_deletion(p):
    for w in p["workers"]: w["traits"] = {}
    for c in group(p)["independent"]:
        assert c["scores"]["P"] == .5 and c["preference_evidence"]["m"] == 2
        assert c["evidence_status"]["P"] == "UNKNOWN"
        assert (c["preference_evidence"]["lower"], c["preference_evidence"]["upper"]) == (0, 1)


@pytest.mark.parametrize("status", ["NO_PREFERENCE", "NOT_COLLECTED", "UNMAPPED_ONLY"])
def test_p_no_dimensions(p, status):
    role = p["task"]["roles"][0]
    if status == "UNMAPPED_ONLY":
        role["preferences"] = [scoped("X", kind="SOFT", source="SELF", dimension_id="OTHER", targets=["X"], operator="ANY")]
    else:
        role["preferences"] = []
        role["preference_collection_status"] = status
    c = candidate(p)
    assert c["scores"]["P"] == .5 and c["evidence_status"]["P"] == status
    assert c["preference_evidence"]["coverage"] is None


def test_duplicate_preference_and_execution_rule(p):
    prefs = p["task"]["roles"][0]["preferences"]
    prefs.append(deepcopy(prefs[0]))
    prefs.append(scoped("EXEC", kind="EXECUTION_RULE", text="操作前告知"))
    assert candidate(p)["preference_evidence"]["m"] == 2


def test_conflicting_preferences(p):
    prefs = p["task"]["roles"][0]["preferences"]
    extra = deepcopy(prefs[0]); extra["targets"] = ["OTHER"]; prefs.append(extra)
    assert candidate(p)["admission"] == "PENDING"


def test_adaptable_style(p):
    rec = p["workers"][0]["traits"]["INTERACTION_STYLE"]
    rec.update(values=["TALKATIVE"], adaptable_values=["QUIET"])
    assert candidate(p)["scores"]["P"] == 1


def test_hard_preference(p):
    p["task"]["roles"][0]["hard_preferences"] = [scoped("HARD", source="SELF", dimension_id="LANGUAGE", targets=["SHANGHAINESE"], operator="ANY")]
    assert candidate(p, "ZHAO")["admission"] == "BLOCKED"


def test_source_separation(p):
    for r in p["feedback"]:
        if r["source"] == "SELF": r.update(source="PROXY", proxy_eligible=True, proxy_identity="FAMILY", proxy_basis="CONFIRMED")
    c = candidate(p)
    assert c["scores"]["R"] == .5 and c["sample_counts"]["elder"] == 0
    p["task"]["expression"]["value"] = "CANNOT_EXPRESS"
    p["task"]["proxy"] = evidence("PROXY", value=True, identity="FAMILY", basis="CONFIRMED")
    c = candidate(p)
    assert c["scores"]["R"] == .8 and c["elder_feedback_mode"] == "PROXY"


def test_one_side_missing(p):
    p["feedback"] = [r for r in p["feedback"] if r["source"] == "SELF"]
    c = candidate(p)
    assert c["scores"]["R"] == .5 and c["relationship_q"]["elder"] == .8


def test_no_history(p):
    p["feedback"] = []; p["fulfillment"] = []
    c = candidate(p)
    assert c["scores"]["R"] == c["scores"]["L"] == .5
    assert c["sample_counts"]["L"] == 0


def test_corrections_and_late_record(p):
    correction = deepcopy(p["feedback"][0]); correction.update(version=2, answer="NO", evidence_ref="CORRECTED")
    p["feedback"].append(correction)
    assert candidate(p)["relationship_q"]["elder"] == .7
    correction["recorded_at"] = "2026-10-24T00:00:00+08:00"
    assert candidate(p)["relationship_q"]["elder"] == .8


@pytest.mark.parametrize("change", ["external", "pending", "future", "old", "different_type"])
def test_fulfillment_exclusions(p, change):
    rec = p["fulfillment"][0]
    if change == "external": rec["outcome"] = "EXTERNAL_CANCELLATION"
    if change == "pending": rec["settled"] = False
    if change == "future": rec["occurred_at"] = "2026-10-24T00:00:00+08:00"
    if change == "old": rec["occurred_at"] = "2026-06-01T00:00:00+08:00"
    if change == "different_type": rec["service_type"] = "OTHER"
    assert candidate(p)["sample_counts"]["L"] == 7


def test_multiple_roles(p):
    role = deepcopy(p["task"]["roles"][0]); role["role_id"] = "second"
    p["task"]["roles"].append(role)
    result = evaluate(p)
    assert len(result["roles"]) == 2 and len(result["roles"][1]["pending"]) == 3


def test_ties(p):
    for w in p["workers"]:
        w["certificates"] = []; w["traits"] = {}
    p["feedback"] = []; p["fulfillment"] = []
    p["workers"].reverse()
    assert [c["worker_id"] for c in group(p)["independent"]] == ["LI", "WU", "ZHAO"]


def test_empty_reasons(p):
    p["workers"] = []
    assert group(p)["empty_reason"] == "NO_WORKERS"


def test_replay_immutable_and_concurrent(p, tmp_path):
    store = RunStore(tmp_path / "runs.db")
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs = list(pool.map(lambda _: store.save(p), range(4)))
    assert all(r == runs[0] for r in runs)
    assert store.replay(runs[0]["run_id"])["identical"]
    p["workers"][0]["version"] = 2
    with pytest.raises(InputError): store.save(p)
    p["request_id"] = "new"
    with pytest.raises(InputError): store.save(p)
    p["snapshot_id"] = "new"
    assert store.save(p)["run_id"] != runs[0]["run_id"]


def test_question_budget():
    c = dict(necessary_conditions_confirmed=True, companionship=True, session_id="s")
    assert [q["question_id"] for q in select_questions(c)] == ["LANGUAGE", "INTERACTION_STYLE"]
    c["history"] = [dict(session_id="s", dimension_id="LANGUAGE", status="ANSWERED")]
    assert len(select_questions(c)) == 1
    c["history"].append(dict(session_id="s", dimension_id="INTERACTION_STYLE", status="UNCLEAR"))
    assert not select_questions(c)


def test_recompute(p, tmp_path):
    store = RunStore(tmp_path / "recompute.db")
    old = store.save(p)
    updated = deepcopy(p)
    updated.update(request_id="changed", snapshot_id="changed")
    updated["workers"][0]["admission"]["care"]["willingness"]["value"] = False
    new = store.recompute(old["run_id"], updated)
    assert new["result"]["roles"][0]["blocked"][0]["worker_id"] == "LI"
    assert store.replay(old["run_id"])["identical"]
    assert store.replay(old["run_id"])["result"]["roles"][0]["independent"][0]["worker_id"] == "LI"
    with pytest.raises(InputError): store.recompute(old["run_id"], p)


def test_preference_raw_text_not_returned(p):
    p["task"]["roles"][0]["preferences"][0]["raw_answer"] = "敏感原话不可回传"
    assert "敏感原话不可回传" not in json.dumps(evaluate(p), ensure_ascii=False)


def test_unconfirmed_hard_preference(p):
    p["task"]["roles"][0]["hard_preferences"] = [dict(dimension_id="LANGUAGE", targets=["SHANGHAINESE"], operator="ANY")]
    assert candidate(p)["admission"] == "PENDING"


def test_invalid_revision_does_not_restore_old_evidence(p):
    correction = deepcopy(p["feedback"][0])
    correction.update(version=2, status="REVOKED")
    p["feedback"].append(correction)
    assert candidate(p)["sample_counts"]["elder"] == 7


@pytest.mark.parametrize("text,reliable,status", [("安静一点的",True,"ANSWERED"),("都可以",True,"NO_PREFERENCE"),("没有特别要求",True,"NO_SPECIAL_REQUIREMENTS"),("",True,"NOT_ANSWERED"),("不要安静的",True,"UNCLEAR"),("安静一点的",False,"RECOGNITION_FAILED")])
def test_answer(text, reliable, status):
    assert record_answer("INTERACTION_STYLE", text, reliable=reliable)["status"] == status


def test_http(p, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(RunStore(tmp_path / "api.db")))
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        assert json.load(urlopen(base + "/health"))["scope"] == "01-03"
        assert "任务适配证据" in urlopen(base).read().decode()
        req = Request(base + "/fit/evaluate", data=json.dumps(p).encode(), headers={"Content-Type":"application/json"})
        result = json.load(urlopen(req))
        assert result["roles"][0]["independent"][0]["total"] == pytest.approx(80.5)
        with pytest.raises(HTTPError) as err: urlopen(Request(base + "/fit/evaluate", data=b"{}"))
        assert err.value.code == 422
    finally:
        server.shutdown(); server.server_close(); thread.join()
