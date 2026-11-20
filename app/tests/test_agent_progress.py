"""Real Agent intake through scheduling and completion, scoped read tools and receipts."""
from datetime import timedelta
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from fit_model.agent_model import ChatModel
from fit_model.engine import canonical, timestamp
from fit_model.server import handler
from fit_model.workflow import Workflow, WorkflowError
from tests.test_intake import NOW, setup, approval, worker_data


ADMIN = 'local-admin'


def new_request(w, actor, profile, key='first'):
    session = w.create_agent_session(dict(request_id='session-'+key, elder_id=profile['elder_id']), actor)
    session = w.save_agent_draft(dict(request_id='draft-'+key, session_id=session['session_id'], expected_version=session['version'],
        fields=dict(service_type='LIFE_CARE', items=['协助进餐'], start='2026-10-28T09:00:00+08:00',
                    end='2026-10-28T10:00:00+08:00', duration_minutes=60)), actor)
    return w.submit_agent_request(dict(request_id='submit-'+key, session_id=session['session_id'],
                                      expected_version=session['version'], declaration=True), actor)


def base_workflow(root):
    clock = [timestamp(NOW)]
    w = Workflow(root / 'progress.sqlite3', clock=lambda:clock[0], automatic_travel=False,
                 agent_model=ChatModel(endpoint='', model='', api_key=''))
    family = w.create_account(dict(username='progress-family', password='family-password1'), 'FAMILY')
    other = w.create_account(dict(username='progress-other', password='family-password1'), 'FAMILY')
    profile = w.create_elder_profile(dict(request_id='profile', name='测试老人', submitted_by='SELF', relationship='',
        contact_name='测试联系人', phone='PRIVATE-PHONE', location='测试住所'), family['id'])
    session = new_request(w, family['id'], profile)
    return w, clock, family, other, profile, session


def scheduled_workflow(root, commit=True):
    env = base_workflow(root)
    w, clock, family, _, profile, session = env
    nurse = w.create_account(dict(username='progress-nurse', password='nurse-password1'))
    worker = w.submit_intake(dict(request_id='worker', data=worker_data()), nurse['id'], 'WORKER')
    setup(w)
    w.review_intake(approval(w, worker, confirmed_skill_groups=['DAILY']), ADMIN)
    record = w.inspect(ADMIN)['intake'][0]
    w.review_intake(approval(w, record), ADMIN)
    w.set_travel(dict(request_id='route', expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站', 'to':'测试住所'}, minutes=20, both=True, verified=True, evidence_ref='TEST_ROUTE'), ADMIN)
    proposal = w.plan(dict(request_id='plan'), ADMIN)
    assert len(proposal['assignments']) == 1
    assignment = proposal['assignments'][0]
    if commit:
        w.confirm(dict(request_id='elder-consent', proposal_id=proposal['proposal_id'], proposal_version=1,
            task_id=assignment['task_id'], kind='ELDER', person_id=profile['elder_id'], mode='SELF',
            decision='ACCEPT', confirmation_source='PHONE', confirmation_note='核实本次时间和护工后同意',
            valid_until=proposal['expires_at']), ADMIN)
        w.confirm(dict(request_id='worker-consent', proposal_id=proposal['proposal_id'], proposal_version=1,
            task_id=assignment['task_id'], kind='WORKER', person_id=nurse['worker_id'], mode='SELF',
            decision='ACCEPT', valid_until=proposal['expires_at']), nurse['id'])
        assignment = w.commit(dict(commit_key='lock', proposal_id=proposal['proposal_id'], proposal_version=1), ADMIN)['assignments'][0]
    return env, nurse, assignment, proposal


def ended_service(env, nurse, assignment, completion='COMPLETE'):
    w, clock, *_ = env
    clock[0] = timestamp(assignment['start'])
    service = w.event(dict(event_id='service-start', assignment_id=assignment['assignment_id'], expected_version=0,
                          type='START', occurred_at=clock[0].isoformat()), nurse['id'])
    clock[0] = timestamp(assignment['end'])
    return w.event(dict(event_id='service-end', assignment_id=assignment['assignment_id'], expected_version=1,
        type='FINISH', occurred_at=clock[0].isoformat(), completion=completion,
        items=service['task']['items'] if completion != 'NOT_COMPLETED' else [],
        note='' if completion == 'COMPLETE' else '未全部完成，请站点核实'), nurse['id'])


def completion_reply(service, clock, **changes):
    return dict(dict(request_id='complete', service_id=service['service_id'], expected_version=service['version'],
        decision='CONFIRM', source='SELF', respondent='测试老人', channel='PHONE', occurred_at=clock[0].isoformat(),
        note='逐项联系核实实际完成', verified=True), **changes)


@pytest.fixture
def env(tmp_path):
    return base_workflow(tmp_path)


def progress(env):
    w, _, family, _, _, session = env
    return w.agent_request_progress(session['submission']['submission_id'], family['id'])


def test_pending_history_works_before_site_setup_and_does_not_leak_raw_context(env):
    w, _, family, _, profile, session = env
    state = progress(env)
    assert state['phase'] == 'PENDING' and state['arrangements'] == []
    assert state['request']['items'] == ['协助进餐']
    assert state['followups'][0]['owner'] == 'STATION'
    page = w.agent_request_history(profile['elder_id'], family['id'])
    assert page['items'][0]['submission_id'] == session['submission']['submission_id']
    assert page['followups'] == w.agent_followups(profile['elder_id'], family['id'])['items']
    public = json.dumps(state, ensure_ascii=False)
    assert all(value not in public for value in ('PRIVATE-PHONE', 'submission_message_id', 'password_hash', 'agent_origin', 'messages'))
    assert w.agent_session_state(session['session_id'], family['id'])['progress']['phase'] == 'PENDING'


def test_real_proposal_commit_finish_and_confirmation_are_distinct(tmp_path):
    env, nurse, assignment, proposal = scheduled_workflow(tmp_path, commit=False)
    w, clock, family, _, profile, _ = env
    state = progress(env)
    assert state['phase'] == 'PROPOSED' and state['arrangements'] == []
    assert state['proposal']['suggested_time']['start'] == assignment['start']
    for kind, person, actor in [('ELDER', profile['elder_id'], ADMIN), ('WORKER', nurse['worker_id'], nurse['id'])]:
        w.confirm(dict(request_id='confirm-'+kind, proposal_id=proposal['proposal_id'], proposal_version=1,
            task_id=assignment['task_id'], kind=kind, person_id=person, mode='SELF', decision='ACCEPT',
            evidence_ref='TEST', valid_until=proposal['expires_at']), actor)
    assignment = w.commit(dict(commit_key='lock', proposal_id=proposal['proposal_id'], proposal_version=1), ADMIN)['assignments'][0]
    assert progress(env)['phase'] == 'COMMITTED'
    notice = w.inspect(ADMIN)['outbox'][0]
    w.notification(dict(request_id='manual-notification-receipt', outbox_id=notice['id'], status='DELIVERED', evidence_ref='MANUAL_RECEIPT'), ADMIN)
    assert progress(env)['notification']['channel'] == 'NOT_CONNECTED'
    service = ended_service(env, nurse, assignment)
    assert progress(env)['phase'] == 'PENDING_CONFIRMATION'
    clock[0] += timedelta(days=1)
    assert progress(env)['phase'] == 'PENDING_CONFIRMATION'
    w.complete_service(completion_reply(service, clock), ADMIN)
    state = progress(env)
    assert state['phase'] == 'CONFIRMED' and not state['followups']
    assert state['arrangements'][0]['participants'][0]['name'] == '测试护工'
    restored = Workflow(w.path, clock=lambda:clock[0], agent_model=ChatModel(endpoint='', model=''))
    assert restored.agent_request_progress(state['submission_id'], family['id']) == state


@pytest.mark.parametrize('legacy', [False, True])
def test_incomplete_and_legacy_completion_never_become_confirmed(tmp_path, legacy):
    env, nurse, assignment, _ = scheduled_workflow(tmp_path)
    w, clock, *_ = env
    service = ended_service(env, nurse, assignment, 'PARTIAL' if not legacy else 'COMPLETE')
    if legacy:
        with w.connect() as db:
            service.pop('closure_status')
            db.execute('UPDATE services SET body=? WHERE id=?', (canonical(service), service['service_id']))
        assert progress(env)['phase'] == 'HISTORICAL_UNKNOWN'
    else:
        assert progress(env)['phase'] == 'NEEDS_REVIEW'
        w.complete_service(completion_reply(service, clock, decision='CLOSE_INCOMPLETE', source='ADMIN_REVIEW'), ADMIN)
        assert progress(env)['phase'] == 'CLOSED_INCOMPLETE'
    assert progress(env)['phase'] != 'CONFIRMED'


@pytest.mark.parametrize('started', [False, True])
def test_time_passing_does_not_invent_service_events_or_release_resources(tmp_path, started):
    env, nurse, assignment, _ = scheduled_workflow(tmp_path)
    w, clock, *_ = env
    if started:
        clock[0] = timestamp(assignment['start'])
        w.event(dict(event_id='start', assignment_id=assignment['assignment_id'], expected_version=0,
                     type='START', occurred_at=clock[0].isoformat()), nurse['id'])
    clock[0] = timestamp(assignment['end']) + timedelta(hours=2)
    with w.connect() as db:
        before = list(db.iterdump())
    state = progress(env)
    assert state['phase'] == ('IN_PROGRESS' if started else 'COMMITTED')
    assert any(item['code'] == 'FINISH_UNREPORTED' for item in state['followups'])
    with w.connect() as db:
        assert list(db.iterdump()) == before


def test_cancelled_arrangement_keeps_demand_open_and_explicit_closure_is_distinct(tmp_path):
    env, _, assignment, _ = scheduled_workflow(tmp_path)
    w, *_ = env
    w.cancel(dict(request_id='cancel', assignment_id=assignment['assignment_id'], reason='原安排需要调整'), ADMIN)
    state = progress(env)
    assert state['phase'] == 'APPROVED'
    assert state['arrangements'][0]['phase'] == 'ARRANGEMENT_CANCELLED'
    w.housekeeping(dict(request_id='close', task_id=state['task_id'], reason='本人明确不再需要此服务'), ADMIN)
    state = progress(env)
    assert state['phase'] == 'CANCELLED' and state['closure']['reason'] == '本人明确不再需要此服务'


def test_expired_or_invalidated_proposals_are_not_current_suggestions(tmp_path):
    env, _, _, _ = scheduled_workflow(tmp_path, commit=False)
    w, clock, *_ = env
    assert progress(env)['phase'] == 'PROPOSED'
    clock[0] += timedelta(hours=1)
    assert progress(env)['phase'] == 'APPROVED' and progress(env)['proposal'] is None
    clock[0] -= timedelta(hours=1)
    w.set_travel(dict(request_id='new-route', expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站', 'to':'测试住所'}, minutes=25, both=True, verified=True, evidence_ref='UPDATED_ROUTE'), ADMIN)
    assert progress(env)['phase'] == 'APPROVED' and progress(env)['proposal'] is None


def test_window_elapsed_is_a_followup_without_implicit_expiry(env):
    w, clock, *_ = env
    clock[0] += timedelta(days=3)
    state = progress(env)
    assert state['phase'] == 'PENDING' and state['intake']['status'] == 'PENDING'
    assert any(item['code'] == 'WINDOW_ELAPSED' for item in state['followups'])


def test_unknown_solver_result_is_not_proof_that_no_caregiver_is_available(tmp_path):
    env, _, _, proposal = scheduled_workflow(tmp_path, commit=False)
    w, *_ = env
    with w.connect() as db:
        result = json.loads(db.execute('SELECT result FROM proposals WHERE id=?', (proposal['proposal_id'],)).fetchone()[0])
        result.update(solver_status='UNKNOWN', assignments=[], unassigned=[{'task_id':'SECRET_OTHER_TASK'}])
        db.execute('UPDATE proposals SET result=? WHERE id=?', (canonical(result), proposal['proposal_id']))
    state = progress(env)
    assert state['phase'] == 'APPROVED' and state['proposal']['solver_status'] == 'UNKNOWN'
    assert '不能认定无人可用' in state['proposal']['explanation']
    assert 'SECRET_OTHER_TASK' not in json.dumps(state)


def test_unknown_closure_cannot_be_reinterpreted_as_a_different_valid_phase(tmp_path):
    env, nurse, assignment, _ = scheduled_workflow(tmp_path)
    w, *_ = env
    service = ended_service(env, nurse, assignment)
    with w.connect() as db:
        service['closure_status'] = 'COMMITTED'
        db.execute('UPDATE services SET body=? WHERE id=?', (canonical(service), service['service_id']))
    assert progress(env)['phase'] == 'UNKNOWN'


def test_staff_revision_preserves_the_original_owners_history_permission(env):
    w, _, family, _, profile, session = env
    sid = session['submission']['submission_id']
    w.review_intake(dict(request_id='return', submission_id=sid, expected_version=1, decision='RETURN', reason='请补充'), ADMIN)
    revised = w.create_agent_session(dict(request_id='staff-revision', elder_id=profile['elder_id'], revise_submission_id=sid), ADMIN)
    w.submit_agent_request(dict(request_id='staff-submit', session_id=revised['session_id'], expected_version=revised['version'], declaration=True), ADMIN)
    assert progress(env)['phase'] == 'PENDING'
    items = w.agent_request_history(profile['elder_id'], family['id'])['items']
    assert len(items) == 1 and items[0]['submission_id'] == sid


def test_same_elder_binding_does_not_expose_another_accounts_private_requests(env):
    w, _, family, other, profile, session = env
    w.grant_elder_access(dict(request_id='grant', elder_id=profile['elder_id'], username=other['username'], confirmed=True), ADMIN)
    assert w.agent_request_history(profile['elder_id'], other['id'])['items'] == []
    with pytest.raises(WorkflowError) as error:
        w.agent_request_progress(session['submission']['submission_id'], other['id'])
    assert error.value.status == 403
    assert len(w.agent_request_history(profile['elder_id'], ADMIN)['items']) == 1
    w.grant_elder_access(dict(request_id='revoke', elder_id=profile['elder_id'], username=family['username'], confirmed=True, revoke=True), ADMIN)
    with pytest.raises(WorkflowError):
        progress(env)


def test_history_pagination_has_no_duplicates_and_checks_current_object_permission(env):
    w, _, family, other, profile, _ = env
    new_request(w, family['id'], profile, 'second')
    new_request(w, family['id'], profile, 'third')
    first = w.agent_request_history(profile['elder_id'], family['id'], limit=2)
    second = w.agent_request_history(profile['elder_id'], family['id'], limit=2, before=first['next_cursor'])
    ids = [item['submission_id'] for item in first['items'] + second['items']]
    assert len(ids) == len(set(ids)) == 3 and second['next_cursor'] is None
    with pytest.raises(WorkflowError):
        w.agent_request_history(profile['elder_id'], other['id'], before=first['next_cursor'])


def test_operation_receipts_are_owner_scoped_and_never_expose_the_stored_payload(env):
    w, _, family, other, profile, session = env
    receipt = w.agent_operation_result('agent_submit', 'submit-first', family['id'])
    assert receipt['status'] == 'RECORDED' and receipt['session_id'] == session['session_id']
    assert 'PRIVATE-PHONE' not in json.dumps(receipt) and 'payload' not in receipt
    assert w.agent_operation_result('agent_submit', 'submit-first', other['id'])['status'] == 'NOT_FOUND'
    assert w.agent_operation_result('agent_submit', 'not-yet-recorded', family['id'])['status'] == 'NOT_FOUND'
    assert w.agent_operation_result('agent_write', 'profile', family['id'])['elder_id'] == profile['elder_id']
    with pytest.raises(WorkflowError):
        w.agent_operation_result('commit', 'lock', family['id'])
    w.grant_elder_access(dict(request_id='revoke', elder_id=profile['elder_id'], username=family['username'], confirmed=True, revoke=True), ADMIN)
    with pytest.raises(WorkflowError):
        w.agent_operation_result('agent_submit', 'submit-first', family['id'])


def test_http_progress_receipts_pagination_and_cross_account_access(env):
    w, _, family, other, profile, session = env
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler(w.runs, w))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    def get(path, cookie=None, body=None):
        headers = {'Content-Type':'application/json'}
        if cookie:
            headers['Cookie'] = cookie
        request = Request(f'http://127.0.0.1:{server.server_port}' + path,
                          data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response), response.headers.get('Set-Cookie')
        except HTTPError as error:
            return error.code, json.load(error), None
    try:
        _, _, token = get('/auth/login', body=dict(username=family['username'], password='family-password1'))
        _, _, other_token = get('/auth/login', body=dict(username=other['username'], password='family-password1'))
        path = '/agent/profiles/' + profile['elder_id'] + '/requests'
        assert get(path)[0] == 401
        assert get(path, token)[1]['items'][0]['phase'] == 'PENDING'
        assert get(path, other_token)[0] == 403
        assert get(path + '?limit=bad', token)[0] == 422
        assert get(path + '?limit=0', token)[0] == 422
        assert get('/agent/requests/' + session['submission']['submission_id'], token)[1]['phase'] == 'PENDING'
        assert get('/agent/operations/agent_submit/submit-first', token)[1]['status'] == 'RECORDED'
        assert get('/agent/operations/agent_submit/submit-first', other_token)[1]['status'] == 'NOT_FOUND'
        assert get('/agent/staff/profiles/' + profile['elder_id'] + '/requests', token)[0] == 403
        assert get('/agent/profiles/' + profile['elder_id'] + '/followups', token)[1]['items']
    finally:
        server.shutdown(); server.server_close(); thread.join()
