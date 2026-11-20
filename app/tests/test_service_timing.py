"""Observed service timing must reserve real resources without changing consented plans."""
from datetime import timedelta

import pytest

from examples.workflow_example import site_example
from fit_model.agent_model import ChatModel
from fit_model.engine import InputError, timestamp
from fit_model.scheduling import activities
from fit_model.workflow import Workflow, WorkflowError

ADMIN = 'local-admin'


def prepared(tmp_path, *, second=False, window_end='10:30', shift_end='18:00'):
    clock = [timestamp('2026-10-23T10:00:00+08:00')]
    workflow = Workflow(tmp_path / 'observed.sqlite3', clock=lambda: clock[0],
                        agent_model=ChatModel(endpoint='',model='',api_key=''))
    snapshot = site_example()
    snapshot['workers'] = {'LI': snapshot['workers']['LI']}
    snapshot['workers']['LI']['availability'][0]['end'] = f'2026-10-24T{shift_end}:00+08:00'
    if not second:
        snapshot['tasks'] = snapshot['tasks'][:1]
    for entry in snapshot['tasks']:
        entry['fit_input']['workers'] = entry['fit_input']['workers'][:1]
        entry['expected_worker_ids'] = ['LI']
    snapshot['tasks'][0]['fit_input']['task']['time_window']['end'] = f'2026-10-24T{window_end}:00+08:00'
    if second:
        snapshot['tasks'][1]['fit_input']['task']['time_window'] = dict(start='2026-10-24T10:25:00+08:00', end='2026-10-24T11:25:00+08:00')
    workflow.import_snapshot(dict(request_id='import', expected_revision=0, snapshot=snapshot), ADMIN)
    proposal = workflow.plan(dict(request_id='solve'), ADMIN)
    assert len(proposal['assignments']) == len(snapshot['tasks'])
    for assignment in proposal['assignments']:
        task = next(e['fit_input']['task'] for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == assignment['task_id'])
        for kind, person in [('ELDER', task['elder_id']), ('WORKER', 'LI')]:
            workflow.confirm(dict(request_id=assignment['task_id'] + kind, proposal_id=proposal['proposal_id'], proposal_version=1, task_id=assignment['task_id'], kind=kind, person_id=person, mode='SELF', decision='ACCEPT', evidence_ref='TEST_CONSENT', valid_until=proposal['expires_at']), ADMIN)
    result = workflow.commit(dict(commit_key='commit', proposal_id=proposal['proposal_id'], proposal_version=1), ADMIN)
    assignments = {a['task_id']: a for a in result['assignments']}
    return workflow, clock, snapshot, assignments


def start(workflow, assignment, when, event_id='start'):
    return workflow.event(dict(event_id=event_id, assignment_id=assignment['assignment_id'], expected_version=0, type='START', occurred_at=when.isoformat(), actual_roles=assignment['roles'], actual_supervision=assignment['supervision']), ADMIN)


def finish(workflow, assignment, when, version=1):
    return workflow.event(dict(event_id='finish', assignment_id=assignment['assignment_id'], expected_version=version, type='FINISH', occurred_at=when.isoformat(), completion='COMPLETE', items=['TEST_SERVICE'], evidence_ref='TEST_FINISH'), ADMIN)


def test_late_start_preserves_plan_and_reserves_full_observed_duration(tmp_path):
    w, clock, _, assignments = prepared(tmp_path)
    a = assignments['T1']
    clock[0] = timestamp(a['start']) + timedelta(minutes=8)
    service = start(w, a, clock[0])
    expected_end = timestamp(a['end']) + timedelta(minutes=8)
    assert service['started_at'] == clock[0].isoformat()
    assert service['expected_end'] == expected_end.isoformat()
    saved = w.inspect(ADMIN)['assignments'][0]
    assert (saved['start'], saved['end']) == (a['start'], a['end'])
    assert saved['actual_start'] == service['started_at']
    assert activities(saved)[0]['end'] == expected_end.isoformat()
    # Other solves see the extended active commitment, not the old 10:00 release.
    assert w.plan(dict(request_id='during-service'), ADMIN)['validation']['valid']
    clock[0] = expected_end
    ended = finish(w, a, clock[0])
    assert ended['resource_review_required'] is False
    saved = w.inspect(ADMIN)['assignments'][0]
    assert saved['actual_start'] == service['started_at'] and saved['actual_end'] == expected_end.isoformat()
    assert saved['start'] == a['start'] and saved['end'] == a['end']


@pytest.mark.parametrize('delay,window_end,shift_end', [(-1, '10:30', '18:00'), (8, '10:00', '18:00'), (8, '10:30', '10:25')])
def test_early_start_window_overrun_or_late_return_cannot_start(tmp_path, delay, window_end, shift_end):
    w, clock, _, assignments = prepared(tmp_path, window_end=window_end, shift_end=shift_end)
    a = assignments['T1']
    clock[0] = timestamp(a['start']) + timedelta(minutes=delay)
    with pytest.raises(InputError):
        start(w, a, clock[0])
    state = w.inspect(ADMIN)
    assert not state['services']
    assert 'actual_start' not in state['assignments'][0]


def test_late_start_requires_current_admission_even_for_backdated_observation(tmp_path):
    w, clock, snapshot, assignments = prepared(tmp_path)
    a = assignments['T1']
    snapshot['tasks'][0]['fit_input']['workers'][0]['admission']['care']['authorization']['valid_until'] = '2026-10-24T09:05:00+08:00'
    w.import_snapshot(dict(request_id='expire-admission', expected_revision=w.inspect(ADMIN)['revision'], snapshot=snapshot), ADMIN)
    clock[0] = timestamp(a['start']) + timedelta(minutes=8)
    with pytest.raises(InputError):
        start(w, a, timestamp(a['start']))
    assert not w.inspect(ADMIN)['services']


def test_late_start_conflicting_with_next_route_requires_cancel_or_replan(tmp_path):
    w, clock, _, assignments = prepared(tmp_path, second=True)
    a = assignments['T1']
    clock[0] = timestamp(a['start']) + timedelta(minutes=8)
    with pytest.raises(InputError, match='TRAVEL'):
        start(w, a, clock[0])
    assert not w.inspect(ADMIN)['services']
    w.cancel(dict(request_id='cancel-next', assignment_id=assignments['T2']['assignment_id'], reason='Allow actual late arrival after explicit dispatch handling'), ADMIN)
    assert start(w, a, clock[0])['status'] == 'IN_PROGRESS'


def test_actual_finish_is_retained_and_conflicting_next_service_is_blocked(tmp_path):
    w, clock, _, assignments = prepared(tmp_path, second=True)
    a = assignments['T1']
    clock[0] = timestamp(a['start'])
    start(w, a, clock[0])
    clock[0] = timestamp(a['end']) + timedelta(minutes=10)
    ended = finish(w, a, clock[0])
    assert ended['resource_review_required'] is True
    assert any(c['code'] == 'TRAVEL' for c in ended['resource_validation']['checks'])
    state = w.inspect(ADMIN)
    assert state['services'][0]['status'] == 'COMPLETED'
    assert state['services'][0]['ended_at'] == clock[0].isoformat()
    assert any('checks' in n['body'] for n in state['outbox'] if n['kind'] == 'NOTICE')
    with pytest.raises(WorkflowError, match='Existing commitments fail current checks'):
        w.plan(dict(request_id='conflicted-plan'), ADMIN)
    clock[0] = timestamp(assignments['T2']['start'])
    with pytest.raises(InputError, match='TRAVEL'):
        start(w, assignments['T2'], clock[0], 'start-next')


def test_recorded_finish_outside_window_and_shift_is_an_explicit_exception(tmp_path):
    w, clock, _, assignments = prepared(tmp_path, shift_end='10:30')
    a = assignments['T1']
    clock[0] = timestamp(a['start'])
    start(w, a, clock[0])
    clock[0] = timestamp('2026-10-24T10:45:00+08:00')
    ended = finish(w, a, clock[0])
    assert ended['resource_review_required']
    failures = {c['code'] for c in ended['resource_validation']['checks']}
    assert {'ACTUAL_TIME_WINDOW', 'ACTUAL_AVAILABILITY'} <= failures
    assert w.inspect(ADMIN)['assignments'][0]['actual_end'] == clock[0].isoformat()


def test_late_start_pause_can_resume_before_extended_end(tmp_path):
    w, clock, _, assignments = prepared(tmp_path)
    a = assignments['T1']
    clock[0] = timestamp(a['start']) + timedelta(minutes=8)
    start(w, a, clock[0])
    clock[0] = timestamp(a['end'])
    w.event(dict(event_id='pause', assignment_id=a['assignment_id'], expected_version=1, type='PAUSE', occurred_at=clock[0].isoformat()), ADMIN)
    clock[0] += timedelta(minutes=1)
    resumed = w.event(dict(event_id='resume', assignment_id=a['assignment_id'], expected_version=2, type='RESUME', occurred_at=clock[0].isoformat()), ADMIN)
    assert resumed['status'] == 'IN_PROGRESS'


def test_unfinished_overdue_service_does_not_release_people_at_forecast_end(tmp_path):
    w, clock, _, assignments = prepared(tmp_path, second=True)
    a = assignments['T1']
    clock[0] = timestamp(a['start'])
    start(w, a, clock[0])
    clock[0] = timestamp(assignments['T2']['start'])
    with pytest.raises(InputError, match='still in another unfinished service'):
        start(w, assignments['T2'], clock[0], 'start-next')
    with pytest.raises(WorkflowError, match='passed its expected end'):
        w.plan(dict(request_id='overdue-plan'), ADMIN)
    assert w.inspect(ADMIN)['services'][0]['status'] == 'IN_PROGRESS'
