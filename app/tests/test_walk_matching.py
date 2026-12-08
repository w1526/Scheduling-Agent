import pytest

from fit_model.matching.care_skills import ORDINARY_WALK, WALK_CLARIFICATION, WALK_SKILL
from fit_model.matching.engine import InputError, admission, timestamp
from fit_model.coordination.changes import RequestChangesMixin
from fit_model.workflow import Workflow


ACTOR = 'local-admin'
NOW = '2026-11-25T13:00:00+08:00'


# 建立可审核陪走需求的测试站点。由 pytest 在请求 site 夹具的用例运行前调用。
@pytest.fixture
def site(tmp_path, monkeypatch):
    # 供 Workflow.now 读取固定的陪走需求审核时刻。
    workflow = Workflow(tmp_path/'walk.sqlite3', clock=lambda: timestamp(NOW), automatic_travel=False, agent_model=object())
    workflow.setup_intake(dict(request_id='site', verified=True, evidence_ref='site rules', site_id='test',
        rules_version='1', grid_minutes=15, buffer_minutes=0, rest_minutes=30,
        max_continuous_minutes=360, travel_counts_as_work=False), ACTOR)
    # 替代 run_task_automation，通过 inspect 读取当前申请以便单测审核结果。
    monkeypatch.setattr(workflow, 'run_task_automation', lambda payload, actor: workflow.inspect(actor)['intake'][0])
    return workflow


# 提交包含指定服务项目的测试需求。供 test_approved_items_drive_matching、test_unclear_walking_support_can_be_corrected_at_review 调用。
def submit(site, item):
    return site.submit_intake(dict(request_id='submit', data=dict(elder_name='测试老人', contact_name='测试联系人',
        submitted_by='SELF', phone='13800138000', location='护理站', service_type='LIFE_CARE', items=[item],
        start='2026-11-25T15:00:00+08:00', end='2026-11-25T17:00:00+08:00', duration_minutes=60,
        declaration=True, skill_matching=True)), ACTOR, 'TASK')


# 提交测试审核结论与核实项目。供 test_approved_items_drive_matching、test_unclear_walking_support_can_be_corrected_at_review 调用。
def approve(site, record, **review):
    return site.review_intake(dict(dict(request_id='approve', decision='APPROVE', review_mode='DECISION_ONLY',
        submission_id=record['submission_id'], expected_version=record['version'], expected_revision=1), **review), ACTOR)


# 验证审核后的项目决定服务类型、技能及语言匹配。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('item,service_type,capability,languages', [
    ('陪我散步', 'COMPANIONSHIP', ORDINARY_WALK, []),
    ('陪同散步', 'COMPANIONSHIP', ORDINARY_WALK, []),
    ('陪我下楼走走', 'COMPANIONSHIP', ORDINARY_WALK, []),
    ('陪我走走，不用扶我', 'COMPANIONSHIP', ORDINARY_WALK, []),
    ('下楼走走，过台阶时扶我一下', 'MOBILITY_ASSISTANCE', WALK_SKILL, []),
    ('陪我散步，要会讲上海话', 'COMPANIONSHIP', ORDINARY_WALK, ['上海话']),
])
def test_approved_items_drive_matching(site, item, service_type, capability, languages):
    approve(site, submit(site, item))
    with site.connect() as db:
        task = site.state(db)[1]['tasks'][0]['fit_input']['task']
    assert task['items'] == [item]
    assert task['service_type'] == service_type
    role, = task['roles']
    assert role['capabilities'] == [capability]
    assert role['language_requirements'] == languages
    profile = dict(worker_id='worker', version=1, evidence_ref='profile', status='VERIFIED',
        occurred_at=NOW, recorded_at=NOW, valid_from=NOW, valid_until='2026-11-26T00:00:00+08:00')
    worker = dict(worker_id='worker', reviewed_profile=profile)
    mode, reasons, *_ = admission(worker, task, role, timestamp(NOW))
    if capability == WALK_SKILL:
        assert mode == 'PENDING' and f'CAPABILITIES:{WALK_SKILL}:UNVERIFIED' in reasons
    elif languages:
        assert mode == 'PENDING' and reasons == ['LANGUAGE:上海话:UNVERIFIED']
        worker['language_evidence'] = dict(profile, values=['上海话'])
        assert admission(worker, task, role, timestamp(NOW))[0] == 'INDEPENDENT'
    else:
        assert mode == 'INDEPENDENT'
        profile['care_skill_review'] = dict(excluded=['陪同外出'])
        assert admission(worker, task, role, timestamp(NOW))[0] == 'BLOCKED'


# 验证可在审核时澄清陪走所需支持。由 pytest 收集并执行，使用 site 夹具。
def test_unclear_walking_support_can_be_corrected_at_review(site):
    record = submit(site, '我最近走不稳，想找个人陪我出去')
    assert WALK_CLARIFICATION in site.task_review_summary(record)['system_review']['issues']
    with pytest.raises(InputError, match=WALK_CLARIFICATION):
        approve(site, record)
    result = approve(site, record, verified_items=['扶我走路'], item_review_basis='已确认需要扶着走')
    assert result['status'] == 'APPROVED'
    assert result['system_review']['skill_requirements'] == [dict(item='扶我走路', skill='搀扶行走')]


# 验证变更服务时使用核实项目并保留语言条件。由 pytest 收集并执行。
def test_service_change_uses_reviewed_items_and_keeps_language_conditions():
    role = dict(role_id='care', capabilities=[WALK_SKILL], professional_requirements=[], language_requirements=['上海话'])
    task = dict(items=['扶我走路'], service_type='MOBILITY_ASSISTANCE', skill_matching=True, roles=[role])
    RequestChangesMixin()._apply_service_change(task, {'items': ['陪我走走，不用扶我']}, NOW, 'change')
    assert task['service_type'] == 'COMPANIONSHIP'
    assert role['capabilities'] == [ORDINARY_WALK]
    assert role['language_requirements'] == ['上海话']
