"""Protocol, scope, and budget checks with no provider network calls."""

from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest

from fit_model.agent_model import ChatModel, DEEPSEEK_ENDPOINT, DEEPSEEK_MODEL, SYSTEM_PROMPT
from fit_model.coordination.models import DeepSeekCoordinator
from fit_model.coordination.policy import CANDIDATE
from fit_model.coordination.runner import CoordinationRunner
from fit_model.engine import timestamp
from fit_model.workflow_contracts import WorkflowError
from tests.test_intake import ADMIN, w
from tests.coordination_eval_intake import (PROMPTS, _lock_journal, evaluate_intake, intake_context, intake_runs,
                                            recover_unrecorded_call, run_batch)
from tests.coordination_evaluation import evaluate
from tests.coordination_gold import GOLD_CASES
from tests.coordination_provider_workflow import run_periodic, run_scenario
from tests.test_coordination_runtime import prepare_coordination_scenario


class ProviderFixture:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request.full_url,json.loads(request.data),timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        if isinstance(response,bytes):
            return BytesIO(response)
        return BytesIO(json.dumps(response).encode())


def envelope(name='save_change_draft', args=None):
    if args is None:
        args = {'simulation_id':'SIM_01','answer_id':'ANSWER_01'}
    return dict(model='fixture-flash',system_fingerprint='fixture-1',
                usage=dict(prompt_tokens=200,completion_tokens=30,prompt_cache_hit_tokens=100,
                           prompt_cache_miss_tokens=100),
                choices=[dict(finish_reason='tool_calls',message=dict(content=None,tool_calls=[
                    dict(id='provider-call-1',type='function',function=dict(
                        name=name,arguments=json.dumps(args)))
                ]))])


def context():
    start, end = '2026-10-28T09:00:00+08:00','2026-10-28T10:00:00+08:00'
    return dict(facts=dict(site_id='PRIVATE-SITE',as_of=start,task=dict(service_type='LIFE_CARE',
        elder_name='敏感姓名', location='敏感住址', time_window=dict(start=start,end=end),duration_minutes=60,
        required_worker_id='PRIVATE-WORKER'),adjustable=[{'field':'start'}],
        diagnosis=dict(code='DATA_REQUIRED',reasons=[],calculation_id='PRIVATE-PROPOSAL',fact_refs=[])),
        results=[dict(result=dict(simulation_id='PRIVATE-SIM',code='FEASIBLE_IN_SCOPE',
                                  options=[dict(start=start,end=end,phone='13900138000')]))],
        answer=dict(answer_id='PRIVATE-ANSWER',answer_type='ACCEPT_OPTION',option_id='PRIVATE-SIM',raw='敏感原话'))


def model(w, fixture, *, daily=1, synthetic=True, evaluation_limit=None):
    w.setup_intake(dict(request_id='setup',site_id='MODEL_FIXTURE',rules_version='test',grid_minutes=15,
        buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,
        evidence_ref='FIXTURE',verified=True,synthetic_demo=synthetic),ADMIN)
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    return DeepSeekCoordinator(w,config,daily_limit=daily,evaluation_limit=evaluation_limit,
                               opener=fixture,sleeper=lambda seconds:None)


BUDGET = dict(case_id='case-fixture',operation_id='decision-fixture')


def test_ordered_tool_batch_resumes_midway_and_returns_all_provider_receipts(tmp_path):
    workflow, clock, family, case, checkpoint = prepare_coordination_scenario(tmp_path)
    start = '2026-10-28T11:00:00+08:00'
    end = '2026-10-28T12:00:00+08:00'
    first = envelope('simulate_request', {'patch':{'start':start,'end':end}})
    calls = first['choices'][0]['message']['tool_calls']
    alternative = envelope('simulate_request', {'patch':{'start':start,'end':end,'duration_minutes':45}})
    calls.append(dict(alternative['choices'][0]['message']['tool_calls'][0], id='provider-call-2'))
    second = envelope('ask_coordination_question', dict(recipient='REQUESTER', question_type='OPTION_CHOICE',
        options=['SIM_01','SIM_02'], fact_refs=[]))
    provider = ProviderFixture([first,second])
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    coordinator = DeepSeekCoordinator(workflow,config,daily_limit=2,opener=provider)

    class Interrupted(BaseException):
        pass

    class CrashAfterFirstTool(CoordinationRunner):
        def _execute_step(self, job, key, part, step, *, final):
            super()._execute_step(job,key,part,step,final=final)
            raise Interrupted()

    with pytest.raises(Interrupted):
        CrashAfterFirstTool(workflow,coordinator,checkpoint).run_once()
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM simulations').fetchone()[0]==1
    clock[0] += timedelta(seconds=91)
    assert CoordinationRunner(workflow,coordinator,checkpoint).run_once()
    assert len(provider.requests)==2
    messages = provider.requests[-1][1]['messages']
    assert [item['id'] for item in messages[-3]['tool_calls']]==['provider-call-1','provider-call-2']
    assert [item['tool_call_id'] for item in messages[-2:]]==['provider-call-1','provider-call-2']
    visible = workflow.coordination_case_state(case['case_id'],family['id'])
    assert visible['case']['tool_call_count']==3 and visible['case']['step_count']==2
    assert len(visible['questions'][0]['options'])==2
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM simulations').fetchone()[0]==2


def test_narrow_travel_failure_retries_full_known_window_before_handoff(tmp_path):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    narrow = dict(start='2026-10-28T10:30:00+08:00',end='2026-10-28T11:30:00+08:00',duration_minutes=60)
    provider = ProviderFixture([envelope('simulate_request', {'patch':narrow}),
        envelope('ask_coordination_question',dict(recipient='REQUESTER', question_type='OPTION_CHOICE',
            options=['SIM_02'],fact_refs=[]))])
    outcome = run_scenario(tmp_path/'travel-retry',config,2,include_worker=True,opener=provider)
    assert outcome['passed'] and outcome['tool_actions']==['simulate_request','simulate_request','ask_coordination_question']
    assert len(provider.requests)==2
    delivered = json.loads(provider.requests[-1][1]['messages'][-1]['content'])
    usable = [trial for trial in delivered['simulations'] if trial['options']]
    assert len(usable)==1 and usable[0]['simulation_id']=='SIM_02'
    assert timestamp(usable[0]['options'][0]['start'])>timestamp(narrow['start'])


def test_batch_with_unauthorized_later_tool_never_executes_first_tool(tmp_path):
    workflow, _, family, case, checkpoint = prepare_coordination_scenario(tmp_path)
    response = envelope('simulate_request', {'patch':{'start':'2026-10-28T11:00:00+08:00'}})
    offered = response['choices'][0]['message']['tool_calls']
    forbidden = envelope('commit', {'actor':'local-admin'})['choices'][0]['message']['tool_calls'][0]
    offered.append(dict(forbidden,id='forbidden-after-preview'))
    provider = ProviderFixture([response])
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    model = DeepSeekCoordinator(workflow,config,daily_limit=1,opener=provider)
    assert CoordinationRunner(workflow,model,checkpoint).run_once()
    visible = workflow.coordination_case_state(case['case_id'],family['id'])
    assert visible['case']['stop_reason']=='TOOL_FORBIDDEN' and visible['case']['tool_call_count']==0
    with workflow.connect() as db:
        assert db.execute('SELECT COUNT(*) FROM simulations').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM tool_operations').fetchone()[0]==0


def test_periodic_regression_skips_until_due_and_detects_identity_change(tmp_path):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    window = dict(start='2026-10-28T10:30:00+08:00',end='2026-10-28T18:00:00+08:00')
    trial = envelope('simulate_request', {'patch':window})
    ask = envelope('ask_coordination_question', dict(recipient='REQUESTER', question_type='OPTION_CHOICE',
        options=['SIM_01'], fact_refs=[]))
    handoff = envelope('handoff_to_staff', {'reason_code':'NO_FEASIBLE_OPTION'})
    initial = [trial, ask, trial, handoff]
    provider = ProviderFixture([*initial, *(dict(item,system_fingerprint='fixture-2') for item in initial)])
    today = timestamp('2026-11-15T09:00:00+08:00')
    root = tmp_path/'periodic'
    first = run_periodic(root,config,2,7,now=today,opener=provider)
    assert first['status']=='PASSED' and first['reserved_calls']==4
    skipped = run_periodic(root,config,2,7,now=today+timedelta(days=6),opener=provider)
    assert skipped['status']=='NOT_DUE' and skipped['reserved_calls']==0 and len(provider.requests)==4
    later = run_periodic(root,config,2,7,now=today+timedelta(days=7),opener=provider)
    assert later['status']=='PASSED' and later['model_identity_changed'] and not later['behavior_changed']
    assert len(provider.requests)==8
    assert (root/'run-000002'/'regression.json').is_file()


def test_workbench_reports_provider_alias_revisions_and_usage(w):
    response = envelope()
    provider = ProviderFixture([response, dict(response, system_fingerprint='fixture-2')])
    coordinator = model(w, provider, daily=2)
    for index in range(2):
        coordinator.decide(context(), ['save_change_draft'], dict(BUDGET, operation_id=f'identity-{index}'))
    report = coordinator.budget_status()
    assert len(report['recent_calls']) == 2
    assert report['recent_calls'][0]['usage']['completion_tokens'] == 30
    assert report['alias_change']['changes'] == {'system_fingerprint': {'before': 'fixture-1', 'after': 'fixture-2'}}
    with w.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM workflow_audit WHERE action='model_alias_changed'").fetchone()[0] == 1


def test_unregistered_person_can_be_a_source_backed_preference_in_evaluation(w):
    sample = next(case for case in GOLD_CASES if case.case_id=='separate-rules-for-replacement-worker-03')
    message_id = 'synthetic-user-turn'
    candidate = {'fields':[], 'clarifications':[], 'requirements':[
        dict(category='PREFERENCE',kind='SOFT',value='[PERSON_01]优先考虑',message_id=message_id,
             excerpt='[PERSON_01]优先考虑，排不到可以另找'),
        dict(category='PREFERENCE',kind='HARD',value='护理员不吸烟属于准入条件',message_id=message_id,
             excerpt='护理员不吸烟属于准入条件',dimension_id='SMOKING',target='NON_SMOKER'),
    ]}
    response = dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(candidate)))])
    row = evaluate_intake(model(w,ProviderFixture([response])),sample,1)
    assert row['schema_valid'] and row['observed']==sample.expected


@pytest.mark.parametrize('include_worker',[True,False])
def test_provider_workflow_measures_outcomes_and_bounds_calls(tmp_path,include_worker):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    window = dict(start='2026-10-28T10:30:00+08:00',end='2026-10-28T18:00:00+08:00')
    responses = [envelope('simulate_request',{'patch':window})]
    if include_worker:
        responses.append(envelope('ask_coordination_question',dict(recipient='REQUESTER',
            question_type='OPTION_CHOICE',options=['SIM_01'],fact_refs=[])))
    else:
        responses.append(envelope('handoff_to_staff',dict(reason_code='NO_FEASIBLE_OPTION')))
    provider = ProviderFixture(responses)
    result = run_scenario(tmp_path/'scenario',config,2,include_worker=include_worker,opener=provider)
    assert result['passed'] and result['questions']==int(include_worker)
    assert len(provider.requests)==result['budget']['calls_today']==len(result['calls'])==2
    assert all(call['status']=='OK' for call in result['calls'])
    assert not result['changed_business_fields'] and result['request_changes']==0
    first_tools = {tool['function']['name']:tool['function']['parameters']['properties']
                   for tool in provider.requests[0][1]['tools']}
    assert 'ask_coordination_question' not in first_tools and 'save_change_draft' not in first_tools
    assert {'get_request_context','diagnose_unassigned','list_adjustable_options'}.isdisjoint(first_tools)
    delivered = json.loads(provider.requests[0][1]['messages'][1]['content'])
    assert delivered['diagnosis']['calculation']=='CALC_01' and delivered['diagnosis']['reasons']
    assert 'start' in delivered['adjustable'] and delivered['window']['start']
    hints = delivered['unverified_trial_windows']
    assert hints==([window] if include_worker else [])
    assert 'worker_id' not in first_tools['simulate_request']['patch']['properties']
    second_tools = {tool['function']['name']:tool['function']['parameters']['properties']
                    for tool in provider.requests[1][1]['tools']}
    if include_worker:
        assert second_tools['ask_coordination_question']['options']['items']['enum']==['SIM_01']
        snapshot = json.loads(provider.requests[1][1]['messages'][1]['content'])
        option, = snapshot['simulations'][0]['options']
        assert timestamp(option['start'])>timestamp(window['start'])
    else:
        assert 'ask_coordination_question' not in second_tools


def test_provider_workflow_reports_budget_handoff_without_exceeding_limit(tmp_path):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    provider = ProviderFixture([envelope('simulate_request',{'patch':{'start':f'2026-10-28T{hour}:00:00+08:00',
        'end':f'2026-10-28T{hour+1}:00:00+08:00'}}) for hour in (11,12)])
    result = run_scenario(tmp_path/'scenario',config,2,include_worker=True,opener=provider)
    assert not result['passed'] and result['status']=='HANDED_OFF'
    assert result['stop_reason']=='MODEL_BUDGET_EXHAUSTED'
    assert len(provider.requests)==result['budget']['calls_today']==2
    assert not result['changed_business_fields'] and result['questions']==result['request_changes']==0


def test_provider_cannot_repeat_read_already_available_in_graph(tmp_path):
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,api_key='fixture-key',provider='deepseek')
    provider = ProviderFixture([envelope('get_request_context',{})])
    result = run_scenario(tmp_path/'scenario',config,2,include_worker=True,opener=provider)
    assert not result['passed'] and result['status']=='HANDED_OFF'
    assert result['stop_reason']=='TOOL_FORBIDDEN'
    assert not result['tool_actions'] and not result['changed_business_fields']
    assert len(result['calls'])==len(provider.requests)==1


def test_deepseek_tool_call_minimizes_data_and_enforces_budget(w):
    fixture = ProviderFixture([envelope()])
    coordinator = model(w,fixture)
    coordinator.config.model = 'existing-intake-model'
    decision = coordinator.decide(context(),['save_change_draft'],BUDGET)
    assert decision['args']=={'simulation_id':'PRIVATE-SIM','answer_id':'PRIVATE-ANSWER'}
    outbound = json.dumps(fixture.requests[0][1],ensure_ascii=False)
    for forbidden in ('PRIVATE-', '13900138000','敏感','fixture-key'):
        assert forbidden not in outbound
    assert fixture.requests[0][1]['thinking']=={'type':'disabled'}
    assert fixture.requests[0][1]['model']==DEEPSEEK_MODEL
    assert fixture.requests[0][0]==DEEPSEEK_ENDPOINT
    with pytest.raises(WorkflowError) as denied:
        coordinator.decide(context(),['save_change_draft'],BUDGET)
    assert denied.value.code=='MODEL_BUDGET_EXHAUSTED'
    assert len(fixture.requests)==1
    assert coordinator.budget_status()['warning_80_percent']
    with w.connect() as db:
        row = db.execute('SELECT status,body FROM model_calls').fetchone()
        ledger = json.loads(row['body'])
        assert row['status']=='OK' and ledger['tool_call_id']=='provider-call-1'
        assert ledger['cost_upper_usd']>0 and ledger['usage']['completion_tokens']==30
        assert 'PRIVATE-' not in row['body'] and 'fixture-key' not in row['body']


@pytest.mark.parametrize(('response','code'),[
    (envelope('commit',{'actor':'local-admin'}),'TOOL_FORBIDDEN'),
    (envelope(args={'simulation_id':'SIM_999','answer_id':'ANSWER_01'}),'SCOPE_DENIED'),
])
def test_provider_cannot_execute_forbidden_tool_or_reference(w,response,code):
    fixture = ProviderFixture([response])
    coordinator = model(w,fixture,daily=3)
    with pytest.raises(WorkflowError) as denied:
        coordinator.decide(context(),['save_change_draft'],BUDGET)
    assert denied.value.code==code
    assert len(fixture.requests)==1


def test_retry_is_bounded_and_recorded(w):
    fixture = ProviderFixture([HTTPError(DEEPSEEK_ENDPOINT,429,'fixture',None,None),envelope()])
    coordinator = model(w,fixture,daily=3)
    coordinator.decide(context(),['save_change_draft'],BUDGET)
    with w.connect() as db:
        calls = db.execute('SELECT status,body FROM model_calls ORDER BY rowid').fetchall()
    assert [row['status'] for row in calls]==['PROVIDER_RATE_LIMIT','OK']
    for row in calls:
        metadata = json.loads(row['body'])
        assert metadata['model_seconds']>=0
        assert metadata['request_parameters']['tool_choice']=='required'


@pytest.mark.parametrize(('response','code','attempts'),[
    (dict(choices=[dict(finish_reason='length',message=dict(content=''))]),'INVALID_MODEL_OUTPUT',2),
    (b'{"choices":','INVALID_MODEL_OUTPUT',2),
    (TimeoutError(),'PROVIDER_UNAVAILABLE',2),
    (HTTPError(DEEPSEEK_ENDPOINT,503,'fixture',None,None),'PROVIDER_UNAVAILABLE',2),
    (HTTPError(DEEPSEEK_ENDPOINT,429,'fixture',None,None),'PROVIDER_RATE_LIMIT',2),
    (HTTPError(DEEPSEEK_ENDPOINT,401,'fixture',None,None),'MODEL_CONFIGURATION',1),
])
def test_failed_provider_hands_off_without_business_writes(tmp_path,response,code,attempts):
    pytest.importorskip('langgraph.checkpoint.sqlite')
    workflow, _, _, case, path = prepare_coordination_scenario(tmp_path)
    fixture = ProviderFixture([response]*attempts)
    config = ChatModel(endpoint=DEEPSEEK_ENDPOINT,model=DEEPSEEK_MODEL,
                       api_key='fixture-key',provider='deepseek')
    model = DeepSeekCoordinator(workflow,config,daily_limit=10,opener=fixture,sleeper=lambda _:None)
    before = workflow.inspect(ADMIN)
    assert CoordinationRunner(workflow,model,path).run_once()
    after = workflow.inspect(ADMIN)
    for key in ('revision','intake','proposals','assignments','confirmations','services'):
        assert after[key]==before[key]
    assert len(fixture.requests)==attempts
    case_state = workflow.coordination_case_state(case['case_id'],ADMIN)
    assert case_state['case']['status']=='HANDED_OFF' and case_state['case']['stop_reason']==code
    assert case_state['questions']==[]
    with workflow.connect() as db:
        assert [row[0] for row in db.execute('SELECT status FROM model_calls ORDER BY rowid')]==[code]*attempts
        assert db.execute("SELECT COUNT(*) FROM workflow_audit WHERE action='coordination_handoff'").fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM request_changes').fetchone()[0]==0


def test_provider_circuit_prevents_further_requests_after_three_failures(w):
    fixture = ProviderFixture([TimeoutError(),TimeoutError(),TimeoutError()])
    coordinator = model(w,fixture,daily=10)
    with pytest.raises(WorkflowError) as unavailable:
        coordinator.decide(context(),['save_change_draft'],BUDGET)
    assert unavailable.value.code=='PROVIDER_UNAVAILABLE'
    with pytest.raises(WorkflowError) as circuit:
        coordinator.decide(context(),['save_change_draft'],dict(BUDGET,operation_id='second'))
    assert circuit.value.code=='MODEL_CIRCUIT_OPEN'
    report = coordinator.budget_status()
    assert report['circuit_open'] and not report['can_start_case']
    assert report['calls_today']==len(fixture.requests)==3


def test_evaluation_resume_recovers_unsaved_observation_without_a_second_call(w):
    case,repeat = next(intake_runs('holdout'))
    response = dict(choices=[dict(finish_reason='stop',message=dict(content='{}'))],
                    usage=dict(prompt_tokens=3,completion_tokens=5))
    fixture = ProviderFixture([response])
    coordinator = model(w,fixture,daily=3)
    journal = Path(w.path).with_suffix('.jsonl')
    with _lock_journal(journal):
        with pytest.raises(OSError):
            run_batch(coordinator,journal,[(case,repeat)],SYSTEM_PROMPT,1)
    assert not fixture.requests
    # Simulate an interruption after recording a successful request but before appending the result.
    initial = evaluate_intake(coordinator,case,repeat)
    with pytest.raises(WorkflowError) as duplicate:
        evaluate_intake(coordinator,case,repeat)
    assert duplicate.value.code=='EVALUATION_ALREADY_RESERVED'
    report = run_batch(coordinator,journal,[(case,repeat)],SYSTEM_PROMPT,1)
    replay = run_batch(coordinator,journal,[(case,repeat)],SYSTEM_PROMPT,1)
    assert report==replay and report['recorded']==report['incomplete']==1
    recovered = json.loads(journal.read_text(encoding='utf-8'))
    assert recovered['source']=='INCOMPLETE_CALL_RECORD' and recovered['ledger_status']=='OK'
    assert recovered['evaluation_source']=='MOCK_PROVIDER_TRANSPORT'
    assert recovered['output_tokens']==5 and len(fixture.requests)==1
    assert recovered['request_parameters']==initial['request_parameters']
    assert recovered['model_seconds']==initial['model_seconds']
    live = DeepSeekCoordinator(w,coordinator.config,daily_limit=3)
    with pytest.raises(ValueError,match='separate intake journals'):
        run_batch(live,journal,[(case,repeat)],SYSTEM_PROMPT,1)
    with pytest.raises(ValueError,match='separate intake databases'):
        run_batch(live,journal.with_name('fresh-journal.jsonl'),[(case,repeat)],SYSTEM_PROMPT,1)


def test_intake_provider_failure_retains_call_parameters_and_latency(w):
    case,repeat = next(intake_runs('holdout'))
    response = dict(model=DEEPSEEK_MODEL,choices=[dict(finish_reason='length',message=dict(content=''))],
                    usage=dict(prompt_tokens=17,completion_tokens=31))
    fixture = ProviderFixture([response])
    coordinator = model(w,fixture)
    row = evaluate_intake(coordinator,case,repeat)
    assert row['source']==row['evaluation_source']=='MOCK_PROVIDER_TRANSPORT'
    assert row['error_code']=='INVALID_MODEL_OUTPUT'
    assert row['returned_model']==DEEPSEEK_MODEL and row['output_tokens']==31
    assert row['model_seconds']>=0 and len(fixture.requests)==1
    assert row['schema_valid'] is False and row['fact_sources_complete'] is False
    assert recover_unrecorded_call(w,case,repeat)==row
    params = row['request_parameters']
    assert params['response_format']=={'type':'json_object'}
    assert params['timeout_seconds']==fixture.requests[0][2]
    assert 'temperature' not in params and 'messages' not in params
    report = evaluate([row])
    assert report['intake_thresholds']['live_runs']==0
    assert report['intake_thresholds']['observed_thresholds']['schema_valid']['denominator']==0
    model_report, = report['provenance']['agent']['models']
    assert model_report['request_parameters']==params


def test_evaluation_budget_persists_across_calendar_days_and_restart(w):
    attempts = list(intake_runs('holdout'))[:3]
    response = dict(choices=[dict(finish_reason='stop',message=dict(content='{}'))])
    fixture = ProviderFixture([response,response])
    coordinator = model(w,fixture,daily=1,evaluation_limit=2)
    today = timestamp(w.now())
    journal = Path(w.path).with_suffix('.jsonl')
    initial = run_batch(coordinator,journal,attempts,SYSTEM_PROMPT,3)
    assert initial['recorded']==1 and initial['stop']=='MODEL_BUDGET_EXHAUSTED'
    w.clock = lambda:today+timedelta(days=1)
    reopened = DeepSeekCoordinator(w,coordinator.config,daily_limit=1,evaluation_limit=2,opener=fixture)
    resumed = run_batch(reopened,journal,attempts,SYSTEM_PROMPT,3)
    assert resumed['recorded']==2 and resumed['stop']=='EVALUATION_BUDGET_EXHAUSTED'
    w.clock = lambda:today+timedelta(days=2)
    final = run_batch(reopened,journal,attempts,SYSTEM_PROMPT,3)
    assert final['budget']['calls_today']==0 and final['budget']['evaluation_calls']==2
    assert final['stop']=='EVALUATION_BUDGET_EXHAUSTED' and len(fixture.requests)==2


def test_tool_result_continues_provider_turn_without_outbound_raw_values(w):
    start = '2026-10-28T09:00:00+08:00'
    fixture = ProviderFixture([envelope('simulate_request',{'patch':{'start':start}}),envelope()])
    coordinator = model(w,fixture,daily=2)
    first = coordinator.decide(context(),['simulate_request'],BUDGET)
    followup = context()
    followup['previous_tool_turn'] = dict(call=first['provider_call'],
                                         receipt=dict(followup['results'][0],ok=True))
    coordinator.decide(followup,['save_change_draft'],BUDGET)
    messages = fixture.requests[-1][1]['messages']
    assert [message['role'] for message in messages]==['system','user','assistant','tool']
    assert messages[-2]['tool_calls']==[first['provider_call']]
    assert messages[-1]['tool_call_id']=='provider-call-1'
    assert json.loads(messages[-1]['content'])['simulation']['simulation_id']=='SIM_01'
    assert 'PRIVATE-' not in json.dumps(messages) and '13900138000' not in json.dumps(messages)


def test_unmarked_site_cannot_send_any_provider_request(w):
    fixture = ProviderFixture([])
    coordinator = model(w,fixture,synthetic=False)
    with pytest.raises(WorkflowError) as denied:
        coordinator.decide(context(),['save_change_draft'],BUDGET)
    assert denied.value.code=='MODEL_DATA_SCOPE' and not fixture.requests


def test_unaccepted_coordination_policy_never_reserves_a_cloud_call(w):
    fixture = ProviderFixture([])
    coordinator = model(w,fixture)
    with pytest.raises(WorkflowError) as denied:
        coordinator.decide(context(),['save_change_draft'],dict(BUDGET,policy_version=CANDIDATE))
    assert denied.value.code=='COORDINATION_POLICY_UNAVAILABLE'
    assert coordinator.budget_status()['calls_today']==0 and not fixture.requests



@pytest.mark.parametrize('category_output', ['present','omitted','cleared'])
def test_evaluation_extraction_records_validated_fields_usage_and_version(w, category_output):
    case,repeat = next(intake_runs('holdout'))
    blocked = replace(case,text='请到未登记的翡翠公寓旁边帮忙。')
    expected = dict(case.expected)
    if category_output=='omitted':
        expected.pop('service_type')
    elif category_output=='cleared':
        expected['service_type'] = None
    candidates = [dict(field=key,value=value,message_id='synthetic-user-turn',excerpt=case.text)
                  for key,value in expected.items()]
    answer = dict(model='fixture-flash',system_fingerprint='fixture-fingerprint',
                  usage=dict(prompt_tokens=300,completion_tokens=160),
                  choices=[dict(finish_reason='stop',message=dict(content=json.dumps(
                      dict(fields=candidates,requirements=[],clarifications=[]))))])
    fixture = ProviderFixture([answer])
    coordinator = model(w,fixture)
    rejected = evaluate_intake(coordinator,blocked,repeat)
    assert rejected['error_code']=='LOCAL_REVIEW' and not fixture.requests
    from fit_model.agent_model import EVALUATION_PROMPT
    row = evaluate_intake(coordinator,case,repeat,prompt=EVALUATION_PROMPT)
    assert row['schema_valid'] and row['fact_sources_complete']
    assert row['observed']==expected
    assert row.get('local_service_type') == ('LIFE_CARE' if category_output=='omitted' else None)
    assert row['condition_misunderstood'] == (category_output!='present')
    assert row['returned_model']=='fixture-flash' and row['input_tokens']==300 and row['output_tokens']==160
    assert row['prompt_version'].startswith('intake-')
    assert fixture.requests[0][1]['response_format']=={'type':'json_object'}
    assert fixture.requests[0][1]['messages'][0]['content']==EVALUATION_PROMPT
    with w.connect() as db:
        ledger = json.loads(db.execute('SELECT body FROM model_calls').fetchone()[0])
    assert ledger['purpose']=='EVALUATE_EXTRACT' and ledger['requested_model']==DEEPSEEK_MODEL


@pytest.mark.parametrize(('day','valid'), [('28',True),('27',False),('29',False)])
def test_retest_candidate_validates_the_replacement_date_from_original_source(w,day,valid):
    from fit_model.agent_model import EVALUATION_RETEST_PROMPT

    case,repeat = next((case,repeat) for case,repeat in intake_runs('holdout') if case.category=='time_negation')
    fields = [dict(field=key,value=value.replace('2026-10-28',f'2026-10-{day}') if isinstance(value,str) else value,
                   message_id='synthetic-user-turn',excerpt=case.text) for key,value in case.expected.items()]
    fixture = ProviderFixture([dict(choices=[dict(finish_reason='stop',
        message=dict(content=json.dumps(dict(fields=fields,requirements=[],clarifications=[]))))])])
    coordinator = model(w,fixture)
    row = evaluate_intake(coordinator,case,repeat,prompt=EVALUATION_RETEST_PROMPT)
    assert fixture.requests[0][1]['messages'][0]['content']==EVALUATION_RETEST_PROMPT
    assert row['schema_valid'] is valid
    assert row['observed']==(case.expected if valid else {})
    assert row['gateway_rejected'] is not valid
    if not valid:
        assert row['validation_rejection']=={'field':'start','reason':'RELATIVE_DATE_MISMATCH'}


@pytest.mark.parametrize(('value','excerpt','reason'), [
    ('2026-10-29T08:25:00+08:00',None,None),
    ('2026-10-28T08:00:00+08:00',None,'RELATIVE_DATE_MISMATCH'),
    ('2026-10-28T08:00:00+08:00','明天08:00到08:30不要了','WITHDRAWN_DATE_SOURCE'),
    ('2026-10-28T08:00:00+08:00','08:00到08:30','WITHDRAWN_DATE_SOURCE'),
    ('2026-10-28T08:00:00+08:00','明天','WITHDRAWN_DATE_SOURCE'),
    ('2026-10-29T08:25:00',None,'INVALID_VALUE'),
])
def test_intake_evaluation_validates_timed_withdrawal_and_records_safe_reason(w,value,excerpt,reason):
    case,repeat = next((case,repeat) for case,repeat in intake_runs('intake_confirmation_check')
                       if case.category=='time_negation')
    excerpt = excerpt or case.text
    fields = [dict(field='start',value=value,message_id='synthetic-user-turn',excerpt=excerpt)]
    fixture = ProviderFixture([dict(choices=[dict(finish_reason='stop',
        message=dict(content=json.dumps(dict(fields=fields))))])])
    row = evaluate_intake(model(w,fixture),case,repeat)
    assert row['schema_valid'] is (reason is None)
    if reason is None:
        assert row['observed']=={'start':value} and 'validation_rejection' not in row
    else:
        assert row['gateway_rejected'] and row['observed']=={}
        assert row['validation_rejection']=={'field':'start','reason':reason}
        assert row['error_code']==('AGENT_INPUT' if reason=='INVALID_VALUE' else 'AGENT_MODEL_OUTPUT')
        assert excerpt not in json.dumps(row,ensure_ascii=False) and value not in json.dumps(row)


@pytest.mark.parametrize(('changes','reason'), [
    ({'kind':'UNKNOWN_KIND'},'REQUIREMENT_SHAPE_INVALID'),
    ({'dimension_id':'LANGUAGE','target':'OTHER'},'REQUIREMENT_TARGET_INVALID'),
    ({'normalized_value':None},'REQUIREMENT_NORMALIZED_VALUE_INVALID'),
    ({'excerpt':'not-from-the-message'},'SOURCE_NOT_FOUND'),
])
def test_bad_requirements_report_a_fixed_reason_without_returning_model_data(w, changes, reason):
    case,repeat = next((case,repeat) for case,repeat in intake_runs('intake_v7_holdout')
                       if case.category=='worker_options')
    requirement = dict(category='LANGUAGE',kind='HARD',value='fixture internal value',
                       message_id='synthetic-user-turn',excerpt='必须会说英语',normalized_value='英语')
    requirement.update(changes)
    response = dict(choices=[dict(finish_reason='stop',message=dict(content=json.dumps(
        dict(requirements=[requirement]))))])
    row = evaluate_intake(model(w,ProviderFixture([response])),case,repeat)
    assert row['error_code']=='AGENT_MODEL_OUTPUT' and row['gateway_rejected']
    assert row['validation_rejection']=={'field':'requirements','reason':reason}
    assert not row['observed'] and 'fixture internal value' not in json.dumps(row)


def test_intake_v8_mock_batch_preserves_raw_categories_and_independent_conditions(w):
    partition = 'intake_v8_holdout'
    prompt = PROMPTS['candidate-v8']
    attempts = list(intake_runs(partition))
    responses = []
    for case,_ in attempts:
        original, context, mappings = intake_context(case)
        message, = context['messages']
        mid,text = message['message_id'],message['text']
        expected = case.expected
        fields, requirements = [], []
        if case.category=='worker_options':
            token, = (span['token'] for span in mappings[original['message_id']]['token_spans']
                      if span['token'].startswith(('[WORKER_','[PERSON_')))
            hard_text, = (clause for clause in text.split('。') if '必须' in clause)
            worker_text, = (clause for clause in text.split('。') if token in clause)
            category,value = expected['required_category'],expected['required_value']
            hard = dict(category=category,kind='HARD',value=hard_text,message_id=mid,excerpt=hard_text)
            if category=='PREFERENCE':
                hard.update(dimension_id='GENDER' if value=='FEMALE' else 'SMOKING',target=value)
            else:
                hard['normalized_value'] = value
            requirements = [hard,dict(category='PREFERENCE',kind='SOFT',value=worker_text,message_id=mid,excerpt=worker_text)]
        else:
            excerpt = text.split('。',1)[1] if case.category=='time_negation' else text
            fields = [dict(field=key,value=value,message_id=mid,excerpt=excerpt) for key,value in expected.items()]
        content = json.dumps(dict(fields=fields,requirements=requirements,clarifications=[]),ensure_ascii=False)
        responses.append(dict(choices=[dict(finish_reason='stop',message=dict(content=content))]))

    provider = ProviderFixture(responses)
    coordinator = model(w,provider,daily=64,evaluation_limit=64)
    rows = [evaluate_intake(coordinator,case,repeat,prompt=prompt) for case,repeat in attempts]
    assert len(provider.requests)==len(rows)==64
    assert all(request[1]['messages'][0]['content']==prompt for request in provider.requests)
    assert all(row['source']=='MOCK_PROVIDER_TRANSPORT' and row['observed']==case.expected
               and row['schema_valid'] and row['fact_sources_complete'] for (case,_),row in zip(attempts,rows,strict=True))
    report = evaluate(rows,partition=partition)
    assert report['arms']['agent']['solved']['passed']==64
    assert report['intake_thresholds']['adoption']['status']=='PENDING'
