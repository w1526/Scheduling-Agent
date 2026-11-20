"""Loopback-only synthetic fixture for the browser coordination check."""

import argparse
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
from threading import Event, Thread

from fit_model.agent_model import ChatModel
from fit_model.coordination.runner import CoordinationRunner
from fit_model.engine import timestamp
from fit_model.server import handler, run_business_jobs, run_coordination_jobs
from fit_model.workflow import Workflow
from tests.coordination_gold import COORDINATION_WORKLOADS, GOLD_CASES, SENT_AT, WORKLOAD_PARTITION
from tests.test_completion import finish, prepare as prepare_completion, reply
from tests.test_coordination_runtime import FakeModel, prepare_coordination_scenario
from tests.test_intake import ADMIN, approve, task_data


def prepare_staff_intake(root):
    path = (root/'staff-intake.sqlite3').resolve()
    if path.parent!=root:
        raise ValueError('use a standard database file inside the fixture directory')
    existing = path.exists()
    if existing:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
        snapshot = json.loads(row[0]) if row else {}
        if snapshot.get('site_id')!='STAFF_INTAKE_EXERCISE' or snapshot.get('rules',{}).get('synthetic_demo') is not True:
            raise ValueError('use the dedicated synthetic staff intake database')
    workflow = Workflow(path,clock=lambda:timestamp(SENT_AT),automatic_travel=False,
                        agent_model=ChatModel(endpoint='',model='',api_key=''))
    if not existing:
        workflow.setup_intake(dict(request_id='staff-intake-setup',site_id='STAFF_INTAKE_EXERCISE',rules_version='staff-intake-1',
            grid_minutes=15,buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,
            evidence_ref='STAFF_EXERCISE',verified=True,synthetic_demo=True),ADMIN)
    workflow.set_coordination_pause(dict(request_id='staff-intake-pause',paused=True,reason='工作人员受理演练'),ADMIN)
    username = 'staff-intake-family'
    with workflow.connect() as db:
        account = db.execute('SELECT id FROM accounts WHERE username=? AND role=?',(username,'FAMILY')).fetchone()
    actor = account['id'] if account else workflow.create_account(dict(username=username,password='pass1234'),'FAMILY')['id']
    workflow.create_elder_profile(dict(request_id='staff-intake-elder',name='受理演练老人',submitted_by='SELF',
        contact_name='受理演练联系人',phone='13800138000',location='测试住所'),actor)
    return workflow


def prepare_feedback_ui(root):
    site_id = 'STAFF_FEEDBACK_EXERCISE'
    path = (root/'completion.sqlite3').resolve()
    if path.parent!=root:
        raise ValueError('use a standard database file inside the fixture directory')
    if not path.exists():
        env = prepare_completion(root,family_account=True,demo_site=site_id)
        workflow,clock,*_ = env
        service = finish(env)
        workflow.complete_service(reply(service,clock),ADMIN)
        return workflow
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
        snapshot = json.loads(row[0]) if row else {}
        if snapshot.get('site_id')!=site_id or snapshot.get('rules',{}).get('synthetic_demo') is not True:
            raise ValueError('use the dedicated synthetic feedback database')
        row = db.execute("SELECT body FROM services WHERE status='COMPLETED' ORDER BY rowid LIMIT 1").fetchone()
        service = json.loads(row[0]) if row else {}
        if service.get('closure_status')!='CONFIRMED':
            raise ValueError('the exercise database is missing its confirmed service')
        as_of = timestamp(service['ended_at'])
    return Workflow(path,clock=lambda:as_of,automatic_travel=False,
                    agent_model=ChatModel(endpoint='',model='',api_key=''))


def prepare_coordination_ui(root, *, manual, site_impact):
    workflow, _, _, case, checkpoints = prepare_coordination_scenario(root)
    worker_id = next(iter(workflow.inspect('local-admin')['snapshot']['workers']))
    workflow.create_account(dict(username='fixture-caregiver',password='pass1234',worker_id=worker_id),
                            'CAREGIVER',actor='local-admin')
    if site_impact:
        competitor = dict(task_data(), elder_name='合成优先需求', phone='13901000000',
                          start='2026-10-28T11:00:00+08:00', end='2026-10-28T12:00:00+08:00')
        submitted = workflow.submit_intake(dict(request_id='site-impact-competitor',data=competitor),ADMIN,'TASK')
        approve(workflow,submitted,priority=0)

    class AskCaregiverFirst(FakeModel):
        def decide(self, context, allowed, budget=None):
            action = super().decide(context,allowed,budget)
            if action['tool']=='ask_coordination_question':
                action['args']['recipient'] = 'SELECTED_CAREGIVER'
            if site_impact and action['tool']=='simulate_request':
                action['args']['scope'] = 'SITE_IMPACT'
            return action

    if manual:
        workflow.set_coordination_pause(dict(request_id='manual-baseline',paused=True,
                                            reason='固定流程与人工协调对照'),'local-admin')
        return workflow,None
    runner = CoordinationRunner(workflow, AskCaregiverFirst(), checkpoints)
    assert runner.run_once()
    if site_impact:
        trials = workflow.coordination_case_state(case['case_id'],ADMIN)['staff_summary']['simulations']
        assert any(trial['code']=='NOT_SELECTED_IN_GLOBAL_PLAN' and trial['site_alternative'] for trial in trials)
    return workflow,runner


def prepare_staff_coordination(root, sample_id, *, arm=None, repeat=1, stop=None):
    sample = next((case for case in GOLD_CASES if case.case_id==sample_id and case.partition in ('holdout',WORKLOAD_PARTITION)
                   and case.category in ('conditional','conflict_recovery')),None)
    if sample is None:
        raise ValueError('select a conditional or recovery case from the sealed coordination cohort')
    if arm not in (None,'fixed_plus_staff','agent') or type(repeat) is not int or not 1<=repeat<=sample.repeats:
        raise ValueError('select a valid staff arm and repetition')
    files = {name:(root/name).resolve() for name in ('business.sqlite3','checkpoint.sqlite3','clock.txt','staff-coordination.json')}
    if any(path.parent!=root for path in files.values()):
        raise ValueError('use standard files inside the fixture directory')
    marker = files['staff-coordination.json']
    clock_path = files['clock.txt']
    stop = Event() if stop is None else stop
    pause_exercise = sample.expected.get('event')=='PAUSE'

    def exercise_clock():
        return timestamp(clock_path.read_text(encoding='utf-8-sig').strip())

    class PauseExerciseModel(FakeModel):
        def decide(self, context, allowed, budget=None):
            response = super().decide(context,allowed,budget)
            while not stop.is_set():
                with workflow.connect() as db:
                    if workflow._coordination_case(db,case_id)['owner_mode']!='AUTOMATIC':
                        return response
                stop.wait(.2)
            raise InterruptedError('the exercise stopped before the delayed result was released')

    if marker.exists():
        recorded = json.loads(marker.read_text(encoding='utf-8'))
        if recorded.get('sample_id')!=sample_id:
            raise ValueError('use a separate exercise directory for another case')
        if recorded.get('arm')!=arm or recorded.get('repeat',1)!=repeat:
            raise ValueError('use a separate exercise directory for another arm or repetition')
        case_id = recorded['case_id']
        with closing(sqlite3.connect(files['business.sqlite3'].as_uri()+'?mode=ro',uri=True)) as db:
            snapshot = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
            existing = db.execute('SELECT 1 FROM coordination_cases WHERE id=?',(case_id,)).fetchone()
        if not existing or not snapshot or json.loads(snapshot[0]).get('rules',{}).get('synthetic_demo') is not True:
            raise ValueError('use the dedicated synthetic coordination database')
        exercise_clock()
        workflow = Workflow(files['business.sqlite3'],clock=exercise_clock,automatic_travel=False,
                            agent_model=ChatModel(endpoint='',model='',api_key=''))
        if arm is not None:
            return workflow,None
        model = PauseExerciseModel() if pause_exercise else FakeModel()
        return workflow,CoordinationRunner(workflow,model,files['checkpoint.sqlite3'])
    if any(path.exists() for path in files.values()):
        raise ValueError('use a new exercise directory')
    workflow, _, family, case, checkpoints = prepare_coordination_scenario(root,worker_start='2026-10-28T10:30:00+08:00',
                                                                            workload=COORDINATION_WORKLOADS.get(sample_id))
    case_id = case['case_id']
    clock_path.write_text(SENT_AT+'\n',encoding='utf-8')
    workflow.clock = exercise_clock
    workflow.plan(dict(request_id='staff-exercise-original-window'),ADMIN)
    if arm is not None:
        current = workflow.coordination_case_state(case_id,ADMIN)['case']
        workflow.coordination_control(dict(request_id='staff-exercise-handoff',case_id=case_id,
            expected_version=current['version'],action='HANDOFF',reason='工作人员配对实操'),ADMIN)
        workflow.set_coordination_pause(dict(request_id='staff-exercise-pause',paused=True,
                                            reason='工作人员配对实操'),ADMIN)
        marker.write_text(json.dumps(dict(sample_id=sample_id,case_id=case_id,arm=arm,repeat=repeat))+'\n',encoding='utf-8')
        return workflow,None
    model = PauseExerciseModel() if pause_exercise else FakeModel()
    runner = CoordinationRunner(workflow,model,checkpoints)
    if not pause_exercise:
        runner.run_once()
        current = workflow.coordination_case_state(case_id,family['id'])['case']
        if current['status']!='WAITING_USER':
            raise ValueError('the coordination exercise did not generate an initial question')
    marker.write_text(json.dumps(dict(sample_id=sample_id,case_id=case_id))+'\n',encoding='utf-8')
    return workflow,runner


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root',type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--manual-only',action='store_true',help='serve the same fixture with coordination disabled')
    mode.add_argument('--site-impact',action='store_true',help='show a validated alternative to a competing site plan')
    mode.add_argument('--staff-intake',action='store_true',help='serve the restartable synthetic staff intake site')
    mode.add_argument('--staff-feedback',action='store_true',help='serve a completed synthetic service for feedback exercises')
    mode.add_argument('--staff-coordination',metavar='CASE_ID',help='serve one restartable coordination exercise')
    parser.add_argument('--staff-arm',choices=('fixed_plus_staff','agent'),help='serve a paired staff exercise without automatic suggestions')
    parser.add_argument('--staff-repeat',type=int,default=1,help='repetition number for the paired staff exercise')
    args = parser.parse_args()
    if (args.staff_arm and not args.staff_coordination) or (args.staff_repeat!=1 and not args.staff_arm):
        parser.error('--staff-arm requires --staff-coordination, and --staff-repeat requires --staff-arm')
    root = args.root.resolve()
    project = Path(__file__).resolve().parents[2]
    allowed = (project/'audit',project/'app'/'artifacts')
    if not any(root!=parent.resolve() and root.is_relative_to(parent.resolve()) for parent in allowed):
        parser.error('use a fixture directory under project audit or app/artifacts')
    stop = Event()
    if args.staff_intake or args.staff_feedback:
        try:
            workflow = prepare_staff_intake(root) if args.staff_intake else prepare_feedback_ui(root)
        except (OSError,ValueError,sqlite3.Error) as error:
            parser.error(str(error))
        runner = None
    elif args.staff_coordination:
        try:
            workflow,runner = prepare_staff_coordination(root,args.staff_coordination,arm=args.staff_arm,
                                                         repeat=args.staff_repeat,stop=stop)
        except (OSError,ValueError,sqlite3.Error) as error:
            parser.error(str(error))
    else:
        workflow,runner = prepare_coordination_ui(root,manual=args.manual_only,site_impact=args.site_impact)
    worker = (Thread(target=run_coordination_jobs,args=(runner,stop),daemon=True) if runner else
              Thread(target=run_business_jobs,args=(workflow,stop),daemon=True))
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker.start()
        print(server.server_port,flush=True)
        try:
            server.serve_forever()
        finally:
            stop.set()
            worker.join(timeout=2)


if __name__=='__main__':
    main()
