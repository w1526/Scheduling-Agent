"""Check the proposed P0 scales and the current task limit with synthetic fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from threading import Barrier, Lock
from time import perf_counter
from unittest.mock import patch

from examples.workflow_example import site_example
from fit_model.engine import InputError, evaluate
from fit_model.scheduling import DEFAULT_ACTIVE_TASK_LIMIT, solve


def replace_task_id(value, task_id):
    if isinstance(value, dict):
        if value.get("task_id") == "T1":
            value["task_id"] = task_id
        for item in value.values():
            replace_task_id(item, task_id)
    elif isinstance(value, list):
        for item in value:
            replace_task_id(item, task_id)


def build_site(task_count, worker_count):
    site = site_example()
    template = site["tasks"][0]
    worker_schedule = site["workers"]["LI"]
    worker_ids = [f"P0-W{i:03}" for i in range(worker_count)]
    site["workers"] = {worker_id: deepcopy(worker_schedule) for worker_id in worker_ids}
    site["tasks"] = []
    for index in range(task_count):
        entry = deepcopy(template)
        fit = entry["fit_input"]
        task_id = f"P0-T{index:03}"
        replace_task_id(fit, task_id)
        fit["request_id"] = fit["snapshot_id"] = task_id
        fit["task"]["elder_id"] = f"P0-E{index:03}"
        group_start = 2 * (index % (worker_count // 2))
        candidates = worker_ids[group_start:group_start + 2]
        profiles = fit["workers"][:2]
        fit["workers"] = [dict(profile, worker_id=worker_id)
                          for profile, worker_id in zip(profiles, candidates, strict=True)]
        fit["feedback"] = []
        fit["fulfillment"] = []
        entry["expected_worker_ids"] = candidates
        site["tasks"].append(entry)
    return site


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--probe-100', action='store_true', help='also solve the 100-task synthetic snapshot in process')
    parser.add_argument('--parallel-directory', type=Path, help='new directory under audit for the two-case synthetic workflow')
    parser.add_argument('--parallel-tasks', type=int, choices=(20,100), default=20)
    parser.add_argument('--shifted-routes', action='store_true', help='use split shifts and two service locations in the parallel fixture')
    parser.add_argument('--site-impact-source', type=Path, help='replay two saved target-only trials from a synthetic SQLite database')
    parser.add_argument('--site-impact-budget', type=float, default=3)
    args = parser.parse_args()
    if args.shifted_routes and (not args.parallel_directory or args.site_impact_source):
        parser.error('--shifted-routes requires a new parallel fixture')
    if args.parallel_directory:
        directory = args.parallel_directory.resolve()
        audit = Path(__file__).resolve().parents[2]/'audit'
        if directory==audit or not directory.is_relative_to(audit) or directory.exists():
            parser.error('choose a new directory below project audit')
    if args.site_impact_source:
        source = args.site_impact_source.resolve()
        if not args.parallel_directory or not source.is_relative_to(audit) or not source.is_file():
            parser.error('provide a synthetic database under audit and a new --parallel-directory')
        if not 0<args.site_impact_budget<=10:
            parser.error('site impact budget must be greater than zero and at most ten seconds')
        print(json.dumps(benchmark_site_impact(source,directory,args.site_impact_budget)))
        return
    for task_count, worker_count in ((10, 10), (20, 50), (100, 50)):
        site = build_site(task_count, worker_count)
        started = perf_counter()
        fits = {entry["fit_input"]["task"]["task_id"]: evaluate(entry["fit_input"])
                for entry in site["tasks"]}
        fit_seconds = perf_counter() - started
        limits = (DEFAULT_ACTIVE_TASK_LIMIT,100) if task_count==100 and args.probe_100 else (DEFAULT_ACTIVE_TASK_LIMIT,)
        for limit in limits:
            for backend in ("EXACT_GRID", "CP_SAT"):
                benchmark(site, fits, task_count, worker_count, fit_seconds, backend, limit)
    if args.parallel_directory:
        print(json.dumps(benchmark_parallel(directory,args.parallel_tasks,shifted_routes=args.shifted_routes)))


def benchmark(site, fits, task_count, worker_count, fit_seconds, backend, limit):
    started = perf_counter()
    try:
        result = solve(site, fits, [], site["tasks"][0]["fit_input"]["as_of"], backend=backend,
                       active_task_limit=limit)
    except InputError as error:
        if task_count != 100 or "at most 20 active tasks" not in str(error):
            raise
        print(json.dumps({
            "tasks": task_count,
            "workers": worker_count,
            "backend": backend,
            "input_rejection": str(error),
        }))
        return
    print(json.dumps({
        "tasks": task_count,
        "workers": worker_count,
        "backend": backend,
        "active_task_limit": limit,
        "fit_seconds": round(fit_seconds, 3),
        "solve_seconds": round(perf_counter() - started, 3),
        "solver_status": result["solver_status"],
        "search_complete": result["search_complete"],
        "coverage_status": result["coverage_status"],
        "assigned": len(result["assignments"]),
        "candidates_generated": result.get("candidate_count", 0),
        "valid": result["validation"]["valid"],
    }))


def benchmark_parallel(directory, task_count, *, shifted_routes=False):
    from fit_model.coordination.runner import CoordinationRunner
    from fit_model.workflow_base import WorkflowConnection
    from tests.test_coordination_runtime import FakeModel, prepare_coordination_scenario
    from tests.test_intake import ADMIN, approve, task_data, worker_data

    directory.mkdir(parents=True)
    workflow, _, family, first, checkpoint = prepare_coordination_scenario(directory,active_task_limit=task_count)
    if shifted_routes:
        for index,(source,minutes) in enumerate((('测试站',25),('测试住所',30))):
            workflow.set_travel(dict(request_id=f'bench-route-{index}',expected_revision=workflow.inspect(ADMIN)['revision'],
                         **{'from':source,'to':'合成住所乙'},minutes=minutes,both=True,verified=True,evidence_ref='FIXTURE'),ADMIN)
    for index in range(1,50):
        data = dict(worker_data(), name=f'合成护工{index:02}', phone=f'1380100{index:04}')
        if shifted_routes:
            start,end = ('08:00','11:35') if index<25 else ('12:30','17:00')
            data['availability'] = [dict(start=f'2026-10-28T{start}:00+08:00',end=f'2026-10-28T{end}:00+08:00')]
        approve(workflow,workflow.submit_intake(dict(request_id=f'bench-worker-{index}',data=data),ADMIN,'WORKER'))
    records = []
    for index in range(1,task_count):
        data = dict(task_data(),elder_name=f'合成服务对象{index:02}', phone=f'1390100{index:04}',
                    submitted_by='SELF', relationship='')
        if shifted_routes:
            start,end = (('09:00','10:00'),('10:05','11:05'),('13:30','14:30'),('14:35','15:35'))[(index//2)%4]
            data.update(start=f'2026-10-28T{start}:00+08:00',end=f'2026-10-28T{end}:00+08:00',
                        location='合成住所乙' if index%2 else '测试住所')
        actor = family['id'] if index==1 else ADMIN
        records.append(approve(workflow,workflow.submit_intake(dict(request_id=f'bench-task-{index}',data=data),actor,'TASK')))
    target = records[0]
    second = workflow.create_coordination_case(dict(request_id='parallel-case',submission_id=target['submission_id'],
        expected_request_version=target['version'],trigger='CONSTRAINT_CONFLICT',goal='并行试算合成需求'),ADMIN)

    barrier = Barrier(2)
    lock = Lock()
    timings = {'sqlite_begin_ms': [], 'mock_model_ms': [], 'simulation_ms': []}
    original_execute = WorkflowConnection.execute
    original_simulate = workflow.simulate_request

    def measured(metric, operation, *args, **kwargs):
        started = perf_counter()
        try:
            return operation(*args,**kwargs)
        finally:
            with lock:
                timings[metric].append(round((perf_counter()-started)*1000,3))

    def timed_execute(conn, sql, parameters=()):
        if sql=='BEGIN IMMEDIATE':
            return measured('sqlite_begin_ms',original_execute,conn,sql,parameters)
        return original_execute(conn,sql,parameters)

    class ParallelModel(FakeModel):
        def decide(self, context, allowed, budget=None):
            if self.calls==0:
                barrier.wait(timeout=15)
            return measured('mock_model_ms',super().decide,context,allowed,budget)

    runners = [CoordinationRunner(workflow,ParallelModel(),checkpoint) for _ in range(2)]
    before = workflow.inspect(ADMIN)
    with patch.object(WorkflowConnection,'execute',timed_execute), patch.object(workflow,'simulate_request',
            side_effect=lambda *args,**kwargs:measured('simulation_ms',original_simulate,*args,**kwargs)):
        started = perf_counter()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(runner.run_once) for runner in runners]
            assert all(job.result(timeout=30) for job in jobs)
        elapsed = perf_counter()-started
    after = workflow.inspect(ADMIN)
    assert len(after['snapshot']['tasks'])==task_count and len(after['snapshot']['workers'])==50
    states = [workflow.coordination_case_state(item['case_id'],family['id']) for item in (first,second)]
    assert all(item['case']['status']=='WAITING_USER' and len(item['questions'])==1 for item in states)
    assert all(option['reserved'] is False for item in states for option in item['questions'][0]['options'])
    changed = [field for field in ('revision','intake','proposals','assignments','confirmations','services')
               if before[field]!=after[field]]
    assert not changed and len(timings['simulation_ms'])==2
    return dict(scope='PARALLEL_SYNTHETIC_WORKFLOW',shifted_routes=shifted_routes,tasks=len(after['snapshot']['tasks']),
        workers=len(after['snapshot']['workers']),parallel_cases=2,elapsed_seconds=round(elapsed,3),
        status=[item['case']['status'] for item in states],
        options=[len(item['questions'][0]['options']) for item in states],changed_business_fields=changed,
        cloud_requests=0,**timings)


def benchmark_site_impact(source, directory, budget):
    from fit_model.agent_model import ChatModel
    from fit_model.engine import timestamp
    from fit_model.workflow import Workflow
    from tests.test_intake import ADMIN

    with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)) as original:
        row = original.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
        if not row or json.loads(row[0])['rules'].get('synthetic_demo') is not True:
            raise ValueError('the source must be a synthetic site')
        trials = [json.loads(row[0]) for row in original.execute("""SELECT body FROM simulations
            WHERE json_extract(body,'$.scope')='TARGET_ONLY' ORDER BY rowid""")]
        if len(trials)!=2 or len({trial['task_id'] for trial in trials})!=2 or len({trial['snapshot_hash'] for trial in trials})!=1:
            raise ValueError('the source must contain two target trials from a shared snapshot')
        directory.mkdir(parents=True)
        db_path = directory/'business.sqlite3'
        with closing(sqlite3.connect(db_path)) as copy:
            original.backup(copy)
    workflow = Workflow(db_path, clock=lambda:timestamp(trials[0]['as_of']), automatic_travel=False,
                        agent_model=ChatModel(endpoint='',model='',api_key=''))
    before = workflow.inspect(ADMIN)
    snapshot = before['snapshot']
    shifts = {(window['start'],window['end']) for worker in snapshot['workers'].values()
              for window in worker['availability']}
    sites = {entry['fit_input']['task']['location'] for entry in snapshot['tasks']}
    shared_target_workers = sorted(set.intersection(*(
        {role['worker_id'] for choice in trial['assignments'] for role in choice['roles']} for trial in trials)))
    barrier = Barrier(2)

    def replay(trial):
        key = 'site-impact-'+trial['operation_id']
        barrier.wait(timeout=10)
        started = perf_counter()
        result = workflow.simulate_request(dict(operation_id=key, submission_id=trial['submission_id'],
            expected_request_version=trial['request_version'], expected_revision=trial['revision'],
            scope='SITE_IMPACT', backend='CP_SAT', budget_seconds=budget, patch=trial['patch']),ADMIN)
        elapsed = perf_counter()-started
        assert result['reserved'] is False and workflow.simulation_receipt(key,ADMIN)==result
        assert result['snapshot_hash']==trial['snapshot_hash']
        return dict(code=result['code'], target_options=len(result['assignments']),
                    elapsed_seconds=round(elapsed,3), site_impact=result['site_impact'],
                    site_alternative=result.get('site_alternative'))

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(replay,trials))
    elapsed = perf_counter()-started
    after = workflow.inspect(ADMIN)
    assert all(before[key]==after[key] for key in ('revision','intake','proposals','assignments','confirmations','services'))
    return dict(scope='PARALLEL_SITE_IMPACT',tasks=len(snapshot['tasks']),workers=len(snapshot['workers']),
                shift_windows=len(shifts),service_locations=len(sites),shared_target_workers=shared_target_workers,
                parallel_cases=2,budget_seconds=budget,elapsed_seconds=round(elapsed,3),cloud_requests=0,results=results)


if __name__ == "__main__":
    main()
