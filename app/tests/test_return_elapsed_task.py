import json
from types import SimpleNamespace

import pytest

from fit_model.core.workflow_contracts import WorkflowError
from fit_model.matching.engine import InputError, canonical, timestamp
from fit_model.workflow import Workflow


ADMIN = 'local-admin'
START = '2026-11-25T14:00:00+08:00'
END = '2026-11-25T17:00:00+08:00'
NEW_START = '2026-11-26T14:00:00+08:00'
NEW_END = '2026-11-26T17:00:00+08:00'


# 建立可控制业务时钟的测试站点。由 pytest 在请求 site 夹具的用例运行前调用。
@pytest.fixture
def site(tmp_path):
    clock = {'now': '2026-11-25T13:00:00+08:00'}
    # 供 Workflow.now 读取用例设定的业务时间。
    workflow = Workflow(tmp_path/'test.sqlite3', clock=lambda: timestamp(clock['now']),
                        # 供助手状态查询模拟模型未配置。
                        automatic_travel=False, agent_model=SimpleNamespace(public_status=lambda: {'configured': False}))
    workflow.setup_intake(dict(request_id='site', verified=True, evidence_ref='rules', site_id='test',
        rules_version='1', grid_minutes=15, buffer_minutes=0, rest_minutes=30,
        max_continuous_minutes=360, travel_counts_as_work=False, charge_mode='QUOTE_REQUIRED'), ADMIN)
    family = workflow.create_account(dict(username='test-family', password='test-password1'), 'FAMILY')['id']
    return workflow, clock, family


# 按当前版本审核测试申请。供 test_owner_can_refill_same_form_after_service_time_is_reached、test_return_requires_admin_and_matching_versions_and_no_assignment 调用。
def approve(workflow, record):
    return workflow.review_intake(dict(request_id='approve-'+str(record['version']), decision='APPROVE',
        review_mode='DECISION_ONLY', submission_id=record['submission_id'], expected_version=record['version'],
        expected_revision=workflow.inspect(ADMIN)['revision']), ADMIN)


# 以家庭账号提交表单需求。供 test_owner_can_refill_same_form_after_service_time_is_reached、test_return_requires_admin_and_matching_versions_and_no_assignment 调用。
def form_submission(workflow, family):
    return workflow.submit_intake(dict(request_id='submit', data=dict(elder_name='测试老人', contact_name='测试联系人',
        submitted_by='SELF', phone='13800138000', location='护理站', service_type='COMPANIONSHIP',
        items=['陪我散步'], start=START, end=END, duration_minutes=60, declaration=True)), family, 'TASK')


# 构造退回已到服务时间需求的请求。供 test_owner_can_refill_same_form_after_service_time_is_reached、test_return_requires_admin_and_matching_versions_and_no_assignment 调用。
def return_payload(workflow, approved):
    return dict(request_id='return-elapsed', submission_id=approved['submission_id'],
                expected_version=approved['version'], expected_revision=workflow.inspect(ADMIN)['revision'])


# 验证所有者可在原表单补填已到期需求。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('elapsed', [START, END])
def test_owner_can_refill_same_form_after_service_time_is_reached(site, elapsed):
    workflow, clock, family = site
    approved = approve(workflow, form_submission(workflow, family))
    with workflow.connect() as db:
        approved['automation']['version'] = 10
        workflow._store_intake(db, approved)
    task_id = approved['entity_id']
    workflow.record_quote(dict(request_id='quote', task_id=task_id, expected_revision=2, expected_quote_version=0,
                               payee='护理站', amount_fen=1000, basis='测试报价'), ADMIN)
    draft = workflow.plan(dict(request_id='draft'), ADMIN)
    command = return_payload(workflow, approved)
    clock['now'] = elapsed

    returned = workflow.return_elapsed_task(command, ADMIN)
    assert workflow.return_elapsed_task(command, ADMIN) == returned
    state = workflow.inspect(ADMIN)
    assert state['snapshot']['tasks'] == []
    assert next(p for p in state['proposals'] if p['proposal_id'] == draft['proposal_id'])['status'] == 'INVALIDATED'
    original, = workflow.family_state(family)['intake']
    assert original['status'] == 'RETURNED' and '填写新的可接受服务时间' in original['reviews'][-1]['reason']
    assert 'automation' not in original

    edit = dict(request_id='edit', submission_id=original['submission_id'], expected_version=original['version'])
    with pytest.raises(InputError):
        workflow.submit_intake(dict(edit, data=original['data']), family, 'TASK')
    submitted = workflow.submit_intake(dict(edit, data=dict(original['data'], start=NEW_START, end=NEW_END)), family, 'TASK')
    assert submitted['status'] == 'PENDING'
    assert [r['decision'] for r in submitted['reviews']] == ['APPROVE', 'RETURN']
    for key in ('entity_id', 'submission_id', 'elder_id', 'owner_account_id'):
        assert submitted[key] == original[key]
    reapproved = approve(workflow, submitted)
    assert reapproved['automation']['version'] > approved['automation']['version']
    state = workflow.inspect(ADMIN)
    task = state['snapshot']['tasks'][0]['fit_input']['task']
    assert task['task_id'] == task_id and task['plan_version'] == task['current_plan_version'] == 2
    assert timestamp(task['time_window']['start']) == timestamp(NEW_START)
    assert state['quote_readiness'][task_id] == 'QUOTE_REQUIRED' and state['quotes'][0]['plan_version'] == 1


# 验证退回需管理员权限、版本一致且无正式安排。由 pytest 收集并执行，使用 site 夹具。
def test_return_requires_admin_and_matching_versions_and_no_assignment(site):
    workflow, clock, family = site
    approved = approve(workflow, form_submission(workflow, family))
    command = return_payload(workflow, approved)
    with pytest.raises(InputError, match='尚未到最早服务时间'):
        workflow.return_elapsed_task(command, ADMIN)
    clock['now'] = END
    with pytest.raises(WorkflowError, match='operator lacks permission'):
        workflow.return_elapsed_task(command, family)
    with pytest.raises(InputError, match='申请已更新'):
        workflow.return_elapsed_task(dict(command, expected_version=1), ADMIN)
    with pytest.raises(InputError, match='站点资料已更新'):
        workflow.return_elapsed_task(dict(command, expected_revision=1), ADMIN)
    with workflow.connect() as db:
        db.execute('INSERT INTO assignments VALUES(?,?,?,?)',
                   ('assignment', approved['entity_id'], 'COMMITTED', '{}'))
    with pytest.raises(InputError, match='已有正式安排'):
        workflow.return_elapsed_task(command, ADMIN)


# 验证从助手提交的需求退回后可修改。由 pytest 收集并执行，使用 site 夹具。
def test_owner_can_revise_agent_request_after_return(site):
    workflow, clock, family = site
    profile = workflow.create_elder_profile(dict(request_id='profile', name='测试老人', submitted_by='SELF',
        contact_name='测试联系人', phone='13800138000', location='护理站'), family)
    session = workflow.create_agent_session(dict(request_id='draft', elder_id=profile['elder_id']), family)
    session = workflow.save_agent_draft(dict(request_id='fill', session_id=session['session_id'],
        expected_version=session['version'], fields=dict(service_type='COMPANIONSHIP',
            items=['陪我散步'], start=START, end=END, duration_minutes=60)), family)
    submitted = workflow.submit_agent_request(dict(request_id='submit', session_id=session['session_id'],
        expected_version=session['version'], declaration=True), family)['submission']
    approved = approve(workflow, submitted)
    clock['now'] = END
    workflow.return_elapsed_task(return_payload(workflow, approved), ADMIN)
    visible, = workflow.family_state(family)['intake']
    assert visible['submission_id'] == approved['submission_id']
    assert visible['status'] == 'RETURNED' and visible['can_revise'] and visible['source'] == 'ASSISTANT'
    assert '填写新的可接受服务时间' in visible['reviews'][-1]['reason']
    assert not {'agent_origin','agent_origin_history','automatic_preferences'}.intersection(visible)
    other = workflow.create_account(dict(username='other-family',password='test-password1'),'FAMILY')['id']
    assert workflow.family_state(other)['intake'] == []
    assert workflow.agent_request_progress(visible['submission_id'],family)['can_revise']
    draft = workflow.create_agent_session(dict(request_id='revise', elder_id=profile['elder_id'],
        revise_submission_id=approved['submission_id']), family)
    assert '填写新的可接受服务时间' in draft['messages'][-1]['text']
    draft = workflow.save_agent_draft(dict(request_id='new-time', session_id=draft['session_id'],
        expected_version=draft['version'], fields=dict(start=NEW_START, end=NEW_END)), family)
    revised = workflow.submit_agent_request(dict(request_id='resubmit', session_id=draft['session_id'],
        expected_version=draft['version'], declaration=True), family)['submission']
    assert revised['submission_id'] == submitted['submission_id'] and revised['status'] == 'PENDING'
    visible, = workflow.family_state(family)['intake']
    assert visible['submission_id'] == submitted['submission_id'] and visible['status'] == 'PENDING' and not visible['can_revise']


# 验证改开始时间时仅重算系统推导的结束时间。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('original_end', ['computed', 'explicit'])
def test_revised_start_recomputes_only_a_derived_end(site, original_end):
    workflow, clock, family = site
    profile = workflow.create_elder_profile(dict(request_id='profile', name='测试老人', submitted_by='SELF',
        contact_name='测试联系人', phone='13800138000', location='护理站'), family)
    draft = workflow.create_agent_session(dict(request_id='original',elder_id=profile['elder_id']),family)
    fields = dict(service_type='COMPANIONSHIP',items=['陪我散步'], start='2026-11-25T15:00:00+08:00',duration_minutes=60)
    if original_end == 'explicit':
        fields['end'] = END
    draft = workflow.save_agent_draft(dict(request_id='fill',session_id=draft['session_id'],
        expected_version=draft['version'],fields=fields),family)
    submitted = workflow.submit_agent_request(dict(request_id='submit',session_id=draft['session_id'],
        expected_version=draft['version'],declaration=True),family)['submission']
    approved = approve(workflow,submitted)
    clock['now'] = '2026-11-25T15:30:00+08:00'
    workflow.return_elapsed_task(return_payload(workflow,approved),ADMIN)
    revision = workflow.create_agent_session(dict(request_id='revision',elder_id=profile['elder_id'],
        revise_submission_id=approved['submission_id']),family)
    sid = revision['session_id']
    assert revision['fields'].get('end') == (END if original_end == 'explicit' else None)

    # 模拟提取修改后的服务时间。在 test_revised_start_recomputes_only_a_derived_end 的处理过程中使用。
    def extract(context):
        latest = context['messages'][-1]
        return {'fields':[dict(field='start',value=END,message_id=latest['message_id'],excerpt=latest['text'])]}

    # 供助手状态查询模拟提取模型已就绪。
    workflow._agent_model = SimpleNamespace(public_status=lambda: {'configured': True},extract=extract)
    revised = workflow.send_agent_message(dict(request_id='new-start',session_id=sid,
        expected_version=revision['version'],text='下午五点开始吧'),family)
    assert revised['fields']['start'] == END and revised['fields']['duration_minutes'] == 60
    if original_end == 'explicit':
        assert revised['fields']['end'] == END and not revised['readiness']['ready']
        return
    assert revised['readiness']['ready'] and revised['readiness']['intake_end'] == '2026-11-25T19:00:00+08:00'
    assert '17:00' in revised['messages'][-1]['text'] and '最晚结束时间为19:00' in revised['messages'][-1]['text']

    # Repair the view of a draft previously saved with the old derived limit.
    with workflow.connect() as db:
        old = json.loads(db.execute('SELECT body FROM agent_sessions WHERE id=?',(sid,)).fetchone()['body'])
        old['fields']['end'] = END
        old['sources']['end'] = dict(kind='RETURNED_REQUEST',submission_id=approved['submission_id'])
        db.execute('UPDATE agent_sessions SET body=? WHERE id=?',(canonical(old),sid))
    reopened = workflow.agent_session_state(sid,family)
    assert 'end' not in reopened['fields'] and reopened['readiness'] == revised['readiness']
    resubmitted = workflow.submit_agent_request(dict(request_id='resubmit',session_id=sid,
        expected_version=reopened['version'],declaration=True),family)
    assert resubmitted['submission']['submission_id'] == submitted['submission_id']
    assert resubmitted['fields']['end'] == '2026-11-25T19:00:00+08:00'
