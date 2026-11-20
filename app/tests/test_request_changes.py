"""Versioned request change controls for review, withdrawal, and restart."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier

import pytest

from fit_model.workflow import Workflow
from fit_model.workflow_contracts import WorkflowError
from tests.test_intake import ADMIN, NOW, UNTIL, approve, setup, submit, task_data, w
from tests.test_simulation_isolation import approved_task


def prepare_unlocked(workflow):
    setup(workflow)
    worker = approve(workflow, submit(workflow))
    request = approve(workflow, submit(workflow, 'TASK', 'target'))
    revision = workflow.inspect(ADMIN)['revision']
    workflow.set_travel(dict(request_id='route', expected_revision=revision,
                             **{'from': '测试站', 'to': '测试住所'}, minutes=20, both=True,
                             verified=True, evidence_ref='FIXTURE'), ADMIN)
    plan = workflow.plan(dict(request_id='initial-plan'), ADMIN)
    assert plan['assignments']
    for kind, person in [('ELDER', request['elder_id']), ('WORKER', worker['entity_id'])]:
        workflow.confirm(dict(request_id='confirm-'+kind, proposal_id=plan['proposal_id'],
                              proposal_version=1, task_id=request['entity_id'], kind=kind, person_id=person,
                              mode='SELF', decision='ACCEPT', evidence_ref='FIXTURE', valid_until=plan['expires_at']), ADMIN)
    return request, plan


def submit_change(workflow, request):
    draft = workflow.save_request_change(dict(
        request_id='draft', submission_id=request['submission_id'], expected_request_version=request['version'],
        patch=dict(start='2026-10-28T13:00:00+08:00', end='2026-10-28T14:00:00+08:00'),
        source_ref='本人请求改到下午'), ADMIN)
    assert draft['status'] == 'DRAFT' and not draft['prior_version_lock_paused']
    return workflow.submit_request_change(dict(
        request_id='explicit-submit', change_id=draft['id'], expected_version=draft['version'],
        declaration=True, source='SELF', identity_verified=True, channel='PHONE',
        respondent='测试老人', occurred_at=NOW, evidence_ref='已电话说明差异并明确提交'), ADMIN)


def commit_payload(plan):
    return dict(commit_key='manual-lock', proposal_id=plan['proposal_id'], proposal_version=1)


def test_manual_material_change_updates_version_and_requires_new_fee_confirmation(w):
    request, old_plan = prepare_unlocked(w)
    draft_payload = dict(request_id='material-draft', submission_id=request['submission_id'],
        expected_request_version=request['version'], source_ref='已核实本人提出的服务修改', patch=dict(
            items=['买菜陪伴'], service_type='COMPANIONSHIP', worker_count=2, location='测试新住所',
            language_requirements=['普通话'], verified_preferences=[dict(dimension_id='SMOKING', target='NON_SMOKER', kind='HARD')],
            quote=dict(payee='测试机构', amount_fen=3200, basis='新时段服务报价')))
    draft = w.save_request_change(draft_payload, ADMIN)
    assert set(draft['difference']) == set(draft_payload['patch'])
    assert w.request_change_overview(request['submission_id'], ADMIN)['changes'] == [draft]
    pending = w.submit_request_change(dict(request_id='material-submit', change_id=draft['id'],
        expected_version=1, declaration=True, source='SELF', identity_verified=True, channel='PHONE',
        respondent='测试老人', occurred_at=NOW, evidence_ref='当事人电话同意提交变更审核'), ADMIN)
    approval = dict(request_id='material-review', change_id=draft['id'], expected_version=pending['version'],
                   decision='APPROVE', reason='复核修改内容', valid_until=UNTIL)
    with pytest.raises(ValueError, match='执行条件'):
        w.review_request_change(approval, ADMIN)
    result = w.review_request_change(dict(approval, requirements_verified=True), ADMIN)
    assert result['new_request_version'] == request['version'] + 1
    assert result['new_quote_version'] == 1
    with w.connect() as db:
        entry, = w.state(db)[1]['tasks']
        task = entry['fit_input']['task']
        assert task['location']=='测试新住所' and task['items']==['买菜陪伴']
        role, = task['roles']
        assert role['count']==2 and role['capabilities']==['COMPANIONSHIP']
        assert role['language_requirements']==['普通话']
        assert role['hard_preferences'][0]['plan_version']==task['plan_version']==2
        quote = json.loads(db.execute('SELECT body FROM task_quotes').fetchone()['body'])
        assert quote['status']=='PENDING_CONFIRMATION' and quote['change_id']==draft['id']
        assert entry['payment_status']=='REVIEW' and task['payment_quote']['plan_version']==2
    with pytest.raises(WorkflowError):
        w.commit(commit_payload(old_plan), ADMIN)


def test_item_change_replaces_required_care_skills(w):
    setup(w)
    worker = approve(w, submit(w), confirmed_skill_groups=['DAILY'])
    request = w.submit_intake(dict(request_id='skill-task', data=dict(task_data(), skill_matching=True)), ADMIN, 'TASK')
    request = approve(w, request)
    task_id, worker_id = request['entity_id'], worker['entity_id']
    assert w.inspect(ADMIN)['admission_checks'][task_id][worker_id]['status'] == 'INDEPENDENT'
    draft = w.save_request_change(dict(request_id='skill-change', submission_id=request['submission_id'],
        expected_request_version=request['version'], source_ref='已核实服务项目变更',
        patch=dict(items=['协助进餐', '床椅转移'], service_type='MOBILITY_ASSISTANCE')), ADMIN)
    pending = w.submit_request_change(dict(request_id='skill-change-submit', change_id=draft['id'],
        expected_version=draft['version'], declaration=True, source='SELF', identity_verified=True, channel='PHONE',
        respondent='测试老人', occurred_at=NOW, evidence_ref='已明确提交'), ADMIN)
    w.review_request_change(dict(request_id='skill-change-review', change_id=draft['id'], expected_version=pending['version'],
        decision='APPROVE', reason='复核修改内容', valid_until=UNTIL, requirements_verified=True), ADMIN)
    assert w.inspect(ADMIN)['admission_checks'][task_id][worker_id] == dict(
        status='PENDING', reasons=['CAPABILITIES:CARE_SKILL/床椅转移:UNVERIFIED'])


def test_rescheduling_requires_fresh_quote_and_keeps_original_confirmation(w):
    request, _ = prepare_unlocked(w)
    task_id = request['entity_id']

    def issue_quote(version):
        return w.record_quote(dict(request_id=f'quote-{version}', expected_revision=w.inspect(ADMIN)['revision'],
            task_id=task_id, expected_quote_version=version-1, payee='测试机构', amount_fen=2500,
            basis='合成报价演练'), ADMIN)

    def confirm_quote(version, key):
        return w.confirm_quote(dict(request_id=key, expected_revision=w.inspect(ADMIN)['revision'], task_id=task_id,
            quote_version=version, source='SELF', channel='PHONE', respondent='测试老人', occurred_at=NOW,
            decision='ACCEPT', verified=True, note='本人明确同意当前报价'), ADMIN)

    def readiness():
        return w.inspect(ADMIN)['quote_readiness'][task_id]

    assert readiness() == 'DEMO_FREE'
    assert issue_quote(1)['plan_version'] == 1
    assert readiness() == 'PENDING_CONFIRMATION'
    confirmed = confirm_quote(1, 'accepted-first')
    assert readiness() == 'CONFIRMED'

    pending = submit_change(w,request)
    changed = w.review_request_change(dict(request_id='approved-after-quote', change_id=pending['id'],
        expected_version=pending['version'], decision='APPROVE', reason='已核实新时段', valid_until=UNTIL), ADMIN)
    assert changed['superseded_quote_version'] == 1 and readiness() == 'REQUOTE_REQUIRED'
    assert w.inspect(ADMIN)['quotes'] == [confirmed]
    assert not w.plan(dict(request_id='fees-still-pending'),ADMIN)['assignments']
    with pytest.raises(WorkflowError, match='待确认报价'):
        confirm_quote(1,'old-quote-cannot-be-used')

    assert issue_quote(2)['plan_version'] == 2 and readiness() == 'PENDING_CONFIRMATION'
    assert confirm_quote(2,'accepted-second')['status'] == 'CONFIRMED'
    assert readiness() == 'CONFIRMED'
    new_plan = w.plan(dict(request_id='ready-with-new-quote'),ADMIN)
    assert [assignment['task_id'] for assignment in new_plan['assignments']] == [task_id]


@pytest.mark.parametrize('round_number',[1,2])
def test_pending_change_blocks_old_commit_and_two_reviewers_cannot_create_two_versions(w,round_number):
    request, old_plan = prepare_unlocked(w)
    unrelated = approved_task(w, 'unrelated')
    # The added request changes the site revision. Rebuild an otherwise valid old-version proposal.
    old_plan = w.plan(dict(request_id='two-task-plan'), ADMIN)
    pending = submit_change(w, request)
    assert pending['prior_version_lock_paused']
    saved = next(record for record in w.inspect(ADMIN)['proposals'] if record['proposal_id']==old_plan['proposal_id'])
    assert saved['confirmation_blockers'][0] == dict(task_id=pending['task_id'],reason='REQUEST_CHANGE_PENDING')
    with pytest.raises(WorkflowError) as error:
        w.commit(commit_payload(old_plan), ADMIN)
    assert error.value.code == 'REQUEST_CHANGE_PENDING'
    other_plan = w.plan(dict(request_id='unrelated-plan'), ADMIN)
    assert {a['task_id'] for a in other_plan['assignments']} == {unrelated['entity_id']}

    reviewers = Barrier(2)
    def review(key):
        reviewers.wait(timeout=10)
        try:
            return w.review_request_change(dict(request_id=key, change_id=pending['id'], expected_version=2,
                                                decision='APPROVE', reason='重新核实时间和项目', valid_until=UNTIL), ADMIN)
        except WorkflowError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(review, ('review-1', 'review-2')))
    assert results.count('VERSION_CONFLICT') == 1
    approved = next(result for result in results if isinstance(result, dict))
    assert approved['new_request_version'] == request['version']+1 and approved['new_plan_version'] == 2
    with w.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM request_versions').fetchone()[0] == 2
    with pytest.raises(WorkflowError, match='proposal'):
        w.commit(commit_payload(old_plan), ADMIN)
    restored = Workflow(w.path, clock=w.clock, automatic_travel=False)
    assert restored.request_change_state(pending['id'], ADMIN) == approved
    auto = restored._recover_task_automation()
    assert len(auto) == 1 and auto[0]['automation']['status'] == 'PROPOSED'
    new_id = auto[0]['automation']['proposal_id']
    assert next(a['plan_version'] for p in restored.inspect(ADMIN)['proposals']
                if p['proposal_id']==new_id for a in p['result']['assignments']
                if a['task_id']==request['entity_id']) == 2
    with pytest.raises(WorkflowError, match='ELDER'):
        restored.commit(dict(commit_key='attempt-new', proposal_id=new_id, proposal_version=1), ADMIN)


def test_return_keeps_target_pause_until_explicit_withdrawal(w):
    request, old_plan = prepare_unlocked(w)
    pending = submit_change(w, request)
    returned = w.review_request_change(dict(request_id='return', change_id=pending['id'], expected_version=2,
                                            decision='RETURN', reason='请补充时间依据'), ADMIN)
    assert returned['prior_version_lock_paused']
    with pytest.raises(WorkflowError) as error:
        w.commit(commit_payload(old_plan), ADMIN)
    assert error.value.code == 'REQUEST_CHANGE_PENDING'
    result = w.withdraw_request_change(dict(request_id='withdraw', change_id=pending['id'], expected_version=3,
                                            declaration=True, reason='本人明确撤回', source='SELF',
                                            identity_verified=True, channel='PHONE'), ADMIN)
    assert result['status'] == 'WITHDRAWN' and not result['prior_version_lock_paused']
    assert not w.inspect(ADMIN)['assignments']
    assert w.inspect(ADMIN)['proposals'][0]['status'] == 'INVALIDATED'


def test_returned_change_can_be_replaced_without_unpausing_old_version(w):
    record, old_plan = prepare_unlocked(w)
    family = w.create_account(dict(username='fixture-family',password='pass1234'),'FAMILY')
    with pytest.raises(WorkflowError) as denied:
        w.request_change_review_queue(family['id'])
    assert denied.value.status == 403
    assert w.request_change_review_queue(ADMIN) == {'changes': []}
    assert w.inspect(ADMIN)['pending_request_change_count'] == 0
    pending = submit_change(w, record)
    assert w.request_change_review_queue(ADMIN) == {'changes': [dict(id=pending['id'],
        submission_id=record['submission_id'],task_id=record['entity_id'],base_version=record['version'],
        submitted_at=pending['submission_confirmation']['at'],editable=True)]}
    assert w.inspect(ADMIN)['pending_request_change_count'] == 1
    assert w.coordination_case_list(ADMIN)['cases'] == []
    returned = w.review_request_change(dict(request_id='return', change_id=pending['id'],
        expected_version=pending['version'], decision='RETURN', reason='需重新核实最晚开始时间'), ADMIN)
    assert w.request_change_review_queue(ADMIN) == {'changes': []}
    assert w.inspect(ADMIN)['pending_request_change_count'] == 0
    revised = dict(submission_id=record['submission_id'], expected_request_version=record['version'],
        replaces_change_id=returned['id'], replaces_change_version=returned['version'],
        patch=dict(start='2026-10-28T13:00:00+08:00', latest_start='2026-10-28T13:30:00+08:00',
                   end='2026-10-28T14:30:00+08:00'), source_ref='本人重新核对可接受的时间范围')
    with pytest.raises(WorkflowError, match='变更单已更新'):
        w.save_request_change(dict(revised, request_id='stale', replaces_change_version=2), ADMIN)
    corrected = w.save_request_change(dict(revised, request_id='corrected'), ADMIN)
    sibling = w.save_request_change(dict(revised, request_id='other-correction'), ADMIN)
    overview = w.request_change_overview(record['submission_id'], ADMIN)
    assert overview['pending_change_id'] == returned['id'] and overview['current_version_lock_paused']
    assert w.request_change_review_queue(ADMIN) == {'changes': []}
    assert w.request_change_state(returned['id'], ADMIN) == returned
    with pytest.raises(WorkflowError) as blocked:
        w.commit(commit_payload(old_plan), ADMIN)
    assert blocked.value.code == 'REQUEST_CHANGE_PENDING'
    resubmit = dict(request_id='resubmit', change_id=corrected['id'], expected_version=corrected['version'],
        declaration=True, source='SELF', identity_verified=True, channel='PHONE',
        respondent='测试老人', occurred_at=NOW, evidence_ref='本人明确同意补充内容并重新提交')
    received = w.submit_request_change(resubmit, ADMIN)
    assert w.submit_request_change(resubmit, ADMIN) == received
    assert received['status'] == 'SUBMITTED' and received['prior_version_lock_paused']
    overview = w.request_change_overview(record['submission_id'], ADMIN)
    assert overview['pending_change_id'] == received['id'] and overview['current_version_lock_paused']
    assert overview['version'] == record['version']
    queued, = w.request_change_review_queue(ADMIN)['changes']
    assert queued['id'] == received['id']
    old = w.request_change_state(returned['id'], ADMIN)
    assert old['status'] == 'SUPERSEDED' and old['superseded_by'] == received['id']
    assert old['review'] == returned['review'] and old['submission_confirmation'] == returned['submission_confirmation']
    assert w.request_change_state(sibling['id'], ADMIN)['status'] == 'SUPERSEDED'
    with pytest.raises(WorkflowError) as blocked:
        w.commit(commit_payload(old_plan), ADMIN)
    assert blocked.value.code == 'REQUEST_CHANGE_PENDING'
    approved = w.review_request_change(dict(request_id='approve-corrected', change_id=received['id'],
        expected_version=received['version'], decision='APPROVE', reason='已核实补充内容', valid_until=UNTIL), ADMIN)
    assert approved['new_request_version'] == record['version']+1
    overview = w.request_change_overview(record['submission_id'], ADMIN)
    assert not overview['current_version_lock_paused'] and overview['pending_change_id'] is None
    assert overview['version'] == approved['new_request_version']
    assert w.request_change_review_queue(ADMIN) == {'changes': []}
