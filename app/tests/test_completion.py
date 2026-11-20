"""Completion closure from real intake, account consent and locked scheduling."""
from copy import deepcopy
from datetime import timedelta
import json
import pytest

from fit_model.agent_model import ChatModel
from fit_model.engine import InputError, timestamp
from fit_model.workflow import Workflow, WorkflowError
from tests.test_intake import NOW, setup, approve, worker_data, task_data

ADMIN = 'local-admin'


def prepare(root, proxy=False, family_account=False, agent_intake=False, demo_site=None):
    clock = [timestamp(NOW)]
    w = Workflow(root / 'completion.sqlite3', clock=lambda: clock[0], automatic_travel=False,
                 agent_model=ChatModel(endpoint='',model='',api_key=''))
    caregiver = w.create_account(dict(username='nurse', password='nurse-password1'))
    stranger = w.create_account(dict(username='other', password='other-password1'))
    worker = w.submit_intake(dict(request_id='worker', data=worker_data()), caregiver['id'], 'WORKER')
    task_actor, data = 'public-intake', task_data()
    if family_account:
        task_actor = w.create_account(dict(username='service-family',password='family-password1'),'FAMILY')['id']
        if proxy:
            data.update(submitted_by='FAMILY',relationship='家属',contact_name='测试代理')
        else:
            data.update(submitted_by='SELF',relationship='')
    if agent_intake:
        from tests.test_agent import complete, submit
        profile = w.create_elder_profile(dict(request_id='feedback-profile',name=data['elder_name'],submitted_by='SELF',
            contact_name=data['contact_name'],phone=data['phone'],location=data['location']),task_actor)
        session = w.create_agent_session(dict(request_id='feedback-session',elder_id=profile['elder_id']),task_actor)
        outcome = submit(w,task_actor,complete(w,task_actor,session))
        task = next(r for r in w.inspect(ADMIN)['intake'] if r['submission_id']==outcome['submission']['submission_id'])
    else:
        task = w.submit_intake(dict(request_id='task', data=data), task_actor, 'TASK')
    setup(w,**({'site_id':demo_site,'synthetic_demo':True} if demo_site else {}))
    approve(w, worker, confirmed_skill_groups=['DAILY'])
    opts = dict(expression_mode='PROXY', proxy_identity='测试代理', proxy_basis='已核实有效授权') if proxy else {}
    approve(w, task, **opts)
    w.set_travel(dict(request_id='route', expected_revision=w.inspect(ADMIN)['revision'], **{'from':'测试站', 'to':'测试住所'}, minutes=20, both=True, verified=True, evidence_ref='TEST_ROUTE'), ADMIN)
    p = w.plan(dict(request_id='plan'), ADMIN)
    a = p['assignments'][0]
    w.confirm(dict(request_id='elder', proposal_id=p['proposal_id'], proposal_version=1, task_id=a['task_id'], kind='ELDER', person_id=task['elder_id'], mode='PROXY' if proxy else 'SELF', proxy_identity='测试代理' if proxy else '', decision='ACCEPT', confirmation_source='PHONE', confirmation_note='核实本次安排并同意', valid_until=p['expires_at']), ADMIN)
    w.confirm(dict(request_id='nurse-consent', proposal_id=p['proposal_id'], proposal_version=1, task_id=a['task_id'], kind='WORKER', person_id=caregiver['worker_id'], mode='SELF', decision='ACCEPT', valid_until=p['expires_at']), caregiver['id'])
    a = w.commit(dict(commit_key='lock', proposal_id=p['proposal_id'], proposal_version=1), ADMIN)['assignments'][0]
    return w, clock, caregiver, stranger, a


def start(env):
    w, clock, nurse, _, a = env
    clock[0] = timestamp(a['start'])
    return w.event(dict(event_id='start', assignment_id=a['assignment_id'], expected_version=0, type='START', occurred_at=clock[0].isoformat()), nurse['id'])


def finish(env, completion='COMPLETE'):
    w, clock, nurse, _, a = env
    svc = start(env)
    clock[0] = timestamp(a['end'])
    return w.event(dict(event_id='finish', assignment_id=a['assignment_id'], expected_version=1, type='FINISH', occurred_at=clock[0].isoformat(), completion=completion, items=[] if completion=='NOT_COMPLETED' else svc['task']['items'], note='' if completion=='COMPLETE' else '老人临时不适，未全部完成'), nurse['id'])


def reply(svc, clock, **changes):
    return dict(dict(request_id='reply', service_id=svc['service_id'], expected_version=svc['version'], decision='CONFIRM', source='SELF', respondent='测试老人', channel='PHONE', occurred_at=clock[0].isoformat(), note='已联系本人核实所有项目完成', verified=True), **changes)


def test_intake_to_confirmed_completion_and_restart(tmp_path):
    env = prepare(tmp_path); w, clock, nurse, other, a = env
    svc = finish(env)
    assert svc['closure_status']=='PENDING_CONFIRMATION'
    assert svc['submitted_by']==nurse['id']
    assert w.caregiver_state(other['id'])['assignments']==[]
    before = w.inspect(ADMIN)
    assert [event['type'] for event in before['services'][0]['execution_events']] == ['START', 'FINISH']
    assert [event['service_version'] for event in before['services'][0]['execution_events']] == [1, 2]
    clock[0] += timedelta(days=1)
    assert w.inspect(ADMIN)['services']==before['services']  # no timeout success
    with pytest.raises(WorkflowError, match='服务安排版本'):
        w.complete_service(reply(svc, clock, assignment_version=0), ADMIN)
    payload = reply(svc, clock, assignment_version=a['assignment_version'])
    done = w.complete_service(payload, ADMIN)
    assert done['closure_status']=='CONFIRMED'
    assert w.complete_service(payload, ADMIN)==done
    with pytest.raises(WorkflowError):
        w.complete_service(dict(payload, note='changed content'), ADMIN)
    restored = Workflow(w.path, clock=lambda:clock[0]).caregiver_state(nurse['id'])['assignments'][0]
    assert restored['closure_status']=='CONFIRMED' and restored['service_version']==3
    assert restored['completion_history'][0]['note']==payload['note']
    assert done['completion_history'][0]['capture_method']=='ADMIN_RECORDED'
    assert done['completion_history'][0]['assignment_version']==a['assignment_version']
    with w.connect() as db:
        events = [json.loads(r[0]) for r in db.execute('SELECT body FROM service_events')]
    assert len(events)==3 and events[-1]['recorded_by']==ADMIN
    with pytest.raises(InputError):
        w.complete_service(dict(payload, request_id='duplicate', expected_version=3), ADMIN)


@pytest.mark.parametrize('completion', ['PARTIAL','NOT_COMPLETED'])
def test_incomplete_requires_admin_resolution_and_never_success(tmp_path, completion):
    env=prepare(tmp_path);w,clock,nurse,_,a=env;svc=finish(env,completion)
    assert svc['closure_status']=='NEEDS_REVIEW'
    for decision in ('CONFIRM','RESOLVE_COMPLETE'):
        with pytest.raises(InputError):w.complete_service(reply(svc,clock,decision=decision),ADMIN)
    done=w.complete_service(reply(svc,clock,decision='CLOSE_INCOMPLETE',source='ADMIN_REVIEW',respondent='站点负责人'),ADMIN)
    assert done['closure_status']=='CLOSED_INCOMPLETE' and done['completion']==completion
    data=dict(request_id='success',service_id=svc['service_id'],worker_id=nurse['worker_id'],version=1,outcome='SUCCESS',standard_version='TEST',reason='test',evidence_ref='TEST')
    with pytest.raises(InputError):w.evidence_record(data,ADMIN,'fulfillment')
    data.update(request_id='external',outcome='EXTERNAL_CAUSE')
    assert w.evidence_record(data,ADMIN,'fulfillment')['record']['settled']


def test_dispute_then_admin_resolution_retains_history(tmp_path):
    env=prepare(tmp_path);w,clock,*_=env;svc=finish(env)
    disputed=w.complete_service(reply(svc,clock,decision='DISPUTE',note='老人表示需要核对服务项目'),ADMIN)
    assert disputed['closure_status']=='NEEDS_REVIEW'
    with pytest.raises(InputError):w.complete_service(reply(disputed,clock,request_id='bypass'),ADMIN)
    done=w.complete_service(reply(disputed,clock,request_id='resolved',decision='RESOLVE_COMPLETE',note='重新联系老人逐项核对，确认全部完成'),ADMIN)
    assert done['closure_status']=='CONFIRMED' and len(done['completion_history'])==2


def test_proxy_eligibility_is_checked_at_confirmation_time(tmp_path):
    env=prepare(tmp_path,proxy=True);w,clock,*_=env;svc=finish(env)
    for changes in ({},dict(source='PROXY',respondent='wrong')):
        with pytest.raises(InputError):w.complete_service(reply(svc,clock,**changes),ADMIN)
    assert w.complete_service(reply(svc,clock,source='PROXY',respondent='测试代理'),ADMIN)['closure_status']=='CONFIRMED'


@pytest.mark.parametrize('changes', [dict(verified=False),dict(note=' '),dict(respondent=''),dict(channel='ONLINE'),dict(occurred_at='2026-10-28T08:00:00+08:00'),dict(occurred_at='2026-10-29T08:00:00+08:00'),dict(expected_version=0),dict(source='PROXY',respondent='测试代理')])
def test_invalid_confirmation_is_atomic(tmp_path, changes):
    env=prepare(tmp_path);w,clock,*_=env;svc=finish(env);before=w.inspect(ADMIN)
    with pytest.raises((InputError,WorkflowError)):w.complete_service(reply(svc,clock,**changes),ADMIN)
    assert w.inspect(ADMIN)==before


def test_permissions_and_finish_validation(tmp_path):
    env=prepare(tmp_path);w,clock,nurse,other,a=env
    clock[0]=timestamp(a['start'])
    payload=dict(event_id='wrong',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=clock[0].isoformat())
    with pytest.raises(WorkflowError):w.event(payload,other['id'])
    svc=start(env);clock[0]=timestamp(a['end'])
    end=dict(event_id='finish',assignment_id=a['assignment_id'],expected_version=1,type='FINISH',occurred_at=clock[0].isoformat(),completion='COMPLETE',items=svc['task']['items'])
    for changes in (dict(items=[]),dict(items=['invented']),dict(completion='NOT_COMPLETED'),dict(completion='PARTIAL',note=''),dict(occurred_at=(clock[0]+timedelta(minutes=1)).isoformat()),dict(expected_version=0)):
        with pytest.raises((InputError,WorkflowError)):w.event(dict(end,**changes),nurse['id'])
    for kind in ('EXCEPTION','PAUSE'):
        with pytest.raises(InputError):w.event(dict(end,type=kind),nurse['id'])
    ended=w.event(end,nurse['id']);assert w.event(end,nurse['id'])==ended
    for actor in (nurse['id'],other['id']):
        with pytest.raises(WorkflowError):w.complete_service(reply(ended,clock),actor)
    evidence=dict(request_id='success',service_id=ended['service_id'],worker_id=nurse['worker_id'],version=1,outcome='SUCCESS',standard_version='TEST',reason='test',evidence_ref='TEST')
    with pytest.raises(InputError):w.evidence_record(evidence,ADMIN,'fulfillment')
    fb=dict(evidence,source='SELF',answer='YES',question_version='1')
    with pytest.raises(InputError):w.evidence_record(fb,ADMIN,'feedback')


def test_unstarted_service_cannot_finish_or_confirm(tmp_path):
    env=prepare(tmp_path);w,clock,nurse,_,a=env
    with pytest.raises(InputError):w.event(dict(event_id='finish',assignment_id=a['assignment_id'],expected_version=0,type='FINISH',occurred_at=clock[0].isoformat(),completion='COMPLETE',items=[]),nurse['id'])
    with pytest.raises(InputError):w.complete_service(reply(dict(service_id='missing',version=0),clock),ADMIN)


def test_exception_after_submission_requires_admin_review(tmp_path):
    env=prepare(tmp_path);w,clock,_,_,a=env;svc=finish(env)
    svc=w.event(dict(event_id='exception',assignment_id=a['assignment_id'],expected_version=svc['version'],type='EXCEPTION',occurred_at=clock[0].isoformat(),facts='完工后发现需要核对的服务事实',responsible_person='测试负责人'),ADMIN)
    assert svc['closure_status']=='NEEDS_REVIEW'
    with pytest.raises(InputError):w.complete_service(reply(svc,clock),ADMIN)
    assert w.complete_service(reply(svc,clock,decision='RESOLVE_COMPLETE'),ADMIN)['closure_status']=='CONFIRMED'
