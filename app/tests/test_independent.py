"""Independent acceptance and edge-case checks against the design document."""
from copy import deepcopy
from datetime import timedelta
from http.server import ThreadingHTTPServer
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from examples.build_example import example, scoped
from fit_model.engine import evaluate, timestamp
from fit_model.questions import select_questions
from fit_model.server import handler
from fit_model.storage import RunStore


def candidate(payload):
    groups = evaluate(payload)["roles"][0]
    return next(c for key in ("independent", "supervised", "pending", "blocked")
                for c in groups[key] if c["worker_id"] == "LI")


@pytest.mark.parametrize("count", [None, 0, -1, True, 1.5, "1"])
def test_role_count_must_be_explicit_positive_integer(count):
    payload = example()
    role = payload["task"]["roles"][0]
    if count is None:
        role.pop("count", None)
    else:
        role["count"] = count
    result = evaluate(payload)
    assert result["status"] == "NEEDS_CONFIRMATION"
    assert not result["roles"]


@pytest.mark.parametrize("key,value", [("scope", ""), ("mode", ""), ("scope", None), ("role_exclusivity", None)])
def test_supervision_values_need_confirmation(key, value):
    payload = example()
    payload["task"]["roles"][0]["supervision"][key] = value
    payload["workers"][0]["admission"]["care"]["authorization"]["value"] = "SUPERVISED"
    assert evaluate(payload)["status"] == "NEEDS_CONFIRMATION"


def test_history_revision_order_uses_instants_across_timezones():
    payload = example()
    first = payload["feedback"][0]
    first["recorded_at"] = "2026-10-02T10:00:00+08:00"
    newer = deepcopy(first)
    newer.update(recorded_at="2026-10-02T03:00:00+00:00", answer="NO", evidence_ref="LATER_UTC")
    payload["feedback"].append(newer)
    assert candidate(payload)["relationship_q"]["elder"] == pytest.approx(.7)
    payload["feedback"].reverse()
    assert candidate(payload)["relationship_q"]["elder"] == pytest.approx(.7)


@pytest.mark.parametrize("kind,key", [("feedback", "service_type"), ("feedback", "worker_id"),
    ("feedback", "elder_id"), ("fulfillment", "service_type"), ("fulfillment", "worker_id")])
def test_history_scope_correction_retracts_previous_record(kind, key):
    payload = example()
    correction = deepcopy(payload[kind][0])
    correction.update(version=2, evidence_ref="CORRECTED_SCOPE")
    correction[key] = "OTHER"
    payload[kind].append(correction)
    counts = candidate(payload)["sample_counts"]
    assert counts["elder" if kind == "feedback" else "L"] == 7


@pytest.mark.parametrize("offset,count", [(0, 1), (-1, 0)])
def test_ninety_day_window_boundary(offset, count):
    payload = example()
    rec = payload["fulfillment"][0]
    rec["occurred_at"] = (timestamp(payload["as_of"]) - timedelta(days=90) + timedelta(seconds=offset)).isoformat()
    payload["fulfillment"] = [rec]
    assert candidate(payload)["sample_counts"]["L"] == count


def test_duplicate_service_not_counted_twice():
    payload = example()
    payload["feedback"] += deepcopy(payload["feedback"])
    payload["fulfillment"] += deepcopy(payload["fulfillment"])
    result = candidate(payload)
    assert result["sample_counts"]["elder"] == 8
    assert result["sample_counts"]["L"] == 8
    assert result["total"] == pytest.approx(80.5)


def test_all_target_preference_keeps_missing_target_unknown():
    payload = example()
    pref = payload["task"]["roles"][0]["preferences"][0]
    pref.update(operator="ALL", targets=["SHANGHAINESE", "MANDARIN"])
    trait = payload["workers"][0]["traits"]["LANGUAGE"]
    trait["complete"] = False
    assert candidate(payload)["scores"]["P"] == .75
    trait["complete"] = True
    assert candidate(payload)["scores"]["P"] == .5


def test_unknown_expression_never_uses_proxy_history():
    payload = example()
    payload["task"]["expression"]["status"] = "UNVERIFIED"
    result = candidate(payload)
    assert result["elder_feedback_mode"] == "UNKNOWN"
    assert result["sample_counts"]["elder"] == 0
    assert result["scores"]["R"] == .5


def test_evaluation_preserves_caller_input():
    payload = example()
    before = deepcopy(payload)
    evaluate(payload)
    assert payload == before


def test_unknown_source_hard_condition_cannot_pass():
    payload = example()
    payload["task"]["expression"]["status"] = "UNVERIFIED"
    payload["task"]["roles"][0]["hard_preferences"] = [scoped(
        "HARD_UNKNOWN", source="UNKNOWN", dimension_id="LANGUAGE",
        targets=["SHANGHAINESE"], operator="ANY")]
    assert candidate(payload)["admission"] == "PENDING"
    assert candidate(payload)["total"] is None


def test_long_care_prioritizes_interaction_after_known_language():
    questions = select_questions(dict(necessary_conditions_confirmed=True,
        session_id="long", long_care=True, valid_dimensions=["LANGUAGE"]))
    assert questions[0]["question_id"] == "INTERACTION_STYLE"
    assert len(questions) <= 2


def test_http_audit_recompute_and_optional_questions(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler(RunStore(tmp_path / "audit.db")))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(path, body):
        request = Request(f"http://127.0.0.1:{server.server_port}{path}",
                          data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            assert response.status == 200
            return json.load(response)

    try:
        payload = example()
        initial = post("/fit/evaluate", payload)
        replay = post("/fit/replay", {"run_id": initial["run_id"]})
        assert replay["identical"] is True
        assert replay["result"] == initial
        updated = deepcopy(payload)
        updated.update(snapshot_id="http-updated", request_id="http-updated")
        updated["workers"][0]["admission"]["care"]["willingness"]["value"] = False
        recomputed = post("/fit/recompute", {"previous_run_id": initial["run_id"], "input": updated})
        assert recomputed["result"]["roles"][0]["blocked"][0]["worker_id"] == "LI"
        assert post("/fit/replay", {"run_id": initial["run_id"]})["result"] == initial
        with pytest.raises(HTTPError) as error:
            post("/fit/recompute", {"previous_run_id": initial["run_id"], "input": payload})
        assert error.value.code == 422
        questions = post("/fit/questions", dict(necessary_conditions_confirmed=True,
            session_id="http", companionship=True, valid_dimensions=["LANGUAGE"]))
        assert [q["question_id"] for q in questions] == ["INTERACTION_STYLE"]
        answer = post("/fit/answer", {"dimension": "INTERACTION_STYLE", "text": "安静一点的"})
        assert answer["status"] == "ANSWERED" and answer["target"] == "QUIET"
        ambiguous = post("/fit/answer", {"dimension": "INTERACTION_STYLE", "text": "不要安静的"})
        assert ambiguous["status"] == "UNCLEAR"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
