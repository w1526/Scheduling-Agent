import json
from types import SimpleNamespace

import pytest

from fit_model.admission.intake import evidence
from fit_model.core.workflow_contracts import WorkflowError
from fit_model.matching.engine import canonical, timestamp
from fit_model.web.public_errors import FieldInputError
from fit_model.workflow import Workflow


ADMIN = 'local-admin'


# 建立带完工服务记录的临时站点。由 pytest 在请求 site 夹具的用例运行前调用。
@pytest.fixture
def site(tmp_path):
    clock = {'now': '2026-11-26T15:00:00+08:00'}
    # 供 Workflow.now 读取测试用例控制的时钟。
    workflow = Workflow(tmp_path / 'site.sqlite3', clock=lambda: timestamp(clock['now']),
                        # 供助手状态查询返回未配置模型的测试状态。
                        agent_model=SimpleNamespace(public_status=lambda: {'configured': False}))
    snapshot = canonical({'tasks': [{'fit_input': {'task': {'task_id': 'task'}}}]})
    with workflow.connect() as db:
        db.execute('INSERT INTO workflow_state VALUES(1,1,?)', (snapshot,))
        for service_id in ('service-one', 'service-two'):
            body = dict(service_id=service_id, task_id='task', closure_status='NEEDS_REVIEW',
                        ended_at='2026-11-26T14:00:00+08:00', task={'items': ['陪同散步']},
                        items=['陪同散步'], completion='COMPLETE', version=1)
            db.execute('INSERT INTO services VALUES(?,?,?,?,?)',
                       (service_id, service_id+'-assignment', 'COMPLETED', 1, canonical(body)))
    return workflow, clock, snapshot


# 构造可覆盖字段的身份核实请求。供 test_reverification_applies_only_to_selected_service、test_proxy_authorization_is_checked_at_reply_time 调用。
def verify_payload(**changes):
    return dict(dict(request_id='verify', service_id='service-one', expected_version=1,
                     source='SELF', respondent='测试老人', channel='PHONE',
                     evidence='使用档案登记的电话联系老人核对身份', verified=True), **changes)


# 构造可覆盖字段的完工答复请求。供 test_reverification_applies_only_to_selected_service、test_proxy_authorization_is_checked_at_reply_time 调用。
def completion_payload(**changes):
    return dict(dict(request_id='close', service_id='service-one', expected_version=2,
                     source='SELF', respondent='测试老人', channel='PHONE', verified=True,
                     decision='RESOLVE_COMPLETE', note='老人答复已完成陪同散步',
                     occurred_at='2026-11-26T14:30:00+08:00'), **changes)


# 验证重新核实仅影响选中的服务。由 pytest 收集并执行，使用 site 夹具。
def test_reverification_applies_only_to_selected_service(site):
    workflow, _, snapshot = site
    with pytest.raises(WorkflowError, match='operator lacks permission'):
        workflow.verify_completion_identity(verify_payload(), 'unprivileged')
    with pytest.raises(FieldInputError, match='实际答复时的授权依据'):
        workflow.complete_service(completion_payload(expected_version=1, source='PROXY'), ADMIN)

    result = workflow.verify_completion_identity(verify_payload(), ADMIN)
    assert result['version'] == 2 and result['completion_identity']['source'] == 'SELF'
    assert workflow.verify_completion_identity(verify_payload(), ADMIN) == result
    with pytest.raises(WorkflowError, match='服务记录已更新'):
        workflow.complete_service(completion_payload(expected_version=1), ADMIN)
    other_service = workflow.complete_service(
        completion_payload(request_id='other', service_id='service-two', expected_version=1), ADMIN)
    assert 'identity_verification_id' not in other_service['completion_history'][0]

    with workflow.connect() as db:
        body = json.loads(db.execute("SELECT body FROM services WHERE id='service-one'").fetchone()[0])
        assert body['closure_status'] == 'NEEDS_REVIEW'
        assert db.execute('SELECT snapshot FROM workflow_state').fetchone()[0] == snapshot
    closed = workflow.complete_service(completion_payload(), ADMIN)
    assert closed['closure_status'] == 'CONFIRMED'
    assert closed['completion_history'][0]['identity_verification_id'] == result['verification']['event_id']
    with pytest.raises(FieldInputError, match='已经结案'):
        workflow.verify_completion_identity(verify_payload(request_id='verify-again', expected_version=3), ADMIN)


# 验证代理授权按实际答复时间判断。由 pytest 收集并执行，使用 site 夹具。
def test_proxy_authorization_is_checked_at_reply_time(site):
    workflow, clock, _ = site
    proxy = verify_payload(source='PROXY', respondent='测试家属')
    with pytest.raises(FieldInputError) as missing:
        workflow.verify_completion_identity(proxy, ADMIN)
    assert missing.value.field == 'proxy_basis'
    proxy['proxy_basis'] = '代理授权资料已核对'
    with pytest.raises(FieldInputError) as expired:
        workflow.verify_completion_identity(dict(proxy, valid_until=clock['now']), ADMIN)
    assert expired.value.field == 'valid_until'

    expiry = '2026-11-26T16:00:00+08:00'
    workflow.verify_completion_identity(dict(proxy, valid_until=expiry), ADMIN)
    clock['now'] = expiry
    with pytest.raises(FieldInputError) as mismatch:
        workflow.complete_service(completion_payload(source='PROXY', respondent='其他家属'), ADMIN)
    assert mismatch.value.field == 'respondent'
    with pytest.raises(FieldInputError, match='代理授权在实际答复时已到期'):
        workflow.complete_service(completion_payload(source='PROXY', respondent='测试家属', occurred_at=expiry), ADMIN)

    closed = workflow.complete_service(completion_payload(source='PROXY', respondent='测试家属'), ADMIN)
    assert closed['completion_history'][0]['proxy_basis'] == proxy['proxy_basis']


# 验证过期后仍可补录有效期内的实际答复。由 pytest 收集并执行，使用 site 夹具。
def test_inline_proxy_authorization_can_be_recorded_after_it_ends(site):
    workflow, clock, _ = site
    expiry = '2026-11-26T16:00:00+08:00'
    clock['now'] = '2026-11-26T17:00:00+08:00'
    payload = completion_payload(expected_version=1, source='PROXY', respondent='测试家属',
                                 identity_verification=dict(proxy_basis='核对书面授权', valid_until=expiry))
    with pytest.raises(FieldInputError) as error:
        workflow.complete_service(dict(payload, occurred_at=expiry), ADMIN)
    assert error.value.field == 'valid_until'
    saved = workflow.complete_service(payload, ADMIN)
    assert saved['closure_status'] == 'CONFIRMED'
    assert 'evidence' not in saved['completion_identity_verification']


# 验证管理员核实本人答复时可直接登记。由 pytest 收集并执行，使用 site 夹具。
@pytest.mark.parametrize('expired_evidence', [True, False])
def test_elder_reply_uses_admin_attestation_without_extra_evidence(site, expired_evidence):
    workflow, _, raw_snapshot = site
    snapshot = json.loads(raw_snapshot)
    task = snapshot['tasks'][0]['fit_input']['task']
    if expired_evidence:
        task['expression'] = evidence('2026-11-25T15:00:00+08:00', '2026-11-25T20:00:00+08:00',
                                      'confirm-test', value='CAN_EXPRESS')
        with workflow.connect() as db:
            db.execute('UPDATE workflow_state SET snapshot=?', (canonical(snapshot),))
    payload = completion_payload(expected_version=1)
    with pytest.raises(FieldInputError) as unverified:
        workflow.complete_service(dict(payload, verified=False), ADMIN)
    assert unverified.value.field == 'verified'
    result = workflow.complete_service(payload, ADMIN)
    assert result['closure_status'] == 'CONFIRMED'
    assert 'completion_identity_verification' not in result


# 验证身份与答复能用同组信息一并保存。由 pytest 收集并执行，使用 site 夹具。
def test_identity_and_reply_save_together_from_the_same_fields(site):
    workflow, _, _ = site
    payload = completion_payload(expected_version=1, source='PROXY', respondent='测试家属')
    with pytest.raises(FieldInputError) as missing:
        workflow.complete_service(payload, ADMIN)
    assert missing.value.field == 'proxy_basis'

    payload['identity_verification'] = {'proxy_basis': '授权委托书可代为确认本次服务'}
    with pytest.raises(FieldInputError, match='这条服务有异常'):
        workflow.complete_service(dict(payload, decision='CONFIRM'), ADMIN)
    with workflow.connect() as db:
        version, raw = db.execute("SELECT version,body FROM services WHERE id='service-one'").fetchone()
        assert version == 1 and 'completion_identity_verification' not in json.loads(raw)
        assert db.execute('SELECT COUNT(*) FROM service_events').fetchone()[0] == 0

    saved = workflow.complete_service(payload, ADMIN)
    verification = saved['completion_identity_verification']
    reply = saved['completion_history'][0]
    assert saved['closure_status'] == 'CONFIRMED' and saved['version'] == 2
    assert reply['identity_verification_id'] == verification['event_id']
    assert all(verification[key] == reply[key] == payload[key] for key in ('source', 'respondent', 'channel'))
    assert workflow.complete_service(payload, ADMIN) == saved
