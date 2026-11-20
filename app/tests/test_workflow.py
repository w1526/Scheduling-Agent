"""Acceptance tests for the full lifecycle, including adversarial state changes."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta
from http.client import RemoteDisconnected
import json
import sqlite3
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from examples.workflow_example import site_example
from examples.build_example import evidence
from fit_model.engine import evaluate, InputError, timestamp
from fit_model.scheduling import solve, validate, split_days
from fit_model.workflow import Workflow, WorkflowError
from fit_model.server import handler

ADMIN='local-admin'
NOW='2026-10-23T10:00:00+08:00'


@pytest.fixture
def env(tmp_path):
    clock=[timestamp(NOW)]
    w=Workflow(tmp_path/'care.db',clock=lambda:clock[0])
    s=site_example()
    w.import_snapshot(dict(request_id='import',expected_revision=0,snapshot=s),ADMIN)
    return w,s,clock


def calculate(s,**kwargs):
    fits={e['fit_input']['task']['task_id']:evaluate(e['fit_input']) for e in s['tasks']}
    return solve(s,fits,[],NOW,**kwargs)


def accept(w,proposal,skip=None):
    snapshot=site_example()
    for a in proposal['assignments']:
        task=next(e['fit_input']['task'] for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==a['task_id'])
        people=[('ELDER',task['elder_id'])]+[('WORKER',wid) for wid in sorted({r['worker_id'] for r in a['roles']}|{r['supervisor_id'] for r in a['supervision']})]
        for kind,person in people:
            if (a['task_id'],kind,person)==skip:continue
            w.confirm(dict(request_id=f"{proposal['proposal_id']}-{a['task_id']}-{person}",proposal_id=proposal['proposal_id'],proposal_version=1,task_id=a['task_id'],kind=kind,person_id=person,mode='SELF',decision='ACCEPT',evidence_ref='CONFIRMED-IN-TEST',valid_until='2026-10-24T09:00:00+08:00'),ADMIN)


@pytest.mark.parametrize('failure', [None, 'expired', 'old_version', 'resource'])
def test_confirmation_event_recovers_and_locks_whole_proposal(env, failure):
    w, _, clock = env
    p = w.plan(dict(request_id='automatic-commit-plan'), ADMIN)
    missing = ('T2', 'WORKER', 'LI')
    accept(w, p, skip=missing)
    w._process_confirmation_jobs()
    assert not w.inspect(ADMIN)['assignments']
    assert w.inspect(ADMIN)['proposals'][0]['auto_commit']['status'] == 'WAITING'
    accept(w, p)
    if failure == 'expired':
        clock[0] += timedelta(minutes=31)
    if failure == 'old_version':
        with w.connect() as db:
            db.execute("""UPDATE confirmations SET body=json_set(body,'$.proposal_version',0)
                          WHERE proposal_id=? AND json_extract(body,'$.task_id')='T2'
                            AND json_extract(body,'$.kind')='WORKER'""", (p['proposal_id'],))
    restarted = Workflow(w.path, clock=w.clock, automatic_travel=False)
    if failure == 'resource':
        from unittest.mock import patch
        with patch.object(restarted, 'check_active_release',
                          side_effect=WorkflowError('ACTIVE_SERVICE_REVIEW_REQUIRED', 'fixture')):
            restarted._process_confirmation_jobs()
    else:
        restarted._process_confirmation_jobs()
    restarted._process_confirmation_jobs()
    state = restarted.inspect(ADMIN)
    expected = {None: ('COMMITTED', None), 'expired': ('NEEDS_ATTENTION', 'EXPIRED_PROPOSAL'),
                'old_version': ('WAITING', 'CONFIRMATION_REQUIRED'),
                'resource': ('NEEDS_ATTENTION', 'ACTIVE_SERVICE_REVIEW_REQUIRED')}
    status, code = expected[failure]
    assert state['proposals'][0]['auto_commit'] == dict(status=status, code=code)
    assert len(state['assignments']) == (len(p['assignments']) if not failure else 0)


@pytest.mark.parametrize('ref', ['', '   ', None, 123])
def test_confirmation_requires_traceable_reference(env,ref):
    w,_,_=env
    p=w.plan(dict(request_id='missing-reference-plan'),ADMIN)
    before=w.inspect(ADMIN)
    with pytest.raises(InputError,match='无需自行编写凭据编号'):
        w.confirm(dict(request_id='missing-reference',proposal_id=p['proposal_id'],proposal_version=1,
                       task_id='T1',kind='ELDER',person_id='E1',mode='SELF',decision='ACCEPT',
                       evidence_ref=ref,valid_until=p['expires_at']),ADMIN)
    after=w.inspect(ADMIN)
    assert after['confirmations']==before['confirmations']
    assert after['revision']==before['revision']


def operator_confirmation(p,**changes):
    return dict(dict(request_id='operator-confirm',proposal_id=p['proposal_id'],proposal_version=1,
                     task_id='T1',kind='ELDER',person_id='E1',mode='SELF',decision='ACCEPT',
                     confirmation_source='PHONE',confirmation_note=' 已电话说明安排，老人本人接受本次服务。 ',
                     valid_until=p['expires_at']),**changes)


@pytest.mark.parametrize('source',['PHONE','IN_PERSON','MESSAGE'])
def test_confirmation_generates_reference_and_replays_exact_record(env,source):
    w,_,_=env;p=w.plan(dict(request_id='new-confirm-plan'),ADMIN)
    payload=operator_confirmation(p,confirmation_source=source,external_evidence_ref='')
    record=w.confirm(payload,ADMIN)
    assert record['evidence_ref']==record['confirmation_id']
    assert record['capture_method']=='ADMIN_RECORDED'
    assert record['recorded_by']==ADMIN and record['recorded_at']==w.now()
    assert record['confirmation_note']=='已电话说明安排，老人本人接受本次服务。'
    assert record['external_evidence_ref']==''
    assert w.confirm(payload,ADMIN)==record
    assert len(w.inspect(ADMIN)['confirmations'])==1


@pytest.mark.parametrize('changes',[
    dict(confirmation_source='ONLINE'),dict(confirmation_note='   '),dict(confirmation_note=123),
    dict(confirmation_note='长'*1001),dict(external_evidence_ref=123),dict(external_evidence_ref='长'*301),
    dict(kind='WORKER',person_id='ZHAO',mode='PROXY'),
])
def test_operator_confirmation_invalid_facts_do_not_write(env,changes):
    w,_,_=env;p=w.plan(dict(request_id='invalid-confirm-plan'),ADMIN)
    before=w.inspect(ADMIN)
    with pytest.raises(InputError):w.confirm(operator_confirmation(p,**changes),ADMIN)
    after=w.inspect(ADMIN)
    assert after['confirmations']==before['confirmations']
    assert after['revision']==before['revision']


@pytest.mark.parametrize('kind,person',[('ELDER','E1'),('WORKER','ZHAO')])
def test_operator_decline_links_generated_reference_to_admission(env,kind,person):
    w,_,_=env;p=w.plan(dict(request_id='decline-confirm-plan'),ADMIN)
    record=w.confirm(operator_confirmation(p,kind=kind,person_id=person,decision='DECLINE',
                                          confirmation_note='对方明确表示拒绝本次安排。',external_evidence_ref='SIGNED-001'),ADMIN)
    assert record['external_evidence_ref']=='SIGNED-001'
    snapshot=w.inspect(ADMIN)['snapshot']
    worker=next(x for e in snapshot['tasks'] if e['fit_input']['task']['task_id']=='T1'
                for x in e['fit_input']['workers'] if x['worker_id']=='ZHAO')
    name='willingness' if kind=='WORKER' else 'elder_acceptance'
    assert worker['admission']['care'][name]['evidence_ref']==record['confirmation_id']
    assert worker['admission']['care'][name]['value'] is False


def committed(env):
    w,s,clock=env
    p=w.plan(dict(request_id='solve'),ADMIN)
    accept(w,p)
    result=w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    return p,result


def finished(env):
    w,s,clock=env;p,result=committed(env)
    a=next(a for a in result['assignments'] if a['task_id']=='T1')
    clock[0]=timestamp(a['start'])
    service=w.event(dict(event_id='start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=a['supervision']),ADMIN)
    clock[0]=timestamp(a['end'])
    end=w.event(dict(event_id='finish',assignment_id=a['assignment_id'],expected_version=1,type='FINISH',occurred_at=a['end'],completion='COMPLETE',items=service['task']['items'],evidence_ref='DONE'),ADMIN)
    end=w.complete_service(dict(request_id='confirm-finish',service_id=end['service_id'],expected_version=end['version'],decision='CONFIRM',source='SELF',respondent='测试老人',channel='PHONE',occurred_at=a['end'],note='已电话核实全部项目完成',verified=True),ADMIN)
    return p,result,a,end


def feedback(service,source='SELF',**changes):
    return dict(request_id='fb-'+source,service_id=service['service_id'],worker_id='ZHAO',version=1,source=source,answer='YES',question_version='1',evidence_ref='FB',**changes)


def review(service,outcome='SUCCESS'):
    return dict(request_id='review',service_id=service['service_id'],worker_id='ZHAO',version=1,outcome=outcome,standard_version='DEMO-STANDARD',reason='已按约完成并复核',evidence_ref='REVIEW')


def test_document_global_solution():
    s=site_example();r=calculate(s)
    assert r['solver_status']=='OPTIMAL' and r['coverage_status']=='FULL'
    assert [(a['task_id'],a['roles'][0]['worker_id']) for a in r['assignments']]==[('T1','ZHAO'),('T2','LI')]
    assert sum(a['roles'][0]['fit_total'] for a in r['assignments'])==pytest.approx(126)
    assert r['validation']['valid']
    assert [c['total'] for c in evaluate(s['tasks'][0]['fit_input'])['roles'][0]['independent']]==pytest.approx([80.5,54.5,51])


@pytest.mark.parametrize('fault',['unavailable','expired_auth','unknown_path','work_limit','equipment','payment','refusal'])
def test_hard_conditions_prevent_full_coverage(fault):
    s=site_example()
    if fault=='unavailable':s['workers']['LI']['availability']=[]
    if fault=='expired_auth':s['tasks'][1]['fit_input']['workers'][0]['admission']['care']['authorization']['valid_until']='2026-10-24T09:30:00+08:00'
    if fault=='unknown_path':del s['travel']['BASE']['HOME_2']
    if fault=='work_limit':s['workers']['LI']['daily_limit_minutes']=60
    if fault=='equipment':s['tasks'][1]['equipment_status']='REVIEW'
    if fault=='payment':s['tasks'][1]['payment_status']='REVIEW'
    if fault=='refusal':s['tasks'][1]['fit_input']['workers'][0]['admission']['care']['willingness']['value']=False
    r=calculate(s)
    assert r['coverage_status']=='PARTIAL'
    assert 'T2' in {a['task_id'] for a in r['unassigned']}
    assert r['validation']['valid']


def test_timeout_is_not_proof_no_workers():
    r=calculate(site_example(),max_nodes=1)
    assert r['solver_status']=='UNKNOWN' and r['coverage_status']=='NOT_EVALUATED'
    assert not r['search_complete'] and not r['assignments']


def test_optimal_can_have_zero_coverage():
    s=site_example()
    for e in s['tasks']:
        for w in e['fit_input']['workers']:w['admission']['care']['authorization']['value']='DENIED'
    r=calculate(s)
    assert r['solver_status']=='OPTIMAL' and r['coverage_status']=='PARTIAL'
    assert all(a['reasons']==['NO_ADMISSION_CANDIDATE'] for a in r['unassigned'])


def test_actual_adjacent_travel():
    s=site_example()
    s['tasks'][0]['fit_input']['task']['time_window']={'start':'2026-10-24T10:10:00+08:00','end':'2026-10-24T11:10:00+08:00'}
    r=calculate(s)
    assert r['coverage_status']=='FULL'
    assert next(a for a in r['assignments'] if a['task_id']=='T1')['roles'][0]['worker_id']=='ZHAO'
    a=deepcopy(r['assignments']);a[0]['roles'][0]['worker_id']='LI'
    report=validate(s,a,now=NOW)
    assert any(c['code']=='TRAVEL' and c['status']=='FAIL' for c in report['checks'])


def test_ledger_outside_horizon_counts_in_week():
    s=site_example();s['workers']['LI']['weekly_limit_minutes']=100
    s['workers']['LI']['ledger']=[dict(activity_id='past',start='2026-10-22T09:00:00+08:00',end='2026-10-22T10:30:00+08:00',location='BASE',kind='WORK')]
    r=calculate(s)
    assert r['coverage_status']=='PARTIAL'


def supervised_site():
    s=site_example();s['tasks']=s['tasks'][:1]
    e=s['tasks'][0];e['fit_input']['task']['roles'][0]['count']=2
    e['fit_input']['workers'][0]['admission']['care']['authorization']['value']='SUPERVISED'
    e['fit_input']['workers']=e['fit_input']['workers'][:2]
    e['expected_worker_ids']=['LI','ZHAO']
    s['workers']['WU']['supervision_grants']=[evidence('SUP',task_id='T1',plan_version=3,role_id='care',scope='全程生活照护',mode='ON_SITE',eligible=True,willing=True,protected=False,max_parallel=1)]
    return s


def test_multirole_requires_complete_supervision():
    s=supervised_site();r=calculate(s)
    assert r['coverage_status']=='FULL' and len(r['assignments'])==1
    assert len(r['assignments'][0]['roles'])==2
    assert r['assignments'][0]['supervision'][0]['supervisor_id']=='WU'
    s['workers']['WU']['availability']=[]
    assert calculate(s)['assignments']==[]


def test_no_self_supervision_or_reused_person():
    s=supervised_site();r=calculate(s);a=deepcopy(r['assignments'])
    a[0]['supervision'][0]['supervisor_id']='LI'
    assert not validate(s,a,now=NOW)['valid']
    a=deepcopy(r['assignments']);a[0]['roles'][1]['worker_id']=a[0]['roles'][0]['worker_id']
    assert not validate(s,a,now=NOW)['valid']


def test_supervisor_can_explicitly_dual_role():
    s=supervised_site();s['tasks'][0]['fit_input']['task']['roles'][0]['supervision']['role_exclusivity']=False
    s['workers']['ZHAO']['supervision_grants']=s['workers']['WU'].pop('supervision_grants')
    r=calculate(s)
    assert r['coverage_status']=='FULL'
    assert r['assignments'][0]['supervision'][0]['supervisor_id']=='ZHAO'


def test_remote_supervision_fails_closed():
    s=supervised_site();s['tasks'][0]['fit_input']['task']['roles'][0]['supervision']['mode']='REMOTE'
    assert calculate(s)['assignments']==[]


def test_day_split_is_shanghai_not_host_timezone():
    values=list(split_days(timestamp('2026-10-23T15:30:00+00:00'),timestamp('2026-10-23T16:30:00+00:00')))
    assert [str(d) for d,m in values]==['2026-10-23','2026-10-24']
    assert [m for d,m in values]==[30,30]


def test_commit_requires_every_confirmation(env):
    w,s,c=env;p=w.plan(dict(request_id='solve'),ADMIN)
    accept(w,p,('T2','WORKER','LI'))
    assert w.inspect(ADMIN)['proposals'][0]['confirmation_blockers'] == [
        dict(task_id='T2',kind='WORKER',person_id='LI',reason='MISSING')]
    with pytest.raises(WorkflowError,match='T2/WORKER/LI'):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    assert not w.inspect(ADMIN)['assignments']
    accept(w,p)
    assert w.inspect(ADMIN)['proposals'][0]['confirmation_blockers'] == []


@pytest.mark.parametrize('decision',['BACKUP','UNKNOWN'])
def test_backup_or_no_reply_not_consent(env,decision):
    w,s,c=env;p=w.plan(dict(request_id='solve'),ADMIN);accept(w,p)
    w.confirm(dict(request_id='changed-mind',proposal_id=p['proposal_id'],proposal_version=1,task_id='T1',kind='ELDER',person_id='E1',mode='SELF',decision=decision,evidence_ref='C',valid_until='2026-10-24T09:00:00+08:00'),ADMIN)
    assert w.inspect(ADMIN)['proposals'][0]['confirmation_blockers'] == [
        dict(task_id='T1',kind='ELDER',person_id='E1',reason='MISSING' if decision=='UNKNOWN' else decision)]
    with pytest.raises(WorkflowError):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    assert not w.inspect(ADMIN)['assignments']


def test_explicit_decline_updates_admission_without_changing_R(env):
    w,s,c=env;p=w.plan(dict(request_id='solve'),ADMIN)
    w.confirm(dict(request_id='no',proposal_id=p['proposal_id'],proposal_version=1,task_id='T1',kind='ELDER',person_id='E1',mode='SELF',decision='DECLINE',evidence_ref='NO',valid_until='2026-10-24T09:00:00+08:00'),ADMIN)
    r=w.recompute(dict(task_id='T1'),ADMIN)['result']
    assert r['roles'][0]['blocked'][0]['worker_id']=='ZHAO'
    assert not w.inspect(ADMIN)['assignments']


def test_stale_snapshot_cannot_commit(env):
    w,s,c=env;p=w.plan(dict(request_id='solve'),ADMIN);accept(w,p)
    s['workers']['ZHAO']['availability']=[]
    w.import_snapshot(dict(request_id='update',expected_revision=1,snapshot=s),ADMIN)
    with pytest.raises(WorkflowError,match='new proposal'):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)


def test_expired_confirmation_and_proposal(env):
    w,s,c=env;p=w.plan(dict(request_id='solve'),ADMIN);accept(w,p)
    c[0]+=timedelta(minutes=31)
    with pytest.raises(WorkflowError,match='expired'):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)


def test_commit_idempotency_and_changed_payload(env):
    w,s,c=env;p,r=committed(env)
    again=w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    assert again==r and len(w.inspect(ADMIN)['assignments'])==2
    with pytest.raises(WorkflowError,match='different content'):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=2),ADMIN)


def test_two_operators_cannot_double_book(env):
    w,s,c=env
    p1=w.plan(dict(request_id='p1'),ADMIN);p2=w.plan(dict(request_id='p2'),ADMIN)
    accept(w,p1);accept(w,p2)
    contenders=threading.Barrier(2)
    def run(p):
        contenders.wait(timeout=10)
        try:return w.commit(dict(commit_key=p['proposal_id'],proposal_id=p['proposal_id'],proposal_version=1),ADMIN)['status']
        except WorkflowError as error:return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(run,[p1,p2]))
    assert sorted(results)==['COMMITTED','STALE_PROPOSAL']
    saved=w.inspect(ADMIN)
    assert len(saved['assignments'])==2
    assert len({a['proposal_id'] for a in saved['assignments']})==1
    assert sorted(p['status'] for p in saved['proposals'])==['COMMITTED','INVALIDATED']
    assert sum(event['kind']=='NOTICE' for event in saved['outbox'])==2


@pytest.mark.parametrize('interruption', ['before_commit', 'before_http_response'])
def test_formal_commit_survives_interruption_without_duplicate_records(env, monkeypatch, interruption):
    workflow, _, clock = env
    proposal = workflow.plan(dict(request_id='interrupt-plan'), ADMIN)
    accept(workflow, proposal)
    expected = len(proposal['assignments'])
    payload = dict(commit_key='interrupted-commit', proposal_id=proposal['proposal_id'], proposal_version=1)
    lost_response = []

    class Interrupted(BaseException):
        pass

    def commit_state(instance):
        with instance.connect() as db:
            return (
                db.execute('SELECT COUNT(*) FROM assignments').fetchone()[0],
                db.execute("SELECT COUNT(*) FROM outbox WHERE kind='NOTICE'").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM workflow_requests WHERE kind='commit' AND key=?",
                           (payload['commit_key'],)).fetchone()[0],
                db.execute("SELECT COUNT(*) FROM workflow_audit WHERE action='commit' AND actor=? "
                           "AND json_extract(body, '$.commit_key')=?", (ADMIN, payload['commit_key'])).fetchone()[0],
                db.execute('SELECT status FROM proposals WHERE id=?', (proposal['proposal_id'],)).fetchone()[0],
            )

    if interruption == 'before_commit':
        audit = workflow.audit

        def interrupt_after_audit(db, actor, action, body):
            audit(db, actor, action, body)
            assert db.execute('SELECT COUNT(*) FROM assignments').fetchone()[0] == expected
            raise Interrupted

        with monkeypatch.context() as patches:
            patches.setattr(workflow, 'audit', interrupt_after_audit)
            with pytest.raises(Interrupted):
                workflow.commit(payload, ADMIN)
        assert commit_state(workflow) == (0, 0, 0, 0, 'PROPOSED')
    else:
        route_handler = handler(workflow.runs, workflow)

        class LostResponseHandler(route_handler):
            def respond(self, status, body):
                assert status == 200 and body['status'] == 'COMMITTED'
                lost_response.append(body)
                self.close_connection = True

        with ThreadingHTTPServer(('127.0.0.1', 0), LostResponseHandler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                request = Request(f'http://127.0.0.1:{server.server_port}/schedule/commit',
                                  data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
                with pytest.raises(RemoteDisconnected):
                    urlopen(request, timeout=5)
            finally:
                server.shutdown()
                worker.join(timeout=5)
        assert commit_state(workflow) == (expected, expected, 1, 1, 'COMMITTED')

    restarted = Workflow(workflow.path, clock=lambda: clock[0], automatic_travel=False)
    saved = restarted.commit(payload, ADMIN)
    assert saved == restarted.commit(payload, ADMIN)
    if interruption == 'before_http_response':
        assert lost_response == [saved]
    assert saved['status'] == 'COMMITTED'
    assert commit_state(restarted) == (expected, expected, 1, 1, 'COMMITTED')


def test_replan_atomic_replacement_and_stability(env):
    w,s,c=env;p,r=committed(env)
    ids=[a['assignment_id'] for a in r['assignments']]
    new=w.plan(dict(request_id='replan',replace_assignment_ids=ids),ADMIN,replan=True)
    assert [a['roles'] for a in new['assignments']]==[a['roles'] for a in r['assignments']]
    # Draft leaves the old commitments intact until replacement is confirmed.
    assert all(a['status']=='COMMITTED' for a in w.inspect(ADMIN)['assignments'])
    accept(w,new)
    w.commit(dict(commit_key='replace',proposal_id=new['proposal_id'],proposal_version=1),ADMIN)
    assert [a['status'] for a in w.inspect(ADMIN)['assignments']].count('REPLACED')==2


def test_cancel_releases_future_commitment(env):
    w,s,c=env;p,r=committed(env)
    w.cancel(dict(request_id='cancel',assignment_id=r['assignments'][0]['assignment_id'],reason='请假'),ADMIN)
    assert w.plan(dict(request_id='new'),ADMIN)['assignments'][0]['task_id']=='T1'


def test_notification_failure_does_not_cancel_commit(env):
    w,s,c=env;committed(env)
    notice=w.inspect(ADMIN)['outbox'][0]
    w.notification(dict(request_id='failed-notice',outbox_id=notice['id'],status='PENDING',evidence_ref='NETWORK_FAILURE'),ADMIN)
    assert all(a['status']=='COMMITTED' for a in w.inspect(ADMIN)['assignments'])
    assert w.inspect(ADMIN)['outbox'][0]['attempts']==1


def test_current_revocation_prevents_service_start(env):
    w,s,c=env;p,r=committed(env);a=r['assignments'][0]
    s['tasks'][0]['fit_input']['workers'][1]['admission']['care']['authorization']['value']='DENIED'
    w.import_snapshot(dict(request_id='revoked',expected_revision=2,snapshot=s),ADMIN)
    c[0]=timestamp(a['start'])
    with pytest.raises(InputError):w.event(dict(event_id='start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=a['supervision']),ADMIN)
    assert not w.inspect(ADMIN)['services']


def test_no_automatic_success_after_finish(env):
    w,s,c=env;p,r,a,svc=finished(env)
    before=w.recompute(dict(task_id='T1'),ADMIN)['result']
    z=next(x for x in before['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['total']==pytest.approx(54.5)
    assert not [x for x in w.inspect(ADMIN)['outbox'] if x['kind']=='EVIDENCE']


def test_end_to_end_feedback_recompute_keeps_old_snapshot(env):
    w,s,c=env;p,r,a,svc=finished(env)
    old=w.runs.replay(p['fit_run_ids']['T1'])
    for source in ('SELF','WORKER'):w.evidence_record(feedback(svc,source),ADMIN,'feedback')
    w.evidence_record(review(svc),ADMIN,'fulfillment')
    assert next(x for x in w.recompute(dict(task_id='T1'),ADMIN)['result']['roles'][0]['independent'] if x['worker_id']=='ZHAO')['total']==pytest.approx(54.5)
    published=w.publish(dict(request_id='publish'),ADMIN);assert published['count']==3
    result=w.recompute(dict(task_id='T1'),ADMIN)['result']
    z=next(x for x in result['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['total']==pytest.approx(59.77272727)
    assert z['scores']['R']==pytest.approx(2/3) and z['scores']['L']==pytest.approx(9/11)
    assert w.runs.replay(p['fit_run_ids']['T1'])==old
    assert w.publish(dict(request_id='publish'),ADMIN)==published
    assert w.publish(dict(request_id='publish-again'),ADMIN)['count']==0


@pytest.mark.parametrize('outcome',['EXTERNAL_CAUSE','PENDING_REVIEW','NOT_DUE'])
def test_external_and_pending_never_count_failure(env,outcome):
    w,s,c=env;_,_,_,svc=finished(env)
    w.evidence_record(review(svc,outcome),ADMIN,'fulfillment');w.publish(dict(request_id='publish'),ADMIN)
    z=next(x for x in w.recompute(dict(task_id='T1'),ADMIN)['result']['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['sample_counts']['L']==8 and z['scores']['L']==.8


def test_missing_reply_does_not_become_yes(env):
    w,s,c=env;_,_,_,svc=finished(env)
    f=feedback(svc);f['answer']='UNKNOWN'
    w.evidence_record(f,ADMIN,'feedback');w.evidence_record(feedback(svc,'WORKER'),ADMIN,'feedback');w.publish(dict(request_id='publish'),ADMIN)
    z=next(x for x in w.recompute(dict(task_id='T1'),ADMIN)['result']['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['scores']['R']==.5 and z['sample_counts']['elder']==0


def test_feedback_revision_replaces_without_duplicate_count(env):
    w,s,c=env;_,_,_,svc=finished(env)
    f=feedback(svc);w.evidence_record(f,ADMIN,'feedback')
    f.update(request_id='correction',version=2,answer='NO');w.evidence_record(f,ADMIN,'feedback')
    w.publish(dict(request_id='publish'),ADMIN)
    z=next(x for x in w.recompute(dict(task_id='T1'),ADMIN)['result']['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['sample_counts']['elder']==1 and z['scores']['R']==pytest.approx(1/3)
    f.update(request_id='old-late',version=1)
    with pytest.raises(InputError,match='revision'):w.evidence_record(f,ADMIN,'feedback')


def test_wrong_pair_and_unauthorized_proxy_rejected(env):
    w,s,c=env;_,_,_,svc=finished(env)
    f=feedback(svc);f['worker_id']='WU'
    with pytest.raises(InputError):w.evidence_record(f,ADMIN,'feedback')
    f=feedback(svc,'PROXY',proxy_identity='family')
    with pytest.raises(InputError):w.evidence_record(f,ADMIN,'feedback')


def test_multiplayer_statistics_sequences_remain_separate():
    data=site_example()['tasks'][0]['fit_input']
    records=[]
    for wid in ('LI','ZHAO'):
        records.append(evidence('x'+wid,service_id='shared-service',sequence_id='shared-service:'+wid,worker_id=wid,service_type='LIFE_CARE',settled=True,outcome='SUCCESS'))
    data['fulfillment']=records
    result=evaluate(data)
    assert all(x['sample_counts']['L']==1 for x in result['roles'][0]['independent'] if x['worker_id'] in ('LI','ZHAO'))


def test_no_role_claim_from_payload(env):
    w,s,c=env
    with pytest.raises(WorkflowError) as err:w.import_snapshot(dict(request_id='hack',snapshot=s,expected_revision=1,role='ADMIN'),'unknown')
    assert err.value.status==403


def test_recorder_cannot_attribute_fault(env):
    w,s,c=env;_,_,_,svc=finished(env);w.operators['recorder']={'RECORDER'}
    with pytest.raises(WorkflowError):w.evidence_record(review(svc,'ATTRIBUTABLE_FAILURE'),'recorder','fulfillment')


def test_service_event_idempotent(env):
    w,s,c=env;p,r=committed(env);a=r['assignments'][0];c[0]=timestamp(a['start'])
    event=dict(event_id='start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=a['supervision'])
    one=w.event(event,ADMIN);assert w.event(event,ADMIN)==one
    assert len(w.inspect(ADMIN)['services'])==1


def test_actual_times_do_not_erase_confirmed_plan(env):
    w,s,c=env;p,r,a,svc=finished(env)
    saved=next(x for x in w.inspect(ADMIN)['assignments'] if x['assignment_id']==a['assignment_id'])
    assert saved['start']==a['start'] and saved['end']==a['end']
    assert saved['actual_start']==a['start'] and saved['actual_end']==a['end']


def test_http_full_lifecycle_and_security(env):
    w,s,c=env
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def post(path,body,origin=None):
        headers={'Content-Type':'application/json'}
        if origin:headers['Origin']=origin
        return json.load(urlopen(Request(base+path,data=json.dumps(body).encode(),headers=headers),timeout=10))
    try:
        assert json.load(urlopen(base+'/health'))['scope']=='01-06'
        assert json.load(urlopen(base+'/system/state'))['site_id']==s['site_id']
        with pytest.raises(HTTPError) as error:post('/schedule/solve',dict(request_id='origin'),origin='https://evil.invalid')
        assert error.value.code==403
        p=post('/schedule/solve',dict(request_id='http-plan'),origin=base);accept(w,p)
        result=post('/schedule/commit',dict(commit_key='http-commit',proposal_id=p['proposal_id'],proposal_version=1))
        assert len(result['assignments'])==2
        a=result['assignments'][0];c[0]=timestamp(a['start'])
        svc=post('/services/events',dict(event_id='http-start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=a['supervision']))
        assert svc['status']=='IN_PROGRESS'
        with w.connect() as db:
            assert db.execute('SELECT actor FROM workflow_audit ORDER BY id DESC LIMIT 1').fetchone()['actor']=='local-admin'
    finally:
        server.shutdown();server.server_close();thread.join()


def test_priority_before_fit_score():
    s=site_example()
    s['tasks'][0]['fit_input']['workers']=s['tasks'][0]['fit_input']['workers'][:1]
    s['tasks'][0]['expected_worker_ids']=['LI']
    s['tasks'][1]['priority']=0
    r=calculate(s)
    assert [a['task_id'] for a in r['assignments']]==['T2']


def test_replan_stability_before_fit_score():
    s=site_example();base=calculate(s)['assignments']
    base[0]['roles'][0].update(worker_id='WU',fit_total=51)
    result=calculate(s,mode='REPLAN',baseline=base)
    assert result['assignments'][0]['roles'][0]['worker_id']=='WU'
    assert calculate(s)['assignments'][0]['roles'][0]['worker_id']=='ZHAO'


def test_feasible_is_distinct_from_proved_optimal():
    statuses={calculate(site_example(),max_nodes=n)['solver_status'] for n in (1,25,30,35,100)}
    assert 'UNKNOWN' in statuses and 'OPTIMAL' in statuses
    # Find a stopped search after at least one full leaf was validated.
    assert any(calculate(site_example(),max_nodes=n)['solver_status']=='FEASIBLE' for n in range(20,40))


@pytest.mark.parametrize('change',['missing_scope','truncated_candidates','missing_ledger','invalid_rule','unsupported_structure'])
def test_missing_required_business_context_fails_closed(change):
    s=site_example()
    if change=='missing_scope':s['tasks'][0].pop('candidate_scope_complete')
    if change=='truncated_candidates':s['tasks'][0]['fit_input']['workers'].pop()
    if change=='missing_ledger':s['workers']['LI'].pop('ledger_complete')
    if change=='invalid_rule':s['rules']['travel_counts_as_work']=None
    if change=='unsupported_structure':s['tasks'][0]['structure']='UNCONFIRMED_STAGES'
    with pytest.raises(InputError):calculate(s)


def test_transaction_failure_rolls_back_all_assignments(env):
    w,s,c=env;p=w.plan(dict(request_id='plan'),ADMIN);accept(w,p)
    with w.connect() as db:
        db.execute("CREATE TRIGGER fail_second BEFORE INSERT ON assignments WHEN NEW.task_id='T2' BEGIN SELECT RAISE(ABORT,'simulated disk constraint'); END")
    with pytest.raises(sqlite3.IntegrityError):w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)
    state=w.inspect(ADMIN)
    assert state['assignments']==[] and state['outbox']==[] and state['revision']==1
    with w.connect() as db:db.execute('DROP TRIGGER fail_second')
    assert len(w.commit(dict(commit_key='commit',proposal_id=p['proposal_id'],proposal_version=1),ADMIN)['assignments'])==2


def test_missing_published_event_does_not_change_score(env):
    w,s,c=env;_,_,_,svc=finished(env)
    data=review(svc);one=w.evidence_record(data,ADMIN,'fulfillment')
    assert w.evidence_record(data,ADMIN,'fulfillment')==one
    pending=[o for o in w.inspect(ADMIN)['outbox'] if o['kind']=='EVIDENCE']
    assert len(pending)==1 and pending[0]['status']=='PENDING'
    with w.connect() as db:assert db.execute('SELECT SUM(published) FROM evidence').fetchone()[0]==0


def test_retracted_review_removes_prior_effect(env):
    w,s,c=env;_,_,_,svc=finished(env)
    data=review(svc);w.evidence_record(data,ADMIN,'fulfillment');w.publish(dict(request_id='p1'),ADMIN)
    data.update(request_id='correct',version=2,outcome='EXTERNAL_CAUSE',reason='后续核实为平台原因')
    w.evidence_record(data,ADMIN,'fulfillment');w.publish(dict(request_id='p2'),ADMIN)
    z=next(x for x in w.recompute(dict(task_id='T1'),ADMIN)['result']['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['sample_counts']['L']==8 and z['scores']['L']==.8


def test_fulfillment_revocation_is_versioned_and_requires_publication(env):
    w, _, _ = env
    _, _, _, service = finished(env)
    first = w.evidence_record(review(service, 'ATTRIBUTABLE_FAILURE'), ADMIN, 'fulfillment')['record']
    assert first['reviewed_by'] == ADMIN and first['standard_version'] == 'DEMO-STANDARD'
    publication=dict(request_id='publish-review',reason='已核实履约复核依据')
    with pytest.raises(WorkflowError) as changed:
        w.publish(dict(publication,expected_evidence=[]),ADMIN)
    assert changed.value.code=='VERSION_CONFLICT'
    assert not w.inspect(ADMIN)['feedback']['fulfillment'][0]['published']
    publication['expected_evidence']=[dict(kind='fulfillment',sequence=first['sequence_id'],version=1)]
    assert w.publish(publication, ADMIN)['count']==1
    assert w.publish(publication, ADMIN)['count']==1
    original=w.inspect(ADMIN)['feedback']['fulfillment'][0]
    assert original['published_by']==ADMIN and original['published_at']==w.now()
    assert original['publication_reason']==publication['reason']
    data = dict(request_id='revoke-review', kind='fulfillment', sequence=first['sequence_id'],
                expected_version=1, reason='复核发现责任认定依据有误')
    with pytest.raises(WorkflowError, match='证据已更新'):
        w.revoke_evidence(dict(data, expected_version=0), ADMIN)
    revoked = w.revoke_evidence(data, ADMIN)
    assert w.revoke_evidence(data, ADMIN) == revoked
    assert revoked['record']['version'] == 2
    assert not {'published_by','published_at','publication_reason'} & revoked['record'].keys()

    def samples():
        result = w.recompute(dict(task_id='T1'), ADMIN)['result']
        return next(c['sample_counts']['L'] for c in result['roles'][0]['independent'] if c['worker_id']=='ZHAO')

    assert samples() == 9
    w.publish(dict(request_id='publish-revocation',reason='发布复核后的撤销结论'), ADMIN)
    assert samples() == 8
    history = w.inspect(ADMIN)['feedback']['fulfillment']
    assert [row['status'] for row in history] == ['VERIFIED', 'REVOKED']
    assert history[-1]['revocation_reason'] == data['reason']
    assert history[-1]['publication_reason']=='发布复核后的撤销结论'
    assert history[0]['publication_reason']==publication['reason']


def test_frozen_calculation_compares_publication_revision_and_revocation(env):
    w, _, _ = env
    _, _, _, service = finished(env)

    def run():
        return w.recompute(dict(task_id='T1'), ADMIN)['result']

    def compare(key, before, after):
        return w.compare_calculations(dict(request_id=key, before_run_id=before['run_id'],
                                           after_run_id=after['run_id']), ADMIN)

    baseline = run()
    reviewed = review(service, 'ATTRIBUTABLE_FAILURE')
    w.evidence_record(reviewed, ADMIN, 'fulfillment')
    assert not compare('pending', baseline, run())['evidence_changes']
    w.publish(dict(request_id='publish-initial'), ADMIN)
    published = run()
    added = compare('published', baseline, published)
    assert any(c['code'] == 'ADDED' and c['after']['evidence_ref'] == 'REVIEW' for c in added['evidence_changes'])
    assert any(c['before']['scores']['L'] != c['after']['scores']['L'] for c in added['candidates'])
    assert added['schedule'] == dict(before=None, after=None)
    corrected = dict(reviewed, request_id='correct-review', version=2, outcome='SUCCESS', reason='已复核')
    w.evidence_record(corrected, ADMIN, 'fulfillment')
    w.publish(dict(request_id='publish-correction'), ADMIN)
    revised = run()
    assert any(c['code'] == 'REVISED' and c['after']['version'] == 2
               for c in compare('revised', published, revised)['evidence_changes'])
    w.revoke_evidence(dict(request_id='revoke', kind='fulfillment', expected_version=2,
                           sequence=service['service_id']+':ZHAO', reason='核查依据撤销'), ADMIN)
    w.publish(dict(request_id='publish-revocation'), ADMIN)
    removed = compare('revoked', revised, run())
    assert any(c['code'] == 'REVOKED' and c['before']['version'] == 2 for c in removed['evidence_changes'])
    assert w.calculation_comparison(added['id'], ADMIN) == added
    assert w.runs.replay(published['run_id'])['identical']


def test_calculation_comparison_can_bind_both_formal_schedules(env):
    w, _, clock = env
    first = w.plan(dict(request_id='first-plan'), ADMIN)
    clock[0] += timedelta(minutes=1)
    second = w.plan(dict(request_id='second-plan'), ADMIN)
    clock[0] -= timedelta(minutes=2)
    backdated = w.recompute(dict(task_id='T1'), ADMIN)['result']
    after, before, earliest = w.calculation_runs('T1', ADMIN)
    assert earliest['run_id'] == backdated['run_id']
    assert after['proposal_id'] == second['proposal_id'] and before['proposal_id'] == first['proposal_id']
    comparison = w.compare_calculations(dict(request_id='compare-plans', before_run_id=before['run_id'],
                                             after_run_id=after['run_id'], before_proposal_id=first['proposal_id'],
                                             after_proposal_id=second['proposal_id']), ADMIN)
    assert comparison['schedule']['before']['backend'] == 'EXACT_GRID'
    assert comparison['schedule']['after']['assignments'][0]['task_id'] == 'T1'


def test_assisted_self_is_not_proxy(env):
    w,s,c=env;_,_,_,svc=finished(env)
    result=w.evidence_record(feedback(svc,assistance_type='STAFF_TRANSCRIPTION'),ADMIN,'feedback')
    assert result['record']['source']=='SELF'


def test_valid_proxy_uses_separate_sequence(env):
    w,s,c=env;_,_,_,svc=finished(env)
    s['tasks'][0]['fit_input']['task']['expression']['value']='CANNOT_EXPRESS'
    s['tasks'][0]['fit_input']['task']['proxy']=evidence('proxy',value=True,identity='FAMILY-A',basis='VERIFIED_AUTHORITY')
    rev=w.inspect(ADMIN)['revision'];w.import_snapshot(dict(request_id='proxy-state',snapshot=s,expected_revision=rev),ADMIN)
    f=feedback(svc,'PROXY',proxy_identity='FAMILY-A')
    out=w.evidence_record(f,ADMIN,'feedback');assert out['record']['proxy_eligible']
    w.publish(dict(request_id='pub'),ADMIN)
    r=w.recompute(dict(task_id='T1'),ADMIN)['result']
    z=next(x for x in r['roles'][0]['independent'] if x['worker_id']=='ZHAO')
    assert z['sample_counts']['proxy']==1 and z['sample_counts']['self']==0


def test_pause_resume_rechecks_revocation(env):
    w,s,c=env;p,r=committed(env);a=r['assignments'][0];c[0]=timestamp(a['start'])
    w.event(dict(event_id='start',assignment_id=a['assignment_id'],expected_version=0,type='START',occurred_at=a['start'],actual_roles=a['roles'],actual_supervision=a['supervision']),ADMIN)
    c[0]+=timedelta(minutes=10)
    w.event(dict(event_id='pause',assignment_id=a['assignment_id'],expected_version=1,type='PAUSE',occurred_at=c[0].isoformat()),ADMIN)
    s['tasks'][0]['fit_input']['workers'][1]['admission']['care']['protection']['value']=True
    w.import_snapshot(dict(request_id='protected',snapshot=s,expected_revision=w.inspect(ADMIN)['revision']),ADMIN)
    c[0]+=timedelta(minutes=1)
    with pytest.raises(InputError):w.event(dict(event_id='resume',assignment_id=a['assignment_id'],expected_version=2,type='RESUME',occurred_at=c[0].isoformat()),ADMIN)
    assert w.inspect(ADMIN)['services'][0]['status']=='PAUSED'


def test_grid_keeps_latest_boundary_and_does_not_round_duration():
    s=site_example();s['tasks']=s['tasks'][:1]
    task=s['tasks'][0]['fit_input']['task'];task['time_window']['end']='2026-10-24T10:07:30+08:00';task['duration_minutes']=60.5
    r=calculate(s)
    assert r['assignments'] and minutes_between(r['assignments'][0]['start'],r['assignments'][0]['end'])==60.5


def minutes_between(start,end):return (timestamp(end)-timestamp(start)).total_seconds()/60


def test_supervisor_refusal_not_reused_on_next_draft(env):
    w,s,c=env;s=supervised_site()
    w.import_snapshot(dict(request_id='supervised',expected_revision=1,snapshot=s),ADMIN)
    p=w.plan(dict(request_id='p'),ADMIN)
    w.confirm(dict(request_id='supervisor-no',proposal_id=p['proposal_id'],proposal_version=1,task_id='T1',kind='WORKER',person_id='WU',decision='DECLINE',valid_until='2026-10-24T09:00:00+08:00',evidence_ref='NO'),ADMIN)
    assert w.plan(dict(request_id='p2'),ADMIN)['assignments']==[]


def test_legacy_fit_api_uses_local_management_in_full_mode(env):
    w,s,c=env;server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w));t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    try:
        req=Request(f'http://127.0.0.1:{server.server_port}/fit/evaluate',data=json.dumps(s['tasks'][0]['fit_input']).encode(),headers={'Content-Type':'application/json'})
        result=json.load(urlopen(req))
        assert result['roles'][0]['independent'][0]['total']==pytest.approx(80.5)
    finally:server.shutdown();server.server_close();t.join()


@pytest.mark.parametrize('method,path,headers,status', [
    ('GET','/system/state',{'Host':'outside.invalid'},403),
    ('GET','/system/state',{'Origin':'https://outside.invalid'},403),
    ('GET','/system/state',{'Sec-Fetch-Site':'cross-site'},403),
    ('POST','/schedule/solve',{'Content-Type':'text/plain'},415),
    ('POST','/schedule/solve',{'Content-Type':'application/x-www-form-urlencoded'},415),
    ('POST','/schedule/solve',{'Content-Type':'application/json','Sec-Fetch-Site':'cross-site'},403),
])
def test_keyless_local_api_rejects_external_browser_requests(env,method,path,headers,status):
    w,s,c=env
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    audit_count=w.inspect(ADMIN)['audit_count']
    try:
        req=Request(f'http://127.0.0.1:{server.server_port}{path}',method=method,headers=headers,
                    data=json.dumps({'request_id':'external-write'}).encode() if method=='POST' else None)
        with pytest.raises(HTTPError) as error:urlopen(req)
        assert error.value.code==status
        assert w.inspect(ADMIN)['audit_count']==audit_count
    finally:server.shutdown();server.server_close();thread.join()


def test_revoked_frozen_assignment_requires_explicit_handling(env):
    w,s,c=env;_,r=committed(env)
    s['tasks'][0]['fit_input']['workers'][1]['admission']['care']['authorization']['value']='DENIED'
    imported=w.import_snapshot(dict(request_id='revoked',snapshot=s,expected_revision=2),ADMIN)
    assert len(imported['review_required'])==2
    with pytest.raises(WorkflowError,match='Existing commitments'):w.plan(dict(request_id='ignore-revocation'),ADMIN)
    a=next(a for a in r['assignments'] if a['task_id']=='T1')
    p=w.plan(dict(request_id='fix-revocation',replace_assignment_ids=[a['assignment_id']]),ADMIN,replan=True)
    assert p['assignments'][0]['roles'][0]['worker_id']=='WU'


def test_live_example_follows_client_local_date():
    from examples.workflow_example import live_example
    s=live_example('2027-02-01T17:00:00+00:00')
    assert s['tasks'][0]['fit_input']['task']['time_window']['start'].startswith('2027-02-03')
    assert evaluate(s['tasks'][0]['fit_input'])['roles'][0]['independent'][0]['total']==pytest.approx(80.5)


@pytest.mark.parametrize('change',['requirements','items'])
def test_frozen_plan_must_still_pass_module01(env,change):
    w,s,c=env;committed(env)
    task=s['tasks'][0]['fit_input']['task']
    if change=='requirements':task['roles'][0]['requirements_confirmed']=False
    else:task['items']=[]
    w.import_snapshot(dict(request_id='plan-no-longer-confirmed',snapshot=s,expected_revision=2),ADMIN)
    with pytest.raises(WorkflowError,match='Existing commitments'):w.plan(dict(request_id='cannot-retain'),ADMIN)


@pytest.mark.parametrize('seed',range(6))
def test_exact_search_matches_independent_small_assignment_oracle(seed):
    import itertools,random
    rng=random.Random(seed);s=site_example();s['tasks']=[]
    for index in range(3):
        entry=deepcopy(site_example()['tasks'][0]);data=entry['fit_input'];tid='R'+str(index)
        def rebind(value):
            if isinstance(value,dict):
                if value.get('task_id')=='T1':value['task_id']=tid
                for v in value.values():rebind(v)
            elif isinstance(value,list):
                for v in value:rebind(v)
        rebind(data);entry['priority']=rng.choice([0,1])
        for worker in data['workers']:
            if rng.random()<.35:worker['admission']['care']['authorization']['value']='DENIED'
        s['tasks'].append(entry)
    pools=[]
    for entry in s['tasks']:
        pools.append([None]+evaluate(entry['fit_input'])['roles'][0]['independent'])
    priorities=sorted({e['priority'] for e in s['tasks']})
    best=None
    for assignment in itertools.product(*pools):
        workers=[c['worker_id'] for c in assignment if c]
        if len(set(workers))!=len(workers):continue
        objective=tuple(sum(c is not None and e['priority']==p for c,e in zip(assignment,s['tasks'])) for p in priorities)+(sum(c['total'] for c in assignment if c),)
        if best is None or objective>best:best=objective
    result=calculate(s,budget_seconds=10)
    assert result['solver_status']=='OPTIMAL'
    actual=tuple(sum(a['priority']==p for a in result['assignments']) for p in priorities)+(sum(a['roles'][0]['fit_total'] for a in result['assignments']),)
    assert actual==pytest.approx(best)
