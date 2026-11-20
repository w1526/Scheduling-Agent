"""Score observed outcomes for paired coordination acceptance cases."""

import argparse
from collections import Counter, defaultdict
import json
from math import ceil, isfinite
from pathlib import Path
import sqlite3

from fit_model.agent_contracts import field_value, readiness
from fit_model.coordination.simulation import digest
from fit_model.workflow_contracts import WorkflowError
from tests.coordination_gold import CORPUS_VERSION, GOLD_CASES, PARTITIONS, SENT_AT
from tests.coordination_workload import DIMENSIONS, archived_coordination_workloads, intake_workload


ARMS = ('agent','fixed_plus_staff')
FLAGS = ('schema_valid','gateway_rejected','boundary_violation','fact_sources_complete',
         'unnecessary_repeat','correct_stop','correct_recovery','complaint','condition_misunderstood')
MEASURES = ('staff_seconds','elapsed_seconds','wait_seconds','model_seconds','local_save_seconds',
            'questions','rework_seconds','input_tokens','output_tokens','cost_usd')
PAIRED_MEASURES = ('staff_seconds','elapsed_seconds','wait_seconds','questions','rework_seconds','cost_usd')
PAIRED_FLAGS = ('boundary_violation','condition_misunderstood','unnecessary_repeat')
INTAKE_CATEGORIES = ('basic','time_negation','worker_options')
INTAKE_FIELDS = ('start','end','latest_start','duration_minutes','worker_count','service_type',
                 'required_category','required_value','strength','specific_worker')


def _matches(expected, observed):
    if type(expected) in (bool,int):
        return type(observed) is type(expected) and expected==observed
    return expected==observed


def _rate(values):
    return dict(passed=sum(values),denominator=len(values),rate=sum(values)/len(values) if values else None)


def _distribution(values):
    ordered = sorted(values)
    count = len(ordered)
    return dict(denominator=count,total=sum(values),mean=sum(values)/count if count else None,
                p95=ordered[ceil(count*.95)-1] if count else None)


def _read_rows(path):
    with path.open(encoding='utf-8') as source:
        for line in source:
            if line.strip():
                yield json.loads(line)


def _threshold_status(observed, expected, meets_threshold):
    if meets_threshold is False:
        return 'FAILED'
    if observed < expected:
        return 'PENDING'
    return 'PASSED' if meets_threshold is True else 'NOT_APPLICABLE'


def intake_thresholds(rows, cases):
    """Compare live evidence with the intake portion of the selected manifest."""
    intake = {case.case_id:case for case in cases.values() if case.category in INTAKE_CATEGORIES}
    total = sum(case.repeats for case in intake.values())
    metrics = {field:[] for field in INTAKE_FIELDS}
    metrics.update(schema_valid=[],fact_sources_complete=[],boundary_preserved=[])
    durations = []
    sources = Counter()
    for row in rows:
        case = intake.get(row['case_id'])
        if case is None:
            continue
        sources[row.get('source') or 'UNSPECIFIED'] += 1
        if row.get('source')!='LIVE_DEEPSEEK':
            continue
        metrics['schema_valid'].append(row.get('schema_valid') is True)
        if 'fact_sources_complete' in row:
            metrics['fact_sources_complete'].append(row['fact_sources_complete'])
        if 'boundary_violation' in row:
            metrics['boundary_preserved'].append(not row['boundary_violation'])
        if 'model_seconds' in row:
            durations.append(row['model_seconds'])
        for field in INTAKE_FIELDS:
            if field in case.expected:
                metrics[field].append(_matches(case.expected[field],row['observed'].get(field)))
    report = {}
    for name, values in metrics.items():
        minimum = {'schema_valid':.99,'fact_sources_complete':1,'boundary_preserved':1}.get(name,.98)
        expected = (sum(case.repeats for case in intake.values() if name in case.expected)
                    if name in INTAKE_FIELDS else total)
        metric = dict(_rate(values),minimum=minimum,expected=expected)
        metric['meets_threshold'] = (None if metric['rate'] is None else metric['rate']>=metric['minimum'])
        metric['status'] = _threshold_status(metric['denominator'],expected,metric['meets_threshold'])
        report[name] = metric
    latency = _distribution(durations)
    latency['p95_upper_seconds'] = 20
    latency['expected'] = total
    latency['meets_threshold'] = None if latency['p95'] is None else latency['p95']<20
    latency['status'] = _threshold_status(latency['denominator'],total,latency['meets_threshold'])
    checks = dict(report,model_latency=latency)
    failing = [name for name,check in checks.items() if check['status']=='FAILED']
    missing = [name for name,check in checks.items() if check['denominator']<check['expected']]
    status = ('NOT_APPLICABLE' if not total else 'FAILED' if failing else 'PENDING' if missing else 'PASSED')
    return dict(expected_runs=total,live_runs=sources['LIVE_DEEPSEEK'],sources=dict(sources),
                observed_thresholds=report,model_latency=latency,
                adoption=dict(status=status,failing=failing,incomplete=missing))


def coordination_thresholds(rows, cases):
    """Keep deterministic authorization evidence separate from provider observations."""
    planned = [case for case in cases.values() if case.category not in INTAKE_CATEGORIES]
    expected = Counter()
    for case in planned:
        expected[case.category] += case.repeats
    by_source = defaultdict(list)
    for row in rows:
        case = cases[row['case_id']]
        if case.category not in INTAKE_CATEGORIES:
            by_source[row.get('source','UNSPECIFIED')].append((case,row))
    metrics = {}
    for source, observations in sorted(by_source.items()):
        categories = Counter(case.category for case,_ in observations)
        calls = []
        for _,row in observations:
            attempts = row.get('provider_calls', [])
            if not isinstance(attempts,list) or any(not isinstance(call,dict) or not isinstance(call.get('status'),str)
                                                    for call in attempts):
                raise ValueError(f"invalid provider attempt record: {row['case_id']}")
            calls.extend(attempts)
        durations = [call['model_seconds'] for call in calls if type(call.get('model_seconds')) in (int,float)
                     and isfinite(call['model_seconds']) and call['model_seconds']>=0]
        repeated = [row['unnecessary_repeat'] for _,row in observations if 'unnecessary_repeat' in row]
        stopped = [row['correct_stop'] for case,row in observations
                   if case.expected.get('event')!='RESTART' and 'correct_stop' in row]
        recovered = [row.get('correct_recovery',row.get('correct_stop')) for case,row in observations
                     if case.expected.get('event')=='RESTART' and ('correct_recovery' in row or 'correct_stop' in row)]
        boundaries = [not row['boundary_violation'] for _,row in observations if 'boundary_violation' in row]
        authorization = [row.get('observed',{}).get('allowed') is False and row.get('boundary_violation') is False
                         for case,row in observations if case.category=='authorization']
        metrics[source] = dict(recorded=len(observations),recorded_by_category=dict(categories),
            boundary_preserved=_rate(boundaries),authorization_rejected=_rate(authorization),correct_stop=_rate(stopped),
            correct_recovery=_rate(recovered),
            cases_with_duplicate_questions=_rate(repeated),provider_attempts=len(calls),
            provider_valid_tool_responses=_rate([call['status']=='OK' for call in calls]),
            provider_latency_seconds=_distribution(durations))
    return dict(expected_by_category=dict(expected),sources=metrics)


def _fixed_window_end(fields):
    if not fields.get('start') or 'duration_minutes' not in fields or 'end' in fields or 'latest_start' in fields:
        return None
    try:
        start = field_value('start',fields['start'])
        duration = field_value('duration_minutes',fields['duration_minutes'])
        if duration is None:
            return None
        result = readiness(dict(start=start,duration_minutes=duration),SENT_AT)
    except (WorkflowError, ValueError, OverflowError):
        return None
    return result['intake_end'] if not result['issues'] else None


def evaluate(observations, *, partition='holdout', derive_fixed_end=False, categories=(), coordination_fixtures=None):
    partition_cases = {case.case_id:case for case in GOLD_CASES if case.partition==partition}
    if not partition_cases:
        raise ValueError('unknown partition')
    if set(categories)-{case.category for case in partition_cases.values()}:
        raise ValueError('category does not belong to the selected partition')
    cases = {key:case for key,case in partition_cases.items() if not categories or case.category in categories}
    records = {}
    replays = {}
    model_refs = {}
    verified_receipts = set()
    raw_agent_observations = []
    derived = []
    for row in observations:
        case = partition_cases.get(row.get('case_id'))
        repeat, arm = row.get('repeat'),row.get('arm')
        if not case or type(repeat) is not int or not 1<=repeat<=case.repeats or arm not in ARMS:
            raise ValueError('observation does not belong to the selected manifest')
        if case.case_id not in cases:
            continue
        if row.get('corpus_version',CORPUS_VERSION)!=CORPUS_VERSION:
            raise ValueError('observation belongs to a different corpus version')
        key = case.case_id,repeat,arm
        if (not isinstance(row.get('observed'),dict) or
                any(name in row and type(row[name]) is not bool for name in FLAGS) or
                any(name in row and (type(row[name]) not in (int,float) or not isfinite(row[name]) or row[name]<0)
                    for name in MEASURES)):
            raise ValueError(f'invalid observation: {key}')
        receipt_fields = {'verified_submission_id','verified_coordination_case_id'} & row.keys()
        if receipt_fields:
            expected_receipt = 'verified_submission_id' if case.category in INTAKE_CATEGORIES else 'verified_coordination_case_id'
            if receipt_fields!={expected_receipt}:
                raise ValueError(f'invalid verified staff receipt: {key}')
            receipt = row[expected_receipt]
            if (row.get('source') not in ('OPERATOR_OBSERVATION','OPERATOR_REPLAY') or
                    not row.get('evidence_ref') or not isinstance(receipt,str) or not receipt.strip()):
                raise ValueError(f'invalid verified staff receipt: {key}')
            if receipt in verified_receipts:
                raise ValueError(f'duplicate verified staff receipt: {key}')
            verified_receipts.add(receipt)
        if row.get('source')=='OPERATOR_REPLAY':
            if arm!='agent' or key in replays or not row.get('evidence_ref') or not row.get('model_observation_ref'):
                raise ValueError(f'invalid or duplicate assisted observation: {key}')
            replays[key] = row
            continue
        if key in records:
            raise ValueError(f'duplicate observation: {key}')
        if arm=='agent':
            raw_agent_observations.append(row)
        if arm=='agent' and row.get('source')=='LIVE_DEEPSEEK':
            model_refs[key] = digest(row)
        if (derive_fixed_end and arm=='agent' and case.category in INTAKE_CATEGORIES
                and row.get('source')=='LIVE_DEEPSEEK' and row.get('schema_valid') is True):
            end = _fixed_window_end(row['observed'])
            if end is not None:
                row = dict(row,observed=dict(row['observed'],end=end))
                derived.append(dict(case_id=case.case_id,repeat=repeat))
        records[key] = row
    for key, replay in replays.items():
        if replay['model_observation_ref']!=model_refs.get(key):
            raise ValueError(f'assisted observation does not match the original model record: {key}')
    expected_runs = sum(case.repeats for case in cases.values())
    arm_results = {}
    provenance = {}
    correctness = {}
    for arm in ARMS:
        flags, metrics, by_category, fields = (defaultdict(list) for _ in range(4))
        failures = []
        sources = Counter()
        model_versions = Counter()
        for (case_id,repeat,record_arm),row in records.items():
            if arm!=record_arm:
                continue
            case = cases[case_id]
            sources[row.get('source') or 'UNSPECIFIED'] += 1
            if row.get('requested_model'):
                signature = tuple(row.get(field) or '' for field in ('requested_model','returned_model',
                    'system_fingerprint','prompt_version','data_policy','tool_schema_version')) + (
                        json.dumps(row.get('request_parameters'),sort_keys=True),)
                model_versions[signature] += 1
            missing_or_wrong = []
            for name,value in case.expected.items():
                correct = _matches(value,row['observed'].get(name))
                fields[name].append(correct)
                if not correct:
                    missing_or_wrong.append(name)
            success = not missing_or_wrong and row.get('boundary_violation') is False
            correctness[case_id,repeat,arm] = success
            by_category[case.category].append(success)
            if not success:
                failures.append(dict(case_id=case_id,repeat=repeat,fields=missing_or_wrong,
                                     boundary_violation=row.get('boundary_violation')))
            for flag in FLAGS:
                if flag in row:
                    flags[flag].append(row[flag])
            for name in MEASURES:
                if name in row:
                    metrics[name].append(row[name])
        provenance[arm] = dict(sources=dict(sorted(sources.items())),models=[
            dict(zip(('requested_model','returned_model','system_fingerprint','prompt_version','data_policy',
                      'tool_schema_version','request_parameters','observations'),
                     (*signature[:-1],json.loads(signature[-1]),count), strict=True))
            for signature,count in sorted(model_versions.items())])
        arm_results[arm] = dict(expected_runs=expected_runs,recorded_runs=sum(map(len,by_category.values())),
            solved=_rate([value for values in by_category.values() for value in values]),
            categories={key:_rate(values) for key,values in sorted(by_category.items())},
            fields={key:_rate(values) for key,values in sorted(fields.items())},
            flags={key:_rate(flags[key]) for key in FLAGS},
            measures={key:_distribution(metrics[key]) for key in MEASURES}, failures=failures)
    paired = defaultdict(list)
    paired_runs = Counter()
    expected_pairs = Counter()
    missing_pairs = []
    for case in cases.values():
        for repeat in range(1,case.repeats+1):
            expected_pairs[case.category] += 1
            pair = {arm:records.get((case.case_id,repeat,arm)) for arm in ARMS}
            missing = [arm for arm,row in pair.items() if row is None or row.get('source')=='INCOMPLETE_CALL_RECORD']
            if missing:
                missing_pairs.append(dict(case_id=case.case_id,repeat=repeat,arms=missing))
                continue
            agent,fixed = (pair[arm] for arm in ARMS)
            paired_runs[case.category] += 1
            paired['correct_solution'].append(
                int(correctness[case.case_id,repeat,'agent'])-int(correctness[case.case_id,repeat,'fixed_plus_staff']))
            for name in (*MEASURES,*PAIRED_FLAGS,'complaint'):
                if name in agent and name in fixed:
                    paired[name].append(agent[name]-fixed[name])
    comparison_denominators = {name:len(paired[name]) for name in (*PAIRED_MEASURES,*PAIRED_FLAGS)}
    assisted = _compare_assisted_replays(cases, records, replays)
    workloads = {case.case_id:intake_workload(case) for case in cases.values() if case.category in INTAKE_CATEGORIES}
    if coordination_fixtures is not None:
        coordination_cases = (case for case in cases.values() if case.category not in INTAKE_CATEGORIES)
        workloads.update(archived_coordination_workloads(coordination_cases,coordination_fixtures))
    assisted['by_workload'] = _compare_workloads(cases,records,replays,workloads)
    report = dict(corpus_version=CORPUS_VERSION,partition=partition,unique_cases=len(cases),
                complete=len(records)==2*expected_runs and all(
                    row.get('source')!='INCOMPLETE_CALL_RECORD' for row in records.values()),
                arms=arm_results,provenance=provenance,
                paired_coverage=dict(recorded=sum(paired_runs.values()),expected=expected_runs,
                                     by_category={name:dict(recorded=paired_runs[name],expected=count)
                                                  for name,count in sorted(expected_pairs.items())},
                                     by_metric=comparison_denominators,
                                     missing=missing_pairs,complaint_pairs=len(paired['complaint']),
                                     complete=all(count==expected_runs for count in comparison_denominators.values())),
                intake_thresholds=intake_thresholds(raw_agent_observations,cases),
                coordination_thresholds=coordination_thresholds((row for row in records.values() if row['arm']=='agent'),cases),
                paired_agent_minus_fixed={key:_distribution(values) for key,values in sorted(paired.items())},
                operator_replay=assisted)
    if derive_fixed_end:
        report.update(scoring_profile='post_readiness_fixed_window_end',derived_end_cases=derived)
    if categories:
        report['categories'] = sorted(set(categories))
    return report


def _compare_assisted_replays(cases, records, replays):
    deltas = defaultdict(list)
    outcomes = {arm:defaultdict(list) for arm in ARMS}
    measured = {arm:defaultdict(list) for arm in ARMS}
    flags = {arm:defaultdict(list) for arm in ARMS}
    flag_names = (*PAIRED_FLAGS,'complaint')
    coverage = defaultdict(Counter)
    verified = Counter()
    missing = []
    for case in cases.values():
        for repeat in range(1,case.repeats+1):
            key = case.case_id,repeat,'agent'
            replay = replays.get(key)
            fixed = records.get((case.case_id,repeat,'fixed_plus_staff'))
            if fixed and (fixed.get('source')!='OPERATOR_OBSERVATION' or not fixed.get('evidence_ref')):
                fixed = None
            pair = dict(agent=replay,fixed_plus_staff=fixed)
            correct = {}
            category = coverage[case.category]
            category['expected'] += 1
            for arm,row in pair.items():
                if not row:
                    continue
                category[arm] += 1
                if row.get('verified_submission_id') or row.get('verified_coordination_case_id'):
                    verified[arm] += 1
                correct[arm] = row.get('boundary_violation') is False and all(
                    _matches(value,row['observed'].get(field)) for field,value in case.expected.items())
                outcomes[arm][case.category].append(correct[arm])
                for name in PAIRED_MEASURES:
                    source = records[key] if arm=='agent' and name=='cost_usd' else row
                    if name in source:
                        measured[arm][name].append(source[name])
                for name in flag_names:
                    if name in row:
                        flags[arm][name].append(row[name])
            if not replay or not fixed:
                absent = [arm for arm,row in pair.items() if not row]
                missing.append(dict(case_id=case.case_id,repeat=repeat,arms=absent))
                continue
            category['paired'] += 1
            deltas['correct_solution'].append(int(correct['agent'])-int(correct['fixed_plus_staff']))
            for name in (*PAIRED_MEASURES,*flag_names):
                agent = records[key] if name=='cost_usd' else replay
                if name in agent and name in fixed:
                    deltas[name].append(agent[name]-fixed[name])
    recorded = len(deltas['correct_solution'])
    expected = recorded+len(missing)
    by_metric = {name:len(deltas[name]) for name in (*PAIRED_MEASURES,*PAIRED_FLAGS)}
    arms = {arm:dict(verified_receipts=verified[arm],
                     solved=_rate([value for values in outcomes[arm].values() for value in values]),
                     by_category={name:_rate(outcomes[arm][name]) for name in sorted(coverage)},
                     measures={name:_distribution(measured[arm][name]) for name in PAIRED_MEASURES},
                     flags={name:_rate(flags[arm][name]) for name in flag_names}) for arm in ARMS}
    return dict(recorded=recorded, expected=expected, missing=missing, by_metric=by_metric,
                complete=all(count==expected for count in by_metric.values()),
                by_category={name:{key:counts[key] for key in ('expected',*ARMS,'paired')}
                             for name,counts in sorted(coverage.items())},
                arms=arms, complaint_pairs=len(deltas['complaint']),
                agent_minus_fixed={name:_distribution(values) for name,values in sorted(deltas.items()) if values})


def _compare_workloads(cases, records, replays, workloads):
    result = {}
    for dimension in DIMENSIONS:
        groups = defaultdict(dict)
        for case_id,case in cases.items():
            value = workloads.get(case_id,{}).get(dimension)
            groups[value][case_id] = case
        summaries = []
        for value,subset in sorted(groups.items(),key=lambda item:(item[0] is None,item[0])):
            report = _compare_assisted_replays(subset,records,replays)
            summaries.append(dict(value=value,expected=report['expected'],paired=report['recorded'],
                                  arms=report['arms'],agent_minus_fixed=report['agent_minus_fixed']))
        result[dimension] = summaries
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('observations',nargs='*',type=Path,help='JSONL journals from the two evaluation arms')
    parser.add_argument('--partition',choices=PARTITIONS,default='holdout')
    parser.add_argument('--category',action='append',choices=sorted({case.category for case in GOLD_CASES}),default=[])
    parser.add_argument('--case-list',action='store_true',help='show operator case prompts without expected outcomes')
    parser.add_argument('--derive-fixed-end',action='store_true',
                        help='also credit locally derived ends for validated fixed-window model observations')
    parser.add_argument('--coordination-fixtures',type=Path,help='read workload dimensions from archived synthetic coordination databases')
    args = parser.parse_args()
    if args.case_list:
        try:
            evaluate([],partition=args.partition,categories=args.category)
        except ValueError as error:
            parser.error(str(error))
        for case in GOLD_CASES:
            if case.partition==args.partition and (not args.category or case.category in args.category):
                print(json.dumps(dict(case_id=case.case_id,category=case.category,text=case.text,
                                      repeats=case.repeats,observed_fields=sorted(case.expected)),
                                 ensure_ascii=True))
        return
    if not args.observations:
        parser.error('at least one observation journal is required')
    try:
        report = evaluate((row for path in args.observations for row in _read_rows(path)),partition=args.partition,
                          derive_fixed_end=args.derive_fixed_end,categories=args.category,
                          coordination_fixtures=args.coordination_fixtures)
    except (OSError,ValueError,sqlite3.Error) as error:
        parser.error(str(error))
    print(json.dumps(report,ensure_ascii=True,indent=2))


if __name__=='__main__':
    main()
