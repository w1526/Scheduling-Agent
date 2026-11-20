"""Regressions for audited buttons: saved facts must reach the next stage."""
from copy import deepcopy
from http.server import ThreadingHTTPServer
import json
import threading
from urllib.request import Request, urlopen

import pytest

from fit_model.engine import InputError, timestamp
from fit_model.server import handler
from fit_model.workflow import Workflow
from tests.map_fixtures import ORIGIN, DESTINATION
from tests.test_auto_travel import make_site, prepare, manual
from tests.test_intake import ADMIN, NOW, setup, submit, approve, worker_data


@pytest.mark.parametrize('same_point', [False, True])
def test_saved_map_estimate_obeys_point_correction(tmp_path, same_point):
    w,client,_=make_site(tmp_path)
    estimate=w.estimate_travel(dict(expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},origin=ORIGIN,destination=DESTINATION,mode='cycling',roundtrip=True),ADMIN)
    w.apply_map_travel(dict(request_id='adopt',expected_revision=w.inspect(ADMIN)['revision'],
        estimate_id=estimate['estimate_id'],verified=True),ADMIN)
    old=w.plan(dict(request_id='before-correction'),ADMIN)
    corrected=DESTINATION if same_point else dict(lon=121.8,lat=31.5)
    w.save_map_location(dict(request_id='correct',expected_revision=w.inspect(ADMIN)['revision'],
        location='测试住所',point=corrected,confirmed=True),ADMIN)
    client.calls.clear()
    if not same_point:
        assert all('测试住所' not in targets for targets in w.inspect(ADMIN)['snapshot']['travel'].values())
        assert w.plan(dict(request_id='without-corrected-routes'),ADMIN)['assignments']==[]
    report=prepare(w,key='after-correction')
    assert report['calculated']==(0 if same_point else 2)
    assert report['reused']==(2 if same_point else 0)
    if not same_point:
        routes=[c for c in client.calls if c[0]=='route']
        assert len(routes)==2 and all(corrected in call[1:3] for call in routes)
    else:assert client.calls==[]
    assert next(p for p in w.inspect(ADMIN)['proposals'] if p['proposal_id']==old['proposal_id'])['status']=='INVALIDATED'


def test_point_correction_preserves_latest_manual_direction(tmp_path):
    w,client,_=make_site(tmp_path)
    estimate=w.estimate_travel(dict(expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},origin=ORIGIN,destination=DESTINATION,mode='cycling',roundtrip=True),ADMIN)
    w.apply_map_travel(dict(request_id='adopt',expected_revision=w.inspect(ADMIN)['revision'],
        estimate_id=estimate['estimate_id'],verified=True),ADMIN)
    manual(w,minutes=42)
    w.save_map_location(dict(request_id='correct',expected_revision=w.inspect(ADMIN)['revision'],
        location='测试住所',point=dict(lon=121.8,lat=31.5),confirmed=True),ADMIN)
    assert w.inspect(ADMIN)['snapshot']['travel']['测试站']['测试住所']==42
    assert prepare(w)['calculated']==1


def test_preexisting_stale_map_routes_are_repaired_on_next_prepare(tmp_path):
    w,client,_=make_site(tmp_path)
    estimate=w.estimate_travel(dict(expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},origin=ORIGIN,destination=DESTINATION,mode='cycling',roundtrip=True),ADMIN)
    w.apply_map_travel(dict(request_id='adopt',expected_revision=w.inspect(ADMIN)['revision'],
        estimate_id=estimate['estimate_id'],verified=True),ADMIN)
    current=w.inspect(ADMIN);snapshot=current['snapshot']
    snapshot['map_locations']['测试住所']=dict(lon=121.8,lat=31.5)
    # Reproduce a pre-fix persisted point edit with the old minutes still present.
    w.import_snapshot(dict(request_id='old-point-edit',expected_revision=current['revision'],snapshot=snapshot),ADMIN)
    client.calls.clear()
    assert prepare(w)['calculated']==2
    assert all(dict(lon=121.8,lat=31.5) in c[1:3] for c in client.calls if c[0]=='route')


def test_public_landing_hides_unowned_tasks_with_caregiver_cookie(tmp_path):
    w=Workflow(tmp_path/'family.db',clock=lambda:timestamp(NOW),automatic_travel=False)
    server=ThreadingHTTPServer(('127.0.0.1',0),handler(w.runs,w))
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    base=f'http://127.0.0.1:{server.server_port}'
    def request(path,data=None,cookie=None):
        headers={'Content-Type':'application/json','X-Workbench-Portal':'elder'}
        if cookie:headers['Cookie']=cookie
        return urlopen(Request(base+path,data=json.dumps(data).encode() if data is not None else None,headers=headers),timeout=10)
    try:
        with request('/auth/register',dict(username='family-worker',password='family-worker-password1')) as response:
            cookie=response.headers['Set-Cookie'].split(';')[0]
        from tests.test_intake import task_data
        saved=json.load(request('/intake/tasks',dict(request_id='family-request',data=task_data()),cookie))
        public=json.load(request('/public/state',cookie=cookie))
        assert public['intake']==[]
        assert saved['submission_id'] in [r['submission_id'] for r in json.load(request('/system/state'))['intake']]
        assert all(r['kind']=='TASK' for r in public['intake'])
        assert public['snapshot'] is None and public['assignments']==[]
        assert json.load(request('/caregiver/state',cookie=cookie))['intake']==[]
        request('/auth/logout',{},cookie).close()
        assert json.load(request('/public/state'))['intake']==public['intake']
    finally:server.shutdown();server.server_close();thread.join()


def reviewed_site(tmp_path, kind='HARD', count=1):
    w=Workflow(tmp_path/'traits.db',clock=lambda:timestamp(NOW),automatic_travel=False)
    setup(w)
    workers={}
    for key,value in [('non_smoker','NON_SMOKER'),('smoker','SMOKER'),('unknown',None)]:
        r=w.submit_intake(dict(request_id=key,data=worker_data()),ADMIN,'WORKER')
        approve(w,r,verified_traits={'SMOKING':value} if value else {},traits_verified=bool(value))
        workers[key]=r['entity_id']
    task=submit(w,'TASK','task')
    approve(w,task,verified_preferences=[dict(dimension_id='SMOKING',target='NON_SMOKER',kind=kind)],
        preferences_verified=True,requirements_resolution='RESOLVED',worker_count=count)
    w.set_travel(dict(request_id='route',expected_revision=w.inspect(ADMIN)['revision'],
        **{'from':'测试站','to':'测试住所'},minutes=5,both=True,verified=True,evidence_ref='ROUTE'),ADMIN)
    return w,workers,task


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_reviewed_hard_condition_changes_admission_and_actual_schedule(tmp_path,backend):
    w,workers,task=reviewed_site(tmp_path)
    fit=w.recompute(dict(task_id=task['entity_id']),ADMIN)['result']['roles'][0]
    assert [c['worker_id'] for c in fit['independent']]==[workers['non_smoker']]
    assert [c['worker_id'] for c in fit['blocked']]==[workers['smoker']]
    assert [c['worker_id'] for c in fit['pending']]==[workers['unknown']]
    plan=w.plan(dict(request_id='plan',backend=backend),ADMIN)
    assert plan['assignments'][0]['roles'][0]['worker_id']==workers['non_smoker']
    restored=Workflow(w.path,clock=lambda:timestamp(NOW),automatic_travel=False)
    assert restored.recompute(dict(task_id=task['entity_id']),ADMIN)['result']['roles']==[fit]


def test_reviewed_soft_preference_changes_score_without_blocking(tmp_path):
    w,workers,task=reviewed_site(tmp_path,kind='SOFT')
    fit=w.recompute(dict(task_id=task['entity_id']),ADMIN)['result']['roles'][0]
    scores={c['worker_id']:c['scores']['P'] for c in fit['independent']}
    assert scores[workers['non_smoker']]>scores[workers['unknown']]>scores[workers['smoker']]
    assert not fit['blocked'] and not fit['pending']


@pytest.mark.parametrize('backend',['EXACT_GRID','CP_SAT'])
def test_required_person_count_and_hard_condition_are_both_enforced(tmp_path,backend):
    w,workers,task=reviewed_site(tmp_path,count=2)
    assert w.plan(dict(request_id='two-people',backend=backend),ADMIN)['assignments']==[]


@pytest.mark.parametrize('changes',[
    dict(verified_traits={'SMOKING':'NON_SMOKER'},traits_verified=False),
    dict(verified_traits={'SMOKING':'guessed'},traits_verified=True),
    dict(verified_traits={'PERSONALITY':'nice'},traits_verified=True),
])
def test_unverified_or_invalid_trait_cannot_be_approved(tmp_path,changes):
    w=Workflow(tmp_path/'invalid.db',clock=lambda:timestamp(NOW));setup(w);r=submit(w)
    before=deepcopy(w.inspect(ADMIN))
    with pytest.raises(InputError):approve(w,r,**changes)
    assert w.inspect(ADMIN)==before


@pytest.mark.parametrize('changes',[
    dict(verified_preferences=[dict(dimension_id='SMOKING',target='NON_SMOKER',kind='HARD')],preferences_verified=False),
    dict(verified_preferences=[dict(dimension_id='SMOKING',target='UNKNOWN',kind='HARD')],preferences_verified=True),
    dict(verified_preferences=[dict(dimension_id='SMOKING',target='NON_SMOKER',kind='HARD')]*2,preferences_verified=True),
    dict(requirements_resolution='UNRESOLVED'),
])
def test_unresolved_or_unverified_task_requirements_do_not_enter_snapshot(tmp_path,changes):
    w=Workflow(tmp_path/'unresolved.db',clock=lambda:timestamp(NOW));setup(w);r=submit(w,'TASK')
    before=deepcopy(w.inspect(ADMIN))
    with pytest.raises(InputError):approve(w,r,**changes)
    assert w.inspect(ADMIN)==before
