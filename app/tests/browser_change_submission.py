"""Run explicitly with pytest. Exercises the V01/V02 rows through two real browser sessions."""
import csv
import os
from pathlib import Path
import subprocess
from threading import Thread

import pytest

from examples.workflow_example import live_example
from fit_model.matching.engine import timestamp
from fit_model.matching.storage import RunStore
from fit_model.server import CareHTTPServer, handler
from fit_model.workflow import Workflow


APP = Path(__file__).resolve().parents[1]
SAMPLES = APP.parent / "文档/03_测试与验收报告/附件/冲突排班Agent流程样例_70组.csv"
NOW = "2026-12-03T08:00:00+08:00"
ADMIN = "local-admin"


def make_draft(workflow):
    family = workflow.create_account(dict(username="family-demo", password="browser-demo7"), "FAMILY")["id"]
    snapshot = live_example(NOW)
    snapshot["tasks"] = snapshot["tasks"][:1]
    task = snapshot["tasks"][0]["fit_input"]["task"]
    task.update(review_mode="DECISION_ONLY", expression={}, elder_name="网页样例老人", items=["生活照护"])
    for role in task["roles"]:
        role.update(preferences=[], hard_preferences=[])
    workflow.import_snapshot(dict(request_id="snapshot", snapshot=snapshot, expected_revision=0), ADMIN)
    submission = "intake-browser"
    with workflow.connect() as db:
        workflow._store_intake(db, dict(submission_id=submission, status="APPROVED", kind="TASK",
            entity_id=task["task_id"], elder_id=task["elder_id"], owner_account_id=family, version=3,
            reviews=[], submitted_at=NOW, updated_at=NOW, data=dict(submitted_by="SELF",
            contact_name="样例家属", elder_name=task["elder_name"], phone="13800138000",
            start=task["time_window"]["start"], end=task["time_window"]["end"],
            location=task["location"], duration_minutes=60, service_type="LIFE_CARE", items=task["items"])))
    patch = dict(start="2026-12-04T10:00:00+08:00", end="2026-12-04T11:00:00+08:00")
    trial = workflow.simulate_request(dict(operation_id="trial", submission_id=submission,
        expected_request_version=3, patch=patch), ADMIN)
    assert trial["assignments"], trial
    draft = workflow.save_request_change(dict(request_id="draft", submission_id=submission,
        expected_request_version=3, patch=patch, simulation_id=trial["id"], source_ref="家属愿意考虑延后"), family)
    return draft


@pytest.mark.parametrize("case_id,expected", [("V01", "SUBMITTED"), ("V02", "DRAFT")])
def test_change_submission(tmp_path, case_id, expected):
    with SAMPLES.open(encoding="utf-8-sig", newline="") as stream:
        sample, = [row for row in csv.DictReader(stream) if row["样例编号"] == case_id]
    assert sample["触发操作"] == "提交D"
    assert sample["预期结果"] == {"SUBMITTED": "进入待审", "DRAFT": "拦截提交"}[expected]
    database = tmp_path / "synthetic.sqlite3"
    workflow = Workflow(database, clock=lambda: timestamp(NOW), automatic_travel=False)
    draft = make_draft(workflow)
    params = [case_id, draft["submission_id"], draft["task_id"], draft["id"]]
    with CareHTTPServer(("127.0.0.1", 0), handler(RunStore(database), workflow)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run(["node", str(Path(__file__).with_suffix(".cjs")), str(server.server_port), *params],
                env=dict(os.environ, TEMP=str(tmp_path), TMP=str(tmp_path), TMPDIR=str(tmp_path)),
                check=True, timeout=90)
        finally:
            server.shutdown()
            thread.join()
    with workflow.connect() as db:
        status, = db.execute("SELECT status FROM request_changes WHERE id=?", (draft["id"],)).fetchone()
        assert status == expected
        _, site = workflow.state(db)
        entry, = site["tasks"]
        assert entry.get("pending_request_change") == (draft["id"] if expected == "SUBMITTED" else None)
        assert entry["fit_input"]["task"]["time_window"]["start"].startswith("2026-12-04T09:00")
        assert db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 0

