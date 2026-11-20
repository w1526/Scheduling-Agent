from unittest.mock import patch
from datetime import timedelta
import pytest
from fit_model.engine import InputError
from fit_model.workflow import WorkflowError
from fit_model.workflow import Workflow
from fit_model.engine import timestamp
from fit_model.agent_contracts import readiness
from tests.test_intake import w, setup, submit, ADMIN, NOW


def decision(w, record, **extra):
    return dict(request_id='decision-'+record['submission_id'], submission_id=record['submission_id'],
                expected_version=record['version'], expected_revision=w.inspect(ADMIN)['revision'],
                decision='APPROVE', review_mode='DECISION_ONLY', **extra)


def test_decision_only_automatically_plans_and_replay_is_idempotent(w):
    setup(w);record=submit(w,'TASK','task');payload=decision(w,record)
    with patch.object(w,'plan_with_travel',wraps=w.plan_with_travel) as plan:
        first=w.review_intake(payload,ADMIN)
        second=w.review_intake(payload,ADMIN)
        assert first==second
        assert plan.call_count==1
    state=w.inspect(ADMIN)
    assert first['status']=='APPROVED' and first['automation']['status']=='NO_SUGGESTION'
    assert len(state['proposals'])==1 and not state['assignments']
    assert state['proposals'][0]['result']['backend']=='CP_SAT'
    task=state['snapshot']['tasks'][0]['fit_input']['task']
    assert task['expression']=={} and task['review_mode']=='DECISION_ONLY'


@pytest.mark.parametrize(('failure_code','expected_reason'), [
    ('ACTIVE_SERVICE_REVIEW_REQUIRED', '超过预计结束时间'),
    ('EXISTING_ASSIGNMENT_REVIEW_REQUIRED', '复核正式安排'),
    ('MAP_UNAVAILABLE', '无法连接地图服务'),
    ('TEST_FAILURE', '联系站点管理员'),
])
def test_planning_failure_keeps_approval_and_can_retry(w, failure_code, expected_reason):
    setup(w);r=submit(w,'TASK','task')
    with patch.object(w,'plan_with_travel',side_effect=WorkflowError(failure_code,'PRIVATE_FIXTURE_DETAIL')):
        result=w.review_intake(decision(w,r),ADMIN)
    assert result['status']=='APPROVED'
    assert result['automation']['status']=='NEEDS_ATTENTION'
    failed,=w.inspect(ADMIN)['intake']
    assert expected_reason in failed['automation']['failure_reason']
    assert 'PRIVATE_FIXTURE_DETAIL' not in str(failed)
    assert not w._recover_task_automation()
    result=w.run_task_automation(dict(submission_id=r['submission_id']),ADMIN)
    assert result['automation']['status']=='NO_SUGGESTION'
    assert result['version']==failed['version']
    assert w.run_task_automation(dict(submission_id=r['submission_id']),ADMIN)==result
    state=w.inspect(ADMIN)
    assert 'failure_reason' not in state['intake'][0]['automation']
    assert len(state['proposals'])==1


@pytest.mark.parametrize('crash_point', ['queued', 'before_proposal', 'after_proposal'])
def test_approved_automation_recovers_after_restart(w, crash_point):
    class Interrupted(BaseException):
        pass

    w.automatic_travel = False
    setup(w)
    record = submit(w, 'TASK', 'task')
    original_plan = w.plan_with_travel

    def interrupted_plan(*args):
        if crash_point == 'after_proposal':
            original_plan(*args)
        raise Interrupted()

    with pytest.raises(Interrupted):
        if crash_point == 'queued':
            with patch.object(w, 'run_task_automation', side_effect=Interrupted):
                w.review_intake(decision(w, record), ADMIN)
        else:
            with patch.object(w, 'plan_with_travel', side_effect=interrupted_plan):
                w.review_intake(decision(w, record), ADMIN)

    before = w.inspect(ADMIN)
    assert before['intake'][0]['status'] == 'APPROVED'
    assert len(before['proposals']) == int(crash_point == 'after_proposal')
    clock = [timestamp(w.now())]
    restarted = Workflow(w.path, clock=lambda: clock[0], automatic_travel=False)
    if crash_point != 'queued':
        assert restarted._recover_task_automation() == []
        clock[0] += timedelta(minutes=3)
    recovered, = restarted._recover_task_automation()
    assert recovered['automation']['status'] == 'NO_SUGGESTION'
    after = restarted.inspect(ADMIN)
    assert len(after['proposals']) == 1 and not after['assignments']
    if before['proposals']:
        assert before['proposals'][0] == after['proposals'][0]
    assert restarted._recover_task_automation() == []


def test_return_requires_reason_and_never_schedules(w):
    setup(w);r=submit(w,'TASK','task');p=decision(w,r);p['decision']='RETURN'
    with pytest.raises(InputError):w.review_intake(p,ADMIN)
    p['reason']='请补充楼栋信息'
    assert w.review_intake(p,ADMIN)['status']=='RETURNED'
    assert not w.inspect(ADMIN)['proposals']


def test_time_pairs_are_sufficient_without_extra_question():
    fields=dict(service_type='LIFE_CARE',items=['协助进餐'],location='住所',contact_name='联系人',phone='13800138000',start='2026-10-28T09:00:00+08:00')
    result=readiness(dict(fields,duration_minutes=60),NOW)
    assert result['ready'] and result['intake_end']=='2026-10-28T10:00:00+08:00'
    result=readiness(dict(fields,end='2026-10-28T10:00:00+08:00'),NOW)
    assert result['ready'] and result['duration_minutes']==60
    assert not readiness(dict(fields,end='2026-10-28T08:00:00+08:00'),NOW)['ready']

@pytest.mark.parametrize('mode',['SELF','PROXY'])
def test_suggestion_still_needs_both_confirmations_before_commit(w,mode):
    from tests.test_intake import worker_data, task_data, approve, UNTIL
    w.automatic_travel=False
    setup(w)
    data=worker_data();data['base_location']='测试住所'
    worker=w.submit_intake(dict(request_id='worker',data=data),ADMIN,'WORKER');approve(w,worker)
    task=submit(w,'TASK','task')
    result=w.review_intake(decision(w,task),ADMIN)
    assert result['automation']['status']=='PROPOSED'
    proposal=w.inspect(ADMIN)['proposals'][-1]['result']
    assert proposal['backend']=='CP_SAT'
    commit=dict(commit_key='commit',proposal_id=proposal['proposal_id'],proposal_version=1)
    with pytest.raises(WorkflowError):w.commit(commit,ADMIN)
    base=dict(proposal_id=proposal['proposal_id'],proposal_version=1,task_id=task['entity_id'],decision='ACCEPT',valid_until=UNTIL,
              confirmation_source='PHONE',confirmation_note='已联系本人核实本次安排')
    w.confirm(dict(base,request_id='elder-confirm',kind='ELDER',person_id=task['elder_id'],mode=mode,
                   proxy_identity='代理人' if mode=='PROXY' else '',proxy_basis='已核实无法自行表达及授权' if mode=='PROXY' else ''),ADMIN)
    with pytest.raises(WorkflowError):w.commit(commit,ADMIN)
    w.confirm(dict(base,request_id='worker-confirm',kind='WORKER',person_id=worker['entity_id'],mode='SELF'),ADMIN)
    assert w.commit(commit,ADMIN)['status']=='COMMITTED'

from tests.test_agent import env, complete, submit as submit_agent


def test_return_reason_is_delivered_to_agent_and_revision_context(env):
    w,_,a,_,profile,s=env
    s=complete(w,a['id'],s)
    result=submit_agent(w,a['id'],s)
    record=w.inspect(ADMIN)['intake'][0]
    w.review_intake(dict(request_id='return',submission_id=record['submission_id'],expected_version=record['version'],
                         decision='RETURN',reason='请补充门牌号'),ADMIN)
    state=w.agent_session_state(s['session_id'],a['id'])
    assert any('请补充门牌号' in m['text'] for m in state['messages'] if m['role']=='ASSISTANT')
    revised=w.create_agent_session(dict(request_id='revise',elder_id=profile['elder_id'],revise_submission_id=record['submission_id']),a['id'])
    assert any('请补充门牌号' in m['text'] for m in revised['messages'])

def test_reviewed_request_hard_preference_schedules_before_consent(w):
    from tests.test_intake import worker_data, approve
    from tests.test_automatic_preferences import origin, requirement
    from fit_model.scheduling import admission_through
    from fit_model.engine import timestamp
    w.automatic_travel=False;setup(w)
    data=worker_data();data['base_location']='测试住所'
    worker=w.submit_intake(dict(request_id='worker',data=data),ADMIN,'WORKER')
    approve(w,worker,verified_traits={'SMOKING':'NON_SMOKER'},traits_verified=True)
    record=submit(w,'TASK','task');record.update(origin(requirement()))
    with w.connect() as db:w._store_intake(db,record)
    result=w.review_intake(decision(w,record),ADMIN)
    assert result['automation']['status']=='PROPOSED'
    state=w.inspect(ADMIN);entry=state['snapshot']['tasks'][0];task=entry['fit_input']['task'];role=task['roles'][0]
    assert task['expression']=={} and not state['assignments']
    start,end=map(timestamp,(task['time_window']['start'],task['time_window']['end']))
    assert admission_through(entry['fit_input']['workers'][0],task,role,start,end,timestamp(w.now()))=='INDEPENDENT'
    task['request_review']['valid_until']=task['time_window']['start']
    assert admission_through(entry['fit_input']['workers'][0],task,role,start,end,timestamp(w.now())) is None
