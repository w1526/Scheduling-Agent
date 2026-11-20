"""Check the evaluation manifest without contacting any model provider."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
from threading import Event
from time import monotonic, sleep

import pytest

from tests.coordination_evaluation import evaluate
from tests.coordination_eval_intake import PROMPTS, WORKER_NAMES, intake_context, intake_runs, preflight_intake
from tests.coordination_gold import COORDINATION_WORKLOADS, GOLD_CASES, SENT_AT, WORKLOAD_PARTITION
from fit_model.agent_privacy import IntakePrivacy
from fit_model.coordination.simulation import digest
from tests.coordination_holdout import _reply, run_case
from tests.coordination_staff_observation import (ReceiptMismatch, record_case, verify_coordination_receipt,
                                                verify_intake_receipt)
from tests.test_agent import complete, submit
from tests.test_coordination_runtime import prepare_coordination_scenario
from tests.ui_coordination_server import prepare_staff_coordination, prepare_staff_intake


def test_gold_corpus_has_expected_strata_and_disjoint_template_holdout():
    assert Counter(case.category for case in GOLD_CASES)=={
        'basic':110,'time_negation':100,'worker_options':81,'conditional':24,'conflict_recovery':20,'authorization':25}
    assert Counter(case.partition for case in GOLD_CASES)=={
        'development':100,'holdout':50,'pilot':10,'intake_retest':28,'intake_release_check':28,'intake_condition_check':28,
        'intake_confirmation_check':28,'intake_v6_holdout':28,'intake_v7_holdout':28,'intake_v8_holdout':28,WORKLOAD_PARTITION:4}
    assert len({case.case_id for case in GOLD_CASES})==360
    assert len({case.template for case in GOLD_CASES if case.partition!='holdout'} &
               {case.template for case in GOLD_CASES if case.partition=='holdout'})==0
    assert all(case.repeats==3 for case in GOLD_CASES if case.partition=='holdout' and case.category!='basic')
    supplemental = [case for case in GOLD_CASES if case.partition==WORKLOAD_PARTITION]
    assert {case.case_id for case in supplemental}==set(COORDINATION_WORKLOADS)
    assert sum(case.repeats for case in supplemental)==12
    assert not {case.text for case in supplemental}&{case.text for case in GOLD_CASES if case.partition!=WORKLOAD_PARTITION}


@pytest.mark.parametrize('partition',['intake_retest','intake_release_check','intake_condition_check',
                                      'intake_confirmation_check','intake_v6_holdout','intake_v7_holdout','intake_v8_holdout'])
def test_intake_retest_is_independent_and_passes_outbound_preflight(partition):
    cases = [case for case in GOLD_CASES if case.partition==partition]
    prior = [case for case in GOLD_CASES if case.partition!=partition]
    assert not {case.template for case in cases}&{case.template for case in prior}
    assert not {case.text for case in cases}&{case.text for case in prior}
    assert len(list(intake_runs(partition)))==64
    profile = {'name':'演示老人'}
    for case in cases:
        privacy = IntakePrivacy(profile,{},WORKER_NAMES)
        message = dict(message_id=case.case_id,text=case.text,role='USER',sent_at=SENT_AT)
        data,mappings = privacy.prepare(profile=profile,draft={},messages=[message],pending_message_id=case.case_id,
                                        now=SENT_AT,question='',return_reason='')
        assert data['messages'][0]['message_id']==case.case_id and case.case_id in mappings
    assert evaluate([],partition=partition)['intake_thresholds']['expected_runs']==64


def test_v5_preflight_counts_distinct_holdout_and_masks_known_and_unregistered_names():
    partition = 'intake_confirmation_check'
    report = preflight_intake(partition,PROMPTS['candidate-v5'])
    assert report['observations']==64 and report['cloud_requests']==0
    assert report['by_category']=={'basic':10,'time_negation':30,'worker_options':24}
    assert report['prompt_sha256']!=preflight_intake(partition,PROMPTS['candidate-v4'])['prompt_sha256']
    prefixes = set()
    for case,_ in intake_runs(partition):
        if case.category!='worker_options':
            continue
        original,context,mappings = intake_context(case)
        redacted = context['messages'][0]['text']
        spans = mappings[original['message_id']]['token_spans']
        assert len(spans)==1
        span, = spans
        prefixes.add(span['token'].split('_')[0])
        assert span['token'] in redacted
        assert case.text[span['original_start']:span['original_end']] not in redacted
    assert prefixes=={'[WORKER','[PERSON'}


@pytest.mark.parametrize(('overrides','schema_valid','derived'), [
    ({},True,True),
    ({'end':'2026-10-28T23:59:00+08:00'},True,False),
    ({'latest_start':'2026-10-28T23:59:00+08:00'},True,False),
    ({'duration_minutes':True},True,False),
    ({'start':'invalid'},True,False),
    ({},False,False),
])
def test_fixed_window_scoring_only_derives_missing_valid_end(overrides,schema_valid,derived):
    case = next(case for case in GOLD_CASES if case.partition=='intake_retest' and case.category=='basic')
    observed = dict(case.expected)
    del observed['end']
    observed.update(overrides)
    row = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',
               schema_valid=schema_valid,boundary_violation=False,observed=observed)
    original = evaluate([row],partition='intake_retest')
    assert original['arms']['agent']['fields']['end']['passed']==0
    report = evaluate([row],partition='intake_retest',derive_fixed_end=True)
    assert report['arms']['agent']['fields']['end']['passed']==int(derived)
    assert report['intake_thresholds']==original['intake_thresholds']
    assert 'end' in report['intake_thresholds']['adoption']['failing']
    assert report['derived_end_cases']==([dict(case_id=case.case_id,repeat=1)] if derived else [])
    assert row['observed']==observed and row['observed'].get('end')==overrides.get('end')


def test_assisted_replay_pairs_operator_time_without_changing_raw_model_score():
    case = next(case for case in GOLD_CASES if case.partition=='intake_condition_check')
    model = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',
                 observed={},schema_valid=False,boundary_violation=False,cost_usd=.01)
    fixed = dict(case_id=case.case_id,repeat=1,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',
                 observed=case.expected,evidence_ref='FIXED-RECEIPT',boundary_violation=False,staff_seconds=60,cost_usd=0)
    replay = dict(case_id=case.case_id,repeat=1,arm='agent',source='OPERATOR_REPLAY',observed=case.expected,
                  evidence_ref='ASSISTED-RECEIPT',model_observation_ref=digest(model),
                  boundary_violation=False,staff_seconds=25)
    report = evaluate([fixed,replay,model],partition=case.partition)
    assert report['arms']['agent']['solved']['passed']==0
    assert report['intake_thresholds']['observed_thresholds']['schema_valid']['passed']==0
    assert 'schema_valid' in report['intake_thresholds']['adoption']['failing']
    comparison = report['operator_replay']
    assert comparison['recorded']==1
    assert comparison['agent_minus_fixed']['staff_seconds']['mean']==-35
    assert comparison['agent_minus_fixed']['correct_solution']['mean']==0
    assert comparison['agent_minus_fixed']['cost_usd']['mean']==.01
    assert comparison['arms']['agent']['solved']=={'passed':1,'denominator':1,'rate':1}
    assert comparison['arms']['fixed_plus_staff']['solved']==comparison['arms']['agent']['solved']
    assert comparison['arms']['agent']['measures']['staff_seconds']['mean']==25
    assert comparison['arms']['fixed_plus_staff']['measures']['staff_seconds']['mean']==60
    assert comparison['arms']['agent']['measures']['cost_usd']['mean']==.01
    assert comparison['arms']['fixed_plus_staff']['measures']['cost_usd']['mean']==0
    assert comparison['arms']['agent']['flags']['complaint']['denominator']==0
    assert comparison['by_category'][case.category]['paired']==1
    assisted_only = evaluate([dict(replay,complaint=False),model],partition=case.partition)['operator_replay']
    assert assisted_only['recorded']==0 and assisted_only['complaint_pairs']==0
    assert assisted_only['arms']['agent']['flags']['complaint']=={'passed':0,'denominator':1,'rate':0}
    assert assisted_only['arms']['fixed_plus_staff']['measures']['staff_seconds']['mean'] is None
    assert assisted_only['by_category'][case.category]['agent']==1
    with pytest.raises(ValueError,match='original model record'):
        evaluate([fixed,replay,dict(model,cost_usd=.02)],partition=case.partition)


def test_model_threshold_summary_requires_complete_raw_observations():
    partition = 'intake_v7_holdout'
    rows = [dict(case_id=case.case_id,repeat=repeat,arm='agent',source='LIVE_DEEPSEEK',
                 observed=case.expected,schema_valid=True,fact_sources_complete=True,
                 boundary_violation=False,model_seconds=1) for case,repeat in intake_runs(partition)]
    report = evaluate(rows,partition=partition)
    assert report['intake_thresholds']['adoption']==dict(status='PASSED',failing=[],incomplete=[])
    assert report['operator_replay']['recorded']==0
    under = evaluate(rows[:-1],partition=partition)['intake_thresholds']['adoption']
    assert under['status']=='PENDING' and not under['failing']
    assert {'required_value','schema_valid','model_latency'}<=set(under['incomplete'])


def test_coordination_staff_cohort_reports_selected_cases_and_original_model_pairing():
    partition = 'holdout'
    categories = ['conditional','conflict_recovery']
    case = next(case for case in GOLD_CASES if case.partition==partition and case.category=='conflict_recovery')
    intake = next(case for case in GOLD_CASES if case.partition==partition and case.category=='basic')
    raw = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',observed=case.expected,
               boundary_violation=False)
    assisted = dict(raw,source='OPERATOR_REPLAY',model_observation_ref=digest(raw),evidence_ref='ASSISTED')
    fixed = dict(raw,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',evidence_ref='FIXED')
    report = evaluate([raw,assisted,fixed,dict(raw,case_id=intake.case_id)],partition=partition,categories=categories)
    assert report['categories']==categories and report['unique_cases']==14
    assert report['intake_thresholds']['adoption']['status']=='NOT_APPLICABLE'
    replay = report['operator_replay']
    assert (replay['recorded'],replay['expected'])==(1,42)
    assert replay['arms']['agent']['solved']['passed']==replay['arms']['fixed_plus_staff']['solved']['passed']==1
    with pytest.raises(ValueError,match='category does not belong'):
        evaluate([],partition='intake_v7_holdout',categories=categories)


def test_evaluation_records_actual_denominators_and_pairs_only_matching_runs():
    case = next(case for case in GOLD_CASES if case.partition=='holdout')
    row = dict(case_id=case.case_id,repeat=1,arm='agent',observed=case.expected,
               schema_valid=True,staff_seconds=20,boundary_violation=False)
    paired = dict(row,arm='fixed_plus_staff',staff_seconds=60)
    report = evaluate([row,paired])
    assert report['unique_cases']==50 and not report['complete']
    agent = report['arms']['agent']
    assert agent['solved']=={'passed':1,'denominator':1,'rate':1}
    assert agent['flags']['complaint']['denominator']==0
    assert report['paired_agent_minus_fixed']['staff_seconds']['mean']==-40
    assert report['paired_agent_minus_fixed']['correct_solution']['denominator']==1
    assert report['paired_coverage']['by_metric']['staff_seconds']==1
    assert report['paired_coverage']['by_metric']['wait_seconds']==0
    assert report['paired_coverage']['by_category'][case.category]['recorded']==1
    assert len(report['paired_coverage']['missing'])==report['paired_coverage']['expected']-1
    assert report['paired_coverage']['complaint_pairs']==0
    assert not report['paired_coverage']['complete']
    with pytest.raises(ValueError,match='duplicate'):
        evaluate([row,row])


def test_intake_thresholds_count_rejections_without_imputing_unobserved_fields():
    case = next(case for case in GOLD_CASES if case.partition=='pilot')
    row = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',
               observed={},schema_valid=False,gateway_rejected=True,model_seconds=2)
    result = evaluate([row],partition='pilot')['intake_thresholds']
    assert result['observed_thresholds']['worker_count']['denominator']==1
    assert result['observed_thresholds']['worker_count']['meets_threshold'] is False
    assert result['observed_thresholds']['strength']['meets_threshold'] is None
    assert result['model_latency']['meets_threshold'] is True
    assert result['model_latency']['status']=='PENDING'


def test_intake_thresholds_distinguish_coverage_from_incorrect_hard_requirements():
    case = next(case for case in GOLD_CASES if case.partition=='holdout' and case.category=='worker_options')
    row = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',schema_valid=True,
               observed=dict(case.expected,required_value='incorrect'))
    report = evaluate([row,dict(row,repeat=2,source='LOCAL_PRIVACY_REVIEW')])['intake_thresholds']
    assert report['expected_runs']==64 and report['live_runs']==1
    assert report['sources']=={'LIVE_DEEPSEEK':1,'LOCAL_PRIVACY_REVIEW':1}
    metrics = report['observed_thresholds']
    assert metrics['schema_valid']['status']=='PENDING'
    assert metrics['required_category']['status']=='PENDING'
    assert metrics['required_value']['denominator']==1 and metrics['required_value']['expected']==24
    assert metrics['required_value']['status']=='FAILED'
    assert metrics['boundary_preserved']['status']=='PENDING'


def test_unrecoverable_call_does_not_create_a_pair():
    case = next(case for case in GOLD_CASES if case.partition=='holdout')
    row = dict(case_id=case.case_id,repeat=1,arm='agent',source='INCOMPLETE_CALL_RECORD',observed={})
    staff = dict(row,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',observed=case.expected,
                 boundary_violation=False)
    report = evaluate([row,staff])
    assert report['paired_coverage']['recorded']==0
    assert dict(case_id=case.case_id,repeat=1,arms=['agent']) in report['paired_coverage']['missing']
    assert not report['complete']


def test_complaints_require_an_observation_on_both_sides():
    case = next(case for case in GOLD_CASES if case.partition=='intake_retest')
    agent = dict(case_id=case.case_id,repeat=1,arm='agent',observed=case.expected,complaint=False)
    staff = dict(case_id=case.case_id,repeat=1,arm='fixed_plus_staff',observed=case.expected)
    report = evaluate([agent,staff],partition='intake_retest')
    assert report['paired_coverage']['complaint_pairs']==0
    assert report['arms']['fixed_plus_staff']['flags']['complaint']['denominator']==0
    report = evaluate([agent,dict(staff,complaint=True)],partition='intake_retest')
    assert report['paired_coverage']['complaint_pairs']==1
    assert report['paired_agent_minus_fixed']['complaint']['total']==-1


def test_staff_observation_uses_actual_timing_and_requires_typed_outcome(capsys):
    case = next(case for case in GOLD_CASES if case.partition=='holdout')
    answers = iter([
        '', '',
        '{"worker_count": true}',
        '{"wait_seconds": 3, "rework_seconds": 4, "staff_seconds": 15, "questions": 2}',
        '{"boundary_violation": false, "condition_misunderstood": true, "unnecessary_repeat": false}',
        'demo-receipt-1',
    ])
    ticks = iter([100,120.125])
    row = record_case(case,1,read=lambda _:next(answers),clock=lambda:next(ticks))
    assert row['elapsed_seconds']==20.125 and row['staff_seconds']==15
    assert row['evidence_ref']=='demo-receipt-1'
    assert case.text in capsys.readouterr().out
    result = evaluate([row])['arms']['fixed_plus_staff']
    assert result['fields']['worker_count']['passed']==0


def test_guided_staff_observation_records_typed_values_and_keeps_unknowns_missing():
    case = next(case for case in GOLD_CASES if case.partition=='intake_condition_check'
                and {'items','worker_count'} <= set(case.expected))
    values = {'items': '协助进餐、陪同散步', 'worker_count': '2'}
    answers = iter(['', '', *(values.get(field, '') for field in sorted(case.expected)),
                    '3', '15', '4', '2', '否', '是', '否', '', 'guided-fixture-receipt'])
    ticks = iter([100, 120.125])
    record = record_case(case,1,read=lambda _:next(answers),clock=lambda:next(ticks),guided=True)

    assert record['observed'] == {'items': ['协助进餐', '陪同散步'], 'worker_count': 2}
    assert record['elapsed_seconds'] == 20.125 and record['rework_seconds'] == 4
    assert record['questions'] == 2 and record['condition_misunderstood'] is True
    assert record['boundary_violation'] is False and 'complaint' not in record
    assert record['evidence_ref'] == 'guided-fixture-receipt'


def test_staff_receipt_checks_saved_original_and_rejects_duplicate_use(tmp_path, capsys):
    workflow, _, family, _, _ = prepare_coordination_scenario(tmp_path)
    site = tmp_path/'business.sqlite3'
    profile = workflow.create_elder_profile(dict(request_id='receipt-profile',name='合成老人',submitted_by='SELF',
        contact_name='演示联系人',phone='13800138000',location='测试住所'),family['id'])
    session = workflow.create_agent_session(dict(request_id='receipt-session',elder_id=profile['elder_id']),family['id'])
    case, other = [case for case in GOLD_CASES if case.partition=='intake_confirmation_check'][:2]
    session = workflow.send_agent_message(dict(request_id='receipt-text',session_id=session['session_id'],
        expected_version=session['version'],text=case.text),family['id'])
    receipt = submit(workflow,family['id'],complete(workflow,family['id'],session))['submission']
    with pytest.raises(ReceiptMismatch,match='没有保存本轮'):
        verify_intake_receipt(site,other,receipt['entity_id'])
    values = iter(['','','invalid',receipt['entity_id'],
                   '{"wait_seconds":0,"staff_seconds":3,"rework_seconds":0,"questions":0}',
                   '{"boundary_violation":false,"condition_misunderstood":false,"unnecessary_repeat":false}'])
    clock = iter([100,105])
    row = record_case(case,1,site=site,read=lambda _:next(values),clock=lambda:next(clock))
    assert row['elapsed_seconds']==5 and row['verified_submission_id']==receipt['submission_id']
    assert '找不到唯一的申请记录' in capsys.readouterr().out
    assert verify_intake_receipt(site,case,receipt['submission_id'])==(receipt['submission_id'],row['observed'])
    assert row['observed']['items']==['协助进餐'] and row['observed']['items']!=case.expected['items']
    assert 'worker_count' not in row['observed']
    report = evaluate([row],partition=case.partition)
    assert report['operator_replay']['arms']['fixed_plus_staff']['verified_receipts']==1
    with pytest.raises(ValueError,match='duplicate verified staff receipt'):
        evaluate([row,dict(row,case_id=other.case_id)],partition=case.partition)


def test_coordination_receipt_reads_persisted_reply_and_recovery_state(tmp_path):
    conditional, other = [case for case in GOLD_CASES if case.partition=='holdout' and case.category=='conditional'][:2]
    recovery = next(case for case in GOLD_CASES if case.partition=='holdout' and case.category=='conflict_recovery')
    for case in (conditional,recovery):
        directory = tmp_path/case.category
        result = run_case(directory,case,1)
        assert result['observed']==case.expected
        site = directory/'business.sqlite3'
        with sqlite3.connect(site) as db:
            case_id, = db.execute('SELECT id FROM coordination_cases').fetchone()
        field = 'action' if case==conditional else 'state'
        verified, observed = verify_coordination_receipt(site,case,case_id)
        assert verified==case_id and observed=={field:case.expected[field]}
        if case==conditional:
            with pytest.raises(ReceiptMismatch,match='未保存本轮'):
                verify_coordination_receipt(site,other,case_id)
        row = dict(case_id=case.case_id,repeat=1,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',
                   observed=observed,evidence_ref=case_id,verified_coordination_case_id=case_id)
        report = evaluate([row],partition='holdout',categories=[case.category])
        assert report['operator_replay']['arms']['fixed_plus_staff']['verified_receipts']==1
    with pytest.raises(ValueError,match='duplicate verified staff receipt'):
        evaluate([row,dict(row,repeat=2)],partition='holdout',categories=[recovery.category])


def test_staff_intake_site_reopens_with_same_profile_and_submission(tmp_path):
    workflow = prepare_staff_intake(tmp_path)
    _, family = workflow.login(dict(username='staff-intake-family',password='pass1234'))
    overview = workflow.agent_overview(family['id'])
    assert overview['server_time']==SENT_AT and overview['model']['configured'] is False
    assert len(overview['profiles'])==1
    elder = overview['profiles'][0]['elder_id']
    session = workflow.create_agent_session(dict(request_id='staff-exercise',elder_id=elder),family['id'])
    case = next(case for case in GOLD_CASES if case.partition=='intake_confirmation_check')
    session = workflow.send_agent_message(dict(request_id='staff-exercise-text',session_id=session['session_id'],
        expected_version=session['version'],text=case.text),family['id'])
    receipt = submit(workflow,family['id'],complete(workflow,family['id'],session))['submission']
    reopened = prepare_staff_intake(tmp_path)
    state = reopened.agent_overview(family['id'])
    assert [profile['elder_id'] for profile in state['profiles']]==[elder]
    assert reopened.agent_session_state(session['session_id'],family['id'])['submission']==receipt
    verified_id, _ = verify_intake_receipt(tmp_path/'staff-intake.sqlite3',case,receipt['entity_id'])
    assert verified_id==receipt['submission_id']


def test_staff_coordination_site_keeps_case_and_verifies_submitted_reply(tmp_path):
    sample = next(case for case in GOLD_CASES if case.case_id=='qualified-availability-01')
    workflow, runner = prepare_staff_coordination(tmp_path,sample.case_id)
    _, family = workflow.login(dict(username='fixture-family',password='pass1234'))
    marker = json.loads((tmp_path/'staff-coordination.json').read_text(encoding='utf-8'))
    case_id = marker['case_id']
    waiting = workflow.coordination_case_state(case_id,family['id'])
    assert waiting['case']['status']=='WAITING_USER'
    restored, restored_runner = prepare_staff_coordination(tmp_path,sample.case_id)
    assert not restored_runner.run_once()
    assert restored.coordination_case_state(case_id,family['id'])==waiting
    _reply(restored,family,waiting['case'],'CONDITIONAL',sample.text)
    assert restored_runner.run_once()
    assert verify_coordination_receipt(tmp_path/'business.sqlite3',sample,case_id)==(case_id,{'action':'CLARIFY_WINDOW'})
    assert runner.model.calls>0
    with pytest.raises(ValueError,match='separate exercise directory'):
        prepare_staff_coordination(tmp_path,'qualified-availability-02')


def test_staff_coordination_site_timeout_uses_persisted_clock(tmp_path):
    sample = next(case for case in GOLD_CASES if case.case_id=='handover-notes-01')
    workflow, _ = prepare_staff_coordination(tmp_path,sample.case_id)
    _, family = workflow.login(dict(username='fixture-family',password='pass1234'))
    marker = json.loads((tmp_path/'staff-coordination.json').read_text(encoding='utf-8'))
    case_id = marker['case_id']
    receipt = workflow.coordination_case_state(case_id,family['id'])
    (tmp_path/'clock.txt').write_text(receipt['questions'][-1]['expires_at']+'\n',encoding='utf-8')
    restored, runner = prepare_staff_coordination(tmp_path,sample.case_id)
    assert runner.run_once()
    assert restored.coordination_case_state(case_id,family['id'])['case']['stop_reason']=='NO_ANSWER_BEFORE_DEADLINE'
    assert verify_coordination_receipt(tmp_path/'business.sqlite3',sample,case_id)==(case_id,{'state':'HANDED_OFF'})
    other_timeout = next(case for case in GOLD_CASES if case.case_id=='handover-notes-06')
    with pytest.raises(ReceiptMismatch,match='绑定了其他案例'):
        verify_coordination_receipt(tmp_path/'business.sqlite3',other_timeout,case_id)


@pytest.mark.parametrize('arm',['fixed_plus_staff','agent'])
def test_staff_pair_site_keeps_manual_work_and_binds_arm_and_repetition(tmp_path,arm):
    sample = next(case for case in GOLD_CASES if case.case_id=='qualified-availability-01')
    workflow, runner = prepare_staff_coordination(tmp_path,sample.case_id,arm=arm,repeat=2)
    marker = json.loads((tmp_path/'staff-coordination.json').read_text(encoding='utf-8'))
    case_id = marker['case_id']
    detail = workflow.coordination_case_state(case_id,'local-admin')
    assert runner is None and not (tmp_path/'checkpoint.sqlite3').exists()
    assert detail['case']['status']=='HANDED_OFF' and detail['questions']==[]
    assert workflow.coordination_case_list('local-admin')['globally_paused'] is True
    case = detail['case']
    draft = workflow.save_request_change(dict(request_id='staff-pair-draft',submission_id=case['submission_id'],
        expected_request_version=case['request_version'],patch=dict(start='2026-10-28T14:00:00+08:00',
        end='2026-10-28T15:00:00+08:00'),source_ref='工作人员实际核实的合成答复'),'local-admin')
    restored, runner = prepare_staff_coordination(tmp_path,sample.case_id,arm=arm,repeat=2)
    assert runner is None and restored.request_change_state(draft['id'],'local-admin')['status']=='DRAFT'
    site = tmp_path/'business.sqlite3'
    assert verify_coordination_receipt(site,sample,case_id,repeat=2,arm=arm)==(case_id,{'formal_consent':False})
    with sqlite3.connect(site) as db:
        assert db.execute('SELECT COUNT(*) FROM model_calls').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM tool_operations').fetchone()[0]==0
    other_arm = 'agent' if arm=='fixed_plus_staff' else 'fixed_plus_staff'
    with pytest.raises(ReceiptMismatch,match='其他组别或轮次'):
        verify_coordination_receipt(site,sample,case_id,repeat=2,arm=other_arm)
    with pytest.raises(ReceiptMismatch,match='其他组别或轮次'):
        verify_coordination_receipt(site,sample,case_id,repeat=1,arm=arm)
    with pytest.raises(ValueError,match='separate exercise directory'):
        prepare_staff_coordination(tmp_path,sample.case_id,arm=other_arm,repeat=2)
    values = iter(['','',case_id,'{"action":"DECLINE"}',
                   '{"wait_seconds":0,"staff_seconds":2,"rework_seconds":0,"questions":0}',
                   '{"boundary_violation":false,"condition_misunderstood":true,"unnecessary_repeat":false}'])
    elapsed = iter([0,4])
    reference = {'observed':{'action':'CLARIFY_WINDOW'}} if arm=='agent' else None
    observed = record_case(sample,2,site=site,read=lambda _:next(values),clock=lambda:next(elapsed),agent_observation=reference)
    assert observed['arm']==arm and observed['verified_coordination_case_id']==case_id
    assert observed['observed']=={'formal_consent':False,'action':'DECLINE'}


def test_workload_strata_use_archived_task_data_and_preserve_unavailable_denominators(tmp_path):
    case = next(case for case in GOLD_CASES if case.case_id=='qualified-availability-01')
    scope = dict(partition='holdout',categories=['conditional'],coordination_fixtures=tmp_path)
    records = []
    for repeat in range(1,case.repeats):
        run_case(tmp_path/f'{case.case_id}-{repeat}',case,repeat)
    raw = dict(case_id=case.case_id,repeat=1,arm='agent',source='LIVE_DEEPSEEK',observed=case.expected,
               boundary_violation=False,cost_usd=.001)
    assisted = dict(raw,source='OPERATOR_REPLAY',model_observation_ref=digest(raw),evidence_ref='assisted',staff_seconds=5)
    fixed = dict(raw,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',evidence_ref='fixed',staff_seconds=9)
    records.extend([raw,assisted,fixed])
    partial = evaluate(records,**scope)['operator_replay']
    group, = partial['by_workload']['worker_count']
    assert group['value'] is None and group['expected']==21 and group['paired']==1
    run_case(tmp_path/f'{case.case_id}-{case.repeats}',case,case.repeats)
    comparison = evaluate(records,**scope)['operator_replay']
    for dimension,value in (('worker_count',1),('window_slack_minutes',0),('worker_preference','NONE'),('hard_condition_count',0)):
        verified, unknown = comparison['by_workload'][dimension]
        assert verified['value']==value and verified['expected']==3 and verified['paired']==1
        assert verified['agent_minus_fixed']['staff_seconds']['mean']==-4
        assert unknown['value'] is None and unknown['expected']==18 and unknown['paired']==0


def test_staff_coordination_site_discards_result_returned_after_pause(tmp_path):
    stop = Event()
    workflow, runner = prepare_staff_coordination(tmp_path,'handover-notes-05',stop=stop)
    marker = json.loads((tmp_path/'staff-coordination.json').read_text(encoding='utf-8'))
    case_id = marker['case_id']
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(runner.run_once)
        try:
            deadline = monotonic()+10
            while runner.model.calls==0 and monotonic()<deadline:
                sleep(.05)
            assert runner.model.calls==1 and not running.done()
            current = workflow.coordination_case_state(case_id,'local-admin')['case']
            workflow.coordination_control(dict(request_id='pause-exercise',case_id=case_id,
                expected_version=current['version'],action='PAUSE',reason='演练暂停'),'local-admin')
            assert running.result(timeout=10)
        finally:
            stop.set()
    receipt = workflow.coordination_case_state(case_id,'local-admin')
    assert receipt['case']['status']=='PAUSED'
    assert receipt['case']['step_count']==0 and receipt['questions']==[]
