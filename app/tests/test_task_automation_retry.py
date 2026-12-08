import pytest

from fit_model.matching.engine import InputError, canonical, timestamp
from fit_model.workflow import Workflow


ACTOR = 'local-admin'
NOW = '2026-11-25T15:00:00+08:00'


# 构造可重试的未安排任务与可控排班替身。由 pytest 在请求 unassigned_request 夹具的用例运行前调用。
@pytest.fixture
def unassigned_request(tmp_path, monkeypatch):
    # 供 Workflow.now 读取固定的重试测试时刻。
    workflow = Workflow(tmp_path/'retry.sqlite3', clock=lambda: timestamp(NOW),
                        automatic_travel=False, agent_model=object())
    workflow.setup_intake(dict(request_id='site', verified=True, evidence_ref='rules', site_id='test',
        rules_version='1', grid_minutes=15, buffer_minutes=0, rest_minutes=30,
        max_continuous_minutes=360, travel_counts_as_work=False), ACTOR)
    record = workflow.submit_intake(dict(request_id='submit', data=dict(elder_name='测试老人',
        contact_name='测试联系人', submitted_by='SELF', phone='13800138000', service_type='COMPANIONSHIP',
        items=['陪我散步'], start='2026-11-25T16:00:00+08:00', end='2026-11-25T20:00:00+08:00',
        duration_minutes=60, location='服务地址', declaration=True)), ACTOR, 'TASK')
    requests = []

    # 模拟按请求标识去重的排班尝试。在 unassigned_request 的处理过程中使用。
    def plan(payload, actor):
        requests.append(payload['request_id'])
        if len(requests) > 1:
            # A second click for the old result can arrive while the fresh plan runs.
            current = workflow.run_task_automation(dict(submission_id=record['submission_id'],
                retry_version=approved['automation']['version']), ACTOR)
            assert current['automation']['status'] == 'RUNNING'

        # 记录本次试算使用的站点状态。在 unassigned_request.plan 的处理过程中使用。
        def save(db):
            revision, snapshot = workflow.state(db)
            located = '服务地址' in snapshot.get('map_locations', {})
            return dict(proposal_id=f'proposal-{revision}', revision=revision,
                        assignments=[dict(task_id=record['entity_id'])] if located else [])
        return workflow.mutate('solve', payload, actor, save)

    monkeypatch.setattr(workflow, 'plan_with_travel', plan)
    approved = workflow.review_intake(dict(request_id='approve', decision='APPROVE', review_mode='DECISION_ONLY',
        submission_id=record['submission_id'], expected_version=record['version'], expected_revision=1), ACTOR)
    assert approved['automation']['status'] == 'NO_SUGGESTION'
    return workflow, approved, requests


# 验证补齐地点后重算且重复点击不会重复执行。由 pytest 收集并执行，使用 unassigned_request 夹具。
def test_retry_after_saving_location_uses_fresh_plan_and_deduplicates_clicks(unassigned_request):
    workflow, approved, requests = unassigned_request
    payload = dict(submission_id=approved['submission_id'])
    previous = approved['automation']
    assert workflow.run_task_automation(payload, ACTOR)['automation'] == previous
    saved = workflow.save_map_location(dict(request_id='location', location='服务地址',
        point=dict(lon=121.4, lat=31.0), confirmed=True, expected_revision=2), ACTOR)
    command = dict(payload, retry_version=previous['version'])

    result = workflow.run_task_automation(command, ACTOR)
    assert result['status'] == 'APPROVED' and result['version'] == approved['version']
    assert result['automation']['status'] == 'PROPOSED'
    assert result['automation']['version'] == previous['version'] + 1
    assert result['automation']['proposal_id'] == f"proposal-{saved['revision']}"
    assert workflow.run_task_automation(command, ACTOR)['automation'] == result['automation']
    assert len(requests) == 2 and len(set(requests)) == 2


# 验证已有正式安排时不能重试。由 pytest 收集并执行，使用 unassigned_request 夹具。
def test_retry_rejects_request_with_formal_assignment(unassigned_request):
    workflow, record, requests = unassigned_request
    with workflow.connect() as db:
        db.execute('INSERT INTO assignments VALUES(?,?,?,?)',
                   ('assignment', record['entity_id'], 'COMMITTED', '{}'))
    with pytest.raises(InputError, match='已有正式安排'):
        workflow.run_task_automation(dict(submission_id=record['submission_id'],
            retry_version=record['automation']['version']), ACTOR)
    assert len(requests) == 1


# 验证旧失败记录仅展示本次尝试相关的通勤问题。由 pytest 收集并执行，使用 unassigned_request 夹具。
def test_legacy_failure_shows_only_travel_issues_for_that_attempt_and_request(unassigned_request):
    workflow, approved, _ = unassigned_request
    sid = approved['submission_id']
    version = approved['automation']['version']
    approved['automation'].update(status='NEEDS_ATTENTION', code='AUTOMATION_FAILED')
    approved['automation'].pop('proposal_id')
    issue = dict(kind='LOCATION', location='服务地址', source='护工出发点', target='服务地址', reason='请校正位置')
    with workflow.connect() as db:
        workflow._store_intake(db, approved)
        for attempt, issues in ((version, [issue, dict(location='无关地址')]), (version+1, [dict(issue, reason='另一次检查')])):
            key = f'schedule-travel-intake-plan-{sid}-{attempt}-2'
            db.execute('INSERT INTO workflow_requests VALUES(?,?,?,?)',
                       ('travel_auto', key, '{}', canonical(dict(issues=issues))))
    reviewed = next(r for r in workflow.inspect(ACTOR)['intake'] if r['submission_id'] == sid)
    assert reviewed['automation']['travel_issues'] == [issue]
    assert '旧记录未保存具体出错原因' in reviewed['automation']['failure_reason']


# 验证意外匹配错误保留失败阶段及诊断日志。由 pytest 收集并执行，使用 unassigned_request 夹具。
def test_unexpected_matching_failure_keeps_stage_and_diagnostic(unassigned_request, monkeypatch, caplog):
    workflow, approved, _ = unassigned_request
    sid = approved['submission_id']

    # 注入匹配阶段异常。在 test_unexpected_matching_failure_keeps_stage_and_diagnostic 的处理过程中使用。
    def fail(*args):
        raise RuntimeError('internal diagnostic')

    monkeypatch.setattr(workflow, 'recompute', fail)
    workflow.run_task_automation(dict(submission_id=sid, retry_version=approved['automation']['version']), ACTOR)
    reviewed = next(r for r in workflow.inspect(ACTOR)['intake'] if r['submission_id'] == sid)
    assert reviewed['automation']['failure_stage'] == 'MATCHING'
    assert '计算护工匹配' in reviewed['automation']['failure_reason']
    assert 'internal diagnostic' not in str(reviewed['automation'])
    assert 'internal diagnostic' in caplog.text
