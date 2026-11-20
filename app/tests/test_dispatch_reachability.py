"""Dispatch must begin from a known physical point at or after the current time."""
from copy import deepcopy
from datetime import timedelta

import pytest

from examples.workflow_example import site_example
from fit_model.engine import InputError, timestamp
from fit_model.workflow import Workflow, WorkflowError

ADMIN='local-admin'
NOW='2026-10-24T08:31:00+08:00'


def position(location='BASE',status='AT_LOCATION',observed_at=NOW,available_at=NOW,**extra):
    return dict(status=status,location=location,observed_at=observed_at,available_at=available_at,
                evidence_ref='TEST_PHYSICAL_POSITION',confirmed_by=ADMIN,**extra)


def scenario(start='08:35',end='08:50'):
    snap=site_example();snap['tasks']=snap['tasks'][:1];snap['workers']={'LI':snap['workers']['LI']}
    entry=snap['tasks'][0];entry['fit_input']['workers']=entry['fit_input']['workers'][:1];entry['expected_worker_ids']=['LI']
    entry['fit_input']['task'].update(duration_minutes=15,time_window=dict(start=f'2026-10-24T{start}:00+08:00',end=f'2026-10-24T{end}:00+08:00'))
    snap['travel']['BASE']['HOME_1']=24;snap['travel']['HOME_1']['BASE']=24
    return snap


def workflow(tmp_path,snapshot=None,now=NOW):
    clock=[timestamp(now)];w=Workflow(tmp_path/'dispatch.sqlite3',clock=lambda:clock[0])
    w.import_snapshot(dict(request_id='import',expected_revision=0,snapshot=snapshot or scenario()),ADMIN)
    return w,clock


def solve(w,backend='EXACT_GRID',key='solve'):
    return w.plan(dict(request_id=key,backend=backend,budget_seconds=5),ADMIN)


def report(w,**changes):
    data=dict(request_id='report',expected_revision=w.inspect(ADMIN)['revision'],worker_id='LI',status='AT_LOCATION',location='BASE',
              observed_at=w.now(),available_at=w.now(),evidence_ref='TEST_ATTENDANCE',verified=True)
    data.update(changes)
    return w.update_dispatch(data,ADMIN)


def confirm(w,plan):
    state=w.inspect(ADMIN);tasks={e['fit_input']['task']['task_id']:e['fit_input']['task'] for e in state['snapshot']['tasks']}
    for a in plan['assignments']:
        for kind,person in [('ELDER',tasks[a['task_id']]['elder_id'])]+[('WORKER',r['worker_id']) for r in a['roles']]:
            w.confirm(dict(request_id=f'{plan["proposal_id"]}-{a["task_id"]}-{person}',proposal_id=plan['proposal_id'],proposal_version=1,
                task_id=a['task_id'],kind=kind,person_id=person,mode='SELF',decision='ACCEPT',evidence_ref='TEST_CONFIRM',valid_until=plan['expires_at']),ADMIN)


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_original_0831_at_base_cannot_reach_0835_and_reports_0900(tmp_path,backend):
    w,_=workflow(tmp_path);report(w)
    plan=solve(w,backend)
    assert plan['assignments']==[] and plan['solver_status']=='OPTIMAL'
    rejected=plan['unassigned'][0]
    assert rejected['reasons']==['CURRENT_POSITION_TRAVEL']
    assert rejected['position_checks'][0]['detail']['earliest_start']=='2026-10-24T09:00:00+08:00'


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_missing_midshift_position_is_not_fabricated_from_0800(tmp_path,backend):
    snap=scenario()
    snap['workers']['LI']['ledger']=[dict(activity_id='lunch',kind='REST',start='2026-10-24T12:00:00+08:00',end='2026-10-24T12:30:00+08:00',location='BASE')]
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert plan['assignments']==[]
    assert plan['unassigned'][0]['reasons']==['CURRENT_LOCATION_REQUIRED']


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_reachable_later_window_is_still_assigned(tmp_path,backend):
    w,_=workflow(tmp_path,scenario('08:30','09:30'));report(w)
    plan=solve(w,backend)
    assert len(plan['assignments'])==1
    assert timestamp(plan['assignments'][0]['start'])>=timestamp('2026-10-24T09:00:00+08:00')


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_already_at_destination_can_take_urgent_task(tmp_path,backend):
    snap=scenario();snap['workers']['LI']['dispatch_state']=position('HOME_1',observed_at='2026-10-24T08:25:00+08:00',available_at='2026-10-24T08:25:00+08:00')
    w,_=workflow(tmp_path,snap)
    assert len(solve(w,backend)['assignments'])==1


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_in_transit_uses_destination_eta_and_preparation(tmp_path,backend):
    snap=scenario();snap['workers']['LI']['dispatch_state']=position(status='IN_TRANSIT',observed_at='2026-10-24T08:10:00+08:00',available_at='2026-10-24T08:34:00+08:00',destination='HOME_1')
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert plan['assignments']==[]
    assert plan['unassigned'][0]['position_checks'][0]['detail']['earliest_start']=='2026-10-24T08:39:00+08:00'


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_reachable_transit_and_later_window_remain_feasible(tmp_path,backend):
    snap=scenario('08:40','08:55');snap['workers']['LI']['dispatch_state']=position(status='IN_TRANSIT',observed_at='2026-10-24T08:10:00+08:00',available_at='2026-10-24T08:34:00+08:00',destination='HOME_1')
    w,_=workflow(tmp_path,snap)
    assert len(solve(w,backend)['assignments'])==1


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_overdue_transit_is_not_assumed_to_have_arrived(tmp_path,backend):
    snap=scenario();snap['workers']['LI']['dispatch_state']=position(status='IN_TRANSIT',observed_at='2026-10-24T08:00:00+08:00',available_at='2026-10-24T08:29:00+08:00',destination='HOME_1')
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert plan['assignments']==[] and plan['unassigned'][0]['reasons']==['TRANSIT_ARRIVAL_UPDATE_REQUIRED']


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_future_departure_readiness_is_respected(tmp_path,backend):
    snap=scenario('09:30','09:45');snap['workers']['LI']['dispatch_state']=position(available_at='2026-10-24T09:10:00+08:00')
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert plan['assignments']==[]
    assert plan['unassigned'][0]['position_checks'][0]['detail']['earliest_start']=='2026-10-24T09:39:00+08:00'


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_current_location_without_route_is_not_zero_travel(tmp_path,backend):
    snap=scenario();snap['workers']['LI']['dispatch_state']=position('NEW_LOCATION')
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert plan['assignments']==[] and plan['unassigned'][0]['reasons']==['CURRENT_POSITION_ROUTE_REQUIRED']


def test_time_passing_before_commit_requires_a_fresh_physical_check(tmp_path):
    w,clock=workflow(tmp_path,now='2026-10-24T08:00:00+08:00');report(w)
    plan=solve(w);assert len(plan['assignments'])==1;confirm(w,plan)
    clock[0]=timestamp('2026-10-24T08:10:00+08:00')
    with pytest.raises(WorkflowError,match='CURRENT_POSITION_TRAVEL'):
        w.commit(dict(commit_key='late-commit',proposal_id=plan['proposal_id'],proposal_version=1),ADMIN)
    assert w.inspect(ADMIN)['assignments']==[]


def test_location_change_invalidates_old_proposal(tmp_path):
    w,_=workflow(tmp_path,now='2026-10-24T08:00:00+08:00');plan=solve(w);confirm(w,plan)
    report(w)
    with pytest.raises(WorkflowError,match='use a new proposal'):
        w.commit(dict(commit_key='stale',proposal_id=plan['proposal_id'],proposal_version=1),ADMIN)


def test_actual_start_cannot_teleport_from_a_recent_base_report(tmp_path):
    w,clock=workflow(tmp_path,now='2026-10-24T08:00:00+08:00');plan=solve(w);confirm(w,plan)
    a=w.commit(dict(commit_key='commit',proposal_id=plan['proposal_id'],proposal_version=1),ADMIN)['assignments'][0]
    clock[0]=timestamp(NOW);report(w)
    clock[0]=timestamp(a['start'])
    with pytest.raises(InputError,match='实际到场时间与已知位置'):
        w.event(dict(event_id='teleport',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=[]),ADMIN)
    assert not w.inspect(ADMIN)['services']


def test_service_start_and_finish_update_persistent_location(tmp_path):
    w,clock=workflow(tmp_path,now='2026-10-24T08:00:00+08:00');plan=solve(w);confirm(w,plan)
    a=w.commit(dict(commit_key='commit',proposal_id=plan['proposal_id'],proposal_version=1),ADMIN)['assignments'][0]
    clock[0]=timestamp(a['start'])
    w.event(dict(event_id='start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=[]),ADMIN)
    assert w.inspect(ADMIN)['snapshot']['workers']['LI']['dispatch_state']['status']=='SERVING'
    with pytest.raises(InputError,match='仍在服务中'):report(w)
    clock[0]=timestamp(a['end'])
    w.event(dict(event_id='finish',assignment_id=a['assignment_id'],expected_version=1,type='FINISH',occurred_at=a['end'],completion='COMPLETE',items=['测试'],evidence_ref='TEST_FINISH'),ADMIN)
    restored=Workflow(w.path,clock=lambda:clock[0]).inspect(ADMIN)['snapshot']['workers']['LI']['dispatch_state']
    assert restored['status']=='AT_LOCATION' and restored['location']=='HOME_1' and restored['available_at']==a['end']


@pytest.mark.parametrize('changes',[
    dict(verified=False),dict(worker_id='missing'),dict(observed_at='2026-10-24T08:32:00+08:00'),
    dict(available_at='2026-10-24T08:30:00+08:00'),dict(status='SERVING'),dict(evidence_ref=''),
    dict(status='IN_TRANSIT',destination='BASE',available_at='2026-10-24T09:00:00+08:00'),
])
def test_dispatch_report_rejects_unverified_future_or_invalid_facts(tmp_path,changes):
    w,_=workflow(tmp_path);before=w.inspect(ADMIN)
    with pytest.raises(InputError):report(w,**changes)
    assert w.inspect(ADMIN)==before


def test_reports_are_versioned_idempotent_and_do_not_overwrite_newer_positions(tmp_path):
    w,clock=workflow(tmp_path);payload=dict(request_id='same',expected_revision=w.inspect(ADMIN)['revision'],worker_id='LI',
        status='AT_LOCATION',location='BASE',observed_at=NOW,available_at=NOW,evidence_ref='TEST',verified=True)
    first=w.update_dispatch(payload,ADMIN)
    assert w.update_dispatch(payload,ADMIN)==first
    with pytest.raises(WorkflowError,match='key already used'):w.update_dispatch(dict(payload,location='HOME_1'),ADMIN)
    with pytest.raises(WorkflowError,match='请刷新'):w.update_dispatch(dict(payload,request_id='stale'),ADMIN)
    clock[0]+=timedelta(minutes=1);report(w,request_id='new')
    with pytest.raises(InputError,match='较早的位置'):report(w,request_id='old',observed_at=NOW)


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_every_person_in_a_two_worker_task_must_be_reachable(tmp_path,backend):
    snap=scenario();second=deepcopy(site_example()['tasks'][0]['fit_input']['workers'][1]);second['worker_id']='ZHAO'
    snap['workers']['ZHAO']=deepcopy(snap['workers']['LI']);entry=snap['tasks'][0]
    entry['fit_input']['workers'].append(second);entry['expected_worker_ids'].append('ZHAO');entry['fit_input']['task']['roles'][0]['count']=2
    snap['workers']['LI']['dispatch_state']=position('HOME_1',observed_at='2026-10-24T08:20:00+08:00',available_at='2026-10-24T08:20:00+08:00')
    snap['workers']['ZHAO']['dispatch_state']=position()
    w,_=workflow(tmp_path,snap)
    assert solve(w,backend)['assignments']==[]


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_an_intermediate_visit_can_repair_nonmetric_position_route(tmp_path,backend):
    snap=scenario('08:58','09:13');snap['workers']['LI']['dispatch_state']=position()
    entry=deepcopy(snap['tasks'][0]);old_id=entry['fit_input']['task']['task_id']
    def rebind(value):
        if isinstance(value,dict):
            if value.get('task_id')==old_id:value['task_id']='INTERMEDIATE'
            for child in value.values():rebind(child)
        elif isinstance(value,list):
            for child in value:rebind(child)
    rebind(entry)
    entry['fit_input']['task'].update(location='HOME_2',time_window=dict(start='2026-10-24T08:37:00+08:00',end='2026-10-24T08:52:00+08:00'))
    snap['tasks'].append(entry);snap['travel']['BASE']['HOME_2']=1;snap['travel']['HOME_2']['HOME_1']=1
    w,_=workflow(tmp_path,snap);plan=solve(w,backend)
    assert {a['task_id'] for a in plan['assignments']}=={'T1','INTERMEDIATE'}


def test_worker_profile_rereview_preserves_last_physical_location(tmp_path):
    from tests.test_intake import setup, submit, approve, worker_data
    clock=[timestamp('2026-10-27T08:00:00+08:00')]
    w=Workflow(tmp_path/'profile.sqlite3',clock=lambda:clock[0]);setup(w)
    record=approve(w,submit(w))
    saved=report(w,worker_id=record['entity_id'],location='测试站')['dispatch_state']
    data=worker_data();data['experience_years']=3
    changed=w.submit_intake(dict(request_id='edit-profile',submission_id=record['submission_id'],expected_version=record['version'],data=data),ADMIN,'WORKER')
    approve(w,changed,request_id='approve-profile-second')
    assert w.inspect(ADMIN)['snapshot']['workers'][record['entity_id']]['dispatch_state']==saved
