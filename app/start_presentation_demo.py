"""Run the presentation's conflict and rescheduling case on an isolated site."""
import argparse
from http.cookies import CookieError, SimpleCookie
import json
from pathlib import Path
from secrets import token_hex
from tempfile import mkdtemp
from threading import Event, Lock, Thread
from uuid import uuid4
import webbrowser

from fit_model.core.workflow_contracts import WorkflowError
from fit_model.matching.engine import InputError, timestamp
from fit_model.server import CareHTTPServer, handler, run_business_jobs
from fit_model.workflow import Workflow
from start_conflict_demo import prepare_demo


ADMIN = "local-admin"
APP = Path(__file__).resolve().parent
GUIDE = APP / "fit_model/frontend/coordination/presentation_demo.html"
DEMO_TIME = timestamp("2026-12-08T10:00:00+08:00")


class DemoConversation:
    """Use the currently offered slots to answer the two offline demo prompts."""

    def public_status(self):
        return {"configured": True}

    def reschedule_reply(self, context):
        message = context["messages"][-1]["text"]
        options = context["options"]
        previous = next((m["text"] for m in reversed(context["messages"][:-1])
                         if m["role"] == "assistant"), "")
        if "最早" in message or "保留原护工" in message:
            for option in options:
                if option["worker"] == "原护工":
                    start = timestamp(option["start"]).strftime("%H:%M")
                    return {"reply": f"方案{option['number']}可以保留原护工，最早 {start} 开始。", "option": None}
        for option in options:
            number = option["number"]
            if f"方案{number}" in message or f"方案 {number}" in message or (
                "就这个" in message and previous.startswith(f"方案{number}可以")
            ):
                return {"reply": f"已选中方案{number}。", "option": number}
        return {"reply": "您可以直接点选方案，或问我保留原护工最早几点。", "option": None}


def review_conflict(site, case, action, **extra):
    return site.review_conflict(dict(
        task_id=case["task_id"], version=case["version"], request_id=uuid4().hex,
        action=action, **extra), ADMIN)


def prepare_presentation(site, login):
    prepare_demo(site)
    owner = site.create_account(login, "FAMILY")["id"]
    with site.connect() as db:
        record = json.loads(db.execute(
            "SELECT body FROM intake_submissions WHERE id=?",
            ("intake-demo-T1",),
        ).fetchone()[0])
        site._store_intake(db, dict(record, owner_account_id=owner))
    first, = site.conflict_list(ADMIN)
    review_conflict(site, first, "return", reason="老人需要晚一点开始")
    returned, = site.conflict_list(ADMIN)
    review_conflict(site, returned, "retry")
    site._process_conflict_review()
    return owner


def progress(site, owner):
    cases = {case["task_id"]: case for case in site.conflict_list(ADMIN)}
    notices = site.family_reschedule_notices(owner)
    changes = site.request_change_review_queue(ADMIN)["changes"]
    with site.connect() as db:
        _, snapshot = site.state(db)
        locked = site.locked(db)
    confirmed = {assignment["task_id"]: assignment for assignment in locked}
    workers = snapshot["workers"]
    elders = {entry["fit_input"]["task"]["task_id"]: entry["fit_input"]["task"]["elder_name"]
              for entry in snapshot["tasks"]}
    schedule = [
        dict(elder=elders[a["task_id"]], start=a["start"], end=a["end"],
             workers=[workers[r["worker_id"]].get("name") or r["worker_id"] for r in a["roles"]])
        for a in sorted(locked, key=lambda a: a["start"])
    ]
    case = cases.get("T2" if "T2" not in confirmed else "T1")
    if "T1" in confirmed:
        stage = "done"
    elif changes:
        stage = "review-change"
    elif case and case["status"] == "CONFIRMING":
        stage = "confirm-first" if case["task_id"] == "T2" else "confirm-final"
    elif case and case["task_id"] == "T2" and case["status"] == "REVIEW":
        stage = "review-first"
    elif notices:
        stage = "elder"
    elif case and case["family_response"] == "DECLINED":
        stage = "staff"
    else:
        stage = "waiting"
    return dict(stage=stage, schedule=schedule, case=case, notice=notices[0] if notices else None,
                change=changes[0] if changes else None)


def record_demo_confirmations(site, case):
    with site.connect() as db:
        proposal = site.proposal(db, case["proposal_id"])
        _, snapshot = site.state(db)
    task_id = case["task_id"]
    task = next(e["fit_input"]["task"] for e in snapshot["tasks"] if e["fit_input"]["task"]["task_id"] == task_id)
    assignment = next(a for a in proposal["assignments"] if a["task_id"] == task_id)
    participants = [("ELDER", task["elder_id"])]
    participants.extend(("WORKER", role["worker_id"]) for role in assignment["roles"])
    for kind, person_id in participants:
        site.confirm(dict(
            request_id=f"demo-{proposal['proposal_id']}-{kind}-{person_id}",
            proposal_id=proposal["proposal_id"], proposal_version=proposal["proposal_version"],
            task_id=task_id, decision="ACCEPT", kind=kind, person_id=person_id,
            mode="SELF", evidence_ref="合成演示答复", valid_until=assignment["start"],
        ), ADMIN)


def review_demo_change(site, change_id):
    with site.connect() as db:
        change = json.loads(db.execute("SELECT body FROM request_changes WHERE id=?", (change_id,)).fetchone()[0])
    site.review_request_change(dict(
        request_id=uuid4().hex, change_id=change_id, expected_version=change["version"],
        decision="APPROVE", reason="演示：核对老人提交的改约方案",
        valid_until=change["patch"]["end"],
    ), ADMIN)


def demo_handler(site, owner, login):
    base = handler(site.runs, site)
    actions = Lock()

    class DemoHandler(base):
        @property
        def demo_cookie(self):
            return f"care_demo_{self.server.server_port}"

        def session_token(self):
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", ""))
            except CookieError:
                return ""
            token = cookie.get(self.demo_cookie)
            return token.value if token else ""

        def respond(self, status, value, content_type="application/json; charset=utf-8"):
            if getattr(self, "session_cookie", "").startswith("care_session="):
                self.session_cookie = self.session_cookie.replace("care_session=", self.demo_cookie + "=", 1)
            return super().respond(status, value, content_type)

        def get_page(self):
            if self.path not in ("/demo", "/demo/state"):
                return super().get_page()
            if not self.valid_host() or not self.valid_origin():
                return
            if self.path == "/demo":
                self.respond(200, GUIDE.read_bytes(), "text/html; charset=utf-8")
            else:
                self.respond(200, progress(site, owner))

        def do_POST(self):
            if self.path not in ("/demo/elder", "/demo/advance"):
                return super().do_POST()
            if not self.valid_host() or not self.valid_origin():
                return
            try:
                with actions:
                    status = progress(site, owner)
                    if self.path == "/demo/elder":
                        notice = status["notice"]
                        if not notice:
                            self.respond(409, {"detail": "当前没有待处理的改约提醒。"})
                            return
                        token, _ = site.login(login)
                        self.send_response(303)
                        self.send_header("Location", "/workflow/elder/reschedule?offer=" + notice["id"])
                        self.send_header("Set-Cookie", f"{self.demo_cookie}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=43200")
                        self.end_headers()
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get_content_type() != "application/json" or not 0 < length <= 160:
                        self.respond(400, {"detail": "无法读取演示操作，请刷新。"})
                        return
                    stage = json.loads(self.rfile.read(length))
                    if stage != status["stage"]:
                        self.respond(409, {"detail": "进度已更新，请按当前页面继续。"})
                        return
                    if stage == "review-first":
                        review_conflict(site, status["case"], "approve")
                    elif stage in ("confirm-first", "confirm-final"):
                        record_demo_confirmations(site, status["case"])
                    elif stage == "review-change":
                        review_demo_change(site, status["change"]["id"])
                    else:
                        self.respond(409, {"detail": "请按当前页提示操作。"})
                        return
                self.respond(200, progress(site, owner))
            except WorkflowError as error:
                self.respond_workflow_error(error)
            except (InputError, ValueError) as error:
                self.respond(400, {"detail": str(error)})

    return DemoHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    artifacts = APP / "artifacts"
    artifacts.mkdir(exist_ok=True)
    data = Path(mkdtemp(prefix="presentation-demo-", dir=artifacts)) / "demo.sqlite3"
    site = Workflow(data, clock=lambda: DEMO_TIME, automatic_travel=False, agent_model=DemoConversation())
    login = {"username": "demo-chen", "password": "Demo1" + token_hex(16)}
    owner = prepare_presentation(site, login)
    stop = Event()
    with CareHTTPServer(("127.0.0.1", 0), demo_handler(site, owner, login)) as server:
        worker = Thread(target=run_business_jobs, args=(site, stop), daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_port}/demo"
        print(f"汇报演示  {url}\n演示数据库  {data}\n按 Ctrl+C 结束演示。", flush=True)
        try:
            if not args.no_browser:
                webbrowser.open(url)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join(timeout=3)


if __name__ == "__main__":
    main()
