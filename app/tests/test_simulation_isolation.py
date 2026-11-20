"""P2 proof of scope, idempotency, and zero formal writes during a simulation."""

from hashlib import sha256

import pytest

from fit_model.engine import InputError, canonical
from fit_model.workflow_contracts import BUSINESS_WORKER, WorkflowError
from tests.test_completion import prepare
from tests.test_intake import ADMIN, approve, setup, submit, task_data, w


def formal_hash(workflow):
    tables = ('workflow_state', 'workflow_requests', 'intake_submissions', 'proposals', 'assignments',
              'confirmations', 'runs', 'snapshots', 'map_estimates', 'auto_travel_runs', 'outbox')
    with workflow.connect() as db:
        state = {table: [list(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                 for table in tables}
    return sha256(canonical(state).encode()).hexdigest()


def approved_task(workflow, key, **changes):
    data = dict(task_data(), start='2026-10-28T11:00:00+08:00', end='2026-10-28T12:00:00+08:00')
    record = workflow.submit_intake(dict(request_id=key, data=data), ADMIN, 'TASK')
    return approve(workflow, record, **changes)


def request(record, key='simulation', **options):
    return dict(operation_id=key, submission_id=record['submission_id'],
                expected_request_version=record['version'], **options)


@pytest.mark.parametrize('backend', ['EXACT_GRID', 'CP_SAT'])
def test_simulation_freezes_locked_work_and_never_writes_formal_tables(tmp_path, backend):
    workflow, _, nurse, _, locked = prepare(tmp_path)
    record = approved_task(workflow, 'candidate')
    before = formal_hash(workflow)
    payload = request(record, backend=backend, patch={'worker_id': nurse['worker_id']})
    result = workflow.simulate_request(payload, ADMIN)
    assert result['code'] == 'FEASIBLE_IN_SCOPE'
    assert result['assignments'][0]['start'] >= locked['end']
    assert result['reserved'] is False and result['requires_user_confirmation']
    assert workflow.simulate_request(payload, ADMIN) == result
    assert workflow.simulation_receipt(payload['operation_id'], ADMIN) == result
    with pytest.raises(WorkflowError, match='绑定'):
        workflow.simulate_request(dict(payload, budget_seconds=0), ADMIN)
    with pytest.raises(InputError, match='不允许'):
        workflow.simulate_request(request(record, 'bypass', patch={'certificates': []}), ADMIN)
    with pytest.raises(WorkflowError):
        workflow.simulate_request(request(record, 'forbidden'), BUSINESS_WORKER)
    assert formal_hash(workflow) == before


def test_global_competition_differs_from_target_only(tmp_path):
    workflow, _, _, _, _ = prepare(tmp_path)
    winner = approved_task(workflow, 'priority-task', priority=0)
    target = approved_task(workflow, 'competing-task')
    before = formal_hash(workflow)
    isolated = workflow.simulate_request(request(target), ADMIN)
    assert isolated['code'] == 'FEASIBLE_IN_SCOPE'
    impact = workflow.simulate_request(request(target, 'impact', scope='SITE_IMPACT'), ADMIN)
    assert impact['code'] == 'NOT_SELECTED_IN_GLOBAL_PLAN'
    assert impact['global_selected_task_ids'] == [winner['entity_id']]
    assert impact['site_impact']['target_selected'] is False
    assert impact['site_impact']['search_complete'] is True
    assert impact['assignments'][0]['task_id'] == target['entity_id']
    assert impact['site_alternative'] == dict(assigned_count=1, omitted_task_ids=[winner['entity_id']])
    assert not impact['search_complete'] and impact['reserved'] is False
    assert formal_hash(workflow) == before


def test_site_impact_keeps_provisional_competing_result_when_budget_is_exhausted(tmp_path, monkeypatch):
    from fit_model.coordination import simulation

    workflow, _, _, _, _ = prepare(tmp_path)
    winner = approved_task(workflow, 'priority-task', priority=0)
    target = approved_task(workflow, 'competing-task')
    candidate = workflow.simulate_request(request(winner,'winner-only'),ADMIN)['assignments']
    assert candidate
    before = formal_hash(workflow)

    def provisional(*args, **kwargs):
        assert 'required_task_id' not in kwargs
        return dict(assignments=candidate, solver_status='FEASIBLE', search_complete=False,
                    candidate_count=2, nodes=kwargs['max_nodes'], validation={'valid':True})

    monkeypatch.setattr(simulation,'solve',provisional)
    payload = request(target,'impact-limited',scope='SITE_IMPACT',max_nodes=100)
    result = workflow.simulate_request(payload,ADMIN)
    assert result['code']=='SEARCH_LIMIT' and not result['assignments']
    assert result['global_selected_task_ids']==[winner['entity_id']]
    assert result['site_impact']==dict(solver_status='FEASIBLE',search_complete=False,
        target_selected=False,assigned_count=1,candidate_count=2)
    assert workflow.simulation_receipt(payload['operation_id'],ADMIN)==result
    assert formal_hash(workflow)==before


def test_zero_budget_and_empty_candidate_domain_are_distinct(w):
    setup(w)
    record = approve(w, submit(w, 'TASK', 'task'))
    before = formal_hash(w)
    assert w.simulate_request(request(record, budget_seconds=0), ADMIN)['code'] == 'SEARCH_LIMIT'
    result = w.simulate_request(request(record, 'empty-domain'), ADMIN)
    assert result['code'] == 'NO_CANDIDATE_IN_DOMAIN'
    assert result['solver_status'] == 'INFEASIBLE' and result['search_complete']
    assert formal_hash(w) == before


def test_coordination_context_reads_only_target_facts_and_current_calculation(w):
    setup(w)
    record = approve(w, submit(w, 'TASK', 'task'))
    plan = w.plan(dict(request_id='formal-calculation'), ADMIN)
    before = formal_hash(w)
    facts = w.coordination_request_context(record['submission_id'], record['version'], ADMIN,
                                           calculation_id=plan['proposal_id'])
    assert facts['diagnosis']['code'] == 'NEEDS_LIMITED_SIMULATION'
    assert facts['diagnosis']['certain'] is False
    assert facts['diagnosis']['fact_refs'] == [plan['proposal_id']]
    assert '测试住所' not in canonical(facts) and '测试老人' not in canonical(facts)
    with pytest.raises(WorkflowError, match='不属于'):
        w.coordination_request_context(record['submission_id'], record['version'], ADMIN, 'foreign-proposal')
    assert formal_hash(w) == before


@pytest.mark.parametrize('backend', ['EXACT_GRID', 'CP_SAT'])
def test_unknown_route_cannot_be_used_as_a_proof_of_infeasibility(w, backend):
    setup(w)
    approve(w, submit(w))
    record = approved_task(w, 'task')
    before = formal_hash(w)
    missing = w.simulate_request(request(record, backend=backend), ADMIN)
    assert missing['code'] == 'DATA_REQUIRED'
    assert missing['missing_routes']
    assert formal_hash(w) == before

    revision = w.inspect(ADMIN)['revision']
    w.set_travel(dict(request_id='outbound', expected_revision=revision,
                      **{'from': '测试站', 'to': '测试住所'}, minutes=240, both=True,
                      verified=True, evidence_ref='SYNTHETIC_TRAVEL'), ADMIN)
    before = formal_hash(w)
    bounded = w.simulate_request(request(record, 'impossible-travel', backend=backend), ADMIN)
    assert bounded['code'] == 'PROVEN_INFEASIBLE_IN_SCOPE'
    assert bounded['solver_status'] == 'INFEASIBLE' and bounded['search_complete']
    assert formal_hash(w) == before
