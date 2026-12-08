import pytest

from fit_model.planner.scheduling import validate


# 构造带计划或实际时间的测试安排。供 test_counted_travel_adds_work_to_the_day_it_occurs 调用。
def assignment(task_id, start, end, *, actual=False):
    return dict(task_id=task_id, start=start+'+08:00', end=end+'+08:00', actual=actual,
                location='护理站', roles=[dict(worker_id='worker')], supervision=[])


# 验证按当地日期统计工时且空闲间隔计作休息。由 pytest 收集并执行。
@pytest.mark.parametrize('assignments,continuous_limit,failures', [
    ([assignment('previous', '2026-11-24T13:00', '2026-11-24T20:00', actual=True),
      assignment('new', '2026-11-25T09:00', '2026-11-25T15:00')], 360, set()),
    ([assignment('new', '2026-11-25T09:00', '2026-11-25T15:01')], 360,
     {'DAILY_WORK', 'CONTINUOUS_WORK'}),
    ([assignment('overnight', '2026-11-25T22:00', '2026-11-26T02:00')], 120, set()),
    ([assignment('first', '2026-11-25T09:00', '2026-11-25T10:30', actual=True),
      assignment('second', '2026-11-25T11:00', '2026-11-25T12:30')], 120, set()),
    ([assignment('first', '2026-11-25T09:00', '2026-11-25T10:30', actual=True),
      assignment('second', '2026-11-25T10:59', '2026-11-25T12:29')], 120, {'CONTINUOUS_WORK'}),
    ([assignment('first', '2026-11-25T09:00', '2026-11-25T12:30', actual=True),
      assignment('second', '2026-11-25T14:00', '2026-11-25T16:31')], 360, {'DAILY_WORK'}),
])
def test_work_limits_use_local_days_and_count_open_gaps_as_rest(assignments, continuous_limit, failures):
    window = dict(start='2026-11-24T00:00+08:00', end='2026-11-27T00:00+08:00',
                  start_location='护理站', end_location='护理站')
    worker = dict(availability=[window], ledger=[], daily_limit_minutes=480, weekly_limit_minutes=2400)
    snapshot = dict(tasks=[], workers={'worker': worker}, travel={},
                    rules=dict(buffer_minutes=0, travel_counts_as_work=True, rest_minutes=30,
                               daily_limit_minutes=360, max_continuous_minutes=continuous_limit))
    report = validate(snapshot, [], assignments, '2026-11-24T00:00+08:00', check_positions=False)
    assert {item['code'] for item in report['checks'] if item['status']=='FAIL'} == failures


# 验证应计入工时的通勤归入实际发生日期。由 pytest 收集并执行。
def test_counted_travel_adds_work_to_the_day_it_occurs():
    completed = assignment('previous', '2026-11-24T14:00', '2026-11-24T19:51', actual=True)
    overnight = assignment('new', '2026-11-25T00:01', '2026-11-25T01:01')
    window = dict(start='2026-11-24T23:50+08:00', end='2026-11-25T02:00+08:00',
                  start_location='出发点', end_location='护理站')
    worker = dict(availability=[window], ledger=[], daily_limit_minutes=480, weekly_limit_minutes=2400)
    snapshot = dict(tasks=[], workers={'worker': worker}, travel={'出发点': {'护理站': 11}},
                    rules=dict(buffer_minutes=0, travel_counts_as_work=True, rest_minutes=30,
                               daily_limit_minutes=360, max_continuous_minutes=360))
    report = validate(snapshot, [], [completed, overnight], '2026-11-24T20:00+08:00', check_positions=False)
    assert {item['code'] for item in report['checks'] if item['status']=='FAIL'} == {'DAILY_WORK'}
