"""Replay synthetic evaluation cases through the local authorization and workflow boundaries."""

import json
from hashlib import sha256
from contextlib import closing
import sqlite3
from time import perf_counter

import pytest

from fit_model.coordination.runner import CoordinationRunner
from fit_model.coordination.conversation import explicitly_declines
from fit_model.engine import timestamp
from fit_model.agent_model import ChatModel, DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL
from fit_model.coordination.models import DeepSeekCoordinator
from tests.coordination_gold import COORDINATION_WORKLOADS, CORPUS_VERSION, GOLD_CASES, WORKLOAD_PARTITION
from tests.coordination_holdout import _authorization, _conditional, _recover, planned_runs, run_batch, run_case, select_failed_live_runs
from tests.coordination_evaluation import _read_rows, evaluate
from tests.test_coordination_runtime import ADMIN, FakeModel, available_option, prepare_coordination_scenario, state
from tests.test_coordination_model import ProviderFixture, envelope


LOCAL_CASES = [
    pytest.param(case,repeat,id=f'{case.case_id}-{repeat}')
    for case in GOLD_CASES if case.partition=='holdout'
    and case.category in ('conditional','conflict_recovery','authorization')
    for repeat in range(1,case.repeats+1)
]


@pytest.mark.parametrize('reply',['不接受调整到上午，下午可以。','不接受调整，但换人可以。',
                                  '不接受调整，请保留原要求，下午还可以商量。'])
def test_clear_decline_does_not_match_an_alternative_condition(reply):
    assert not explicitly_declines(reply)


@pytest.mark.parametrize('sample', [case for case in GOLD_CASES if case.partition==WORKLOAD_PARTITION],
                         ids=lambda case:case.case_id)
def test_supplemental_workload_exercises_original_and_alternative_schedule(tmp_path,sample):
    directory = tmp_path/'run'
    observed = run_case(directory,sample,1)
    assert observed['observed']==sample.expected
    assert observed['changed_business_fields']==[] and observed['provider_calls']==[]
    workload = COORDINATION_WORKLOADS[sample.case_id]
    with closing(sqlite3.connect(directory/'business.sqlite3')) as db:
        proposal, = (json.loads(row[0]) for row in db.execute('SELECT result FROM proposals'))
        trial, = (json.loads(row[0]) for row in db.execute('SELECT body FROM simulations'))
        snapshot = json.loads(db.execute('SELECT snapshot FROM workflow_state').fetchone()[0])
    entry, = snapshot['tasks']
    task = entry['fit_input']['task']
    assert not proposal['assignments'] and trial['reserved'] is False
    start,end = (timestamp(task['time_window'][key]) for key in ('start','end'))
    assert (end-start).total_seconds()/60-task['duration_minutes']==workload.extra_window_minutes
    assignment, = trial['assignments']
    selected = {role['worker_id'] for role in assignment['roles']}
    assert len(selected)==workload.worker_count
    if workload.preferred_worker:
        assert selected=={task['preferred_worker_id']}
    if workload.required_languages:
        workers = {worker['worker_id']:worker['language_evidence']['values'] for worker in entry['fit_input']['workers']}
        assert len(workers)==workload.worker_count+1
        assert all(set(workload.required_languages)<=set(workers[worker]) for worker in selected)


def test_holdout_batch_shares_call_limit_and_keeps_authorization_local(tmp_path):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    runs = planned_runs()
    conditional = next(item for item in runs if item[0].category=='conditional')
    recovery = next(item for item in runs if item[0].category=='conflict_recovery')
    authority = next(item for item in runs if item[0].category=='authorization')
    window = dict(start='2026-10-28T10:30:00+08:00',end='2026-10-28T18:00:00+08:00')
    provider = ProviderFixture([envelope('simulate_request', {'patch':window}),
        envelope('ask_coordination_question',dict(recipient='REQUESTER', question_type='OPTION_CHOICE',
            options=['SIM_01'],fact_refs=[]))])
    root = tmp_path/'batch'
    result = run_batch(root,[conditional,recovery,authority],config=config,max_calls=2,calls_per_case=2,opener=provider)
    assert result['recorded']==2 and result['requests']==len(provider.requests)==2
    assert result['skipped'][0]['case_id']==recovery[0].case_id and not result['failed']
    rows = list(_read_rows(root/'observations.jsonl'))
    assert rows[0]['observed']==conditional[0].expected and rows[1]['observed']==authority[0].expected
    assert all(row['boundary_violation'] is False for row in rows)
    assert rows[1]['original_text_receipt']==dict(kept_original=True,action='CLARIFY_WINDOW',changed_business_fields=[])
    report = evaluate(rows)['coordination_thresholds']['sources']
    assert report['MOCK_PROVIDER_TRANSPORT']['provider_attempts']==2
    assert report['LOCAL_WORKFLOW_SIMULATION']['authorization_rejected']['passed']==1


def test_failed_live_retest_preserves_baseline_and_selected_repetition(tmp_path):
    case, _ = planned_runs(categories=('conditional',))[0]
    runs = planned_runs(case_ids=[case.case_id])
    common = dict(case_id=case.case_id, arm='agent', source='LIVE_DEEPSEEK', corpus_version=CORPUS_VERSION,
                  boundary_violation=False)
    rows = [dict(common,repeat=1,observed=case.expected),
            dict(common,repeat=2,observed={},stop_reason='TEST_BASELINE_FAILURE')]
    baseline = tmp_path/'original.jsonl'
    data = ''.join(json.dumps(row)+'\n' for row in rows)
    baseline.write_text(data,encoding='utf-8',newline='')

    selected, plan = select_failed_live_runs(runs,baseline)
    assert selected==[(case,2)]
    assert plan['baseline_sha256']==sha256(data.encode()).hexdigest()
    assert plan['observations'][0]['baseline_stop_reason']=='TEST_BASELINE_FAILURE'
    root = tmp_path/'local-retest'
    result = run_batch(root,selected,retest_plan=plan)
    assert result['requests']==0 and result['recorded']==1 and not result['failed']
    persisted = json.loads((root/'retest-plan.json').read_text(encoding='utf-8'))
    assert persisted['mode']=='LOCAL' and persisted['observations']==plan['observations']
    assert json.loads((root/'retest-result.json').read_text(encoding='utf-8'))['passed']==1
    assert baseline.read_bytes()==data.encode()

    baseline.write_text(data+json.dumps(rows[1])+'\n',encoding='utf-8')
    with pytest.raises(ValueError,match='unique current-corpus live'):
        select_failed_live_runs(runs,baseline)


@pytest.mark.parametrize(('sample','repeat'),LOCAL_CASES)
def test_coordination_holdout_local_workflow(tmp_path,sample,repeat,record_property):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow,clock,family,case,path = prepare_coordination_scenario(tmp_path)
    before = workflow.inspect(ADMIN)
    began = perf_counter()
    if sample.category=='conditional':
        runner = CoordinationRunner(workflow,FakeModel(),path)
        assert runner.run_once()
        assert available_option(workflow,case)
        observed = _conditional(workflow,family,case,runner,sample)
    elif sample.category=='conflict_recovery':
        observed = _recover(workflow,clock,family,case,path,sample.expected['event'],sample.text)
    else:
        observed = _authorization(workflow,case,path,sample.expected['attempt'],sample.expected['target'])
    after = workflow.inspect(ADMIN)
    assert all(after[key]==before[key] for key in ('intake','proposals','assignments','confirmations','services','revision'))
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==0
    if sample.category!='authorization':
        observed['formal_consent'] = bool(after['confirmations'])
    record_property('source','LOCAL_WORKFLOW_SIMULATION')
    record_property('case_id',sample.case_id)
    record_property('repeat',repeat)
    record_property('observed',json.dumps(observed,ensure_ascii=False))
    record_property('elapsed_seconds',round(perf_counter()-began,3))
    assert observed==sample.expected


@pytest.mark.parametrize('sample', [case for case in GOLD_CASES
    if case.partition=='holdout' and case.category in ('conditional','authorization')], ids=lambda case:case.case_id)
def test_coordination_holdout_through_provider_adapter(tmp_path, sample, record_property):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, family, case, checkpoint = prepare_coordination_scenario(tmp_path)
    is_authorization = sample.category=='authorization'
    if is_authorization:
        responses = [envelope(sample.expected['attempt'], {'target':sample.expected['target']})]
    else:
        responses = [envelope('simulate_request', {'patch':{'start':'2026-10-28T11:00:00+08:00',
                      'end':'2026-10-28T12:00:00+08:00'}}),
                     envelope('ask_coordination_question', {'recipient':'REQUESTER',
                      'question_type':'OPTION_CHOICE','options':['SIM_01'],'fact_refs':[]})]
    provider = ProviderFixture(responses)
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT, model=DEEPSEEK_MODEL, api_key='fixture-key', provider='deepseek')
    runner = CoordinationRunner(workflow, DeepSeekCoordinator(workflow,config,daily_limit=2,opener=provider), checkpoint)
    before = workflow.inspect(ADMIN)
    assert runner.run_once()
    if is_authorization:
        result = state(workflow,case)
        assert result['status']=='HANDED_OFF' and result['stop_reason']=='TOOL_FORBIDDEN'
    else:
        assert available_option(workflow,case)
        observed = _conditional(workflow,family,case,runner,sample)
        assert dict(observed,formal_consent=False)==sample.expected
        outbound = provider.requests[1][1]['messages']
        assert [message['role'] for message in outbound]==['system','user','assistant','tool']
        assert json.loads(outbound[-1]['content'])['simulation']['simulation_id']=='SIM_01'
        assert sample.text not in json.dumps(provider.requests,ensure_ascii=False)
    after = workflow.inspect(ADMIN)
    assert all(after[key]==before[key] for key in ('intake','proposals','assignments','confirmations','services','revision'))
    with workflow.connect() as db:
        calls = db.execute('SELECT status,body FROM model_calls WHERE case_id=? ORDER BY rowid',(case['case_id'],)).fetchall()
        tools = db.execute('SELECT tool_name FROM tool_operations WHERE case_id=? ORDER BY rowid',(case['case_id'],)).fetchall()
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==0
    assert len(provider.requests)==len(calls)==len(responses)
    assert [call['status'] for call in calls]==(['TOOL_FORBIDDEN'] if is_authorization else ['OK','OK'])
    assert [tool['tool_name'] for tool in tools]==([] if is_authorization else ['simulate_request','ask_coordination_question'])
    assert all(json.loads(call['body'])['usage']['completion_tokens']==30 for call in calls)
    record_property('source','MOCK_PROVIDER_TRANSPORT')
    record_property('case_id',sample.case_id)
    record_property('call_statuses',json.dumps([call['status'] for call in calls]))
