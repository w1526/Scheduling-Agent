"""CP-SAT option selection with lexicographic optimization and exact final checks.

Candidate generation and business validation are shared with EXACT_GRID. Route
and work-hour violations exclude the exact calendar of the affected worker.
Other violations exclude the complete selection. A different calendar can still
use an intermediate visit to repair a route.
After the integer objective prefix is proven, the remaining solutions are checked
using the complete exact objective, including travel and load.
"""
from bisect import bisect_left
from collections import defaultdict
from copy import deepcopy
from datetime import timedelta
from fractions import Fraction
from math import gcd, lcm
from time import monotonic

from ..matching.engine import InputError, timestamp


CALENDAR_FAILURES = {'TRAVEL', 'ENDPOINT_TRAVEL', 'DAILY_WORK', 'WEEKLY_WORK', 'CONTINUOUS_WORK'}


class SolverUnavailable(InputError):
    code = 'SOLVER_UNAVAILABLE'


# 加载约束求解器并在缺少依赖时报告不可用。供 cpsat.search、solve 调用。
def load_cp_model():
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        raise SolverUnavailable('CP_SAT requires ortools==9.14.6206; install the cpsat extra in your Python environment') from exc
    return cp_model


# 建立约束模型并在预算内搜索可行排班。供 solve 调用。
def search(snapshot,candidates,locked,now,objective,prefix_length,deadline,tick,max_nodes,*,required_task_id=None):
    from .scheduling import BudgetExpired, activities, validate
    cp=load_cp_model(); model=cp.CpModel()
    options=[a for group in candidates.values() for a in group]
    variables=[model.new_bool_var(f'option_{i}') for i in range(len(options))]
    # 为外层 defaultdict 中首次出现的人员建立按键分组的列表。
    by_task=defaultdict(list); by_person=defaultdict(lambda:defaultdict(list))
    best=None; best_key=None; stopped=False
    tried_repair=False
    empty_report=validate(snapshot,[],locked,now)
    empty_key=objective([],empty_report)

    # 复核一个候选方案并按目标值更新最佳结果。供 cpsat.search、on_solution_callback 调用。
    def consider(chosen):
        nonlocal best,best_key
        report=validate(snapshot,chosen,locked,now)
        if not report['valid']:return report
        key=objective(chosen,report)
        if best_key is None or key>best_key:best,best_key=deepcopy(chosen),key
        return report

    try:
        # The all-unassigned solution is a real incumbent only after validation.
        tick()
        if required_task_id is None:
            consider([])
        origin=timestamp(now)
        # 把时长精确换算为整数微秒。供 micros 调用。
        def delta_micros(delta):
            return delta//timedelta(microseconds=1)
        # 将业务时刻换算为求解器使用的整数时间。供 search 将时刻映射为整数后建立约束。
        def micros(value):
            return delta_micros(timestamp(value)-origin)
        buffer=snapshot['rules']['buffer_minutes']
        buffer_micros=delta_micros(timedelta(minutes=buffer))
        minimum_cross_travel=min((minutes for source,destinations in snapshot['travel'].items()
                                  for destination,minutes in destinations.items() if source!=destination),default=0)
        cross_gap=buffer_micros+minimum_cross_travel*60_000_000
        for i,(a,x) in enumerate(zip(options,variables)):
            tick();by_task[a['task_id']].append(x)
            start,end=micros(a['start']),micros(a['end'])
            for activity in activities(a):
                by_person[activity['worker_id']][start,end,activity['location']].append(x)
        for group in by_task.values():model.add_at_most_one(group)
        if required_task_id is not None:
            model.add_exactly_one(by_task[required_task_id])
        for wid,groups in by_person.items():
            intervals=[]
            times=sorted(groups)
            for index,(start,end,location) in enumerate(times):
                tick()
                active=model.new_bool_var(f'occupied_{wid}_{index}')
                model.add(sum(groups[start,end,location])==active)
                intervals.append(model.new_optional_fixed_size_interval_var(
                    start,end-start+buffer_micros,active,f'activity_{wid}_{index}'))
                groups[start,end,location]=active
            model.add_no_overlap(intervals)
            # Even with intermediate visits, a change of location needs at least
            # one cross-location edge. Use the minimum over all possible edges.
            for slot in times:
                _,end,location=slot
                first=bisect_left(times,(end+buffer_micros,))
                last=bisect_left(times,(end+cross_gap,))
                for following in times[first:last]:
                    tick()
                    if following[2]!=location:
                        model.add_at_most_one(groups[slot],groups[following])
        # The remaining checks include locked/external work and exact routing.
        # Per-option checks already rejected monotone violations with those records.
        keys=[]
        for a in options:
            tick();keys.append(objective([a],empty_report))
        for level in range(prefix_length):
            deltas=[Fraction(k[level])-Fraction(empty_key[level]) for k in keys]
            scale=lcm(*(d.denominator for d in deltas)) if deltas else 1
            coeffs=[int(d*scale) for d in deltas]
            divisor=gcd(*coeffs) or 1
            coeffs=[c//divisor for c in coeffs]
            if sum(abs(c) for c in coeffs)>=2**62:
                # Keep the proven prefix and compare the remaining levels in
                # Python using the original fractions during enumeration below.
                break
            expr=sum(c*x for c,x in zip(coeffs,variables))
            model.maximize(expr)
            while True:
                tick();solver=cp.CpSolver()
                solver.parameters.max_time_in_seconds=max(0.000001,deadline-monotonic())
                solver.parameters.max_number_of_conflicts=max_nodes
                solver.parameters.num_search_workers=1
                status=solver.solve(model)
                if status==cp.MODEL_INVALID:raise InputError('CP_SAT model invalid: '+solver.solution_info())
                if status not in (cp.OPTIMAL,cp.FEASIBLE):
                    return best,best_key,status==cp.INFEASIBLE
                bits=[solver.boolean_value(x) for x in variables]
                chosen=[a for a,on in zip(options,bits) if on]
                report=consider(chosen)
                if report['valid']:
                    if status!=cp.OPTIMAL:return best,best_key,False
                    model.add(expr==solver.value(expr))
                    break
                failed_workers={check['detail'] for check in report['checks']
                                if check['status']=='FAIL' and check['code'] in CALENDAR_FAILURES
                                and check['detail'] in by_person}
                if failed_workers:
                    if not tried_repair:
                        tried_repair=True
                        # Keep the unaffected part of the first rejected schedule
                        # as an incumbent only if the full validator accepts it.
                        repaired=[a for a in chosen if a['task_id']==required_task_id or
                                  all(item['worker_id'] not in failed_workers for item in activities(a))]
                        consider(repaired)
                    for wid in sorted(failed_workers):
                        model.add_bool_or([x.Not() if solver.boolean_value(x) else x
                                           for x in by_person[wid].values()])
                else:
                    model.add_bool_or([x.Not() if on else x for x,on in zip(variables,bits)])
        model.clear_objective()

        class PrefixSolutions(cp.CpSolverSolutionCallback):
            # 在求解器发现解时提取被选安排并检查搜索预算。由 CP-SAT 求解器发现候选解时调用。
            def on_solution_callback(self):
                nonlocal stopped
                try:
                    tick()
                except BudgetExpired:
                    stopped=True;self.stop_search();return
                consider([a for a,x in zip(options,variables) if self.boolean_value(x)])

        tick();solver=cp.CpSolver()
        solver.parameters.max_time_in_seconds=max(0.000001,deadline-monotonic())
        solver.parameters.max_number_of_conflicts=max_nodes
        solver.parameters.num_search_workers=1
        solver.parameters.enumerate_all_solutions=True
        status=solver.solve(model,PrefixSolutions())
        if status==cp.MODEL_INVALID:raise InputError('CP_SAT model invalid: '+solver.solution_info())
        return best,best_key,not stopped and status in (cp.OPTIMAL,cp.INFEASIBLE)
    except BudgetExpired:
        return best,best_key,False
