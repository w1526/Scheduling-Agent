"""Exercise real SQLite LangGraph checkpoints with deterministic model actions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import sqlite3
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

from fit_model.coordination.runner import CoordinationRunner
from fit_model.coordination.simulation import digest
from fit_model.coordination import backup
from fit_model.agent_model import ChatModel
from fit_model.coordination.policy import CANDIDATE, STABLE
from tests.closure_acceptance import measure_closure
from fit_model.engine import InputError, timestamp
from fit_model.server import handler
from fit_model.workflow import Workflow, WorkflowError
from fit_model import workflow_base
from tests.test_completion import finish, reply
from tests.test_intake import ADMIN, NOW, UNTIL, approve, setup, submit, task_data, worker_data


class FakeModel:
    route = 'fake-test'

    def __init__(self):
        self.calls = 0

    def decide(self, context, allowed, budget=None):
        self.calls += 1
        results = [receipt['result'] for receipt in context['results'] if receipt['ok']]
        simulation = next((r for r in results if isinstance(r,dict) and 'simulation_id' in r), None)
        if context['answer']:
            return dict(tool='save_change_draft', args=dict(answer_id=context['answer']['answer_id'],
                                                            simulation_id=context['answer']['option_id']))
        if simulation:
            return dict(tool='ask_coordination_question', args=dict(recipient='REQUESTER', question_type='OPTION_CHOICE',
                                                                     options=[simulation['simulation_id']], fact_refs=[]))
        return dict(tool='simulate_request', args=dict(patch=dict(start='2026-10-28T11:00:00+08:00',
                                                                   end='2026-10-28T12:00:00+08:00')))


def prepare_coordination_scenario(tmp_path, *, include_worker=True, worker_start=None, active_task_limit=None, workload=None):
    clock = [timestamp(NOW)]
    workflow = Workflow(tmp_path/'business.sqlite3', clock=lambda:clock[0], automatic_travel=False,
                        agent_model=ChatModel(endpoint='',model='',api_key=''))
    rules = {'active_task_limit':active_task_limit} if active_task_limit is not None else {}
    setup(workflow,synthetic_demo=True,**rules)
    worker_count = workload.worker_count if workload else 1
    extra_worker = bool(workload and (workload.preferred_worker or workload.required_languages))
    worker_ids = []
    if include_worker:
        for index in range(worker_count+extra_worker):
            data = worker_data()
            if index:
                data.update(name=f'测试护工{index+1}',phone=f'1380013800{index}')
                data['qualification']['number'] = f'TEST-CERT-{index+1}'
            if worker_start:
                data['availability'][0]['start'] = worker_start
            if workload and workload.required_languages and index<worker_count:
                data['languages'] = list(workload.required_languages)
            worker = workflow.submit_intake(dict(request_id='register' if not index else f'register-{index}',data=data),ADMIN,'WORKER')
            approve(workflow,worker)
            worker_ids.append(worker['entity_id'])
    family = workflow.create_account(dict(username='fixture-family',password='pass1234'),'FAMILY')
    data = dict(task_data(),submitted_by='SELF',relationship='')
    review = {}
    if workload:
        data['end'] = (timestamp(data['end'])+timedelta(minutes=workload.extra_window_minutes)).isoformat()
        review.update(worker_count=worker_count,language_requirements=list(workload.required_languages))
        if workload.preferred_worker:
            review.update(preferred_worker_id=worker_ids[0],preferred_worker_evidence='FIXTURE_NAMED_PREFERENCE')
    record = workflow.submit_intake(dict(request_id='target',data=data),family['id'],'TASK')
    record = approve(workflow,record,**review)
    workflow.set_travel(dict(request_id='route',expected_revision=workflow.inspect(ADMIN)['revision'],
                             **{'from':'测试站','to':'测试住所'}, minutes=20,both=True,verified=True,
                             evidence_ref='FIXTURE'),ADMIN)
    trigger = 'PREFERRED_WORKER_UNAVAILABLE' if workload and workload.preferred_worker else 'CONSTRAINT_CONFLICT'
    create = dict(request_id='create-case', submission_id=record['submission_id'],
                  expected_request_version=record['version'], trigger=trigger,
                  goal='比较可接受服务时段')
    with pytest.raises(InputError):
        workflow.create_coordination_case(dict(create,trigger='MISSING_DATE'),ADMIN)
    case = workflow.create_coordination_case(create,ADMIN)
    assert workflow.create_coordination_case(create,ADMIN)==case
    return workflow, clock, family, case, tmp_path/'checkpoint.sqlite3'


@pytest.fixture
def scenario(tmp_path):
    return prepare_coordination_scenario(tmp_path)


def state(workflow, case):
    with workflow.connect() as db:
        return workflow._coordination_case(db,case['case_id'])


def available_option(workflow, case):
    with workflow.connect() as db:
        qid = workflow._coordination_case(db,case['case_id'])['pending_question_id']
        question = json.loads(db.execute('SELECT body FROM coordination_questions WHERE id=?', (qid,)).fetchone()['body'])
        return qid, question['options'][0]['option_id']


@pytest.mark.parametrize('legacy_question_key',[False,True])
def test_equivalent_new_trial_cannot_repeat_a_delivered_question(scenario, legacy_question_key):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    assert CoordinationRunner(workflow,FakeModel(),path).run_once()
    qid, option = available_option(workflow,case)
    with workflow.connect() as db:
        trial = json.loads(db.execute('SELECT body FROM simulations WHERE id=?',(option,)).fetchone()['body'])
        if legacy_question_key:
            previous = digest(dict(options=[option],recipient=family['id']))
            db.execute('UPDATE coordination_questions SET question_hash=? WHERE id=?',(previous,qid))
    duplicate = workflow.simulate_request(dict(operation_id='equivalent-new-trial',submission_id=case['submission_id'],
        expected_request_version=case['request_version'],patch=trial['patch']),ADMIN)
    assert duplicate['id']!=option
    with workflow.connect() as db:
        original = workflow._coordination_case(db,case['case_id'])
        workflow._save_coordination_case(db,original,attempted_simulation_ids=[option,duplicate['id']])
        with pytest.raises(WorkflowError) as rejected:
            workflow._open_coordination_question(db,original,dict(recipient='REQUESTER',question_type='OPTION_CHOICE',
                options=[duplicate['id']],fact_refs=[]))
        assert rejected.value.code=='REPEATED_QUESTION'
        assert db.execute('SELECT COUNT(*) FROM coordination_questions').fetchone()[0]==1


def test_staff_case_filters_and_handoff_summary_keep_family_scope(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, family, case, path = scenario
    assert CoordinationRunner(workflow, FakeModel(), path).run_once()
    qid, option = available_option(workflow, case)
    active = workflow.coordination_case_state(case['case_id'], ADMIN)
    assert active['staff_summary']['awaiting'][0]['question_id'] == qid
    assert active['staff_summary']['simulations'][0]['id'] == option
    result = workflow.coordination_control(dict(request_id='take-over-summary', case_id=case['case_id'],
        expected_version=active['case']['version'], action='HANDOFF', reason='按实际回电接管'), ADMIN)
    summary = result['handoff_summary']
    assert summary['awaiting'][0]['recipient_id'] == family['id']
    assert summary['simulations'][0]['reserved'] is False
    refreshed = workflow.coordination_case_state(case['case_id'], ADMIN)
    assert refreshed['staff_summary'] == summary and refreshed['questions'][0]['status'] == 'CANCELLED'
    assert refreshed['questions'][0]['receipts'][-1] == dict(
        stage='CANCELLED',channel='IN_APP',at=workflow.now(),actor=ADMIN)
    assert workflow.coordination_control(dict(request_id='take-over-summary',case_id=case['case_id'],
        expected_version=active['case']['version'],action='HANDOFF',reason='按实际回电接管'),ADMIN)==result
    visible = workflow.coordination_case_state(case['case_id'], family['id'])
    assert 'staff_summary' not in visible and 'handoff_summary' not in visible['case']
    assert 'actor' not in visible['questions'][0]['receipts'][-1]
    with pytest.raises(WorkflowError, match='问题已过期'):
        workflow.answer_coordination_question(dict(request_id='late-reply', question_id=qid,
            expected_request_version=case['request_version'], answer_type='ACCEPT_OPTION', option_id=option), family['id'])
    visible = workflow.coordination_case_state(case['case_id'], family['id'])
    assert visible['questions'][0]['receipts'][-1]['stage'] == 'STALE'
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM coordination_answers WHERE question_id=?', (qid,)).fetchone()
    assert 'handoff_summary' not in workflow.coordination_case_list(family['id'])['cases'][0]
    with pytest.raises(WorkflowError) as denied:
        workflow.coordination_case_list(family['id'], status='HANDED_OFF')
    assert denied.value.status == 403

    clock[0] += timedelta(days=1)
    other = approve(workflow, submit(workflow, 'TASK', 'case-page-two'))
    newer = workflow.create_coordination_case(dict(request_id='case-page-two', submission_id=other['submission_id'],
        expected_request_version=other['version'], trigger='CONSTRAINT_CONFLICT', goal='核对变化'), ADMIN)
    first = workflow.coordination_case_list(ADMIN, 1)
    assert [item['case_id'] for item in first['cases']] == [newer['case_id']]
    second = workflow.coordination_case_list(ADMIN, 1, cursor=first['next_cursor'])
    assert [item['case_id'] for item in second['cases']] == [case['case_id']]
    assert second['next_cursor'] is None
    first_day = case['created_at'][:10]
    filtered = workflow.coordination_case_list(ADMIN, status='HANDED_OFF', created_from=first_day, created_to=first_day)
    assert [item['case_id'] for item in filtered['cases']] == [case['case_id']]
    assert not workflow.coordination_case_list(ADMIN, status='NEW', created_to=first_day)['cases']
    before = workflow.inspect(ADMIN)
    assert before['manual_coordination_count'] == 1
    close = dict(request_id='close-after-review',case_id=case['case_id'],expected_version=result['version'],
                 action='CLOSE',reason='已按人工流程复核处理')
    with pytest.raises(WorkflowError) as denied:
        workflow.coordination_control(close,family['id'])
    assert denied.value.status==403
    closed = workflow.coordination_control(close, ADMIN)
    assert workflow.coordination_control(close, ADMIN)==closed
    assert closed['closure']==dict(closed_by=ADMIN,closed_at=workflow.now(),reason=close['reason'])
    staff = workflow.coordination_case_state(case['case_id'], ADMIN)
    assert staff['case']['status']=='CLOSED' and staff['staff_summary']==summary
    assert staff['case']['closure']==closed['closure']
    assert not workflow.coordination_case_list(ADMIN,status='HANDED_OFF')['cases']
    family_view = workflow.coordination_case_state(case['case_id'],family['id'])
    assert family_view['case']['status']=='CLOSED'
    assert 'closure' not in family_view['case'] and close['reason'] not in json.dumps(family_view,ensure_ascii=False)
    assert 'closure' not in workflow.coordination_case_list(family['id'])['cases'][0]
    after = workflow.inspect(ADMIN)
    assert after['manual_coordination_count'] == 0
    assert all(after[key]==before[key] for key in ('snapshot','assignments','proposals','intake','confirmations'))


def test_workflow_write_lock_retries_before_transaction(scenario, monkeypatch):
    workflow, _, _, _, _ = scenario
    delays = []
    with workflow.connect() as holder, workflow.connect() as writer:
        holder.execute('BEGIN IMMEDIATE')
        def release(delay):
            delays.append(delay)
            holder.rollback()
        monkeypatch.setattr(workflow_base, 'sleep', release)
        writer.execute('BEGIN IMMEDIATE')
        assert writer.in_transaction and delays == [0.05]
        assert writer.execute('PRAGMA busy_timeout').fetchone()[0] == 15000


def test_conditional_proposal_reply_triggers_safe_handoff_without_consent(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    workflow.coordination_control(dict(request_id='close-test-case', case_id=case['case_id'], expected_version=case['version'],
                                       action='CLOSE', reason='开始检测业务触发'), ADMIN)
    plan = workflow.plan(dict(request_id='plan-conditional'), ADMIN)
    assignment, = plan['assignments']
    task, = workflow.inspect(ADMIN)['snapshot']['tasks']
    worker, = assignment['roles']
    common = dict(proposal_id=plan['proposal_id'], proposal_version=plan['proposal_version'], task_id=case['task_id'],
                  mode='SELF', valid_until=plan['expires_at'])
    workflow.confirm(dict(common, request_id='worker-confirm', kind='WORKER', person_id=worker['worker_id'],
                          decision='ACCEPT', evidence_ref='合成测试护工接单'), ADMIN)
    reply = workflow.confirm(dict(common, request_id='conditional-confirm', kind='ELDER',
        person_id=task['fit_input']['task']['elder_id'], decision='CONDITIONAL', confirmation_source='PHONE',
        confirmation_note='电话核实后按原话记录', condition='下午可以，但三点前须结束。'), ADMIN)
    with pytest.raises(WorkflowError) as no_consent:
        workflow.commit(dict(commit_key='no-conditional-commit', proposal_id=plan['proposal_id'], proposal_version=1), ADMIN)
    assert no_consent.value.code == 'CONFIRMATION_REQUIRED'
    model = FakeModel()
    assert CoordinationRunner(workflow, model, path).run_once()
    handed_off, = workflow.coordination_case_list(ADMIN, status='HANDED_OFF')['cases']
    assert handed_off['trigger']=='CONDITIONAL_ACCEPTANCE' and model.calls==0
    summary = workflow.coordination_case_state(handed_off['case_id'], ADMIN)['staff_summary']
    assert summary['trigger_reply']['confirmation_id'] == reply['confirmation_id']
    assert summary['trigger_reply']['condition'] == reply['condition']
    assert not workflow.inspect(ADMIN)['assignments']


def test_search_finding_no_combination_for_multiworker_request_opens_conflict(scenario):
    workflow, _, family, _, _ = scenario
    record = workflow.submit_intake(dict(request_id='two-worker-request', data=dict(task_data(),
        submitted_by='SELF', relationship='')), family['id'], 'TASK')
    record = approve(workflow, record, worker_count=2)
    plan = workflow.plan(dict(request_id='two-worker-plan'), ADMIN)
    with workflow.connect() as db:
        workflow._emit_coordination_trigger(db, record, 'NO_SUGGESTION', 'two-worker-trigger', plan['proposal_id'])
    while workflow._consume_coordination_trigger():
        pass
    conflicts = workflow.coordination_case_list(ADMIN)['cases']
    conflict, = [item for item in conflicts if item['submission_id']==record['submission_id']]
    assert conflict['trigger']=='CONSTRAINT_CONFLICT'
    assert not workflow.inspect(ADMIN)['assignments']


def test_restart_accept_option_produces_draft_then_approved_change_returns_to_workflow(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, family, case, path = scenario
    assert CoordinationRunner(workflow,FakeModel(),path).run_once()
    waiting = state(workflow,case)
    assert waiting['status']=='WAITING_USER', waiting
    qid, option = available_option(workflow,case)
    restored = Workflow(workflow.path,clock=lambda:clock[0],automatic_travel=False)
    payload = dict(request_id='reply',question_id=qid,expected_request_version=case['request_version'],
                   answer_type='ACCEPT_OPTION',option_id=option)
    stranger = restored.create_account(dict(username='unrelated-family',password='pass1234'),'FAMILY')
    with pytest.raises(WorkflowError,match='站内问题'):
        restored.answer_coordination_question(payload,stranger['id'])
    answer = restored.answer_coordination_question(payload,family['id'])
    assert restored.answer_coordination_question(payload,family['id'])==answer
    runner = CoordinationRunner(restored,FakeModel(),path)
    assert runner.run_once()
    waiting = state(restored,case)
    assert waiting['status']=='WAITING_STAFF', waiting
    change = restored.request_change_state(waiting['pending_change_id'],family['id'])
    assert change['status']=='DRAFT' and not change['prior_version_lock_paused']
    submitted = restored.submit_request_change(dict(request_id='submit-change',change_id=change['id'],
        expected_version=1,declaration=True,source='SELF',evidence_ref='确认时间差异并提交重审'),family['id'])
    approved = restored.review_request_change(dict(request_id='approve-change',change_id=change['id'],
        expected_version=submitted['version'],decision='APPROVE',reason='现场复核时段',valid_until=UNTIL),ADMIN)
    assert runner.run_once()
    assert state(restored,case)['status']=='READY_FOR_WORKFLOW'
    assert approved['new_request_version']==case['request_version']+1
    assert not restored.inspect(ADMIN)['assignments']


@pytest.mark.parametrize('answer_type', ['DECLINE','HANDOFF',None])
def test_decline_handoff_and_timeout_do_not_create_change(scenario,answer_type):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, family, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    assert runner.run_once()
    qid,_ = available_option(workflow,case)
    if answer_type:
        workflow.answer_coordination_question(dict(request_id='reply',question_id=qid,
            expected_request_version=case['request_version'],answer_type=answer_type),family['id'])
    else:
        clock[0]+=timedelta(minutes=5)
    assert runner.run_once()
    terminal = state(workflow,case)
    assert terminal['status']==('CLOSED' if answer_type=='DECLINE' else 'HANDED_OFF')
    question, = workflow.coordination_case_state(case['case_id'],family['id'])['questions']
    stages = [receipt['stage'] for receipt in question['receipts']]
    if answer_type:
        assert 'ANSWERED' in stages and 'EXPIRED' not in stages and 'CANCELLED' not in stages
    else:
        assert stages[-1]=='EXPIRED' and question['reply_block_reason']=='DEADLINE_REACHED'
        restarted = Workflow(workflow.path,clock=workflow.clock,automatic_travel=False)
        assert restarted.coordination_case_state(case['case_id'],family['id'])['questions']==[question]
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM request_changes').fetchone()


@pytest.mark.parametrize('action',['PAUSE','HANDOFF','CLOSE','GLOBAL_PAUSE'])
def test_stopped_question_retains_one_receipt_after_restart(scenario,action):
    workflow, _, family, case, path = scenario
    assert CoordinationRunner(workflow,FakeModel(),path).run_once()
    before = workflow.coordination_case_state(case['case_id'],ADMIN)
    if action=='GLOBAL_PAUSE':
        payload=dict(request_id='stop-receipt',paused=True,reason='核对消息停止')
        operation=workflow.set_coordination_pause
    else:
        payload=dict(request_id='stop-receipt',case_id=case['case_id'],
            expected_version=before['case']['version'],action=action,reason='核对消息停止')
        operation=workflow.coordination_control
    saved=operation(payload,ADMIN)
    assert operation(payload,ADMIN)==saved
    restored=Workflow(workflow.path,clock=workflow.clock,automatic_travel=False)
    question,=restored.coordination_case_state(case['case_id'],ADMIN)['questions']
    assert question['status']=='CANCELLED'
    stopped=[receipt for receipt in question['receipts'] if receipt['stage']=='CANCELLED']
    assert stopped==[dict(stage='CANCELLED',channel='IN_APP',at=workflow.now(),actor=ADMIN)]
    personal,=restored.coordination_case_state(case['case_id'],family['id'])['questions']
    assert all('actor' not in receipt for receipt in personal['receipts'])
    assert [receipt['stage'] for receipt in personal['receipts']][-1]=='CANCELLED'
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM coordination_answers').fetchone()[0]==0
        assert db.execute("SELECT COUNT(*) FROM coordination_jobs WHERE status IN ('QUEUED','LEASED')").fetchone()[0]==0


@pytest.mark.parametrize('reply_before_start,legacy', [(False,False), (True,False), (False,True)])
def test_earlier_candidate_start_limits_reply_and_draft(tmp_path, reply_before_start, legacy):
    workflow, clock, family, case, path = prepare_coordination_scenario(tmp_path)
    clock[0] = timestamp('2026-10-28T08:56:00+08:00')
    inspected = workflow.inspect(ADMIN)
    worker_id, = inspected['snapshot']['workers']
    workflow.update_dispatch(dict(request_id='present-at-candidate-location', expected_revision=inspected['revision'],
        worker_id=worker_id, verified=True, status='AT_LOCATION', location='测试住所',
        observed_at='2026-10-28T08:45:00+08:00', available_at='2026-10-28T08:45:00+08:00',
        evidence_ref='SYNTHETIC-POSITION'), ADMIN)

    class EarlierOption(FakeModel):
        def decide(self, context, allowed, budget=None):
            action = super().decide(context,allowed,budget)
            if action['tool']=='simulate_request':
                action['args']['patch'].update(start='2026-10-28T08:58:00+08:00', end='2026-10-28T09:58:00+08:00')
            return action

    runner = CoordinationRunner(workflow,EarlierOption(),path)
    assert runner.run_once()
    qid, option = available_option(workflow,case)
    if legacy:
        with workflow.connect() as db:
            previous_deadline = '2026-10-28T09:00:00+08:00'
            db.execute("""UPDATE coordination_questions SET expires_at=?,
                body=json_set(json_remove(body,'$.expiry_reason'),'$.expires_at',?) WHERE id=?""",
                (previous_deadline, previous_deadline, qid))
            db.execute('UPDATE coordination_jobs SET due_at=? WHERE event_id=?',(previous_deadline,qid+'-timeout'))
    message, = workflow.coordination_case_state(case['case_id'],family['id'])['questions']
    assert timestamp(message['expires_at']) == timestamp('2026-10-28T08:58:00+08:00')
    assert message['expiry_reason']=='OPTION_START' and 'reply_block_reason' not in message
    answer = dict(request_id='candidate-start-reply',question_id=qid,expected_request_version=case['request_version'],
                  answer_type='ACCEPT_OPTION',option_id=option)
    if reply_before_start:
        clock[0] += timedelta(minutes=1)
        assert workflow.answer_coordination_question(answer,family['id'])['answer_id']
    clock[0] = timestamp(message['expires_at'])
    if not reply_before_start:
        expired, = workflow.coordination_case_state(case['case_id'],family['id'])['questions']
        assert expired['reply_block_reason']=='DEADLINE_REACHED'
        with pytest.raises(WorkflowError) as failure:
            workflow.answer_coordination_question(answer,family['id'])
        assert failure.value.code=='STALE_REPLY'
    assert runner.run_once()
    terminal = state(workflow,case)
    assert terminal['status']=='HANDED_OFF'
    assert terminal['stop_reason']==('STALE_SIMULATION' if reply_before_start else 'NO_ANSWER_BEFORE_DEADLINE')
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM request_changes').fetchone()


@pytest.mark.parametrize('action', ['GLOBAL_PAUSE','HANDOFF'])
def test_pause_and_handoff_discard_inflight_model_result(scenario,action):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, _, case, path = scenario
    started, release = Event(),Event()

    class Delayed(FakeModel):
        def decide(self, context, allowed, budget=None):
            started.set()
            assert release.wait(10)
            return super().decide(context,allowed)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(CoordinationRunner(workflow,Delayed(),path).run_once)
        assert started.wait(10)
        if action=='GLOBAL_PAUSE':
            workflow.set_coordination_pause(dict(request_id='pause-all',paused=True,reason='测试暂停'),ADMIN)
        else:
            workflow.coordination_control(dict(request_id='handoff',case_id=case['case_id'],
                expected_version=state(workflow,case)['version'],action='HANDOFF',reason='人工接管'),ADMIN)
        release.set()
        assert future.result()
    paused = state(workflow,case)
    assert paused['status']==('PAUSED' if action=='GLOBAL_PAUSE' else 'HANDED_OFF')
    assert paused['ownership_epoch']==2 and paused['step_count']==0
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM tool_operations').fetchone()
        assert not db.execute('SELECT 1 FROM simulations').fetchone()


@pytest.mark.parametrize('missing_checkpoint',[False,True])
def test_restart_replays_receipt_when_process_exits_before_checkpoint(scenario,missing_checkpoint):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, _, case, path = scenario

    class Interrupted(BaseException):
        pass

    class CrashAfterQuestion(CoordinationRunner):
        def _execute(self, job, ordinal):
            route = super()._execute(job,ordinal)
            if route=='WAIT':
                raise Interrupted()
            return route

    model = FakeModel()
    with pytest.raises(Interrupted):
        CrashAfterQuestion(workflow,model,path).run_once()
    assert state(workflow,case)['status']=='WAITING_USER' and model.calls==2
    assert not CoordinationRunner(workflow,model,path).run_once()
    clock[0]+=timedelta(seconds=91)
    restored = Workflow(workflow.path,clock=lambda:clock[0],automatic_travel=False)
    if missing_checkpoint:
        path = path.with_name('rebuilt-checkpoint.sqlite3')
    assert CoordinationRunner(restored,model,path).run_once()
    assert model.calls==2
    with restored.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM coordination_questions').fetchone()[0]==1
        assert db.execute("SELECT COUNT(*) FROM outbox WHERE kind='COORDINATION_QUESTION'").fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM tool_operations').fetchone()[0]==2


def test_model_cannot_call_commit_or_change_actor(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, _, case, path = scenario

    class Forbidden:
        def decide(self, context, allowed, budget=None):
            return dict(tool='commit',args={'actor':'local-admin'})

    assert CoordinationRunner(workflow,Forbidden(),path).run_once()
    assert state(workflow,case)['stop_reason']=='TOOL_FORBIDDEN'
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM assignments').fetchone()
        assert not db.execute('SELECT 1 FROM tool_operations').fetchone()
        audit = db.execute("SELECT body FROM workflow_audit WHERE action='coordination_handoff'").fetchone()
        assert json.loads(audit['body'])['code']=='TOOL_FORBIDDEN'


def test_conditional_reply_requires_full_window_and_resimulates_without_treating_it_as_consent(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    model = FakeModel()
    runner = CoordinationRunner(workflow,model,path)
    assert runner.run_once()
    qid, _ = available_option(workflow,case)
    workflow.answer_coordination_question(dict(request_id='conditional',question_id=qid,
        expected_request_version=case['request_version'],answer_type='CONDITIONAL',
        reply='下午可以，但三点前结束'),family['id'])
    assert runner.run_once()
    clarification = workflow.coordination_case_state(case['case_id'],family['id'])['questions'][-1]
    assert clarification['question_type']=='CLARIFY_WINDOW'
    assert clarification['latest_end_hint']=='2026-10-28T15:00:00+08:00'
    assert 'earliest_start' not in clarification
    window = dict(request_id='clarified',question_id=clarification['question_id'],
                  expected_request_version=case['request_version'],answer_type='TIME_WINDOW',
                  earliest_start='2026-10-28T14:30:00+08:00',latest_end='2026-10-28T15:00:00+08:00')
    with pytest.raises(InputError):
        workflow.answer_coordination_question(window,family['id'])
    workflow.answer_coordination_question(dict(window,earliest_start='2026-10-28T13:00:00+08:00'),family['id'])
    assert runner.run_once()
    new_question = workflow.coordination_case_state(case['case_id'],family['id'])['questions'][-1]
    assert new_question['question_type']=='OPTION_CHOICE'
    assert timestamp(new_question['options'][0]['end'])<=timestamp(clarification['latest_end_hint'])
    assert model.calls==2
    with workflow.connect() as db:
        assert not db.execute('SELECT 1 FROM request_changes').fetchone()


@pytest.mark.parametrize('legacy_message',[False,True])
def test_handoff_preserves_pending_clarification_and_existing_deadline(scenario, legacy_message):
    workflow, _, family, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    assert runner.run_once()
    qid, _ = available_option(workflow,case)
    raw = '下午可以，但三点前结束'
    workflow.answer_coordination_question(dict(request_id='handoff-conditional',question_id=qid,
        expected_request_version=case['request_version'],answer_type='CONDITIONAL',reply=raw),family['id'])
    assert runner.run_once()
    clarification = workflow.coordination_case_state(case['case_id'],family['id'])['questions'][-1]
    assert clarification['recipient_role']=='FAMILY'
    if legacy_message:
        clarification.pop('recipient_role')
        with workflow.connect() as db:
            db.execute('UPDATE coordination_questions SET body=? WHERE id=?',
                       (json.dumps(clarification),clarification['question_id']))
    staff = workflow.coordination_case_state(case['case_id'],ADMIN)
    summary = staff['staff_summary']['awaiting'][0]
    assert summary['latest_end_hint']=='2026-10-28T15:00:00+08:00' and summary['recipient_role']=='FAMILY'
    assert staff['questions'][0]['answer']['raw']==raw
    workflow.coordination_control(dict(request_id='handoff-while-clarifying',case_id=case['case_id'],
        expected_version=staff['case']['version'],action='HANDOFF',reason='人工核对可接受时段'),ADMIN)
    after = workflow.coordination_case_state(case['case_id'],ADMIN)
    assert after['case']['status']=='HANDED_OFF' and after['staff_summary']['awaiting']==[summary]
    assert after['questions'][-1]['status']=='CANCELLED'
    assert 'staff_summary' not in workflow.coordination_case_state(case['case_id'],family['id'])


def test_inbox_http_separates_availability_read_and_reply(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    assert runner.run_once()
    question_id, option = available_option(workflow,case)
    token, _ = workflow.login(dict(username='fixture-family',password='pass1234'))
    other = workflow.create_account(dict(username='fixture-other',password='pass1234'),'FAMILY')
    other_token, _ = workflow.login(dict(username=other['username'],password='pass1234'))
    server = ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner))
    thread = Thread(target=server.serve_forever,daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    route = '/coordination/cases/'+case['case_id']

    def request(path, body=None, cookie=token):
        headers = {'Content-Type':'application/json','Cookie':'care_session='+cookie}
        data = json.dumps(body).encode() if body is not None else None
        with urlopen(Request(base+path,data=data,headers=headers),timeout=10) as response:
            return response.read()

    def stages():
        return [r['stage'] for r in json.loads(request(route))['questions'][0]['receipts']]

    try:
        assert b'/static/coordination.js' in request('/workflow/elder/coordination')
        assert stages()==['GENERATED','QUEUED','AVAILABLE','EXTERNAL_NOT_CONNECTED']
        scoped = json.loads(request('/coordination/cases?status=WAITING_USER&limit=1', cookie=''))
        assert [item['case_id'] for item in scoped['cases']] == [case['case_id']]
        with pytest.raises(HTTPError) as invalid_page:
            request('/coordination/cases?cursor=-1', cookie='')
        assert invalid_page.value.code == 422
        with pytest.raises(HTTPError) as denied_filter:
            request('/coordination/cases?status=WAITING_USER')
        assert denied_filter.value.code == 403
        change_route = '/request-changes?submission_id='+case['submission_id']
        assert json.loads(request(change_route))['editable']
        with pytest.raises(HTTPError) as denied_changes:
            request(change_route, cookie=other_token)
        assert denied_changes.value.code == 403
        with pytest.raises(HTTPError) as denied:
            request(route,cookie=other_token)
        assert denied.value.code==403
        mark = dict(request_id='read-once',question_id=question_id)
        assert request(route+'/read',mark)==request(route+'/read',mark)
        lookup = route+'/read?request_id=read-once'
        assert json.loads(request(lookup))=={'recorded':True}
        assert json.loads(request(lookup,cookie=other_token))=={'recorded':False}
        assert stages()[-1]=='READ'
        assert not workflow.inspect(ADMIN)['assignments']
        request(route+'/answers',dict(request_id='reply',question_id=question_id,
            expected_request_version=case['request_version'],answer_type='ACCEPT_OPTION',option_id=option))
        assert stages()[-2:]==['READ','ANSWERED']
        assert not workflow.inspect(ADMIN)['assignments']
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_cloud_policy_workbench_blocks_candidate_and_permits_rollback(scenario):
    from fit_model.agent_model import DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL
    from fit_model.coordination.models import DeepSeekCoordinator

    workflow, _, _, _, path = scenario
    payload = dict(request_id='candidate',policy_version=CANDIDATE,expected_policy_version=STABLE,
                   reviewed=True,evidence_ref='LOCAL-REPLAY',reason='验证策略切换')
    coordinator = DeepSeekCoordinator(workflow,ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,
        api_key='fixture-key',provider='deepseek'),daily_limit=1)
    runner = CoordinationRunner(workflow,coordinator,path)
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        route = f'http://127.0.0.1:{server.server_port}/coordination/policy-releases'

        def request(body=None, *, path=None):
            data = json.dumps(body).encode() if body else None
            url = route if path is None else f'http://127.0.0.1:{server.server_port}'+path
            with urlopen(Request(url,data=data,headers={'Content-Type':'application/json'}),timeout=5) as response:
                return json.load(response)

        try:
            assert request()['available_versions']==[STABLE]
            with pytest.raises(HTTPError) as denied:
                request(payload)
            assert denied.value.code in (400,422)
            assert request()['history']==[]
            workflow.release_coordination_policy(payload,ADMIN)  # Release through the simulated environment.
            assert request()['active_version']==CANDIDATE
            record=approve(workflow,submit(workflow,'TASK','candidate-only-target'))
            candidate=workflow.create_coordination_case(dict(request_id='candidate-case',submission_id=record['submission_id'],
                expected_request_version=record['version'],trigger='CONSTRAINT_CONFLICT',goal='核对旧策略恢复'),ADMIN)
            manual=workflow.coordination_control(dict(request_id='candidate-handoff',case_id=candidate['case_id'],
                expected_version=candidate['version'],action='HANDOFF',reason='人工复核'),ADMIN)
            detail_path='/coordination/cases/'+candidate['case_id']
            assert request(path=detail_path)['policy_available'] is False
            rollback = dict(payload,request_id='rollback-cloud',policy_version=STABLE,expected_policy_version=CANDIDATE)
            assert request(rollback)['version']==STABLE
            assert request()['active_version']==STABLE
            before=workflow.coordination_case_state(candidate['case_id'],ADMIN)
            with workflow.connect() as db:
                jobs_before=db.execute('SELECT COUNT(*) FROM coordination_jobs').fetchone()[0]
            with pytest.raises(HTTPError) as unsupported:
                request(dict(request_id='unsupported-resume',expected_version=manual['version'],reason='尝试恢复旧策略'),
                        path=detail_path+'/resume')
            assert unsupported.value.code==409
            assert json.load(unsupported.value)['code']=='COORDINATION_POLICY_UNAVAILABLE'
            assert workflow.coordination_case_state(candidate['case_id'],ADMIN)==before
            with workflow.connect() as db:
                assert db.execute('SELECT COUNT(*) FROM coordination_jobs').fetchone()[0]==jobs_before
            assert coordinator.budget_status()['calls_today']==0
        finally:
            server.shutdown()
            worker.join(timeout=2)


@pytest.mark.parametrize('paused',[False,True],ids=['worker-disabled','site-paused'])
def test_workbench_creates_manual_cases_when_automatic_coordination_cannot_run(scenario, paused):
    workflow, _, family, existing, path = scenario
    model = FakeModel()
    runner = CoordinationRunner(workflow,model,path) if paused else None
    if paused:
        workflow.set_coordination_pause(dict(request_id='site-pause',paused=True,reason='故障演练'),ADMIN)
    fresh = approve(workflow,workflow.submit_intake(dict(request_id='fallback-target',
        data=dict(task_data(), submitted_by='SELF', relationship='')),family['id'],'TASK'))
    reason = 'GLOBAL_PAUSE' if paused else 'COORDINATION_RUNTIME_UNAVAILABLE'
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}/coordination/'

        def request(route, body=None):
            data = json.dumps(body).encode() if body is not None else None
            headers = {'Content-Type':'application/json'}
            with urlopen(Request(base+route,data=data,headers=headers),timeout=5) as response:
                return json.load(response)

        try:
            assert request('budget')['worker_available'] is paused
            for request_id, submission, expected_case in (
                ('take-over-existing',existing,existing['case_id']),
                ('save-new',dict(submission_id=fresh['submission_id'],request_version=fresh['version']),None),
            ):
                body = dict(request_id=request_id,submission_id=submission['submission_id'],
                    expected_request_version=submission['request_version'],trigger='CONSTRAINT_CONFLICT',goal='人工核查服务条件')
                case = request('cases',body)
                if expected_case:
                    assert case['case_id']==expected_case
                    assert case['ownership_epoch']>existing['ownership_epoch']
                assert case['status']=='HANDED_OFF' and case['owner_mode']=='MANUAL'
                assert case['stop_reason']==reason and case['handoff_summary']['stop_reason']==reason
                assert request('cases',body)==case
                assert request('cases?request_id='+request_id)==dict(recorded=True,case_id=case['case_id'])
                route = 'cases/'+case['case_id']
                with pytest.raises(HTTPError) as failure:
                    request(route+'/resume',dict(request_id=request_id+'-resume',
                        expected_version=case['version'],reason='尝试恢复'))
                assert failure.value.code==(422 if paused else 503)
                assert request(route)['case']['owner_mode']=='MANUAL'
            with workflow.connect() as db:
                assert db.execute('SELECT status FROM coordination_jobs').fetchall()[0]['status']=='CANCELLED'
                assert db.execute('SELECT COUNT(*) FROM coordination_jobs').fetchone()[0]==1
                assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0]==0
            assert model.calls==0
            trial = workflow.simulate_request(dict(operation_id='manual-fallback-trial',
                submission_id=existing['submission_id'],expected_request_version=existing['request_version'],
                patch=dict(start='2026-10-28T11:00:00+08:00',end='2026-10-28T12:00:00+08:00')),ADMIN)
            assert trial['id']
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_workbench_receipts_are_scoped_to_the_action_and_operator(scenario):
    workflow, _, _, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    token, _ = workflow.login(dict(username='fixture-family',password='pass1234'))
    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}/coordination/'

        def request(route, *, body=None, key=None, cookie=None):
            url = base+route if key is None else base+route+'?'+urlencode({'request_id':key})
            data = json.dumps(body).encode() if body is not None else None
            headers = {'Content-Type':'application/json'}
            if cookie:
                headers['Cookie'] = 'care_session='+cookie
            with urlopen(Request(url,data=data,headers=headers),timeout=5) as response:
                return json.load(response)

        try:
            assert request('cases',key='unknown')=={'recorded':False}
            assert request('cases',key='create-case')==dict(recorded=True,case_id=case['case_id'])
            assert request('settings',key='create-case')=={'recorded':False}
            with pytest.raises(HTTPError) as wrong_actor:
                request('cases',key='create-case',cookie=token)
            assert wrong_actor.value.code==403
            with pytest.raises(HTTPError) as bad_key:
                request('cases',key='')
            assert bad_key.value.code==422
            paused = dict(request_id='settings-write',paused=True,reason='验证暂停回执')
            assert request('settings',body=paused)=={'paused':True}
            assert request('settings',key='settings-write')=={'recorded':True}
            assert request('policy-releases',key='settings-write')=={'recorded':False}
            release = dict(request_id='release-write',policy_version=CANDIDATE,expected_policy_version=STABLE,
                           reviewed=True,evidence_ref='LOCAL-REPLAY',reason='验证发布回执')
            assert request('policy-releases',body=release)['version']==CANDIDATE
            assert request('policy-releases',key='release-write')=={'recorded':True}
            assert request('cases',key='release-write')=={'recorded':False}
            control = dict(request_id='control-write',expected_version=state(workflow,case)['version'],reason='验证个案操作')
            assert request('cases/'+case['case_id']+'/close',body=control)['status']=='CLOSED'
            assert request('cases',key='control-write')=={'recorded':False}
            assert request('cases',key='create-case')==dict(recorded=True,case_id=case['case_id'])
        finally:
            server.shutdown()
            worker.join(timeout=2)


@pytest.mark.parametrize('blocked_by', ['daily_limit', 'circuit'])
def test_unavailable_model_routes_new_cases_to_staff_without_next_day_restart(scenario, blocked_by):
    from fit_model.agent_model import DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL
    from fit_model.coordination.models import DeepSeekCoordinator

    workflow, clock, family, case, path = scenario
    workflow.coordination_control(dict(request_id='close-fixture', case_id=case['case_id'], expected_version=case['version'],
        action='CLOSE', reason='独立测试预算个案'), ADMIN)
    records = [approve(workflow,workflow.submit_intake(dict(request_id=f'budget-task-{index}',
        data=dict(task_data(), submitted_by='SELF', relationship='')),family['id'],'TASK')) for index in range(2)]

    def unexpected_call(*args, **kwargs):
        pytest.fail('预算转人工不应发起外部调用')

    coordinator = DeepSeekCoordinator(workflow,ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,
        api_key='fixture-key',provider='deepseek'),daily_limit=5,opener=unexpected_call)
    runner = CoordinationRunner(workflow,coordinator,path)
    day = clock[0].date().isoformat()
    with workflow.connect() as db:
        db.executemany('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',
            [(f'fixture-{i}','fixture','fixture',day,'OK',workflow.now(),'{}') for i in range(4)])
    warning = coordinator.budget_status()
    assert warning['warning_80_percent'] and warning['can_start_case']

    with workflow.connect() as db:
        if blocked_by=='daily_limit':
            db.execute('INSERT INTO model_calls VALUES(?,?,?,?,?,?,?)',
                       ('fixture-last','fixture','fixture',day,'OK',workflow.now(),'{}'))
        else:
            db.execute("UPDATE model_calls SET status='PROVIDER_UNAVAILABLE' WHERE id<>'fixture-0'")
        workflow._emit_coordination_trigger(db,records[0],'DECLINED','fixture-decline','fixture-proposal')
    reason = 'MODEL_BUDGET_EXHAUSTED' if blocked_by=='daily_limit' else 'MODEL_CIRCUIT_OPEN'
    assert runner.run_once()
    auto, = workflow.coordination_case_list(ADMIN,status='HANDED_OFF')['cases']
    assert auto['stop_reason']==reason and auto['submission_id']==records[0]['submission_id']

    with ThreadingHTTPServer(('127.0.0.1',0),handler(workflow.runs,workflow,runner)) as server:
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        base = f'http://127.0.0.1:{server.server_port}/coordination/cases'

        def post(url, payload):
            with urlopen(Request(url,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json'}),timeout=5) as response:
                return json.load(response)

        try:
            manual = post(base,dict(request_id='budget-manual-create',submission_id=records[1]['submission_id'],
                expected_request_version=records[1]['version'],trigger='CONSTRAINT_CONFLICT',goal='站点人工核对'))
            assert manual['status']=='HANDED_OFF' and manual['stop_reason']==reason
            with pytest.raises(HTTPError) as error:
                post(base+'/'+manual['case_id']+'/resume',dict(request_id='try-resume',expected_version=manual['version'],reason='恢复演练'))
            assert error.value.code==429
        finally:
            server.shutdown()
            worker.join(timeout=2)

    draft = workflow.save_request_change(dict(request_id='manual-business-continues',submission_id=records[1]['submission_id'],
        expected_request_version=records[1]['version'],patch=dict(start='2026-10-28T13:00:00+08:00',end='2026-10-28T14:00:00+08:00'),
        source_ref='实际人工核对'), ADMIN)
    assert draft['status']=='DRAFT'
    clock[0] += timedelta(days=1)
    assert coordinator.budget_status()['can_start_case'] and not runner.run_once()
    assert len(workflow.coordination_case_list(ADMIN,status='HANDED_OFF')['cases'])==2
    with workflow.connect() as db:
        assert not db.execute("SELECT 1 FROM coordination_jobs WHERE case_id IN (?,?)",
                              (auto['case_id'],manual['case_id'])).fetchone()


def test_staff_attestation_preserves_reply_source_and_creates_only_draft(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    assert runner.run_once()
    question_id, option = available_option(workflow,case)
    payload = dict(request_id='verified-reply',case_id=case['case_id'],question_id=question_id,
                   expected_request_version=case['request_version'],answer_type='ACCEPT_OPTION',option_id=option,
                   channel='PHONE',source='SELF',respondent='测试老人',reply='十一点可以考虑',
                   evidence_ref='站点测试电话记录',identity_verified=True)
    with pytest.raises(WorkflowError,match='permission'):
        workflow.answer_coordination_question(payload,family['id'],staff_recorded=True)
    with pytest.raises(InputError,match='核实'):
        workflow.answer_coordination_question(dict(payload,identity_verified=False),ADMIN,staff_recorded=True)
    reply = workflow.answer_coordination_question(payload,ADMIN,staff_recorded=True)
    assert workflow.answer_coordination_question(payload,ADMIN,staff_recorded=True)==reply
    question = workflow.coordination_case_state(case['case_id'],ADMIN)['questions'][0]
    assert question['receipts'][-1]['stage']=='VERIFIED_REPLY'
    assert question['receipts'][-1]['channel']=='PHONE'
    assert question['answer']['recorded_by']==ADMIN
    assert question['answer']['raw']==payload['reply']
    assert 'answer' not in workflow.coordination_case_state(case['case_id'],family['id'])['questions'][0]
    assert runner.run_once()
    change = workflow.request_change_state(state(workflow,case)['pending_change_id'],ADMIN)
    assert change['status']=='DRAFT'
    assert not workflow.inspect(ADMIN)['assignments']


def test_policy_release_and_rollback_preserve_waiting_case_version(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, family, stable_case, path = scenario

    class VersionRecorder(FakeModel):
        def __init__(self):
            super().__init__()
            self.versions = []

        def decide(self, context, allowed, budget=None):
            self.versions.append((budget['policy_version'],budget['prompt_version']))
            return super().decide(context,allowed,budget)

    model = VersionRecorder()
    runner = CoordinationRunner(workflow,model,path)
    assert runner.run_once()
    assert {version for version,_ in model.versions}=={STABLE}

    def create(w, key):
        target = w.submit_intake(dict(request_id=key,data=dict(task_data(),submitted_by='SELF',relationship='')),
                                 family['id'],'TASK')
        approved = approve(w,target)
        return w.create_coordination_case(dict(request_id='create-'+key,submission_id=target['submission_id'],
            expected_request_version=approved['version'],trigger='CONSTRAINT_CONFLICT',goal='比较可行服务时段'),ADMIN)

    publish = dict(request_id='publish-candidate',policy_version=CANDIDATE,expected_policy_version=STABLE,
                   reviewed=True,evidence_ref='FIXTURE-EVAL',reason='核对隔离测试证据')
    with pytest.raises(WorkflowError,match='permission'):
        workflow.release_coordination_policy(publish,family['id'])
    with pytest.raises(InputError,match='评估证据'):
        workflow.release_coordination_policy(dict(publish,reviewed=False),ADMIN)
    released = workflow.release_coordination_policy(publish,ADMIN)
    assert released['budgets']['decisions_per_case']==18
    assert released['budgets']['questions_per_case']==6
    assert workflow.release_coordination_policy(publish,ADMIN)==released
    candidate_case = create(workflow,'candidate')
    assert candidate_case['policy_version']==CANDIDATE
    assert runner.run_once() and state(workflow,candidate_case)['status']=='WAITING_USER'
    restored = Workflow(workflow.path,clock=lambda:clock[0],automatic_travel=False)
    assert restored.coordination_policy_releases(ADMIN)['active_version']==CANDIDATE
    assert state(restored,stable_case)['policy_version']==STABLE
    assert state(restored,candidate_case)['policy_version']==CANDIDATE
    rollback = dict(publish,request_id='rollback',policy_version=STABLE,expected_policy_version=CANDIDATE,
                    reason='恢复上个稳定版本')
    restored.release_coordination_policy(rollback,ADMIN)
    with pytest.raises(WorkflowError) as stale:
        restored.release_coordination_policy(dict(rollback,request_id='stale-release'),ADMIN)
    assert stale.value.code=='VERSION_CONFLICT'
    history = restored.coordination_policy_releases(ADMIN)
    assert history['active_version']==STABLE
    assert [(row['version'],row['status'],row['reviewed_by']) for row in history['history']]==[
        (STABLE,'ACTIVE',ADMIN),(CANDIDATE,'SUPERSEDED',ADMIN)]
    with restored.connect() as db:
        audit = db.execute("SELECT body FROM workflow_audit WHERE action='coordination_policy_released' ORDER BY id").fetchall()
    assert [json.loads(row['body'])['version'] for row in audit]==[CANDIDATE,STABLE]
    qid, option = available_option(restored,candidate_case)
    restored.answer_coordination_question(dict(request_id='accept-candidate',question_id=qid,
        expected_request_version=candidate_case['request_version'],answer_type='ACCEPT_OPTION',option_id=option),
        family['id'])
    restarted = CoordinationRunner(restored,model,path)
    assert restarted.run_once()
    candidate = state(restored,candidate_case)
    assert model.versions[-1]==(CANDIDATE,candidate_case['prompt_version'])
    assert candidate['pending_change_id'] and candidate['status']=='WAITING_STAFF'
    assert not restored.inspect(ADMIN)['assignments']
    assert create(restored,'after-rollback')['policy_version']==STABLE


def test_expired_job_can_be_reclaimed_by_only_one_worker_and_old_lease_cannot_write(scenario):
    workflow, clock, _, case, _ = scenario
    first = workflow._claim_coordination_job()
    clock[0] = timestamp(first['lease_until'])
    another = Workflow(workflow.path,clock=lambda:clock[0],automatic_travel=False)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda instance:instance._claim_coordination_job(),(workflow,another)))
    current, = [result for result in results if result]
    assert current['id']==first['id'] and current['lease_owner']!=first['lease_owner']
    with workflow.connect() as db:
        with pytest.raises(WorkflowError) as denied:
            workflow._verify_coordination_lease(db,first)
        assert denied.value.code=='OWNERSHIP_CHANGED'
        assert workflow._verify_coordination_lease(db,current)['case_id']==case['case_id']
        assert db.execute('SELECT COUNT(*) FROM coordination_jobs').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM tool_operations').fetchone()[0]==0


def test_model_response_is_discarded_after_snapshot_revision_changes(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, _, case, path = scenario
    requested, ready = Event(), Event()

    class DelayedModel(FakeModel):
        def decide(self, context, allowed, budget=None):
            requested.set()
            assert ready.wait(10)
            return super().decide(context,allowed,budget)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(CoordinationRunner(workflow,DelayedModel(),path).run_once)
        try:
            assert requested.wait(10)
            workflow.set_travel(dict(request_id='updated-route',expected_revision=workflow.inspect(ADMIN)['revision'],
                **{'from':'测试站','to':'测试住所'},minutes=25,both=True,verified=True,evidence_ref='UPDATED'),ADMIN)
        finally:
            ready.set()
        assert future.result(timeout=10)
    failed = state(workflow,case)
    assert failed['status']=='HANDED_OFF' and failed['stop_reason']=='VERSION_CONFLICT'
    with workflow.connect() as db:
        for table in ('tool_operations','coordination_questions','request_changes','assignments'):
            assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]==0


def test_preferred_worker_conflict_automatically_offers_both_tradeoffs(tmp_path):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    clock = [timestamp(NOW)]
    workflow = Workflow(tmp_path/'preferences.sqlite3',clock=lambda:clock[0],automatic_travel=False)
    setup(workflow)
    preferred = dict(worker_data(),name='王阿姨',availability=[
        dict(start='2026-10-28T13:00:00+08:00',end='2026-10-28T17:00:00+08:00')])
    caregiver = workflow.create_account(dict(username='preferred-caregiver',password='pass1234'),'CAREGIVER')
    worker = workflow.submit_intake(dict(request_id='preferred',data=preferred),caregiver['id'],'WORKER')
    approve(workflow,worker)
    approve(workflow,submit(workflow,key='alternate'))
    family = workflow.create_account(dict(username='preferred-family',password='pass1234'),'FAMILY')
    target = workflow.submit_intake(dict(request_id='target',data=dict(task_data(),submitted_by='SELF',
                                                                      relationship='',phone='13800138010')),
                                   family['id'],'TASK')
    workflow.set_travel(dict(request_id='route',expected_revision=workflow.inspect(ADMIN)['revision'],
                             **{'from':'测试站','to':'测试住所'},minutes=20,both=True,verified=True,
                             evidence_ref='FIXTURE'),ADMIN)
    approved = workflow.review_intake(dict(request_id='review-preference',submission_id=target['submission_id'],
        expected_revision=workflow.inspect(ADMIN)['revision'],expected_version=target['version'],
        decision='APPROVE',review_mode='DECISION_ONLY',preferred_worker_id=worker['entity_id'],
        preferred_worker_evidence='提交人确认上午优先考虑王阿姨'),ADMIN)
    assert approved['automation']['status']=='PROPOSED'
    runner = CoordinationRunner(workflow,FakeModel(),tmp_path/'checkpoints.sqlite3')
    assert runner.run_once()
    cases = workflow.coordination_case_list(family['id'])['cases']
    assert len(cases)==1 and cases[0]['trigger']=='PREFERRED_WORKER_UNAVAILABLE'
    case = cases[0]
    question = workflow.coordination_case_state(case['case_id'],family['id'])['questions'][0]
    assert {item['keeps_preferred_worker'] for item in question['options']}=={True,False}
    assert any(ref.startswith('AVAILABILITY:') for ref in question['fact_refs'])
    assert all(not item['reserved'] for item in question['options'])
    assert not workflow.inspect(ADMIN)['assignments']

    def answer(question, key, kind, **values):
        workflow.answer_coordination_question(dict(request_id=key,question_id=question['question_id'],
            expected_request_version=case['request_version'],answer_type=kind,**values),family['id'])
        assert runner.run_once()
        return workflow.coordination_case_state(case['case_id'],family['id'])['questions'][-1]

    clarification = answer(question,'condition','CONDITIONAL',reply='下午可以，但三点前结束')
    assert clarification['latest_end_hint']=='2026-10-28T15:00:00+08:00'
    revised = answer(clarification,'window','TIME_WINDOW',earliest_start='2026-10-28T13:00:00+08:00',
                     latest_end='2026-10-28T15:00:00+08:00')
    chosen, = revised['options']
    assert chosen['keeps_preferred_worker'] and timestamp(chosen['end'])<=timestamp(clarification['latest_end_hint'])
    answer(revised,'accept-preferred','ACCEPT_OPTION',option_id=chosen['option_id'])
    change_id = state(workflow,case)['pending_change_id']
    submitted = workflow.submit_request_change(dict(request_id='submit-change',change_id=change_id,
        expected_version=1,declaration=True,source='SELF',evidence_ref='确认下午服务并提交站点'),family['id'])
    workflow.review_request_change(dict(request_id='approve-change',change_id=change_id,
        expected_version=submitted['version'],decision='APPROVE',reason='现场复核时段',valid_until=UNTIL),ADMIN)
    assert runner.run_once() and state(workflow,case)['status']=='READY_FOR_WORKFLOW'
    fresh, = workflow._recover_task_automation()
    proposal_id = fresh['automation']['proposal_id']
    proposal = next(item['result'] for item in workflow.inspect(ADMIN)['proposals'] if item['proposal_id']==proposal_id)
    planned, = proposal['assignments']
    assert planned['roles'][0]['worker_id']==worker['entity_id']
    confirmation = dict(proposal_id=proposal_id,proposal_version=proposal['proposal_version'],
                        task_id=target['entity_id'],mode='SELF',decision='ACCEPT',valid_until=proposal['expires_at'])
    workflow.confirm(dict(confirmation,request_id='confirm-elder',kind='ELDER',person_id=target['elder_id'],
                          confirmation_source='PHONE',confirmation_note='本人明确确认新方案'),ADMIN)
    workflow._process_confirmation_jobs()
    assert not workflow.inspect(ADMIN)['assignments']
    workflow.confirm(dict(confirmation,request_id='confirm-worker',kind='WORKER',person_id=worker['entity_id'],
                          confirmation_source='ONLINE',confirmation_note='明确同意新安排'),caregiver['id'])
    workflow._process_confirmation_jobs()
    assignment, = workflow.inspect(ADMIN)['assignments']
    assert assignment['status']=='COMMITTED'
    service = finish((workflow,clock,caregiver,None,assignment))
    done = workflow.complete_service(reply(service,clock),ADMIN)
    assert done['closure_status']=='CONFIRMED'
    next_data = dict(task_data(),submitted_by='SELF',relationship='',phone='13800138010',
                     start='2026-10-29T09:00:00+08:00',end='2026-10-29T10:00:00+08:00')
    next_request = workflow.submit_intake(dict(request_id='next-request',data=next_data),family['id'],'TASK',
                                          elder_id=target['elder_id'])
    approve(workflow,next_request)

    def calculate():
        return workflow.recompute(dict(task_id=next_request['entity_id']),ADMIN)['result']

    def samples():
        result = calculate()
        return next(item['sample_counts'] for item in result['roles'][0]['independent']
                    if item['worker_id']==worker['entity_id'])

    before = samples()
    before_run = calculate()['run_id']
    feedback_sequences = []
    for source, actor in [('SELF',ADMIN),('WORKER',caregiver['id'])]:
        record = workflow.submit_service_feedback(dict(request_id='feedback-'+source,service_id=done['service_id'],
            expected_version=done['version'],worker_id=worker['entity_id'],source=source,answer='YES',
            question_version='1',channel='PHONE',respondent='测试老人',occurred_at=clock[0].isoformat(),
            note='愿意继续同类服务'),actor)
        workflow.review_service_feedback(dict(request_id='verify-'+source,feedback_id=record['id'],expected_version=1,
            decision='VERIFY',identity_verified=True,basis='核实答复人和继续服务意愿'),ADMIN)
        saved_feedback = workflow.inspect(ADMIN)['feedback']['evidence'][-1]
        feedback_sequences.append(('feedback',saved_feedback['sequence'],source))
    review = dict(request_id='fulfillment',service_id=done['service_id'],worker_id=worker['entity_id'],
        version=1,outcome='SUCCESS',standard_version='DEMO-STANDARD',reason='已按约完成并复核',
        evidence_ref='FIXTURE-FULFILLMENT')
    initial = workflow.evidence_record(review,ADMIN,'fulfillment')['record']
    assert samples()==before
    assert workflow.publish(dict(request_id='publish'),ADMIN)['count']==3
    after = samples()
    assert all(after[key]==before[key]+1 for key in ('elder','worker_pair','L'))
    published_run = calculate()['run_id']
    sequence = initial['sequence_id']
    workflow.evidence_record(dict(review,request_id='revise-fulfillment',version=2,
                                  outcome='ATTRIBUTABLE_FAILURE',evidence_ref='FIXTURE-REVISION'),ADMIN,'fulfillment')
    assert calculate()['run_id']==published_run
    workflow.publish(dict(request_id='publish-revision'),ADMIN)
    revised_run = calculate()['run_id']
    workflow.revoke_evidence(dict(request_id='revoke-fulfillment',sequence=sequence,expected_version=2,
                                  kind='fulfillment',reason='复核后撤销测试证据'),ADMIN)
    assert calculate()['run_id']==revised_run
    workflow.publish(dict(request_id='publish-revocation'),ADMIN)
    revoked_run = calculate()['run_id']
    report = measure_closure(workflow,
        publication_runs=[(before_run,published_run,*key,None,1)
                          for key in [*feedback_sequences,('fulfillment',sequence,None)]],
        revision_runs=[
            (published_run,revised_run,'fulfillment',sequence,None,1,2),
            (revised_run,revoked_run,'fulfillment',sequence,None,2,None),
        ])
    counts = {key:(item['count'],item['denominator']) for key,item in report.items() if isinstance(item,dict)}
    assert counts==dict(execution=(1,1),completion_review=(1,1),feedback_review=(2,2),
                        publication_use=(3,3),revision_propagation=(2,2))
    assert report['feedback_skipped']==0
    assert workflow.runs.replay(published_run)['identical']
    (tmp_path/'closure-measurement.json').write_text(json.dumps({
        'scenario':'preferred-caregiver-availability', 'source':'synthetic-local-workflow',
        'database':workflow.path,
        'runs':dict(before=before_run,after_publication=published_run,
                    after_revision=revised_run,after_revocation=revoked_run),
        'metrics':report,
    },ensure_ascii=False,indent=2),encoding='utf-8')


def test_resource_update_after_trial_rejects_old_option(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario
    runner = CoordinationRunner(workflow,FakeModel(),path)
    assert runner.run_once()
    qid, option = available_option(workflow,case)
    workflow.set_travel(dict(request_id='resource-update',expected_revision=workflow.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},minutes=30,both=True,verified=True,evidence_ref='RESOURCE-UPDATE'),ADMIN)
    workflow.answer_coordination_question(dict(request_id='accept-stale-option',question_id=qid,
        expected_request_version=case['request_version'],answer_type='ACCEPT_OPTION',option_id=option),family['id'])
    assert runner.run_once()
    failed = state(workflow,case)
    assert failed['status']=='HANDED_OFF' and failed['stop_reason']=='STALE_SIMULATION'
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM coordination_answers').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM assignments').fetchone()[0]==0


def test_no_feasible_trial_routes_to_staff_without_sending_question(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario

    class NoFeasibleOption:
        def decide(self, context, allowed, budget=None):
            if context['results']:
                assert context['results'][-1]['result']['options']==[]
                return dict(tool='handoff_to_staff',args=dict(reason_code='NO_FEASIBLE_OPTION'))
            return dict(tool='simulate_request',args=dict(patch=dict(
                start='2026-10-28T20:00:00+08:00',end='2026-10-28T21:00:00+08:00')))

    assert CoordinationRunner(workflow,NoFeasibleOption(),path).run_once()
    visible = workflow.coordination_case_state(case['case_id'],family['id'])
    assert visible['case']['status']=='HANDED_OFF' and visible['case']['stop_reason']=='NO_FEASIBLE_OPTION'
    assert visible['questions']==[] and not workflow.inspect(ADMIN)['assignments']
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM simulations').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==0


def test_unavailable_inbox_records_failed_delivery_before_handoff(scenario):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, path = scenario

    class AskUnlinkedCaregiver(FakeModel):
        def decide(self, context, allowed, budget=None):
            action = super().decide(context, allowed, budget)
            if action['tool']=='ask_coordination_question':
                action['args']['recipient'] = 'SELECTED_CAREGIVER'
            return action

    assert CoordinationRunner(workflow, AskUnlinkedCaregiver(), path).run_once()
    staff = workflow.coordination_case_state(case['case_id'], ADMIN)
    assert staff['case']['stop_reason']=='IN_APP_DELIVERY_FAILED'
    assert staff['staff_summary']['delivery_failures'][0]['stage']=='FAILED'
    assert not staff['questions']
    assert not workflow.coordination_case_state(case['case_id'], family['id'])['questions']


def test_shutdown_backup_recovers_waiting_case_and_preserves_receipts(scenario, monkeypatch):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, clock, family, case, path = scenario
    assert CoordinationRunner(workflow,FakeModel(),path).run_once()
    before = workflow.coordination_case_state(case['case_id'],family['id'])
    qid, option = available_option(workflow,case)
    monkeypatch.setattr(backup, 'PROJECT', path.parent)
    manifest_path = backup.backup_coordination(workflow.path, path, path.parent/'audit')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    assert manifest['batch_id'] == manifest_path.parent.name
    assert manifest['databases']['business']['inventory']['key_rows']['coordination_cases']==1
    assert manifest['databases']['checkpoints']['inventory']['key_rows']['checkpoints']>0
    unchanged = backup.preview_restore(manifest_path,workflow.path)
    assert all(row['current_only_or_changed']==0 for row in unchanged['tables'].values())
    assert unchanged['current_audit_date_range']==dict(first_utc=None,last_utc=None)
    destination = path.parent/'audit'/'restored'
    assert backup.restore_coordination(manifest_path, destination) == destination
    business_copy = destination/'business.sqlite3'
    checkpoint_copy = destination/'business-checkpoints.sqlite3'
    with pytest.raises(ValueError, match='新的隔离目录'):
        backup.restore_coordination(manifest_path, destination)
    with pytest.raises(ValueError, match='输出目录'):
        backup.restore_coordination(manifest_path, path.parent/'outside-isolation')

    saved_checkpoint = manifest_path.parent/'checkpoints.sqlite3'
    original_checkpoint = saved_checkpoint.read_bytes()
    saved_checkpoint.write_bytes(original_checkpoint + b'damaged')
    damaged_destination = destination.with_name('damaged-restore')
    try:
        with pytest.raises(ValueError, match='checkpoints 备份 SHA-256 不匹配'):
            backup.restore_coordination(manifest_path, damaged_destination)
        with pytest.raises(ValueError, match='checkpoints 备份 SHA-256 不匹配'):
            backup.preview_restore(manifest_path,workflow.path)
    finally:
        saved_checkpoint.write_bytes(original_checkpoint)
    assert not damaged_destination.exists() and not list(destination.parent.glob('.restore-*'))
    restored = Workflow(business_copy,clock=lambda:clock[0],automatic_travel=False)
    assert restored.coordination_case_state(case['case_id'],family['id'])==before
    restored.answer_coordination_question(dict(request_id='restored-reply',question_id=qid,
        expected_request_version=case['request_version'],answer_type='ACCEPT_OPTION',option_id=option),family['id'])
    assert CoordinationRunner(restored,FakeModel(),checkpoint_copy).run_once()
    assert state(restored,case)['status']=='WAITING_STAFF'
    assert state(workflow,case)['status']=='WAITING_USER'
    with restored.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM coordination_answers').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM assignments').fetchone()[0]==0

    clock[0] += timedelta(seconds=20)
    workflow.answer_coordination_question(dict(request_id='after-backup',question_id=qid,
        expected_request_version=case['request_version'],answer_type='CONDITIONAL',reply='尚未同意，请先核对时段'),family['id'])
    assert CoordinationRunner(workflow,FakeModel(),path).run_once()
    current_bytes = Path(workflow.path).read_bytes()
    changes = backup.preview_restore(manifest_path,workflow.path)
    assert changes['status']=='REVIEW_ONLY'
    assert changes['tables']['coordination_answers']==dict(current_rows=1,backup_rows=0,current_only_or_changed=1)
    assert changes['tables']['coordination_cases']==dict(current_rows=1,backup_rows=1,current_only_or_changed=1)
    assert changes['current_audit_date_range']==dict(first_utc='2026-10-27T00:00:20.000Z',last_utc='2026-10-27T00:00:20.000Z')
    assert '尚未同意' not in json.dumps(changes,ensure_ascii=False) and case['case_id'] not in json.dumps(changes)
    assert Path(workflow.path).read_bytes()==current_bytes
    other_site = path.parent/'other-site.sqlite3'
    with sqlite3.connect(other_site) as db:
        db.execute('CREATE TABLE workflow_state(id INTEGER PRIMARY KEY,snapshot TEXT)')
        db.execute('INSERT INTO workflow_state VALUES(1,?)',(json.dumps({'site_id':'OTHER_SYNTHETIC'}),))
    with pytest.raises(ValueError,match='属于同一站点'):
        backup.preview_restore(manifest_path,other_site)
    with pytest.raises(ValueError,match='business 数据库类型不符'):
        backup.backup_coordination(path,workflow.path,destination.parent)
