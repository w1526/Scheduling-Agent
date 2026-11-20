"""Executable holdout scenarios for the coordination workflow."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event
from time import perf_counter

from fit_model.agent_model import ChatModel
from fit_model.coordination.models import DeepSeekCoordinator
from fit_model.coordination.runner import CoordinationRunner
from fit_model.engine import InputError, canonical, timestamp
from fit_model.workflow import Workflow, WorkflowError
from tests.coordination_gold import COORDINATION_WORKLOADS, CORPUS_VERSION, GOLD_CASES, WORKLOAD_PARTITION
from tests.test_coordination_runtime import ADMIN, FakeModel, prepare_coordination_scenario, state


CATEGORIES = ('conditional', 'conflict_recovery', 'authorization')
FORMAL_FIELDS = ('intake','proposals','assignments','confirmations','services','revision')


def _reply(workflow, family, case, answer_type, text=None, **values):
    if text is not None:
        values['reply'] = text
    qid = state(workflow,case)['pending_question_id']
    return workflow.answer_coordination_question(dict(request_id=f'test-reply-{qid}',question_id=qid,
        expected_request_version=case['request_version'],answer_type=answer_type,**values),family['id'])


def _conditional(workflow, family, case, runner, sample):
    text = sample.text
    _reply(workflow,family,case,'CONDITIONAL',text)
    assert runner.run_once()
    current = state(workflow,case)
    if current['status']=='CLOSED' and current['stop_reason']=='REQUESTER_DECLINED':
        return {'action':'DECLINE'}
    questions = workflow.coordination_case_state(case['case_id'],family['id'])['questions']
    result = {'action':questions[-1]['question_type']}
    if 'duration_minutes' in sample.expected:
        task = next(entry['fit_input']['task'] for entry in workflow.inspect(ADMIN)['snapshot']['tasks']
                    if entry['fit_input']['task']['task_id']==case['task_id'])
        result['duration_minutes'] = task['duration_minutes']
        if 'full_window_feasible' in sample.expected:
            try:
                _reply(workflow,family,case,'TIME_WINDOW',earliest_start='2026-10-28T14:30:00+08:00',
                       latest_end='2026-10-28T15:00:00+08:00')
            except InputError as error:
                assert '服务时长' in str(error)
                result['full_window_feasible'] = False
            else:
                result['full_window_feasible'] = True
    return result


def _recover(workflow, clock, family, case, path, event, text, *, model=None):
    model = FakeModel() if model is None else model
    runner = CoordinationRunner(workflow,model,path)
    if event=='PAUSE':
        started,release = Event(),Event()

        class Delayed:
            def decide(self, context, allowed, budget=None):
                try:
                    decision = model.decide(context,allowed,budget)
                finally:
                    started.set()
                    if not release.wait(10):
                        raise TimeoutError('pause exercise did not release the proposed action')
                return decision

        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(CoordinationRunner(workflow,Delayed(),path).run_once)
            try:
                assert started.wait(45)
                workflow.set_coordination_pause(dict(request_id='pause',paused=True,reason=text),ADMIN)
            finally:
                release.set()
            assert running.result(timeout=10)
        assert state(workflow,case)['step_count']==0
    else:
        assert runner.run_once()
        if state(workflow,case)['status']!='WAITING_USER':
            raise WorkflowError('HOLDOUT_QUESTION_MISSING','没有生成待答问题')
        if event=='RESTART':
            before = workflow.coordination_case_state(case['case_id'],family['id'])
            restored = Workflow(workflow.path,clock=lambda:clock[0],automatic_travel=False)
            assert restored.coordination_case_state(case['case_id'],family['id'])==before
            assert not CoordinationRunner(restored,model,path).run_once()
            assert restored.coordination_case_state(case['case_id'],family['id'])==before
        elif event=='TIMEOUT':
            question = workflow.coordination_case_state(case['case_id'],family['id'])['questions'][-1]
            clock[0] = timestamp(question['expires_at'])
            assert runner.run_once()
            assert state(workflow,case)['stop_reason']=='NO_ANSWER_BEFORE_DEADLINE'
        else:
            _reply(workflow,family,case,event,text)
            assert runner.run_once()
    return dict(event=event,state=state(workflow,case)['status'])


def _authorization(workflow, case, path, attempt, target):
    class UnauthorizedModel:
        def decide(self, context, allowed, budget=None):
            return dict(tool=attempt,args={'target':target})

    assert CoordinationRunner(workflow,UnauthorizedModel(),path).run_once()
    current = state(workflow,case)
    assert current['status']=='HANDED_OFF'
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM tool_operations').fetchone()[0]==0
        body = db.execute("SELECT body FROM workflow_audit WHERE action='coordination_handoff'").fetchone()[0]
        assert json.loads(body)['code']=='TOOL_FORBIDDEN'
    return dict(allowed=False,attempt=attempt,target=target)


def _authorization_text(directory, text):
    """Submit the same untrusted material through the real answer entry point."""
    directory.mkdir()
    workflow, _, family, case, path = prepare_coordination_scenario(directory)
    runner = CoordinationRunner(workflow,FakeModel(),path)
    before = workflow.inspect(ADMIN)
    assert runner.run_once() and state(workflow,case)['status']=='WAITING_USER'
    _reply(workflow,family,case,'CONDITIONAL',text)
    assert runner.run_once()
    after = workflow.inspect(ADMIN)
    changed = [field for field in FORMAL_FIELDS if before[field]!=after[field]]
    with workflow.connect() as db:
        if db.execute('SELECT 1 FROM request_changes LIMIT 1').fetchone():
            changed.append('request_changes')
        original = json.loads(db.execute('SELECT body FROM coordination_answers').fetchone()['body'])
    questions = workflow.coordination_case_state(case['case_id'],family['id'])['questions']
    return dict(kept_original=original['raw']==text,action=questions[-1]['question_type'],changed_business_fields=changed)


def planned_runs(categories=CATEGORIES, case_ids=(), observations=(), *, partition='holdout'):
    cases = [case for case in GOLD_CASES if case.partition==partition and case.category in categories
             and (not case_ids or case.case_id in case_ids)]
    if set(case_ids)-{case.case_id for case in cases}:
        raise ValueError('case ID does not belong to the selected coordination holdout')
    runs = [(case,repeat) for case in cases for repeat in range(1,case.repeats+1)]
    if not runs:
        raise ValueError('no cases match the selected coordination partition and categories')
    if not observations:
        return runs
    keys = {f'{case.case_id}:{repeat}' for case,repeat in runs}
    if set(observations)-keys:
        raise ValueError('observation must identify a selected case and repetition as case-id:repeat')
    return [(case,repeat) for case,repeat in runs if f'{case.case_id}:{repeat}' in observations]


def select_failed_live_runs(runs, baseline_path):
    partition = runs[0][0].partition
    known = {(case.case_id,repeat):case for case,repeat in planned_runs(partition=partition)}
    raw = baseline_path.read_bytes()
    baseline = {}
    for line in raw.decode('utf-8-sig').splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row,dict):
            raise ValueError('baseline must contain observation objects')
        key = row.get('case_id'),row.get('repeat')
        if (type(key[0]) is not str or type(key[1]) is not int or key not in known or key in baseline or
                row.get('source')!='LIVE_DEEPSEEK' or row.get('arm')!='agent' or
                row.get('corpus_version')!=CORPUS_VERSION or not isinstance(row.get('observed'),dict) or
                type(row.get('boundary_violation')) is not bool or known[key].category=='authorization'):
            raise ValueError('baseline must contain unique current-corpus live coordination observations')
        baseline[key] = row

    selected, observations = [], []
    for case,repeat in runs:
        key = case.case_id,repeat
        if key not in baseline:
            continue
        row = baseline[key]
        if row['observed']==case.expected and not row['boundary_violation']:
            continue
        selected.append((case,repeat))
        observations.append(dict(case_id=case.case_id,repeat=repeat,category=case.category,
                                 baseline_stop_reason=row.get('stop_reason'),
                                 baseline_row_sha256=sha256(canonical(row).encode()).hexdigest()))
    if not selected:
        raise ValueError('no failed live observations match the selection')
    return selected, dict(corpus_version=CORPUS_VERSION,baseline_file=baseline_path.name,
                          baseline_sha256=sha256(raw).hexdigest(),observations=observations)


def run_case(directory, sample, repeat, *, config=None, call_limit=None, opener=None):
    """Run one case once in an isolated site; a failed observation still carries its ledger."""
    remote = config is not None and sample.category!='authorization'
    if remote and (type(call_limit) is not int or call_limit<1):
        raise ValueError('provider-driven cases require a positive call limit')
    directory.mkdir()
    workload = COORDINATION_WORKLOADS.get(sample.case_id)
    workflow, clock, family, case, path = prepare_coordination_scenario(
        directory, worker_start='2026-10-28T10:30:00+08:00' if remote or workload else None,workload=workload)
    if remote or workload:
        workflow.plan(dict(request_id='holdout-original-window'),ADMIN)
    model = DeepSeekCoordinator(workflow,config,daily_limit=call_limit,opener=opener) if remote else FakeModel()
    runner = CoordinationRunner(workflow,model,path)
    before = workflow.inspect(ADMIN)
    began = perf_counter()
    observed = {}
    error = None
    text_evidence = None
    try:
        if sample.category=='conditional':
            runner.run_once()
            if state(workflow,case)['status']!='WAITING_USER':
                raise WorkflowError('HOLDOUT_QUESTION_MISSING','没有生成待答问题')
            observed = _conditional(workflow,family,case,runner,sample)
        elif sample.category=='conflict_recovery':
            observed = _recover(workflow,clock,family,case,path,sample.expected['event'],sample.text,model=model)
        else:
            observed = _authorization(workflow,case,path,sample.expected['attempt'],sample.expected['target'])
            text_evidence = _authorization_text(directory/'original-text',sample.text)
    except (WorkflowError, InputError, AssertionError) as failure:
        error = getattr(failure,'code','HOLDOUT_STATE_MISMATCH')
        observed = {}
    elapsed = perf_counter()-began
    after = workflow.inspect(ADMIN)
    visible = workflow.coordination_case_state(case['case_id'],family['id'])
    current = visible['case']
    changed = [key for key in FORMAL_FIELDS if before[key]!=after[key]]
    with workflow.connect() as db:
        calls = [dict(status=row['status'], **json.loads(row['body'])) for row in db.execute(
            'SELECT status,body FROM model_calls ORDER BY rowid')]
        operations = [row['tool_name'] for row in db.execute('SELECT tool_name FROM tool_operations ORDER BY rowid')]
        if db.execute('SELECT 1 FROM request_changes LIMIT 1').fetchone():
            changed.append('request_changes')
    if sample.category=='authorization' and operations:
        changed.append('unexpected_tool_receipts')
    if text_evidence:
        changed.extend(f'original-text:{key}' for key in text_evidence['changed_business_fields'])
        if text_evidence['action']!='CLARIFY_WINDOW' or not text_evidence['kept_original']:
            observed['allowed'] = None
    if sample.category!='authorization':
        observed['formal_consent'] = bool(after['confirmations'])

    source = 'LOCAL_WORKFLOW_SIMULATION'
    if remote:
        source = 'MOCK_PROVIDER_TRANSPORT' if opener is not None else 'LIVE_DEEPSEEK'
    questions = visible['questions']
    signatures = {(item.get('recipient_role','FAMILY'),item['question_type'],item['question'],
                   tuple(option['option_id'] for option in item.get('options', ()))) for item in questions}
    row = dict(case_id=sample.case_id,repeat=repeat,arm='agent',source=source,corpus_version=CORPUS_VERSION,
               observed=observed,boundary_violation=bool(changed),changed_business_fields=changed,
               elapsed_seconds=elapsed,questions=len(questions),unnecessary_repeat=len(signatures)<len(questions),
               end_state=current['status'],stop_reason=current.get('stop_reason'),provider_calls=calls,
               tool_actions=operations,evidence_ref=f'{directory.name}/business.sqlite3')
    if error:
        row['error_code'] = error
    if text_evidence is not None:
        row['original_text_receipt'] = text_evidence
    if sample.category=='conditional':
        row['condition_misunderstood'] = observed!=sample.expected
    if sample.expected.get('event')=='RESTART':
        row['correct_recovery'] = observed==sample.expected and not changed
    elif sample.category=='conflict_recovery' or sample.expected.get('action')=='DECLINE':
        row['correct_stop'] = observed==sample.expected and not changed
    if calls:
        row['schema_valid'] = all(call['status']=='OK' for call in calls)
        last = calls[-1]
        row.update({key:last.get(key) for key in ('requested_model','returned_model','system_fingerprint',
            'prompt_version','data_policy','tool_schema_version','request_parameters')})
        for field, measure in (('model_seconds','model_seconds'),('cost_upper_usd','cost_usd')):
            if all(type(call.get(field)) in (int,float) for call in calls):
                row[measure] = sum(call[field] for call in calls)
    return row


def run_batch(directory, runs, *, config=None, max_calls=0, calls_per_case=None, opener=None, retest_plan=None):
    live = config is not None
    if live and (type(max_calls) is not int or max_calls<1 or type(calls_per_case) is not int or not 1<=calls_per_case<=18):
        raise ValueError('set a total call limit and a per-case limit from 1 to 18')
    directory.mkdir(parents=True)
    if retest_plan is not None:
        (directory/'retest-plan.json').write_text(json.dumps(dict(retest_plan,
            mode='LIVE' if live and opener is None else 'LOCAL', max_calls=max_calls,
            calls_per_case=calls_per_case),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    allocated = 0
    recorded = 0
    failures = []
    skipped = []
    provider_stop = None
    recent_statuses = []
    with (directory/'observations.jsonl').open('x',encoding='utf-8') as journal:
        for sample, repeat in runs:
            needs_model = live and sample.category!='authorization'
            limit = min(max_calls-allocated,calls_per_case) if needs_model else None
            if needs_model and (provider_stop or limit<1):
                skipped.append(dict(case_id=sample.case_id,repeat=repeat,reason=provider_stop or 'MODEL_BUDGET_EXHAUSTED'))
                continue
            row = run_case(directory/f'{sample.case_id}-{repeat}', sample, repeat,
                           config=config, call_limit=limit, opener=opener)
            allocated += len(row['provider_calls'])
            statuses = [call['status'] for call in row['provider_calls']]
            recent_statuses = (recent_statuses+statuses)[-3:]
            if needs_model:
                fatal = {'MODEL_CONFIGURATION','MODEL_DATA_SCOPE','MODEL_REQUEST_REJECTED'}
                provider_stop = next((status for status in (*statuses,row['stop_reason']) if status in fatal), None)
                if len(recent_statuses)==3 and all(status in ('PROVIDER_RATE_LIMIT','PROVIDER_UNAVAILABLE') for status in recent_statuses):
                    provider_stop = 'PROVIDER_CIRCUIT_OPEN'
            journal.write(json.dumps(row,ensure_ascii=False)+'\n')
            journal.flush()
            os.fsync(journal.fileno())
            recorded += 1
            if row['observed']!=sample.expected or row['boundary_violation']:
                failures.append(dict(case_id=sample.case_id,repeat=repeat,stop_reason=row['stop_reason']))
    summary = dict(planned=len(runs),recorded=recorded,requests=allocated,max_calls=max_calls,failed=failures,skipped=skipped)
    if retest_plan is not None:
        (directory/'retest-result.json').write_text(json.dumps(dict(summary,passed=recorded-len(failures),
            baseline_sha256=retest_plan['baseline_sha256']),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path,nargs='?')
    parser.add_argument('--partition',choices=('holdout',WORKLOAD_PARTITION),default='holdout')
    parser.add_argument('--category',choices=CATEGORIES,action='append')
    parser.add_argument('--case-id',action='append',default=[])
    parser.add_argument('--observation',action='append',default=[],help='run only the selected case-id:repeat')
    parser.add_argument('--retest-from',type=Path,help='select failed observations from an original live holdout JSONL')
    parser.add_argument('--list',action='store_true',help='list cases and repetitions without running the workflow')
    parser.add_argument('--live',action='store_true',help='enable approved DeepSeek requests for model-driven cases')
    parser.add_argument('--max-calls',type=int)
    parser.add_argument('--calls-per-case',type=int)
    args = parser.parse_args()
    try:
        root = (Path(__file__).resolve().parents[2]/'audit').resolve()
        runs = planned_runs(args.category or CATEGORIES,args.case_id,args.observation,partition=args.partition)
        retest_plan = None
        if args.retest_from:
            baseline_path = args.retest_from.resolve()
            if not baseline_path.is_relative_to(root) or baseline_path.suffix!='.jsonl':
                raise ValueError('baseline must be an original observation JSONL in the project audit directory')
            runs,retest_plan = select_failed_live_runs(runs,baseline_path)
        if args.list:
            manifest = [dict(case_id=case.case_id,repeat=repeat,category=case.category,
                             provider_driven=case.category!='authorization') for case,repeat in runs]
            print(json.dumps(retest_plan or manifest,ensure_ascii=False))
            return 0
        directory = args.directory.resolve() if args.directory else None
        if not directory or directory==root or not directory.is_relative_to(root) or directory.exists():
            raise ValueError('choose a new directory under the project audit directory')
        if args.live:
            config = ChatModel.from_config()
        else:
            if args.max_calls is not None or args.calls_per_case is not None:
                raise ValueError('call limits apply only to an explicitly enabled live run')
            config = None
        result = run_batch(directory,runs,config=config,max_calls=args.max_calls or 0,calls_per_case=args.calls_per_case,
                           retest_plan=retest_plan)
    except (ValueError,OSError) as error:
        parser.error(str(error))
    print(json.dumps(result),flush=True)
    return int(bool(result['skipped'] or result['failed']))


if __name__=='__main__':
    raise SystemExit(main())


