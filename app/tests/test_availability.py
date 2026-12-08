import pytest

from examples.workflow_example import site_example
from fit_model.coordination.queries import CoordinationQueryMixin
from fit_model.matching.engine import evaluate
from fit_model.planner.scheduling import solve


# 验证未填写可用时段时求解器仍可排班。由 pytest 收集并执行。
@pytest.mark.parametrize('backend', ['EXACT_GRID', 'CP_SAT'])
@pytest.mark.parametrize('condition,scheduled', [
    ('unrestricted', True),
    ('outside_window', False),
    ('missing_route', False),
    ('daily_limit', False),
])
def test_empty_availability_does_not_limit_scheduling_time(backend, condition, scheduled):
    if backend == 'CP_SAT':
        pytest.importorskip('ortools.sat.python.cp_model')
    snapshot = site_example()
    snapshot['tasks'] = [snapshot['tasks'][0]]
    fit_input = snapshot['tasks'][0]['fit_input']
    now = fit_input['as_of']
    fit_input['task']['required_worker_id'] = 'LI'
    worker = snapshot['workers']['LI']
    worker['availability'] = []
    worker['dispatch_state'] = dict(status='AT_LOCATION', location='BASE', observed_at=now,
                                    available_at=now, confirmed_by='demo', evidence_ref='position')
    if condition == 'outside_window':
        worker['availability'] = [dict(start='2026-10-24T09:30:00+08:00', end='2026-10-24T18:00:00+08:00',
                                       start_location='BASE', end_location='BASE')]
    if condition == 'missing_route':
        del snapshot['travel']['BASE']['HOME_1']
    if condition == 'daily_limit':
        worker['daily_limit_minutes'] = 59

    result = solve(snapshot, {'T1': evaluate(fit_input)}, [], now, backend=backend)
    assert bool(result['assignments']) is scheduled
    if scheduled:
        assert result['assignments'][0]['roles'][0]['worker_id'] == 'LI'
    if condition == 'missing_route':
        assert result['unassigned'][0]['reasons'] == ['CURRENT_POSITION_ROUTE_REQUIRED']


# 验证协调试算也把空可用时段视为无限制。由 pytest 收集并执行。
def test_coordination_treats_empty_availability_as_unrestricted():
    snapshot = site_example()
    entry = snapshot['tasks'][0]
    entry['expected_worker_ids'] = ['LI']
    entry['fit_input']['task']['preferred_worker_id'] = 'LI'
    snapshot['workers']['LI']['availability'] = []
    preference = CoordinationQueryMixin._coordination_preference(snapshot, entry)
    assert preference['fits_original_window']
    assert preference['alternate_window']['start'] == '2026-10-24T10:00:00+08:00'
    assert CoordinationQueryMixin._coordination_trial_windows(snapshot, entry, entry['fit_input']['as_of'])
