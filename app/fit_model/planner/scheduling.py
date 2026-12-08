"""Small-site exact search and an objective-independent schedule validator.

All times are aware. Candidate start times form an explicit finite grid; OPTIMAL
means optimal over that grid, never over an unstated continuous-time model.
"""
from collections import defaultdict
from copy import deepcopy
from datetime import timedelta, timezone
from fractions import Fraction
from itertools import combinations, product
from time import monotonic

from ..matching.engine import InputError, admission, canonical, timestamp, valid, task_issues
from .dispatch import check_dispatch_state, position_check
from ..travel.location_points import route_minutes

LOCAL = timezone(timedelta(hours=8))
OBJECTIVE_VERSION = "daily-lexicographic-1"
DEFAULT_ACTIVE_TASK_LIMIT = 20
DEFAULT_DAILY_WORK_LIMIT = 360
PARTIAL_SAFE = {'TASK_UNIQUE','PLAN_CURRENT','PLAN_CONFIRMED','REQUEST_CHANGE_PENDING','TIME_WINDOW','LOCATION','PAYMENT','EQUIPMENT',
                'ROLE_COMPLETE','DISTINCT_PEOPLE','ADMISSION_VALID','SUPERVISION_VALID',
                'SUPERVISION_COMPLETE','SUPERVISION_PARALLEL','LEDGER_UNIQUE','AVAILABILITY',
                'NO_OVERLAP','RESOURCE_KNOWN'}


# 判断部分排班的校验结果能否继续搜索。供 solve、visit 调用。
def partial_valid(report):
    # Route and workload can change when an intervening task replaces a direct leg.
    return all(c['status']=='PASS' for c in report['checks'] if c['code'] in PARTIAL_SAFE)


# 在排班输入违反约束时抛出指定错误。供 interval、check_snapshot 调用。
def require(condition, message):
    if not condition:
        raise InputError(message)


# 将起止时间字段解析为有效时间区间。供 check_snapshot、validate 调用。
def interval(value):
    start, end = timestamp(value['start']), timestamp(value['end'])
    require(end > start, 'interval end must be after start')
    return start, end


# 判断可用时段是否覆盖一次完整服务。供 validate、_personnel_impacts 调用。
def availability_covers(windows, start, end):
    """An empty list leaves the schedule unrestricted. Missing data cannot establish coverage."""
    return windows is not None and (not windows or any(
        left <= start and end <= right for left, right in map(interval, windows)))


# 计算两个时刻之间的分钟数。供 validate 调用。
def minutes(start, end):
    return (end - start).total_seconds() / 60


# 检查站点快照、任务、人员与资源配置的结构和限制。供 solve、import_snapshot 调用。
def check_snapshot(snapshot, *, active_task_limit=None):
    require(isinstance(snapshot, dict), 'snapshot must be an object')
    require(snapshot.get('site_id') and snapshot.get('rules_version'), 'site and rules version required')
    rules = snapshot['rules']
    configured_limit = rules.get('active_task_limit', DEFAULT_ACTIVE_TASK_LIMIT)
    require(type(configured_limit) is int and 1<=configured_limit<=100, 'invalid active task limit')
    require(configured_limit<=DEFAULT_ACTIVE_TASK_LIMIT or rules.get('synthetic_demo') is True,
            'larger site limit requires a synthetic site')
    if active_task_limit is None:
        active_task_limit = configured_limit
    for name in ('grid_minutes', 'buffer_minutes', 'rest_minutes', 'max_continuous_minutes'):
        require(type(rules.get(name)) is int and rules[name] >= (1 if name in ('grid_minutes','max_continuous_minutes') else 0), f'invalid {name}')
    if 'daily_limit_minutes' in rules:
        daily_limit = rules['daily_limit_minutes']
        require(type(daily_limit) is int and 1 <= daily_limit <= 1440, 'invalid site daily work limit')
    require(type(rules.get('travel_counts_as_work')) is bool, 'explicit travel work rule required')
    require(rules.get('confirmed_by') and rules.get('evidence_ref'), 'rules must be confirmed')
    require(isinstance(snapshot.get('tasks'), list) and isinstance(snapshot.get('workers'), dict), 'tasks/workers required')
    ids = []
    for entry in snapshot['tasks']:
        data = entry['fit_input']; task = data['task']; ids.append(task['task_id'])
        require(type(entry.get('priority')) is int and entry['priority'] >= 0 and entry.get('priority_confirmed_by'), 'confirmed nonnegative priority required')
        require(entry.get('payment_status') in ('PASS','NOT_REQUIRED','REVIEW'), 'payment decision required')
        require(entry.get('equipment_status') in ('PASS','NOT_REQUIRED','REVIEW'), 'equipment decision required')
        require(entry.get('structure') == 'SYNCHRONOUS_DISTINCT', 'only fixed duration synchronous distinct-person roles supported')
        require(entry.get('candidate_scope_complete') is True, 'complete upstream candidate scope must be attested')
        require(set(entry.get('expected_worker_ids',[]))=={w['worker_id'] for w in data['workers']}, 'incomplete candidate return or mismatched input scope')
    require(len(ids)==len(set(ids)), 'duplicate task id')
    require(type(active_task_limit) is int and 1<=active_task_limit<=100, 'invalid active task limit')
    require(sum(not e.get('closed') for e in snapshot['tasks'])<=active_task_limit,
            f'prototype accepts at most {active_task_limit} active tasks per snapshot')
    for wid, worker in snapshot['workers'].items():
        require(isinstance(wid,str) and wid and worker.get('version'), 'worker id/version required')
        require(worker.get('ledger_complete') is True, 'full day/week ledger confirmation required')
        if 'dispatch_state' in worker:check_dispatch_state(worker['dispatch_state'])
        for name in ('daily_limit_minutes','weekly_limit_minutes'):
            require(type(worker.get(name)) is int and worker[name]>0, f'{wid}: {name} required')
        require(isinstance(worker.get('availability'),list) and isinstance(worker.get('ledger'),list), 'availability and ledger required')
        spans=[]
        for window in worker['availability']:
            spans.append(interval(window))
            require(window.get('start_location') and window.get('end_location'), 'availability endpoint locations required')
        spans.sort()
        require(all(a[1]<=b[0] for a,b in zip(spans,spans[1:])), 'overlapping availability windows')
        ledger_ids=[]
        for activity in worker['ledger']:
            interval(activity)
            require(activity.get('location') and activity.get('activity_id'), 'ledger location/id required')
            require(activity.get('kind') in ('SERVICE','SUPERVISION','WORK','REST'), 'invalid ledger kind')
            ledger_ids.append(activity['activity_id'])
        require(len(ledger_ids)==len(set(ledger_ids)), 'duplicate ledger activity')
    require(isinstance(snapshot.get('travel'),dict), 'travel matrix required')
    for destinations in snapshot['travel'].values():
        for value in destinations.values():
            require(type(value) is int and value>=0, 'travel minutes must be nonnegative integers')
    canonical(snapshot)


# 查询两个地点间的通勤分钟数。供 validate 调用。
def journey(snapshot, origin, destination):
    return route_minutes(snapshot, origin, destination)


# 判断证据有效期是否覆盖完整服务时段。供 admission_through、supervisor_ok 调用。
def covers(rec, start, end, now):
    return valid(rec,now) and timestamp(rec['valid_from']) <= start and end <= timestamp(rec['valid_until'])


# 检查某护工在整个服务时段内是否符合角色准入条件。供 validate、event.operation 调用。
def admission_through(worker, task, role, start, end, now):
    """Re-evaluate both interval boundaries without letting future records in."""
    state = admission(worker,task,role,now)[0]
    if state not in ('INDEPENDENT','SUPERVISED'):
        return None
    from ..matching.engine import admission_facts
    facts,_=admission_facts(worker,task,role)
    records=[facts[k] for k in ('authorization','willingness','protection','elder_acceptance') if k in facts]
    records += [facts['capabilities'][k] for k in role['capabilities']]
    records += [facts['professional'][k] for k in role['professional_requirements']]
    records += [facts['language'][k] for k in role.get('language_requirements',[])]
    for pref in role.get('hard_preferences',[]):
        records += [pref,worker.get('traits',{}).get(pref['dimension_id'],{}),
                    task.get('request_review',{}) if pref.get('source')=='REVIEWED_REQUEST' and task.get('review_mode')=='DECISION_ONLY' else task.get('expression',{})]
        if pref.get('source')=='PROXY': records.append(task.get('proxy',{}))
    return state if all(covers(rec,start,end,now) for rec in records) else None


# 检查带教人员在服务时段内是否具有相应授权。供 validate、solve 调用。
def supervisor_ok(snapshot, wid, task, role, start, end, now):
    condition=role.get('supervision',{})
    # Explicitly reject unsupported remote/partial/parallel supervision.
    if condition.get('mode')!='ON_SITE' or condition.get('coverage','FULL')!='FULL':
        return False
    for grant in snapshot['workers'].get(wid,{}).get('supervision_grants',[]):
        if (covers(grant,start,end,now) and grant.get('task_id')==task['task_id']
                and grant.get('plan_version')==task['plan_version'] and grant.get('role_id')==role['role_id']
                and grant.get('scope')==condition.get('scope') and grant.get('mode')=='ON_SITE'
                and grant.get('eligible') is True and grant.get('willing') is True
                and grant.get('protected') is False and grant.get('max_parallel')==1):
            return True
    return False


# 将一条安排展开为各参与人员的活动。供 validate、alternative_with_target 调用。
def activities(assignment):
    people={r['worker_id']:'SERVICE' for r in assignment['roles']}
    for sup in assignment['supervision']:
        people.setdefault(sup['supervisor_id'],'SUPERVISION')
    return [dict(worker_id=wid,start=assignment.get('actual_start',assignment['start']),end=assignment.get('actual_end',assignment.get('expected_actual_end',assignment['end'])),location=assignment['location'],
                 kind=kind,actual=assignment.get('actual',False),started='actual_start' in assignment,
                 activity_id=assignment.get('assignment_id',assignment['task_id']),task_id=assignment['task_id']) for wid,kind in people.items()]


# 按午夜将跨日工作区间切成每日片段。供 validate 调用。
def split_at_midnight(start,end):
    start,end=start.astimezone(LOCAL),end.astimezone(LOCAL)
    while start<end:
        midnight=(start+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
        finish=min(end,midnight)
        yield start,finish
        start=finish


# 判断任务是否满足当前支付或报价约束。供 validate、solve 调用。
def payment_ready(snapshot, entry):
    task = entry['fit_input']['task']
    quote = task.get('payment_quote')
    if quote or snapshot['rules'].get('charge_mode') == 'QUOTE_REQUIRED':
        return (entry['payment_status'] == 'PASS' and isinstance(quote, dict) and
                quote.get('status') == 'CONFIRMED' and quote.get('plan_version') == task['plan_version'])
    return entry['payment_status'] in ('PASS', 'NOT_REQUIRED')


# 逐项核验候选安排的时间、资质、通勤、工时和资源约束。供 alternative_with_target、solve 调用。
def validate(snapshot, selected, locked=(), now=None, allow_started=False, *, check_positions=True):
    """No score or search assumptions: reconstruct roles, authorization, routes and limits."""
    now=timestamp(now) if isinstance(now,str) else now
    require(now is not None,'validator time required')
    checks=[]
    # 把单项约束检查与原因追加到报告。供 validate 调用。
    def check(code,ok,detail):
        checks.append(dict(code=code,status='PASS' if ok else 'FAIL',detail=detail))
    entries={e['fit_input']['task']['task_id']:e for e in snapshot['tasks']}
    seen=set(); calendar=defaultdict(list)
    for a in list(locked)+list(selected):
        for activity in activities(a): calendar[activity['worker_id']].append(activity)
        check('TASK_UNIQUE',a['task_id'] not in seen,a['task_id']);seen.add(a['task_id'])
    for a in selected:
        tid=a['task_id']; entry=entries.get(tid)
        check('PLAN_CURRENT',entry is not None and a.get('plan_version')==entry['fit_input']['task']['plan_version'],tid)
        if entry is None: continue
        task=entry['fit_input']['task']; start,end=interval(dict(start=a.get('actual_start',a['start']),end=a.get('actual_end',a.get('expected_actual_end',a['end']))))
        low,high=interval(task['time_window'])
        check('TIME_WINDOW',low<=start<end<=high and minutes(start,end)==task['duration_minutes'] and (allow_started or start>=now),tid)
        check('PLAN_CONFIRMED',not task_issues(task) and timestamp(task['confirmed_at'])<=now,tid)
        if entry.get('pending_request_change'):
            check('REQUEST_CHANGE_PENDING',False,tid)
        check('LOCATION',a['location']==task['location'],tid)
        check('PAYMENT',payment_ready(snapshot,entry),tid)
        check('EQUIPMENT',entry['equipment_status'] in ('PASS','NOT_REQUIRED'),tid)
        roles={r['role_id']:r for r in task['roles']}; workers={w['worker_id']:w for w in entry['fit_input']['workers']}
        check('ROLE_COMPLETE',len(a['roles'])==sum(r['count'] for r in roles.values()) and all(sum(x['role_id']==rid for x in a['roles'])==r['count'] for rid,r in roles.items()),tid)
        service_ids=[r['worker_id'] for r in a['roles']]
        check('DISTINCT_PEOPLE',len(service_ids)==len(set(service_ids)),tid)
        needed=set(); supplied=set()
        for chosen in a['roles']:
            wid,rid=chosen['worker_id'],chosen['role_id']
            state=admission_through(workers[wid],task,roles[rid],start,end,now) if wid in workers and rid in roles else None
            check('ADMISSION_VALID',state in ('INDEPENDENT','SUPERVISED'),f'{tid}/{rid}/{wid}')
            if state=='SUPERVISED': needed.add((rid,wid))
        for sup in a['supervision']:
            rid,wid,sid=sup['role_id'],sup['worker_id'],sup['supervisor_id'];supplied.add((rid,wid))
            role=roles.get(rid,{})
            allowed=(rid,wid) in needed and sid!=wid and supervisor_ok(snapshot,sid,task,role,start,end,now)
            if sid in service_ids:
                allowed=allowed and role.get('supervision',{}).get('role_exclusivity') is False
                allowed=allowed and any(r['worker_id']==sid and admission_through(workers[sid],task,roles[r['role_id']],start,end,now)=='INDEPENDENT' for r in a['roles'])
            check('SUPERVISION_VALID',allowed,f'{tid}/{rid}/{sid}')
        check('SUPERVISION_COMPLETE',needed==supplied and len(supplied)==len(a['supervision']),tid)
        check('SUPERVISION_PARALLEL',len({s['supervisor_id'] for s in a['supervision']})==len(a['supervision']),tid)
    total_travel=0; ratios=[]
    for wid,worker in snapshot['workers'].items():
        proposed=calendar.pop(wid,[])
        # Ledger entries are historical/external; app-owned commitments must never be imported twice.
        # 为 sorted 提取开始时刻，供工时和相邻活动检查。
        items=sorted([dict(a,external=True) for a in worker['ledger']]+proposed,key=lambda a:timestamp(a['start']))
        ids=[a['activity_id'] for a in items]
        check('LEDGER_UNIQUE',len(ids)==len(set(ids)),wid)
        work_segments=[]
        scheduled_days = {start.date() for activity in proposed if not activity.get('actual')
                          for start, _ in split_at_midnight(*interval(activity))}
        if check_positions and any(not a.get('actual') and not a.get('started') and timestamp(a['end'])>now for a in proposed):
            future=[a for a in items if not a.get('actual') and not a.get('started')
                    and timestamp(a['end'])>now and not (a.get('external') and timestamp(a['start'])<=now)]
            if future:
                first=future[0]
                checks.append(position_check(snapshot,wid,worker,items,first['location'],timestamp(first['start']),now))
        for a in items:
            start,end=interval(a)
            if a['kind']!='REST':work_segments.append((start,end))
            if a in proposed and not a.get('actual'):
                check('AVAILABILITY',availability_covers(worker['availability'],start,end),f"{wid}/{a['activity_id']}")
        # Check every adjacent activity, including external commitments outside the task window.
        for a,b in zip(items,items[1:]):
            ae,bs=timestamp(a['end']),timestamp(b['start'])
            travel=journey(snapshot,a['location'],b['location'])
            check('NO_OVERLAP',ae<=bs,wid)
            check('TRAVEL',travel is not None and ae+timedelta(minutes=(travel or 0)+snapshot['rules']['buffer_minutes'])<=bs,wid)
            if travel is not None:
                total_travel+=travel
                if snapshot['rules']['travel_counts_as_work'] and travel:work_segments.append((ae,ae+timedelta(minutes=travel)))
        # Include departure and return from each declared availability window.
        for window in worker['availability']:
            ws,we=interval(window)
            inside=[a for a in items if ws<=timestamp(a['start']) and timestamp(a['end'])<=we]
            if not inside:continue
            first,last=inside[0],inside[-1]
            for origin,dest,lo,hi,activity,is_depart in (
                    (window['start_location'],first['location'],ws,timestamp(first['start']),first,True),
                    (last['location'],window['end_location'],timestamp(last['end']),we,last,False)):
                travel=journey(snapshot,origin,dest)
                check('ENDPOINT_TRAVEL',travel is not None and lo+timedelta(minutes=(travel or 0)+snapshot['rules']['buffer_minutes'])<=hi,wid)
                if travel is not None:
                    total_travel+=travel
                    if snapshot['rules']['travel_counts_as_work'] and travel:
                        span = (hi-timedelta(minutes=travel),hi) if is_depart else (lo,lo+timedelta(minutes=travel))
                        work_segments.append(span)
                        if activity in proposed and not activity.get('actual'):
                            scheduled_days.update(start.date() for start, _ in split_at_midnight(*span))
        # Count exact day/week minutes; merge touching/overlapping segments to avoid dual-role duplication.
        merged=[]
        for s,e in sorted(work_segments):
            if merged and s<=merged[-1][1]:merged[-1]=(merged[-1][0],max(e,merged[-1][1]))
            else:merged.append((s,e))
        scheduled_weeks = {day.isocalendar()[:2] for day in scheduled_days}
        daily=defaultdict(list);weekly=defaultdict(float)
        for s,e in merged:
            for start,end in split_at_midnight(s,e):
                day=start.date()
                daily[day].append((start,end))
                weekly[day.isocalendar()[:2]]+=minutes(start,end)
        # Count completed work on affected days without revalidating unrelated dates.
        worker_limit = worker['daily_limit_minutes']
        daily_limit = min(worker_limit, snapshot['rules'].get('daily_limit_minutes', worker_limit))
        check('DAILY_WORK',all(sum(minutes(*span) for span in daily[day])<=daily_limit
                              for day in scheduled_days),wid)
        check('WEEKLY_WORK',all(weekly[week]<=worker['weekly_limit_minutes'] for week in scheduled_weeks),wid)
        for day in sorted(scheduled_days):
            duty=0;last_end=None
            for start,end in daily[day]:
                if last_end is not None and minutes(last_end,start)>=snapshot['rules']['rest_minutes']:
                    duty=0
                duty+=minutes(start,end)
                check('CONTINUOUS_WORK',duty<=snapshot['rules']['max_continuous_minutes'],wid)
                last_end=end
        capacity=sum(minutes(*interval(w)) for w in worker['availability'])
        if capacity:ratios.append(sum(minutes(*interval(a)) for a in proposed)/capacity)
    check('RESOURCE_KNOWN',not calendar,','.join(calendar))
    return dict(valid=all(c['status']=='PASS' for c in checks),checks=checks,travel_minutes=total_travel,
                load_spread=max(ratios)-min(ratios) if ratios else 0)


class BudgetExpired(Exception): pass


# 试探包含指定任务的替代排班。供 solve 调用。
def alternative_with_target(snapshot, options, chosen, locked, now, tick):
    for option in options:
        tick()
        if validate(snapshot, [*chosen, option], locked, now)['valid']:
            return [*chosen, option]
        affected = {item['worker_id'] for item in activities(option)}
        start, end = interval(option)
        retained = [assignment for assignment in chosen if not (
            any(item['worker_id'] in affected for item in activities(assignment))
            and timestamp(assignment['start']) < end and start < timestamp(assignment['end']))]
        tick()
        if len(retained) < len(chosen) and validate(snapshot, [*retained, option], locked, now)['valid']:
            return [*retained, option]
    return []


# 生成候选人员与时段组合并按选定后端求解和验证草案。供 PlanningMixin.plan、_run_simulation 调用。
def solve(snapshot, fits, locked, now, mode='BASELINE', baseline=(), budget_seconds=3, max_nodes=50000,
          backend='EXACT_GRID', *, required_task_id=None, active_task_limit=None, alternative_task_id=None, candidate_allowed=None, keep_assignments=(), keep_times=()):
    require(backend in ('EXACT_GRID','CP_SAT'), 'unknown scheduling backend')
    if backend == 'CP_SAT':
        from .cpsat import load_cp_model
        load_cp_model()  # Fail explicitly before searching if the optional dependency is absent.
    check_snapshot(snapshot, active_task_limit=active_task_limit)
    require(mode in ('BASELINE','REPLAN'), 'unknown schedule mode')
    require(isinstance(budget_seconds,(int,float)) and not isinstance(budget_seconds,bool) and 0<budget_seconds<=30,'budget must be in (0,30]')
    require(type(max_nodes) is int and 0<max_nodes<=500000,'max_nodes must be in [1,500000]')
    now_dt=timestamp(now); full_deadline=monotonic()+budget_seconds;nodes=0;complete=True
    reserve_alternative = alternative_task_id is not None and max_nodes >= 20
    deadline = full_deadline - min(0.25, budget_seconds / 5) if reserve_alternative else full_deadline
    node_limit = max_nodes - min(20, max_nodes // 5) if reserve_alternative else max_nodes
    # 检查本轮搜索是否已超出时间或节点预算。供 solve、visit 调用。
    def tick():
        nonlocal nodes
        nodes+=1
        if nodes>node_limit or monotonic()>=deadline:raise BudgetExpired
    locked_ids={a['task_id'] for a in locked}
    entries=[e for e in snapshot['tasks'] if not e.get('closed') and e['fit_input']['task']['task_id'] not in locked_ids]
    require(required_task_id is None or any(e['fit_input']['task']['task_id']==required_task_id for e in entries),
            'required task must be active and unlocked')
    # 供 sort 先按任务优先级、再按任务编号排序。
    entries.sort(key=lambda e:(e['priority'],e['fit_input']['task']['task_id']))
    pinned={a['task_id']:a for a in keep_assignments}
    require(not (pinned or keep_times) or backend=='EXACT_GRID','keeping a reviewed arrangement requires exact search')
    fixed_times={}
    for condition in keep_times:
        fixed_times.setdefault(condition['task_id'],set()).add((timestamp(condition['start']),timestamp(condition['end'])))
    mandatory=set(pinned)|set(fixed_times)
    locked_times={a['task_id']:interval(a) for a in locked}
    time_scope_valid=all(tid in {e['fit_input']['task']['task_id'] for e in entries}
                         or (tid in locked_times and fixed_times[tid]=={locked_times[tid]}) for tid in fixed_times)
    if required_task_id is not None:
        mandatory.add(required_task_id)
    candidates={};reasons={};best=None;best_key=None
    fixed_check=validate(snapshot,[],locked,now)
    if not fixed_check['valid']:
        return dict(solver_status='INFEASIBLE',coverage_status='NOT_EVALUATED',assignments=[],unassigned=[],validation=fixed_check,objective_version=OBJECTIVE_VERSION,backend=backend,search_complete=True)
    rejected_evidence = {}
    locked_workers = {item['worker_id'] for assignment in locked for item in activities(assignment)}
    resources = snapshot['workers']
    priorities=sorted({e['priority'] for e in entries}); baseline_map={a['task_id']:a for a in baseline}
    # 生成候选安排的稳定比较键。供 objective 调用。
    def signature(a):return (a['start'],[(r['role_id'],r['worker_id']) for r in a['roles']],a['supervision'])
    # 计算当前组合的多项排序目标。供 visit 调用。
    def objective(chosen,report):
        coverage=tuple(sum(a['priority']==p for a in chosen) for p in priorities)
        score=sum((sum(Fraction(str(r['fit_total'])) for r in a['roles'])/len(a['roles']) for a in chosen),Fraction(0))
        chosen_map={a['task_id']:a for a in chosen}
        changes=sum(tid not in chosen_map or signature(old)!=signature(chosen_map[tid]) for tid,old in baseline_map.items())
        middle=(-changes,score) if mode=='REPLAN' else (score,-changes)
        return coverage+middle+(-report['travel_minutes'],-report['load_spread'])
    try:
        for entry in entries:
            tick(); data=entry['fit_input'];task=data['task'];tid=task['task_id'];fit=fits[tid]
            candidates[tid]=[]
            if entry.get('pending_request_change'):reasons[tid]=['REQUEST_CHANGE_PENDING'];continue
            if fit['status']!='EVALUATED':reasons[tid]=['TASK_NEEDS_CONFIRMATION'];continue
            if not payment_ready(snapshot,entry) or entry['equipment_status']=='REVIEW':reasons[tid]=['BUSINESS_REVIEW'];continue
            role_options=[]
            for role,group in zip(task['roles'],fit['roles']):
                pool=group['independent']+group['supervised']
                if not pool:reasons[tid]=['NO_ADMISSION_CANDIDATE']
                role_options.append((role,combinations(pool,role['count'])))
            lo,hi=interval(task['time_window']); latest=hi-timedelta(minutes=task['duration_minutes'])
            starts=[];s=lo
            while s<=latest:
                tick();starts.append(s);s+=timedelta(minutes=snapshot['rules']['grid_minutes'])
            if latest not in starts:starts.append(latest)
            # Materialize only under the shared budget; no hidden top-K pruning.
            groups=[]
            for role,options in role_options:
                group=[]
                for option in options:tick();group.append(option)
                groups.append(group)
            for choices in product(*groups):
                tick(); flat=[c for choice in choices for c in choice]
                if len({c['worker_id'] for c in flat})!=len(flat):continue
                for start in starts:
                    tick();end=start+timedelta(minutes=task['duration_minutes'])
                    roles=[dict(role_id=c['role_id'],worker_id=c['worker_id'],fit_total=c['total'],fit_run_id=fit['run_id']) for c in flat]
                    supervision=[]
                    for c in flat:
                        if c['admission']=='SUPERVISED':
                            r=next(r for r in task['roles'] if r['role_id']==c['role_id'])
                            supervision.append([dict(role_id=c['role_id'],worker_id=c['worker_id'],supervisor_id=wid) for wid in sorted(snapshot['workers']) if supervisor_ok(snapshot,wid,task,r,start,end,now_dt)])
                    for supervisors in product(*supervision):
                        tick();a=dict(task_id=tid,plan_version=task['plan_version'],priority=entry['priority'],start=start.isoformat(),end=end.isoformat(),location=task['location'],roles=roles,supervision=list(supervisors))
                        # Unaffected calendars were verified in fixed_check. Final
                        # selections still run the complete site validator.
                        affected = locked_workers | {item['worker_id'] for item in activities(a)}
                        candidate_snapshot = dict(snapshot,workers={wid:resources[wid] for wid in affected if wid in resources})
                        if tid in fixed_times and fixed_times[tid]!={(start,end)}:
                            continue
                        if tid in pinned and signature(a)!=signature(pinned[tid]):
                            continue
                        if candidate_allowed and not candidate_allowed(a):
                            continue
                        check = validate(candidate_snapshot,[a],locked,now,check_positions=False)
                        if partial_valid(check):
                            candidates[tid].append(a)
                        elif tid not in rejected_evidence:
                            rejected_evidence[tid] = [c for c in check['checks'] if c['status']=='FAIL'][:8]
            if not candidates[tid] and tid not in reasons:reasons[tid]=['NO_FEASIBLE_COMBINATION_ON_GRID']
        # 递归尝试候选组合并保留较优的可行解。由 solve 启动，并递归搜索下一组候选安排。
        def visit(index,chosen):
            nonlocal best,best_key
            tick()
            report=validate(snapshot,chosen,locked,now)
            if not partial_valid(report):return
            if index==len(entries):
                if not report['valid']:return
                key=objective(chosen,report)
                if best_key is None or key>best_key:best_key=key;best=deepcopy(chosen)
                return
            tid=entries[index]['fit_input']['task']['task_id']
            for a in candidates[tid]:visit(index+1,chosen+[a])
            if tid not in mandatory:visit(index+1,chosen)
        if backend == 'CP_SAT':
            from .cpsat import search
            best,best_key,complete=search(snapshot,candidates,locked,now,objective,len(priorities)+2,deadline,tick,
                                          node_limit,required_task_id=required_task_id)
        elif time_scope_valid:
            visit(0,[])
    except BudgetExpired:complete=False
    chosen=best or []; selected_ids={a['task_id'] for a in chosen}
    alternative=[]
    if reserve_alternative and alternative_task_id not in selected_ids:
        deadline, node_limit = full_deadline, max_nodes
        try:
            alternative=alternative_with_target(snapshot,candidates.get(alternative_task_id,[]),chosen,locked,now,tick)
        except BudgetExpired:
            pass
    report=validate(snapshot,chosen,locked,now)
    status=('INFEASIBLE' if required_task_id is not None and best is None else 'OPTIMAL') if complete else (
        'FEASIBLE' if best is not None else 'UNKNOWN')
    unassigned=[]
    for entry in entries:
        tid=entry['fit_input']['task']['task_id']
        if tid in selected_ids:continue
        explanation=dict(task_id=tid,reasons=reasons.get(tid,['NOT_ASSIGNED_REASON_UNCONFIRMED' if complete else 'SEARCH_LIMIT']))
        # These are the position checks for this task against the returned plan,
        # not a claim that one failed intermediate route proves global infeasibility.
        options=candidates.get(tid,[]);position_failures=[]
        for option in options:
            if monotonic()>=deadline:break
            failures=[c for c in validate(snapshot,chosen+[option],locked,now)['checks']
                      if c['status']=='FAIL' and c['code'] in ('CURRENT_LOCATION_REQUIRED','POSITION_OBSERVATION_AFTER_TIME',
                         'TRANSIT_ARRIVAL_UPDATE_REQUIRED','CURRENT_POSITION_ROUTE_REQUIRED','CURRENT_POSITION_TRAVEL')]
            if not failures:break
            position_failures.extend(failures)
        else:
            if options and position_failures:
                explanation.update(reasons=sorted({c['code'] for c in position_failures}),
                                   position_checks=list({canonical(c):c for c in position_failures}.values()))
        if options and best is not None and complete:
            checks = validate(snapshot,[*chosen,options[0]],locked,now)['checks']
            explanation['conflict_checks'] = [c for c in checks if c['status']=='FAIL'][:8]
        elif not options and complete and tid in rejected_evidence:
            explanation['conflict_checks'] = rejected_evidence[tid]
        unassigned.append(explanation)
    return dict(solver_status=status,coverage_status=('FULL' if len(chosen)==len(entries) else 'PARTIAL') if status in ('OPTIMAL','FEASIBLE') else 'NOT_EVALUATED',
        assignments=chosen,unassigned=unassigned,
        validation=report,objective_version=OBJECTIVE_VERSION,backend=backend,search_complete=complete,nodes=nodes,
        candidate_count=sum(map(len,candidates.values())),
        objective_values=[str(value) for value in best_key] if best_key is not None else None,
        model_scope='fixed-duration synchronous roles; explicit minute grid; on-site full supervision with parallel limit 1',
        mode=mode,retained_task_ids=sorted(locked_ids),fit_run_ids={tid:f['run_id'] for tid,f in fits.items()},
        **({'target_alternative': alternative} if alternative else {}),
        **({'required_task_id': required_task_id} if required_task_id is not None else {}))
