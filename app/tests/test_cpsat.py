"""Differential and lifecycle acceptance for the optional CP-SAT backend."""
from copy import deepcopy
from fractions import Fraction
import builtins
import random

import pytest

from fit_model.engine import evaluate, InputError
from fit_model.scheduling import solve, validate
from tests.p0_schedule_benchmark import build_site
from tests import test_workflow as old

pytest.importorskip('ortools', reason='install project cpsat extra to run CP-SAT acceptance')
NOW=old.NOW


def test_capacity_probe_keeps_default_snapshot_limit_and_reports_candidates():
    snapshot = build_site(21,50)
    fits = {entry['fit_input']['task']['task_id']:evaluate(entry['fit_input']) for entry in snapshot['tasks']}
    now = snapshot['tasks'][0]['fit_input']['as_of']
    with pytest.raises(InputError,match='at most 20 active tasks'):
        solve(snapshot,fits,[],now,backend='CP_SAT')
    result = solve(snapshot,fits,[],now,backend='CP_SAT',active_task_limit=100)
    assert result['candidate_count']==42 and result['validation']['valid']
    snapshot['rules']['active_task_limit'] = 100
    with pytest.raises(InputError,match='synthetic site'):
        solve(snapshot,fits,[],now,backend='CP_SAT')
    snapshot['rules']['synthetic_demo'] = True
    result = solve(snapshot,fits,[],now,backend='CP_SAT')
    assert result['candidate_count']==42 and result['validation']['valid']


def test_objective_outside_integer_range_preserves_exact_order():
    snapshot = build_site(1, 2)
    fit_input = snapshot['tasks'][0]['fit_input']
    fit = evaluate(fit_input)
    candidates = fit['roles'][0]['independent']
    assert len(candidates) == 2
    candidates[0]['total'] = '90.00000000000000000001'
    candidates[1]['total'] = '90.00000000000000000002'
    fits = {fit_input['task']['task_id']: fit}

    exact = solve(snapshot, fits, [], fit_input['as_of'], backend='EXACT_GRID')
    cp_sat = solve(snapshot, fits, [], fit_input['as_of'], backend='CP_SAT')

    assert cp_sat['solver_status'] == 'OPTIMAL' and cp_sat['search_complete']
    assert cp_sat['validation']['valid']
    assert cp_sat['objective_values'] == exact['objective_values']
    assert cp_sat['assignments'][0]['roles'][0]['worker_id'] == candidates[1]['worker_id']


def compare(snapshot,locked=(),**kwargs):
    fits={e['fit_input']['task']['task_id']:evaluate(e['fit_input']) for e in snapshot['tasks']}
    results=[solve(snapshot,fits,locked,NOW,backend=b,budget_seconds=15,**kwargs) for b in ('EXACT_GRID','CP_SAT')]
    for r in results:
        assert r['solver_status']=='OPTIMAL',r
        assert r['search_complete'] and r['validation']['valid']
        assert validate(snapshot,r['assignments'],locked,NOW)['valid']
    a,b=results
    assert a['coverage_status']==b['coverage_status']
    assert a['objective_values']==b['objective_values']
    return results


@pytest.mark.parametrize('fault',['none','unavailable','expired','path','daily','weekly','continuous','payment','equipment','refusal','zero','fractional','empty'])
def test_business_constraints_match(fault):
    s=old.site_example()
    if fault=='unavailable':s['workers']['LI']['availability']=[]
    if fault=='expired':s['tasks'][1]['fit_input']['workers'][0]['admission']['care']['authorization']['valid_until']='2026-10-24T09:30:00+08:00'
    if fault=='path':del s['travel']['BASE']['HOME_2']
    if fault=='daily':s['workers']['LI']['daily_limit_minutes']=50
    if fault=='weekly':
        s['workers']['LI']['weekly_limit_minutes']=100
        s['workers']['LI']['ledger']=[dict(activity_id='past',start='2026-10-22T09:00:00+08:00',end='2026-10-22T10:30:00+08:00',location='BASE',kind='WORK')]
    if fault=='continuous':s['rules']['max_continuous_minutes']=50
    if fault in ('payment','equipment'):s['tasks'][1][fault+'_status']='REVIEW'
    if fault=='refusal':s['tasks'][1]['fit_input']['workers'][0]['admission']['care']['willingness']['value']=False
    if fault=='zero':
        for e in s['tasks']:
            for w in e['fit_input']['workers']:w['admission']['care']['authorization']['value']='DENIED'
    if fault=='fractional':
        s['tasks']=s['tasks'][:1];t=s['tasks'][0]['fit_input']['task']
        t['duration_minutes']=60.5;t['time_window']['end']='2026-10-24T10:07:30+08:00'
    if fault=='empty':s['tasks']=[]
    compare(s)


@pytest.mark.parametrize('mode',['normal','missing','dual','remote'])
def test_supervision_matches(mode):
    s=old.supervised_site()
    if mode=='missing':s['workers']['WU']['availability']=[]
    if mode=='remote':s['tasks'][0]['fit_input']['task']['roles'][0]['supervision']['mode']='REMOTE'
    if mode=='dual':
        s['tasks'][0]['fit_input']['task']['roles'][0]['supervision']['role_exclusivity']=False
        s['workers']['ZHAO']['supervision_grants']=s['workers']['WU'].pop('supervision_grants')
    compare(s)


def randomized_site(seed):
    rng=random.Random(seed);s=old.site_example();s['tasks']=[]
    for i in range(3):
        e=deepcopy(old.site_example()['tasks'][0]);tid='R'+str(i)
        def rebind(v):
            if isinstance(v,dict):
                if v.get('task_id')=='T1':v['task_id']=tid
                for x in v.values():rebind(x)
            elif isinstance(v,list):
                for x in v:rebind(x)
        rebind(e['fit_input']);e['priority']=rng.choice([0,1,2])
        task=e['fit_input']['task'];hour=9+rng.randrange(3)
        task['time_window']={'start':f'2026-10-24T{hour:02}:00:00+08:00','end':f'2026-10-24T{hour+1:02}:15:00+08:00'}
        task['location']=rng.choice(['HOME_1','HOME_2'])
        for w in e['fit_input']['workers']:
            if rng.random()<.25:w['admission']['care']['authorization']['value']='DENIED'
        s['tasks'].append(e)
    for w in s['workers'].values():w['daily_limit_minutes']=rng.choice([90,180,480])
    return s


@pytest.mark.parametrize('seed',range(24))
def test_random_small_schedules_match(seed):
    compare(randomized_site(seed))


@pytest.mark.parametrize('mode',['BASELINE','REPLAN'])
def test_stability_and_locked_match(mode):
    s=old.site_example();base=old.calculate(s)['assignments']
    s['tasks'][0]['fit_input']['workers'][1]['admission']['care']['authorization']['value']='DENIED'
    compare(s,locked=[base[1]],mode=mode,baseline=[base[0]])


def test_document_expected_result():
    _,r=compare(old.site_example())
    assert [(a['task_id'],a['roles'][0]['worker_id']) for a in r['assignments']]==[('T1','ZHAO'),('T2','LI')]
    assert float(Fraction(r['objective_values'][1]))==pytest.approx(126)


def test_limits_do_not_claim_optimal():
    s=old.site_example()
    r=old.calculate(s,backend='CP_SAT',max_nodes=1)
    assert r['solver_status']=='UNKNOWN' and not r['search_complete']
    observed=[]
    for n in range(25,85):
        r=old.calculate(s,backend='CP_SAT',max_nodes=n)
        if r['solver_status']=='FEASIBLE':
            assert r['validation']['valid'] and not r['search_complete'];observed.append(n);break
    assert observed


def test_invalid_locked_is_infeasible():
    s=old.site_example();a=old.calculate(s)['assignments'][0]
    other=deepcopy(a);other['task_id']='external';other['assignment_id']='external'
    fits={e['fit_input']['task']['task_id']:evaluate(e['fit_input']) for e in s['tasks']}
    for backend in ('EXACT_GRID','CP_SAT'):
        r=solve(s,fits,[a,other],NOW,backend=backend)
        assert r['solver_status']=='INFEASIBLE' and not r['validation']['valid']


@pytest.mark.parametrize('seed',range(6))
def test_cpsat_matches_independent_assignment_oracle(seed,monkeypatch):
    original=old.solve
    def cp_solve(*args,**kwargs):return original(*args,**kwargs,backend='CP_SAT')
    monkeypatch.setattr(old,'solve',cp_solve)
    old.test_exact_search_matches_independent_small_assignment_oracle(seed)


def test_intermediate_visit_can_repair_nonmetric_route():
    s=randomized_site(0)
    for i,e in enumerate(s['tasks']):
        data=e['fit_input'];task=data['task'];h=9+i
        task['time_window']={'start':f'2026-10-24T{h:02}:{i*10:02}:00+08:00','end':f'2026-10-24T{h+1:02}:{i*10:02}:00+08:00'}
        task['location']='ABC'[i];data['workers']=data['workers'][:1];e['expected_worker_ids']=['LI']
        data['workers'][0]['admission']['care']['authorization']['value']='INDEPENDENT'
    s['rules']['buffer_minutes']=0;s['rules']['travel_counts_as_work']=True
    s['rules']['max_continuous_minutes']=600
    for w in s['workers'].values():w['daily_limit_minutes']=600
    s['travel']={a:{b:10 for b in ['BASE','A','B','C']} for a in ['BASE','A','B','C']}
    s['travel']['A']['C']=120
    _,r=compare(s)
    assert len(r['assignments'])==3


@pytest.mark.parametrize('travel_work',[False,True])
def test_travel_and_load_break_score_ties(travel_work):
    s=randomized_site(5);s['rules']['travel_counts_as_work']=travel_work
    fits={e['fit_input']['task']['task_id']:evaluate(e['fit_input']) for e in s['tasks']}
    for f in fits.values():
        for role in f['roles']:
            for c in role['independent']+role['supervised']:c['total']=50
    results=[solve(s,fits,[],NOW,backend=b,budget_seconds=15) for b in ('EXACT_GRID','CP_SAT')]
    assert all(r['solver_status']=='OPTIMAL' and r['validation']['valid'] for r in results)
    assert results[0]['objective_values']==results[1]['objective_values']


def test_explicit_backend_and_missing_dependency(monkeypatch):
    with pytest.raises(InputError,match='unknown scheduling backend'):old.calculate(old.site_example(),backend='TYPO')
    original=builtins.__import__
    def missing(name,*args,**kwargs):
        if name.startswith('ortools'):raise ImportError('simulated absent dependency')
        return original(name,*args,**kwargs)
    monkeypatch.setattr(builtins,'__import__',missing)
    with pytest.raises(InputError,match='requires ortools'):old.calculate(old.site_example(),backend='CP_SAT')
    assert old.calculate(old.site_example())['backend']=='EXACT_GRID'


@pytest.mark.parametrize('scenario',[
    'test_commit_requires_every_confirmation','test_two_operators_cannot_double_book',
    'test_transaction_failure_rolls_back_all_assignments',
    'test_end_to_end_feedback_recompute_keeps_old_snapshot',
    'test_revoked_frozen_assignment_requires_explicit_handling',
    'test_replan_atomic_replacement_and_stability',
    'test_http_full_lifecycle_and_security',
])
def test_cpsat_lifecycle(tmp_path,monkeypatch,scenario):
    import fit_model.planning as workflow
    original=workflow.solve
    calls=[]
    def cp_solve(*args,**kwargs):
        kwargs['backend']='CP_SAT';r=original(*args,**kwargs);calls.append(r);return r
    monkeypatch.setattr(workflow,'solve',cp_solve)
    clock=[old.timestamp(NOW)];w=old.Workflow(tmp_path/'cp.db',clock=lambda:clock[0]);s=old.site_example()
    w.import_snapshot(dict(request_id='import',expected_revision=0,snapshot=s),old.ADMIN)
    getattr(old,scenario)((w,s,clock))
    assert calls and all(r['backend']=='CP_SAT' for r in calls)
