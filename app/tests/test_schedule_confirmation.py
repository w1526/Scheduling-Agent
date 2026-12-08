from datetime import timedelta
from email import message_from_bytes
from io import BytesIO
import json

import pytest

from examples.workflow_example import live_example
from fit_model.admission.intake import evidence
from fit_model.core.workflow_contracts import BUSINESS_WORKER, WorkflowError
from fit_model.matching.engine import canonical, timestamp
from fit_model.planner.scheduling import activities
from fit_model.server import handler
from fit_model.workflow import Workflow


ADMIN = 'local-admin'
NOW = '2026-10-23T15:00:00+08:00'


# 建立含排班草案、家庭和护工账号的测试站点。由 pytest 在请求 site 夹具的用例运行前调用。
@pytest.fixture
def site(tmp_path):
    clock = [timestamp(NOW)]
    # 供 Workflow.now 读取用例当前设定的时刻。
    workflow = Workflow(tmp_path/'schedule.sqlite3', clock=lambda: clock[0],
                        agent_model=object(), automatic_travel=False)
    family = workflow.create_account(dict(username='family', password='test-password1'), 'FAMILY')['id']
    stranger = workflow.create_account(dict(username='other', password='test-password1'), 'FAMILY')['id']
    snapshot = live_example(NOW)
    snapshot['tasks'] = snapshot['tasks'][:1]
    task = snapshot['tasks'][0]['fit_input']['task']
    task.update(review_mode='DECISION_ONLY', expression={}, items=['陪伴'], elder_name='测试老人')
    snapshot['workers']['LI']['name']='测试护工'
    for role in task['roles']:
        role.update(preferences=[], hard_preferences=[])
    workflow.import_snapshot(dict(request_id='snapshot', snapshot=snapshot, expected_revision=0), ADMIN)
    with workflow.connect() as db:
        workflow._store_intake(db, dict(submission_id='intake-demo', status='APPROVED', kind='TASK',
            entity_id=task['task_id'], elder_id=task['elder_id'], owner_account_id=family,
            version=2, reviews=[], submitted_at=NOW, updated_at=NOW,
            data=dict(submitted_by='SELF', contact_name='测试联系人', elder_name=task['elder_name'],
                      phone='13800138000', start=task['time_window']['start'], end=task['time_window']['end'],
                      duration_minutes=30, location=task['location'], service_type='COMPANIONSHIP',
                      items=task['items'], notes='')))
    draft = workflow.plan(dict(request_id='plan'), ADMIN)
    assignment, = draft['assignments']
    workers = {}
    for person in activities(assignment):
        wid = person['worker_id']
        workers[wid] = workflow.create_account(dict(username='worker-'+wid.lower(), password='test-password1',
                                                    worker_id=wid), actor=ADMIN)['id']
    reply = dict(proposal_id=draft['proposal_id'], proposal_version=draft['proposal_version'],
                 task_id=task['task_id'], decision='ACCEPT')
    return workflow, clock, family, stranger, workers, draft, reply


# 验证各方按任意顺序同意后仅生成一次正式安排。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('first', ['family', 'workers'])
def test_personal_replies_lock_once_after_everyone_accepts(site, first):
    workflow, _, family, stranger, workers, draft, reply = site
    invitation, = workflow.family_state(family)['pending_confirmations']
    assert invitation['proposal_id'] == draft['proposal_id'] and invitation['mode'] == 'SELF'
    assert workflow.family_state(stranger)['pending_confirmations'] == []
    with pytest.raises(WorkflowError) as denied:
        workflow.confirm(dict(reply, request_id='other'), stranger)
    assert denied.value.status == 403

    # 提交家庭端的排班答复。在 test_personal_replies_lock_once_after_everyone_accepts 的处理过程中使用。
    def family_replies():
        payload = dict(reply, request_id='family', person_id='forged', mode='PROXY')
        receipt = workflow.confirm(payload, family)
        assert receipt['mode'] == 'SELF' and receipt['person_id'] != 'forged'
        assert receipt['capture_method'] == 'FAMILY_ONLINE'
        assert workflow.confirm(payload, family) == receipt

    # 逐个提交各参与护工的排班答复。在 test_personal_replies_lock_once_after_everyone_accepts 的处理过程中使用。
    def workers_reply():
        for wid, actor in workers.items():
            invitation, = workflow.caregiver_state(actor)['pending_confirmations']
            assert invitation['proposal_id'] == draft['proposal_id']
            workflow.confirm(dict(reply, request_id=wid, kind='WORKER', person_id=wid, mode='SELF',
                                  valid_until=invitation['expires_at']), actor)

    steps = [family_replies, workers_reply] if first == 'family' else [workers_reply, family_replies]
    steps[0]()
    workflow._process_confirmation_jobs()
    assert workflow.family_state(family)['family_schedules'] == []
    steps[1]()
    workflow._process_confirmation_jobs()
    workflow._process_confirmation_jobs()
    family_state = workflow.family_state(family)
    assignment, = family_state['family_schedules']
    assert assignment['status'] == 'COMMITTED' and family_state['pending_confirmations'] == []
    assert workflow.family_state(stranger)['family_schedules'] == []
    for actor in workers.values():
        saved, = workflow.caregiver_state(actor)['assignments']
        assert saved['assignment_id'] == assignment['assignment_id']
    with workflow.connect() as db:
        formal, = db.execute('SELECT body FROM assignments').fetchall()
        assert json.loads(formal['body'])['confirmed_by'] == BUSINESS_WORKER


# 验证家庭拒绝或附条件时不能锁定草案。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('decision', ['DECLINE', 'CONDITIONAL'])
def test_family_refusal_or_condition_never_locks(site, decision):
    workflow, _, family, _, workers, _, reply = site
    for wid, actor in workers.items():
        invitation, = workflow.caregiver_state(actor)['pending_confirmations']
        workflow.confirm(dict(reply, request_id=wid, kind='WORKER', person_id=wid, mode='SELF',
                              valid_until=invitation['expires_at']), actor)
    receipt = workflow.confirm(dict(reply, request_id='family', decision=decision, condition='改时间'), family)
    workflow._process_confirmation_jobs()
    assert receipt['decision'] == decision
    assert workflow.family_state(family)['family_schedules'] == []


# 验证代理须获授权且不能答复已过期草案。由 pytest 收集并执行，使用 site 夹具。
def test_only_verified_proxy_can_reply_and_expired_draft_cannot_be_answered(site):
    workflow, clock, family, _, _, draft, reply = site
    with workflow.connect() as db:
        record = json.loads(db.execute("SELECT body FROM intake_submissions WHERE id='intake-demo'").fetchone()['body'])
        record['data']['submitted_by'] = 'FAMILY'
        workflow._store_intake(db, record)
    assert workflow.family_state(family)['pending_confirmations'] == []
    with pytest.raises(WorkflowError, match='授权代理'):
        workflow.confirm(dict(reply, request_id='unverified'), family)
    with workflow.connect() as db:
        _, snapshot = workflow.state(db)
        task = snapshot['tasks'][0]['fit_input']['task']
        until = (timestamp(draft['expires_at']) + timedelta(hours=1)).isoformat()
        task['expression'] = evidence(NOW,until,'identity',value='CANNOT_EXPRESS')
        task['proxy'] = evidence(NOW,until,'authority',value=True,identity='测试联系人',basis='已核实授权')
        db.execute('UPDATE workflow_state SET snapshot=?',(canonical(snapshot),))
    invitation, = workflow.family_state(family)['pending_confirmations']
    assert invitation['mode'] == 'PROXY'
    result = workflow.confirm(dict(reply, request_id='verified'), family)
    assert result['mode'] == 'PROXY' and result['proxy_identity'] == '测试联系人'
    clock[0] = timestamp(invitation['expires_at'])
    assert workflow.family_state(family)['pending_confirmations'] == []
    with pytest.raises(WorkflowError) as expired:
        workflow.confirm(dict(reply, request_id='late'), family)
    assert expired.value.code == 'EXPIRED_PROPOSAL'


# 验证家庭确认接口要求有效家庭会话。由 pytest 收集并执行，使用 site 夹具。
def test_family_http_route_requires_the_family_session(site):
    workflow, _, _, _, _, _, reply = site

    class LocalHandler(handler(workflow.runs,workflow)):
        # 以测试缓冲区替代网络输入输出。由 LocalHandler 初始化测试请求时调用。
        def setup(self):
            self.rfile, self.wfile = self.request

        # 结束内存中的模拟请求。由 LocalHandler 在测试请求结束时调用。
        def finish(self):
            pass

    # 向测试处理器提交带会话的模拟请求并解析响应。供 test_family_http_route_requires_the_family_session 调用。
    def post(path, payload, cookie=''):
        body = canonical(payload).encode()
        request = (f'POST {path} HTTP/1.0\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n'
                   f'Cookie: {cookie}\r\nContent-Length: {len(body)}\r\n\r\n').encode() + body
        response = BytesIO()
        LocalHandler((BytesIO(request),response),('127.0.0.1',8000),None)
        line, _, remainder = response.getvalue().partition(b'\r\n')
        headers, _, output = remainder.partition(b'\r\n\r\n')
        return int(line.split()[1]), json.loads(output), message_from_bytes(headers)['Set-Cookie']

    command = dict(reply,request_id='web')
    assert post('/family/confirm',command)[0] == 401
    assert post('/schedule/confirm',command)[0] == 404
    status, _, cookie = post('/auth/login',dict(username='family', password='test-password1'))
    assert status == 200
    status, receipt, _ = post('/family/confirm',command,cookie.split(';',1)[0])
    assert status == 200 and receipt['capture_method'] == 'FAMILY_ONLINE'
