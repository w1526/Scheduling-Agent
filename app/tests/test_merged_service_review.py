import json
from types import SimpleNamespace

import pytest
from test_completion_identity import site, completion_payload, ADMIN
from fit_model.core.workflow_contracts import WorkflowError
from fit_model.matching.engine import InputError, canonical
from fit_model.web.http_routes import workflow_routes


# 准备可同时测试完工与履约评价的服务记录。由 pytest 在请求 prepared 夹具的用例运行前调用。
@pytest.fixture
def prepared(site):
    workflow, _, _ = site
    with workflow.connect() as db:
        for row in db.execute('SELECT id,body FROM services').fetchall():
            body = json.loads(row['body'])
            body.update(started_at='2026-11-26T13:00:00+08:00', actual_roles=[{'worker_id':'worker'}])
            body['task'].update(task_id='task',elder_id='elder',service_type='COMPANIONSHIP')
            db.execute('UPDATE services SET body=? WHERE id=?',(canonical(body),row['id']))
    return workflow


# 构造用于完工结案的履约评价。供 test_atomic_completion_and_rating_are_idempotent、test_bad_rating_rolls_back_completion 调用。
def rating(**changes):
    return dict(dict(worker_id='worker',version=1,outcome='SUCCESS',publish_now=True),**changes)


# 读取指定测试表的数据行。供 test_atomic_completion_and_rating_are_idempotent、test_bad_rating_rolls_back_completion 调用。
def rows(workflow, table):
    with workflow.connect() as db:
        return [dict(r) for r in db.execute('SELECT * FROM '+table)]


# 验证合并提交完工及评价的原子性和幂等性。由 pytest 收集并执行，使用 prepared 夹具。
@pytest.mark.parametrize('publish',[False,True])
def test_atomic_completion_and_rating_are_idempotent(prepared,publish):
    payload=completion_payload(expected_version=1,fulfillment=rating(publish_now=publish))
    result=prepared.complete_service(payload,ADMIN)
    assert prepared.complete_service(payload,ADMIN)==result
    evidence=rows(prepared,'evidence')
    assert len(evidence)==1 and evidence[0]['published']==int(publish)
    saved=json.loads(evidence[0]['body'])
    assert saved['evidence_ref']==result['completion_history'][0]['confirmation_id']
    assert saved['reason']==payload['note']
    assert saved['standard_version']==''
    assert result['closure_status']=='CONFIRMED'


# 验证无效评价使同次完工结案一起回滚。由 pytest 收集并执行，使用 prepared 夹具。
@pytest.mark.parametrize('change',[{'version':2},{'worker_id':'other'},{'standard_version':'x'*121}])
def test_bad_rating_rolls_back_completion(prepared,change):
    before=rows(prepared,'services')
    with pytest.raises(Exception):
        prepared.complete_service(completion_payload(expected_version=1,fulfillment=rating(**change)),ADMIN)
    assert rows(prepared,'services')==before
    for table in ('evidence','service_events','outbox','workflow_requests'):
        assert rows(prepared,table)==[]


# 验证尚有异议时不能发布履约评价。由 pytest 收集并执行，使用 prepared 夹具。
def test_unresolved_dispute_cannot_publish_rating(prepared):
    with pytest.raises(Exception,match='结案'):
        prepared.complete_service(completion_payload(expected_version=1,decision='DISPUTE',fulfillment=rating()),ADMIN)
    assert rows(prepared,'evidence')==[]


# 验证限定发布范围时保留原待处理证据。由 pytest 收集并执行，使用 prepared 夹具。
def test_scoped_publication_preserves_legacy_pending_records(prepared):
    for sid in ('service-one','service-two'):
        prepared.complete_service(completion_payload(request_id=sid,service_id=sid,expected_version=1),ADMIN)
    old=dict(rating(publish_now=False),request_id='old',service_id='service-two',evidence_ref='old-ref',reason='old reason')
    prepared.evidence_record(old,ADMIN,'fulfillment')
    prepared.evidence_record(dict(old,request_id='new',service_id='service-one',publish_now=True,standard_version='standard-1'),ADMIN,'fulfillment')
    evidence=rows(prepared,'evidence')
    assert [(r['sequence'],r['published']) for r in evidence]==[('service-two:worker',0),('service-one:worker',1)]
    assert [json.loads(r['body'])['standard_version'] for r in evidence]==['','standard-1']
    prepared.publish({'request_id':'legacy-publish','reason':'审核历史记录'},ADMIN)
    assert all(r['published']==1 for r in rows(prepared,'evidence'))


# 验证履约接口分配版本并关联证据来源。由 pytest 收集并执行，使用 prepared 夹具。
def test_fulfillment_route_assigns_version_and_reference(prepared):
    closed = prepared.complete_service(completion_payload(expected_version=1), ADMIN)
    submit = workflow_routes(prepared, SimpleNamespace(start=None))['/services/fulfillment-review']
    payload = dict(request_id='first', service_id='service-one', worker_id='worker', expected_evidence_version=0,
                   outcome='SUCCESS', reason='已按约核实', publish_now=True)
    first = submit(payload, ADMIN)
    assert submit(payload, ADMIN) == first
    assert prepared.evidence_operation_recorded('fulfillment', 'first', ADMIN) == {'recorded': True}
    assert first['record']['version'] == 1
    assert first['record']['evidence_ref'] == closed['completion_history'][-1]['confirmation_id']

    with pytest.raises(WorkflowError, match='履约评价已更新'):
        submit(dict(payload, request_id='stale'), ADMIN)
    revision = submit(dict(payload, request_id='revision', expected_evidence_version=1,
                           reason='补充电话核实结果', publish_now=False), ADMIN)
    assert revision['record']['version'] == 2
    assert revision['record']['evidence_ref'] == first['record']['evidence_ref']
    assert [(row['version'], row['published']) for row in rows(prepared, 'evidence')] == [(1, 1), (2, 0)]


# 验证无确认回执时履约证据关联服务。由 pytest 收集并执行，使用 prepared 夹具。
def test_fulfillment_without_confirmation_references_service(prepared):
    payload = dict(request_id='pending', service_id='service-one', worker_id='worker',
                   outcome='PENDING_REVIEW', reason='实际完成情况待核实')
    result = prepared.evidence_record(payload, ADMIN, 'fulfillment')
    assert result['record']['version'] == 1
    assert result['record']['evidence_ref'] == 'service-one'


# 验证反馈审核只能发布当前回执。由 pytest 收集并执行，使用 prepared 夹具。
def test_feedback_review_can_publish_only_current_receipt(prepared):
    prepared.complete_service(completion_payload(expected_version=1),ADMIN)
    receipt=prepared.submit_service_feedback(dict(request_id='feedback',service_id='service-one',expected_version=2,
        worker_id='worker',source='WORKER',answer='YES',question_version='1',channel='PHONE',
        respondent='护工',occurred_at='2026-11-26T14:30:00+08:00',note='本人愿意继续合作'),ADMIN)
    payload=dict(request_id='review',feedback_id=receipt['id'],expected_version=1,decision='VERIFY',
        basis='电话核实本人答复',identity_verified=True,publish_now=True)
    prepared.operators['recorder']={'RECORDER'}
    with pytest.raises(Exception,match='permission'):
        prepared.review_service_feedback(payload,'recorder')
    assert rows(prepared,'evidence')==[]
    assert rows(prepared,'feedback_submissions')[0]['review_state']=='PENDING_REVIEW'
    result=prepared.review_service_feedback(payload,ADMIN)
    assert prepared.review_service_feedback(payload,ADMIN)==result
    assert rows(prepared,'evidence')[0]['published']==1


# 创建与测试服务关联的护工身份。由 pytest 在请求 caregiver 夹具的用例运行前调用。
@pytest.fixture
def caregiver(prepared):
    with prepared.connect() as db:
        db.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?)',
                   ('caregiver', 'caregiver', '', '', 'CAREGIVER', 'worker'))
        _, snapshot = prepared.state(db)
        snapshot['workers'] = {'worker': {'name': '测试护工'}}
        db.execute('UPDATE workflow_state SET snapshot=?', (canonical(snapshot),))
    return 'caregiver'


# 构造可覆盖字段的服务反馈请求。供 test_feedback_requires_confirmed_full_completion、test_completion_confirmation_opens_caregiver_feedback 调用。
def feedback_payload(**changes):
    return dict(dict(request_id='feedback', service_id='service-one', expected_version=1,
                     worker_id='worker', source='WORKER', answer='YES', question_version='1'), **changes)


# 验证只有已确认全部完成的服务开放评价。由 pytest 收集并执行，使用 prepared、caregiver 夹具。
@pytest.mark.parametrize('status,completion,closure', [
    ('IN_PROGRESS', 'COMPLETE', 'CONFIRMED'),
    ('COMPLETED', 'COMPLETE', 'PENDING_CONFIRMATION'),
    ('COMPLETED', 'COMPLETE', 'NEEDS_REVIEW'),
    ('COMPLETED', 'COMPLETE', 'CLOSED_INCOMPLETE'),
    ('COMPLETED', 'COMPLETE', None),
    ('COMPLETED', 'PARTIAL', 'CONFIRMED'),
])
def test_feedback_requires_confirmed_full_completion(prepared, caregiver, status, completion, closure):
    with prepared.connect() as db:
        db.execute("""UPDATE services SET status=?, body=json_set(body,'$.completion',?,'$.closure_status',?)
                      WHERE id='service-one'""", (status, completion, closure))
        assert prepared._personal_service_feedback(db, caregiver, prepared.account(caregiver, db=db)) == []

    with pytest.raises(InputError, match='服务'):
        prepared.submit_service_feedback(feedback_payload(), caregiver)
    assert rows(prepared, 'feedback_submissions') == []
    assert rows(prepared, 'workflow_requests') == []


# 验证确认完工后护工可提交服务反馈。由 pytest 收集并执行，使用 prepared、caregiver 夹具。
def test_completion_confirmation_opens_caregiver_feedback(prepared, caregiver):
    prepared.complete_service(completion_payload(expected_version=1), ADMIN)
    with prepared.connect() as db:
        available = prepared._personal_service_feedback(db, caregiver, prepared.account(caregiver, db=db))
    assert [(row['service_id'], row['expected_version']) for row in available] == [('service-one', 2)]
    receipt = prepared.submit_service_feedback(feedback_payload(expected_version=2), caregiver)
    assert receipt['review_state'] == 'PENDING_REVIEW'


# 验证未完全履约结案仅关闭本服务待办反馈。由 pytest 收集并执行，使用 prepared 夹具。
@pytest.mark.parametrize('already_closed', [False, True])
def test_incomplete_service_dismisses_only_its_pending_feedback(prepared, already_closed):
    close = completion_payload(expected_version=1, decision='CLOSE_INCOMPLETE')
    if already_closed:
        prepared.complete_service(close, ADMIN)
    pending = dict(version=1, review_state='PENDING_REVIEW', answer='YES')
    with prepared.connect() as db:
        db.execute("UPDATE workflow_state SET snapshot=json_set(snapshot, '$.tasks[0].fit_input.workers', json('[]'))")
        for receipt_id, service_id in [('old-feedback', 'service-one'), ('other-feedback', 'service-two')]:
            receipt = dict(pending, id=receipt_id, service_id=service_id, worker_id='worker', source='WORKER')
            db.execute('INSERT INTO feedback_submissions VALUES(?,?,?,?,?,?,?)',
                       (receipt_id, service_id, 'worker', 'WORKER', 1, 'PENDING_REVIEW', canonical(receipt)))

    workflow = prepared
    if already_closed:
        workflow = type(prepared)(prepared.path, clock=prepared.clock, agent_model=prepared._agent_model)
    else:
        result = prepared.complete_service(close, ADMIN)
        assert prepared.complete_service(close, ADMIN) == result
    stored = {row['id']: row for row in rows(workflow, 'feedback_submissions')}
    with workflow.connect() as db:
        workbench = {receipt['id']: receipt for receipt in workflow.feedback_workbench(db)['receipts']}
    assert workbench['old-feedback']['answer'] == 'YES'
    assert workbench['old-feedback']['review_state'] == stored['old-feedback']['review_state'] == 'NOT_REQUIRED'
    assert workbench['old-feedback']['version'] == stored['old-feedback']['version'] == 2
    assert workbench['other-feedback']['review_state'] == 'PENDING_REVIEW'

    review = dict(request_id='review', feedback_id='old-feedback', expected_version=1,
                  basis='服务已按未全部完成结案', identity_verified=True, publish_now=True)
    for decision in ('VERIFY', 'REJECT'):
        with pytest.raises(WorkflowError, match='无需核查'):
            workflow.review_service_feedback(dict(review, decision=decision), ADMIN)
    reopened = type(workflow)(workflow.path, clock=workflow.clock, agent_model=workflow._agent_model)
    assert rows(reopened, 'evidence') == []
    assert len([row for row in rows(reopened, 'workflow_audit') if row['action'] == 'close_incomplete_service_feedback']) == 1
