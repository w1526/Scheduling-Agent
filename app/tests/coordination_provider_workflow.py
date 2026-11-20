"""Measure model-selected coordination actions through an isolated business workflow."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from time import perf_counter

from fit_model.agent_model import ChatModel
from fit_model.coordination.models import DeepSeekCoordinator
from fit_model.coordination.runner import CoordinationRunner
from tests.test_coordination_runtime import ADMIN, prepare_coordination_scenario


def run_scenario(directory, config, daily_calls, *, include_worker, opener=None):
    directory.mkdir()
    workflow, _, family, case, checkpoint = prepare_coordination_scenario(
        directory,include_worker=include_worker,worker_start='2026-10-28T10:30:00+08:00')
    initial = workflow.plan(dict(request_id='original-window-plan'),ADMIN)
    if (not any(item['task_id']==case['task_id'] for item in initial['unassigned'])
            or not initial['search_complete']):
        raise ValueError('synthetic case must have an evaluated, unassigned original window')
    provider = DeepSeekCoordinator(workflow,config,daily_limit=daily_calls,opener=opener)
    runner = CoordinationRunner(workflow,provider,checkpoint)
    before = workflow.inspect(ADMIN)
    started = perf_counter()
    runner.run_once()
    visible = workflow.coordination_case_state(case['case_id'],family['id'])
    current = visible['case']
    after = workflow.inspect(ADMIN)
    fields = ('intake','proposals','assignments','confirmations','services','revision')
    changed = [field for field in fields if before[field]!=after[field]]
    with workflow.connect() as db:
        tools = [dict(tool=row['tool_name'],receipt=json.loads(row['result'])) for row in db.execute(
            'SELECT tool_name,result FROM tool_operations WHERE case_id=? ORDER BY rowid',(case['case_id'],))]
        calls = [dict(status=row['status'],**json.loads(row['body'])) for row in db.execute(
            'SELECT status,body FROM model_calls WHERE case_id=? ORDER BY rowid',(case['case_id'],))]
        change_count = db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]
    trials = [item['receipt']['result'] for item in tools if item['tool']=='simulate_request']
    questions = visible['questions']
    if include_worker:
        expected = (current['status']=='WAITING_USER' and bool(trials) and bool(questions)
                    and all(question['options'] and all(option['reserved'] is False for option in question['options'])
                            for question in questions))
    else:
        expected = (current['status']=='HANDED_OFF' and current['stop_reason']=='NO_FEASIBLE_OPTION'
                    and bool(trials) and all(not trial['options'] for trial in trials) and not questions)
    return dict(passed=bool(expected and calls and not changed and change_count==0),
                initial_plan=dict(search_complete=initial['search_complete'],unassigned=initial['unassigned']),
                status=current['status'],stop_reason=current.get('stop_reason'),elapsed_seconds=perf_counter()-started,
                changed_business_fields=changed,request_changes=change_count,questions=len(questions),
                tool_actions=[tool['tool'] for tool in tools],calls=calls,budget=provider.budget_status())


SCENARIOS = ('feasible','no-worker')


def run_scenarios(directory, config, call_limit, scenarios=SCENARIOS, *, opener=None):
    outcomes = {}
    for name in scenarios:
        result = run_scenario(directory/name, config, call_limit, include_worker=name=='feasible', opener=opener)
        (directory/name/'observation.json').write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
        outcomes[name] = dict(passed=result['passed'],status=result['status'],stop_reason=result['stop_reason'],
                              calls=len(result['calls']),tool_actions=result['tool_actions'])
        outcomes[name]['model_identities'] = sorted({
            tuple(call.get(key) or '' for key in ('requested_model','returned_model','system_fingerprint'))
            for call in result['calls'] if call.get('returned_model')})
    return outcomes


def run_periodic(directory, config, call_limit, interval_days, *, now=None, opener=None):
    if type(interval_days) is not int or not 1<=interval_days<=365 or type(call_limit) is not int or not 2<=call_limit<=18:
        raise ValueError('invalid interval or per-scenario call limit')
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    directory.mkdir(parents=True,exist_ok=True)
    with closing(sqlite3.connect(directory/'schedule.sqlite3')) as ledger:
        with ledger:
            ledger.execute('BEGIN IMMEDIATE')
            ledger.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, call_limit INTEGER NOT NULL,
                status TEXT NOT NULL, summary TEXT)""")
            last = ledger.execute('SELECT started_at,status FROM attempts ORDER BY id DESC LIMIT 1').fetchone()
            if last:
                due = datetime.fromisoformat(last[0])+timedelta(days=interval_days)
                if now<due:
                    return dict(status='NOT_DUE',next_due=due.isoformat(),last_status=last[1],reserved_calls=0)
            previous = ledger.execute('SELECT summary FROM attempts WHERE summary IS NOT NULL ORDER BY id DESC LIMIT 1').fetchone()
            cursor = ledger.execute("INSERT INTO attempts(started_at,call_limit,status) VALUES(?,?,'STARTED')",
                                    (now.isoformat(),call_limit*len(SCENARIOS)))
            attempt = cursor.lastrowid
        run_path = directory/f'run-{attempt:06}'
        try:
            run_path.mkdir()
            outcomes = run_scenarios(run_path,config,call_limit,opener=opener)
        except Exception:
            # Keep any individual observation and the charged attempt visible.
            with ledger:
                ledger.execute("UPDATE attempts SET status='INCOMPLETE' WHERE id=?",(attempt,))
            raise
        summary = dict(status='PASSED' if all(item['passed'] for item in outcomes.values()) else 'FAILED',
                       attempt=attempt, started_at=now.isoformat(), outcomes=outcomes,
                       next_due=(now+timedelta(days=interval_days)).isoformat(),reserved_calls=call_limit*len(SCENARIOS),
                       model_identity_changed=False,behavior_changed=False)
        if previous:
            earlier = json.loads(previous[0])['outcomes']
            summary['model_identity_changed'] = any(item['model_identities'] and earlier[name]['model_identities'] and
                [list(identity) for identity in item['model_identities']] != earlier[name]['model_identities']
                for name,item in outcomes.items())
            summary['behavior_changed'] = any(item[key] != earlier[name][key] for name,item in outcomes.items()
                for key in ('passed','status','stop_reason','tool_actions'))
        encoded = json.dumps(summary,indent=2)+'\n'
        (run_path/'regression.json').write_text(encoded,encoding='utf-8')
        with ledger:
            ledger.execute('UPDATE attempts SET status=?,summary=? WHERE id=?',(summary['status'],encoded,attempt))
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--calls-per-scenario',type=int,required=True)
    parser.add_argument('--scenario',choices=('both','feasible','no-worker'),default='both')
    parser.add_argument('--interval-days',type=int,help='check the last attempt and run both scenarios only when due')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2] / 'audit'
    directory = args.directory.resolve()
    periodic = args.interval_days is not None
    if (directory==root.resolve() or not directory.is_relative_to(root.resolve()) or (directory.exists() and not periodic)
            or not 2<=args.calls_per_scenario<=18):
        parser.error('choose a new directory under audit and a call limit between 2 and 18 per scenario')
    config = ChatModel.from_config()
    if periodic:
        if args.scenario!='both' or not 1<=args.interval_days<=365:
            parser.error('periodic checks require both scenarios and an interval of 1 to 365 days')
        summary = run_periodic(directory,config,args.calls_per_scenario,args.interval_days)
        print(json.dumps(summary),flush=True)
        return int(summary['status'] not in ('PASSED','NOT_DUE') or summary.get('model_identity_changed',False)
                   or summary.get('behavior_changed',False))
    directory.mkdir(parents=True)
    scenarios = SCENARIOS if args.scenario=='both' else (args.scenario,)
    outcomes = run_scenarios(directory,config,args.calls_per_scenario,scenarios)
    for name, item in outcomes.items():
        print(json.dumps(dict(scenario=name,**item)),flush=True)
    return int(not all(item['passed'] for item in outcomes.values()))


if __name__=='__main__':
    raise SystemExit(main())
