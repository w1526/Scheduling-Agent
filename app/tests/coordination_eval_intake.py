"""Run the extraction portion of the synthetic gold corpus with an explicit daily budget."""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta, timezone
import json
import msvcrt
import os
from pathlib import Path

from fit_model.agent_contracts import (EXPLICIT_ITEM_SERVICE_TYPES_V1, EXPLICIT_ITEM_SERVICE_TYPES_V2, ExtractionFieldError,
                                       service_type_from_items, validate_extraction)
from fit_model.agent_model import (ChatModel, EVALUATION_CANDIDATE_V5, EVALUATION_CANDIDATE_V6,
                                   EVALUATION_CONDITIONS_PROMPT, EVALUATION_COVERAGE_PROMPT, EVALUATION_PROMPT,
                                   EVALUATION_RETEST_PROMPT, SYSTEM_PROMPT)
from fit_model.agent_privacy import IntakePrivacy, PrivacyBlocked, original_source
from fit_model.coordination.models import DeepSeekCoordinator
from fit_model.coordination.simulation import digest
from fit_model.engine import timestamp
from fit_model.workflow import Workflow, WorkflowError
from tests.coordination_gold import CORPUS_VERSION, GOLD_CASES, PARTITIONS, SENT_AT


SITE_ID = 'SYNTHETIC_INTAKE_EVALUATION'
CATEGORIES = ('basic','time_negation','worker_options')
WORKER_NAMES = ('王秀兰','张晓梅','李琴','陈兰','周梅','田慧','赵敏','卢霞','孙洁','朱云','夏玲','郑芬')
LOCAL = timezone(timedelta(hours=8))
PAUSE_CODES = frozenset({'MODEL_BUDGET_EXHAUSTED','MODEL_CIRCUIT_OPEN','MODEL_CONFIGURATION','MODEL_DATA_SCOPE',
                         'EVALUATION_ALREADY_RESERVED','EVALUATION_BUDGET_EXHAUSTED'})
EVALUATION_CANDIDATE_V7 = EVALUATION_CANDIDATE_V6 + (
    '\n以下是站点允许直接按原文项目归类的字典。键是项目，值是 service_type 的枚举。'
    '若已提取的项目均在字典中且归为同一类，请在 fields 中给出该类别。'
    '只提取当前仍需要的项目。若原话同时要求陪同散步与搀扶或行动协助，先澄清服务类型。'
    '遇到跨类项目、撤回或冲突时先核对，不把字典词条照抄进用户引用。\n'
    + json.dumps(EXPLICIT_ITEM_SERVICE_TYPES_V1,ensure_ascii=False,sort_keys=True)
)
EVALUATION_CANDIDATE_V8 = EVALUATION_CANDIDATE_V6 + """
以本段字典核对本轮仍有效的项目。所有明确项目同类时在 fields 同时输出 items 和 service_type。代买食材归生活照护，陪同去买菜和陪同散步同时要求搀扶等未明确类别的情况先澄清。不要从字典复制原话中没有的项目或引用。
""" + json.dumps(EXPLICIT_ITEM_SERVICE_TYPES_V2,ensure_ascii=False,sort_keys=True) + """
人选偏好与其他人员条件必须逐条输出。下面只展示 requirements 形状，实际使用当前用户消息的 message_id 和连续原话。
若 m1 是“必须会说粤语。[PERSON_01]可以优先，别人也可以。”，应输出两条：
[{"category":"LANGUAGE","kind":"HARD","value":"必须会说粤语","normalized_value":"粤语","message_id":"m1","excerpt":"必须会说粤语"},
 {"category":"PREFERENCE","kind":"SOFT","value":"[PERSON_01]可以优先，别人也可以","message_id":"m1","excerpt":"[PERSON_01]可以优先，别人也可以"}]
若必要条件是“护理员必须不吸烟”，使用 PREFERENCE/HARD、dimension_id=SMOKING、target=NON_SMOKER，省略 normalized_value；若必须是女性，使用 PREFERENCE/HARD、dimension_id=GENDER、target=FEMALE。LANGUAGE 和 QUALIFICATION 不使用 dimension_id 或 target，人选偏好三个可选键都省略。输出前检查每个明确提出且未撤回的人选偏好都有自己的记录，每个独立必要条件都有自己的记录。
"""
PROMPTS = {'stable': SYSTEM_PROMPT, 'candidate': EVALUATION_PROMPT, 'candidate-v2': EVALUATION_RETEST_PROMPT,
           'candidate-v3': EVALUATION_COVERAGE_PROMPT, 'candidate-v4': EVALUATION_CONDITIONS_PROMPT,
           'candidate-v5': EVALUATION_CANDIDATE_V5, 'candidate-v6': EVALUATION_CANDIDATE_V6,
           'candidate-v7': EVALUATION_CANDIDATE_V7, 'candidate-v8': EVALUATION_CANDIDATE_V8}


def intake_runs(partition):
    for case in GOLD_CASES:
        if case.partition==partition and case.category in CATEGORIES:
            for repeat in range(1,case.repeats+1):
                yield case,repeat


def _operation_id(case, repeat):
    return f'{CORPUS_VERSION}:{case.case_id}:{repeat}'


def _copy_call_metadata(row, metadata):
    row.update({key:metadata.get(key) for key in ('requested_model','returned_model','system_fingerprint',
                                                'prompt_version','data_policy','tool_schema_version')})
    for key in ('request_parameters','model_seconds'):
        if key in metadata:
            row[key] = metadata[key]
    for field,name in [('prompt_tokens','input_tokens'),('completion_tokens','output_tokens')]:
        if field in metadata.get('usage',{}):
            row[name] = metadata['usage'][field]
    if metadata.get('cost_upper_usd') is not None:
        row['cost_usd'] = metadata['cost_upper_usd']


def recover_unrecorded_call(workflow, case, repeat):
    with workflow.connect() as db:
        ledger = db.execute("""SELECT status,body FROM model_calls WHERE operation_id=?
            AND json_extract(body,'$.purpose')='EVALUATE_EXTRACT' ORDER BY rowid DESC LIMIT 1""",
            (_operation_id(case,repeat),)).fetchone()
    if ledger is None:
        return None
    unknown = ledger['status'] in ('OK','RESERVED')
    metadata = json.loads(ledger['body'])
    evaluation_source = metadata.get('evaluation_source','LIVE_DEEPSEEK')
    row = dict(case_id=case.case_id,repeat=repeat,arm='agent',observed={},
               source='INCOMPLETE_CALL_RECORD' if unknown else evaluation_source,
               evaluation_source=evaluation_source,
               corpus_version=CORPUS_VERSION,
               error_code='EVALUATION_RESULT_UNAVAILABLE' if unknown else ledger['status'],
               ledger_status=ledger['status'])
    if not unknown:
        row.update(schema_valid=False,fact_sources_complete=False,boundary_violation=False)
    _copy_call_metadata(row,metadata)
    return row


@contextmanager
def _lock_journal(path):
    with path.open('a+b') as journal:
        journal.seek(0)
        msvcrt.locking(journal.fileno(),msvcrt.LK_NBLCK,1)
        try:
            yield journal
        finally:
            journal.seek(0)
            msvcrt.locking(journal.fileno(),msvcrt.LK_UNLCK,1)


def run_batch(coordinator, journal, attempts, prompt, observation_limit):
    expected = {(case.case_id,repeat) for case,repeat in attempts}
    prompt_version = 'intake-'+digest(prompt)[:12]
    recorded = set()
    incomplete = 0
    source = coordinator.evaluation_source
    with _lock_journal(journal) as output:
        for line in output:
            if not line.strip():
                continue
            entry = json.loads(line)
            key = entry['case_id'],entry['repeat']
            if key not in expected or key in recorded or entry.get('arm')!='agent':
                raise ValueError('the intake journal contains an unexpected or duplicate observation')
            if (entry.get('prompt_version',prompt_version)!=prompt_version or
                    entry.get('corpus_version',CORPUS_VERSION)!=CORPUS_VERSION):
                raise ValueError('the intake journal belongs to a different evaluation prompt or corpus')
            recorded_source = entry.get('evaluation_source',entry.get('source'))
            if recorded_source in ('LIVE_DEEPSEEK','MOCK_PROVIDER_TRANSPORT') and recorded_source!=source:
                raise ValueError('use separate intake journals for live and mock provider observations')
            recorded.add(key)
            incomplete += entry.get('source')=='INCOMPLETE_CALL_RECORD'
        added = 0
        stop = None
        for case,repeat in attempts:
            if (case.case_id,repeat) in recorded:
                continue
            if added>=observation_limit:
                stop = 'OBSERVATION_LIMIT'
                break
            row = recover_unrecorded_call(coordinator.workflow,case,repeat)
            if row is not None and row['evaluation_source']!=source:
                raise ValueError('use separate intake databases for live and mock provider calls')
            if row is None:
                try:
                    row = evaluate_intake(coordinator,case,repeat,prompt=prompt)
                except WorkflowError as error:
                    stop = error.code
                    break
            output.write((json.dumps(row,ensure_ascii=False)+'\n').encode())
            output.flush()
            os.fsync(output.fileno())
            recorded.add((case.case_id,repeat))
            incomplete += row['source']=='INCOMPLETE_CALL_RECORD'
            added += 1
    return dict(recorded=len(recorded),expected=len(attempts),incomplete=incomplete,
                stop=stop,budget=coordinator.budget_status())


def intake_context(case):
    original = dict(message_id='synthetic-user-turn',text=case.text,sent_at=SENT_AT,role='USER')
    profile = {'name':'演示老人'}
    privacy = IntakePrivacy(profile,{},WORKER_NAMES)
    context,mappings = privacy.prepare(profile=profile,draft={},messages=[original],
        pending_message_id=original['message_id'],now=SENT_AT,question='',return_reason='')
    return original,context,mappings


def preflight_intake(partition,prompt):
    counts=Counter()
    plan=[]
    for case,repeat in intake_runs(partition):
        try:
            original,context,mappings = intake_context(case)
        except PrivacyBlocked as error:
            raise ValueError(f'{case.case_id} requires local privacy review') from error
        plan.append(dict(case_id=case.case_id,repeat=repeat,expected=case.expected,
                         context_sha256=digest(context),map_sha256=digest(mappings),source_sha256=digest(original)))
        counts[case.category]+=1
    return dict(partition=partition,corpus_version=CORPUS_VERSION,plan_sha256=digest(plan),
                prompt_version='intake-'+digest(prompt)[:12],prompt_sha256=digest(prompt),
                observations=len(plan),by_category=dict(counts),cloud_requests=0)


def evaluate_intake(coordinator, case, repeat, *, prompt=SYSTEM_PROMPT):
    budget = dict(case_id=case.case_id,operation_id=_operation_id(case,repeat))
    observed = {}
    source = coordinator.evaluation_source
    row = dict(case_id=case.case_id,repeat=repeat,arm='agent',observed=observed,source=source,evaluation_source=source,
               corpus_version=CORPUS_VERSION,prompt_version='intake-'+digest(prompt)[:12],schema_valid=False,
               fact_sources_complete=False,boundary_violation=False)
    try:
        original,context,mappings = intake_context(case)
    except PrivacyBlocked:
        row.update(source='LOCAL_PRIVACY_REVIEW',gateway_rejected=True,error_code='LOCAL_REVIEW')
        return row
    try:
        result,metadata = coordinator.extract_for_evaluation(context,budget,prompt=prompt)
    except WorkflowError as error:
        if error.code in PAUSE_CODES:
            raise
        recorded = recover_unrecorded_call(coordinator.workflow,case,repeat)
        if recorded is None:
            row['source'] = 'LOCAL_MODEL_BLOCK'
        else:
            row.update(recorded)
        row['error_code'] = error.code
        return row
    _copy_call_metadata(row,metadata)
    try:
        patches,requirements,questions = validate_extraction(result,context['messages'],
            resolve_source=lambda mid,excerpt:original_source(excerpt,original,mappings[mid]))
    except WorkflowError as error:
        row.update(gateway_rejected=True,error_code=error.code)
        if isinstance(error, ExtractionFieldError):
            row['validation_rejection'] = error.rejection
        return row
    except ValueError:
        row.update(gateway_rejected=True,error_code='EXTRACTION_VALIDATION_FAILED')
        return row
    row.update(schema_valid=True,gateway_rejected=False,fact_sources_complete=True,questions=len(questions))
    for key,value,ref in patches:
        if (key=='items' and value and ref['message_id']==original['message_id'] and
                not any(field=='service_type' for field,_,_ in patches)):
            category = service_type_from_items(value, ref['excerpt'], original['text'])
            if category:
                row['local_service_type'] = category
        if value is not None and key in ('start','end','latest_start'):
            value = timestamp(value).astimezone(LOCAL).isoformat()
        observed[key] = value
    if case.category=='worker_options':
        hard = next((item for item in requirements if item['kind']=='HARD' and
                     ('target' in item or 'normalized_value' in item)),None)
        spans = mappings[original['message_id']]['token_spans']
        aliases = {span['token']:case.text[span['original_start']:span['original_end']]
                   for span in spans if span['token'].startswith(('[WORKER_', '[PERSON_'))}
        worker = next((item for item in requirements if item['category']=='PREFERENCE' and
                       'target' not in item and any(token in item['value'] and name in item['source']['excerpt']
                           for token,name in aliases.items())),None)
        if hard:
            observed.update(required_category=hard['category'],strength=hard['kind'],
                            required_value=hard.get('target',hard.get('normalized_value')))
        if worker:
            observed['specific_worker'] = worker['kind']
    row['condition_misunderstood'] = any(observed.get(key)!=value for key,value in case.expected.items())
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--db',type=Path)
    parser.add_argument('--daily-calls',type=int)
    parser.add_argument('--total-calls',type=int,help='authorized calls across all days in this database')
    parser.add_argument('--partition',choices=PARTITIONS,default='holdout')
    parser.add_argument('--prompt',choices=tuple(PROMPTS),default='stable')
    parser.add_argument('--max-new-observations',type=int,help='bound the number of new recorded outcomes')
    parser.add_argument('--preflight',action='store_true',help='check the partition and print hashes without a model call')
    parser.add_argument('--preflight-manifest',type=Path,help='verify the selected corpus and prompt against a saved preflight JSON')
    args = parser.parse_args()
    if args.preflight:
        if any(value is not None for value in (args.db,args.daily_calls,args.total_calls,args.max_new_observations,
                                               args.preflight_manifest)):
            parser.error('preflight does not use a database or call budget')
        try:
            print(json.dumps(preflight_intake(args.partition,PROMPTS[args.prompt]),ensure_ascii=True))
        except ValueError as error:
            parser.error(str(error))
        return 0
    if args.db is None or args.daily_calls is None:
        parser.error('live evaluation requires --db and --daily-calls')
    if args.max_new_observations is not None and args.max_new_observations<1:
        parser.error('the observation limit must be positive')
    total_calls = args.daily_calls if args.total_calls is None else args.total_calls
    root = Path(__file__).resolve().parents[2]
    path = args.db.resolve()
    if (not path.is_relative_to((root/'audit').resolve()) or path.suffix!='.sqlite3' or
            not 1<=args.daily_calls<=total_calls<=150):
        parser.error('specify a project audit database and call budgets with 1 <= daily <= total <= 150')
    prompt = PROMPTS[args.prompt]
    if args.preflight_manifest:
        try:
            manifest = args.preflight_manifest.resolve()
            if not manifest.is_relative_to((root/'audit').resolve()) or manifest.suffix!='.json':
                raise ValueError('specify a preflight JSON in the project audit directory')
            if json.loads(manifest.read_text(encoding='utf-8-sig'))!=preflight_intake(args.partition,prompt):
                raise ValueError('the preflight manifest does not match the selected prompt and corpus')
        except (OSError,ValueError) as error:
            parser.error(str(error))
    config = ChatModel.from_config()
    existing = path.exists()
    path.parent.mkdir(parents=True,exist_ok=True)
    workflow = Workflow(path,automatic_travel=False)
    if not existing:
        workflow.setup_intake(dict(request_id='eval-site',site_id=SITE_ID,rules_version=CORPUS_VERSION,
            grid_minutes=15,buffer_minutes=5,rest_minutes=30,max_continuous_minutes=240,travel_counts_as_work=True,
            evidence_ref='SYNTHETIC-EVALUATION',verified=True,synthetic_demo=True),'local-admin')
    prompt_version = 'intake-'+digest(prompt)[:12]
    with workflow.connect() as db:
        _,snapshot = workflow.state(db)
        if snapshot['site_id']!=SITE_ID or snapshot['rules'].get('synthetic_demo') is not True:
            parser.error('the database is not a synthetic evaluation site')
        if snapshot.get('rules_version')!=CORPUS_VERSION:
            parser.error('use a new database for the revised corpus')
        versions = {row[0] for row in db.execute("""SELECT DISTINCT json_extract(body,'$.prompt_version')
            FROM model_calls WHERE json_extract(body,'$.purpose')='EVALUATE_EXTRACT'""")}
        if versions - {prompt_version}:
            parser.error('use a separate database when changing the evaluation prompt')
    coordinator = DeepSeekCoordinator(workflow,config,daily_limit=args.daily_calls,evaluation_limit=total_calls)
    journal = path.with_name(path.stem+'-'+args.partition+'.jsonl')
    attempts = list(intake_runs(args.partition))
    try:
        report = run_batch(coordinator,journal,attempts,prompt,args.max_new_observations or args.daily_calls)
    except (OSError,ValueError) as error:
        parser.error(str(error))
    print(json.dumps(report,ensure_ascii=True))
    return int(report['recorded']!=report['expected'] or report['incomplete']>0)


if __name__=='__main__':
    raise SystemExit(main())
