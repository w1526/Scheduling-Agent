from datetime import timedelta
import pytest
from fit_model.workflow import Workflow, WorkflowError
from fit_model.engine import timestamp
from examples.workflow_example import site_example
from tests.test_workflow import accept


@pytest.fixture
def env(tmp_path):
    clock=[timestamp('2026-10-23T10:00:00+08:00')]
    w=Workflow(tmp_path/'housekeeping.db',clock=lambda:clock[0],automatic_travel=False)
    w.import_snapshot(dict(request_id='seed',expected_revision=0,snapshot=site_example()),'local-admin')
    return w,clock


def test_closure_persists_history_and_excludes_both_solvers(env):
    w,_=env;p=w.plan(dict(request_id='plan'),'local-admin');tid=p['assignments'][0]['task_id']
    result=w.housekeeping(dict(request_id='close',task_id=tid,reason='结束测试需求'),'local-admin')
    assert result['closed_task_ids']==[tid]
    state=w.inspect('local-admin')
    assert next(e for e in state['snapshot']['tasks'] if e['fit_input']['task']['task_id']==tid)['closed']['reason']=='结束测试需求'
    assert state['proposals'][0]['status']=='INVALIDATED'
    for backend in ('EXACT_GRID','CP_SAT'):
        new=w.plan(dict(request_id=backend,backend=backend),'local-admin')
        assert tid not in {a['task_id'] for a in new['assignments']}
        assert tid not in {a['task_id'] for a in new['unassigned']}
    restarted=Workflow(w.path,clock=w.clock)
    assert next(e for e in restarted.inspect('local-admin')['snapshot']['tasks'] if e['fit_input']['task']['task_id']==tid)['closed']


def test_sweep_expires_only_uncommitted_demand_and_keeps_overdue_assignment(env):
    w,clock=env;p=w.plan(dict(request_id='plan'),'local-admin');accept(w,p)
    committed=w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),'local-admin')
    pending=w.plan(dict(request_id='pending'),'local-admin')
    clock[0]+=timedelta(days=3)
    result=w.housekeeping(dict(request_id='sweep'),'local-admin')
    assert pending['proposal_id'] in result['expired_proposal_ids']
    state=w.inspect('local-admin');assert all(a['status']=='COMMITTED' for a in state['assignments'])
    a=committed['assignments'][0]
    with pytest.raises(WorkflowError):w.housekeeping(dict(request_id='blocked',task_id=a['task_id'],reason='不能绕过正式安排'),'local-admin')
    w.cancel(dict(request_id='cancel',assignment_id=a['assignment_id'],reason='用户要求清理未执行测试安排'),'local-admin')
    result=w.housekeeping(dict(request_id='sweep2'),'local-admin');assert a['task_id'] in result['closed_task_ids']
    state=w.inspect('local-admin');saved=next(x for x in state['assignments'] if x['assignment_id']==a['assignment_id'])
    assert saved['status']=='CANCELLED' and saved['cancellation_reason']=='用户要求清理未执行测试安排'


def test_caregiver_cannot_close_demand(env):
    w,_=env;a=w.create_account(dict(username='worker',password='worker-password1'))
    with pytest.raises(WorkflowError) as e:w.housekeeping(dict(request_id='forbidden'),a['id'])
    assert e.value.status==403
