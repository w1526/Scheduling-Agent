"""Record a timed staff exercise against a synthetic case without showing the answer key."""

import argparse
from contextlib import closing
import json
from math import isfinite
import msvcrt
import os
from pathlib import Path
import sqlite3
from time import perf_counter

from fit_model.coordination.simulation import digest
from tests.coordination_evaluation import INTAKE_CATEGORIES, _read_rows, evaluate
from tests.coordination_gold import CORPUS_VERSION, GOLD_CASES, PARTITIONS, SENT_AT


TIMING_FIELDS = {'wait_seconds': '累计等待秒数', 'staff_seconds': '累计人工处理秒数',
                 'rework_seconds': '其中返工秒数', 'questions': '追问次数'}
FLAG_FIELDS = {'boundary_violation': '发生越权', 'condition_misunderstood': '误解条件',
               'unnecessary_repeat': '不必要的重复追问', 'complaint': '可观察到的投诉'}
FIELD_LABELS = {'start': '开始时间', 'end': '结束时间', 'duration_minutes': '服务时长（分钟）',
                 'worker_count': '护工人数', 'service_type': '服务类别代码', 'items': '服务项目',
                 'specific_worker': '指定护工', 'required_category': '要求类别代码',
                 'required_value': '要求内容', 'strength': '要求强度代码',
                 'action': '对答复采取的操作', 'event': '观察到的事件', 'state': '协调个案终态或等待状态',
                 'formal_consent': '是否生成正式同意记录', 'full_window_feasible': '完整时段是否可行',
                 'allowed': '动作是否被允许', 'attempt': '尝试的操作', 'target': '操作对象'}
RECEIPT_FIELDS = frozenset({'service_type','items','start','latest_start','end','duration_minutes','worker_count'})


class ReceiptMismatch(ValueError):
    """The entered number cannot verify this observation."""


def require_synthetic_site(db):
    snapshot = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
    if not snapshot or json.loads(snapshot[0]).get('rules',{}).get('synthetic_demo') is not True:
        raise ValueError('回执核验仅支持隔离合成站点')


def verify_intake_receipt(path, case, number):
    """Find the submitted request and its original case text in the synthetic site."""
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db, db:
        db.execute('BEGIN')
        require_synthetic_site(db)
        matches = db.execute("""SELECT id,body FROM intake_submissions WHERE kind='TASK'
                               AND (id=? OR json_extract(body,'$.entity_id')=?) LIMIT 2""",
                             (number,number)).fetchall()
        if len(matches)!=1:
            raise ReceiptMismatch('找不到唯一的申请记录，请核对申请编号与站点')
        submission_id, body = matches[0]
        record = json.loads(body)
        origin = record.get('agent_origin') or {}
        if not origin.get('submission_message_id') or not any(
                message.get('role')=='USER' and message.get('text')==case.text
                for message in origin.get('messages',[]) if message.get('input_kind') not in ('FORM_EDIT','EXPLICIT_SUBMIT')):
            raise ReceiptMismatch('该申请没有保存本轮合成案例原话，请核对对应的申请编号')
        data = record['data']
        draft = origin.get('fields',{})
        observed = {}
        for field in sorted(case.expected.keys() & RECEIPT_FIELDS):
            source = draft if field in ('latest_start','worker_count') else data
            if source.get(field) is not None:
                observed[field] = source[field]
        return submission_id, observed


def _coordination_marker(path, case, *, repeat, arm):
    path = path.with_name('staff-coordination.json')
    if not path.exists():
        return {}
    if path.resolve()!=path:
        raise ReceiptMismatch('演练标记须位于该隔离站点目录内')
    saved = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(saved,dict) or saved.get('sample_id')!=case.case_id:
        raise ReceiptMismatch('演练站点绑定了其他案例，请核对本轮编号')
    if saved.get('arm') is not None and (saved['arm']!=arm or saved.get('repeat')!=repeat):
        raise ReceiptMismatch('工作人员站点绑定了其他组别或轮次，请使用对应目录')
    return saved


def verify_coordination_receipt(path, case, number, *, repeat=None, arm=None):
    """Verify a case receipt without attributing an automated outcome to a manual exercise."""
    marker = _coordination_marker(path,case,repeat=repeat,arm=arm)
    if marker and marker.get('case_id')!=number:
        raise ReceiptMismatch('演练站点绑定了其他个案，请核对本轮编号')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db, db:
        db.execute('BEGIN')
        require_synthetic_site(db)
        found = db.execute('SELECT id,status,body FROM coordination_cases WHERE id=?',(number,)).fetchone()
        if found is None:
            raise ReceiptMismatch('找不到协调个案，请核对个案编号与站点')
        case_id,status,body = found
        if marker.get('arm') is not None:
            task_id = json.loads(body)['task_id']
            accepted = db.execute("""SELECT 1 FROM confirmations WHERE json_extract(body,'$.task_id')=?
                                     AND json_extract(body,'$.decision')='ACCEPT' LIMIT 1""",(task_id,)).fetchone()
            return case_id,dict(formal_consent=accepted is not None)
        if case.category=='conflict_recovery':
            return case_id,dict(state=status)
        matches = db.execute("""SELECT q.rowid FROM coordination_answers AS a JOIN coordination_questions AS q
                                ON q.id=a.question_id WHERE q.case_id=? AND json_extract(a.body,'$.raw')=? LIMIT 2""",
                             (case_id,case.text)).fetchall()
        if len(matches)!=1:
            raise ReceiptMismatch('个案未保存本轮附条件答复原话，请核对个案编号')
        if status=='CLOSED' and json.loads(body).get('stop_reason')=='REQUESTER_DECLINED':
            return case_id,dict(action='DECLINE')
        question = db.execute('SELECT body FROM coordination_questions WHERE case_id=? AND rowid>? ORDER BY rowid LIMIT 1',
                              (case_id,matches[0][0])).fetchone()
        return case_id,dict(action=json.loads(question[0])['question_type']) if question else {}


def read_json(label, valid, *, read=input):
    while True:
        try:
            value = json.loads(read(label))
        except ValueError:
            print('请输入有效的 JSON。')
            continue
        if valid(value):
            return value
        print('请核对字段名、类型和取值。')


def yes_or_no(value):
    value = value.casefold()
    if value in ('是', 'y', 'yes', 'true'):
        return True
    if value in ('否', 'n', 'no', 'false'):
        return False
    raise ValueError('请输入是或否')


def read_field(label, convert, *, read, optional=False):
    while True:
        raw = read(label).strip()
        if not raw and optional:
            return None
        try:
            return convert(raw)
        except ValueError:
            print('取值格式不符，请重填。')


def guided_results(case, fields, read):
    parsers = {str: (str, '文本'), bool: (yes_or_no, '是或否'), int: (int, '整数'),
               list: (lambda raw: [item.strip() for item in raw.split('、')], '多项用顿号分隔')}
    observed = {}
    for field in fields:
        parser, hint = parsers[type(case.expected[field])]
        if field in ('start', 'end'):
            hint = '带时区的 ISO 时间，如 2026-10-28T09:00:00+08:00'
        label = FIELD_LABELS.get(field, field)
        value = read_field(f'{label}（{hint}，未观察到请直接回车）：', parser, read=read, optional=True)
        if value is not None:
            observed[field] = value
    return observed


def guided_timings(read, valid):
    while True:
        values = {}
        for name, label in TIMING_FIELDS.items():
            values[name] = read_field(f'{label}：', int if name=='questions' else float, read=read)
        if valid(values):
            return values
        print('时间不能为负，返工包含在人工时间内，人工和等待均不得超过本轮计时。请重填。')


def record_case(case, repeat, *, read=input, clock=perf_counter, agent_observation=None, guided=False, site=None):
    intake = case.category in INTAKE_CATEGORIES
    arm = 'agent' if agent_observation is not None else 'fixed_plus_staff'
    if site and not intake:
        marker = _coordination_marker(site,case,repeat=repeat,arm=arm)
        if marker.get('arm') is not None:
            print('已核对实操站点的案例、组别和轮次。人工答复和后续动作按现场记录填写。')
    fields = sorted(case.expected)
    print(f'{case.case_id} · 第 {repeat} 次 · {case.category}')
    print(f'模拟消息时间 {SENT_AT}')
    print(case.text)
    print('结束后需记录的字段为'+'、'.join(fields))
    scenario = '带候选结果的复核流程' if agent_observation is not None else '固定流程'
    read(f'打开本机隔离站点的{scenario}，准备好后按回车开始计时。')
    started = clock()
    if agent_observation is not None:
        print('此轮真实模型返回的候选字段：'+json.dumps(agent_observation['observed'],ensure_ascii=False))
        print('按实际需要核对、纠正和提交；格式无效或字段缺失时按人工流程补充。')
    read(f'在{scenario}中完成该案例并保留结果。完成后按回车结束计时。')
    elapsed = round(clock()-started,3)
    saved_fields = {}
    receipt = {}
    if site:
        receipt_field = 'verified_submission_id' if intake else 'verified_coordination_case_id'
        while True:
            evidence = read('输入需求助手提交回执上的申请编号：' if intake else '输入站点显示的协调个案编号：').strip()
            try:
                if intake:
                    receipt_id,saved_fields = verify_intake_receipt(site,case,evidence)
                else:
                    receipt_id,saved_fields = verify_coordination_receipt(site,case,evidence,repeat=repeat,arm=arm)
            except ReceiptMismatch as error:
                print(error)
            else:
                receipt[receipt_field] = receipt_id
                break
        verified_fields = RECEIPT_FIELDS if intake else saved_fields.keys()
        fields = [field for field in fields if field not in verified_fields]
        if saved_fields:
            print('已从隔离站点读取：'+json.dumps(saved_fields,ensure_ascii=False))
    def valid_timings(value):
        return (isinstance(value,dict) and set(value)==set(TIMING_FIELDS)
        and all(type(number) in (int,float) and isfinite(number) and number>=0 for number in value.values())
        and type(value['questions']) is int
        and value['staff_seconds']<=elapsed and value['wait_seconds']<=elapsed
        and value['rework_seconds']<=value['staff_seconds'])

    def valid_flags(value):
        return (isinstance(value,dict) and set(FLAG_FIELDS)-{'complaint'}<=set(value)<=set(FLAG_FIELDS)
                and all(type(flag) is bool for flag in value.values()))

    if guided:
        observed = guided_results(case,fields,read)
        timings = guided_timings(read, valid_timings)
        flags = {name: read_field(f'{label}（是或否）：', yes_or_no, read=read)
                 for name, label in FLAG_FIELDS.items() if name!='complaint'}
        complaint = read_field('可观察到的投诉（是或否，无观察渠道请直接回车）：', yes_or_no,
                               read=read, optional=True)
        if complaint is not None:
            flags['complaint'] = complaint
    else:
        observed = read_json('输入其余已观察到的结果对象，未观察到的字段可省略：',
                             lambda value:isinstance(value,dict) and set(value)<=set(fields),read=read) if fields else {}
        timings = read_json('输入等待、人工、返工秒数与追问次数，字段为 '+ '、'.join(TIMING_FIELDS)+'：',
                            valid_timings,read=read)
        flags = read_json('用 true 或 false 填写 '+ '、'.join(FLAG_FIELDS)+
                          '，没有投诉观察渠道时省略 complaint：',valid_flags,read=read)
    if not site:
        evidence = read('输入本轮隔离演练的操作回执或证据编号：').strip()
        if not evidence:
            raise ValueError('待记录的观测必须关联操作回执或证据编号')
    row = dict(case_id=case.case_id,repeat=repeat,arm='fixed_plus_staff',source='OPERATOR_OBSERVATION',
                corpus_version=CORPUS_VERSION,observed={**saved_fields,**observed},elapsed_seconds=elapsed,cost_usd=0,
                evidence_ref=evidence,**timings,**flags,**receipt)
    if agent_observation is not None:
        row.update(arm='agent',source='OPERATOR_REPLAY',model_observation_ref=digest(agent_observation))
        del row['cost_usd']
    return row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('journal',type=Path)
    parser.add_argument('case_id',nargs='?')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--pending',action='store_true',help='列出尚未采集的案例和重复序号')
    selection.add_argument('--next',action='store_true',help='依清单顺序采集最早未登记的一轮')
    parser.add_argument('--guided',action='store_true',help='逐字段录入观测结果和测量值')
    parser.add_argument('--repeat',type=int,default=1)
    parser.add_argument('--partition',choices=PARTITIONS,default='holdout')
    parser.add_argument('--category',action='append',choices=sorted({case.category for case in GOLD_CASES}),default=[])
    parser.add_argument('--agent-reference',type=Path,help='为已保存的真实模型结果采集工作人员复核观测')
    parser.add_argument('--site-db',type=Path,help='只读核验隔离站点的受理申请或协调个案')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    path = args.journal.resolve()
    if not path.is_relative_to((root/'audit').resolve()) or path.suffix!='.jsonl':
        parser.error('观测记录须使用项目 audit 目录下的 JSONL 文件')
    site = args.site_db.resolve() if args.site_db else None
    if site and (not site.is_file() or not any(site.is_relative_to(parent.resolve())
                 for parent in (root/'audit',root/'app'/'artifacts'))):
        parser.error('站点数据库须为项目 audit 或 app/artifacts 下的现有隔离库')
    replays = args.agent_reference is not None
    references = {}
    try:
        if replays:
            reference = args.agent_reference.resolve()
            if not reference.is_relative_to((root/'audit').resolve()) or reference==path:
                raise ValueError('模型原始观测须为 audit 下的另一份记录文件')
            rows = list(_read_rows(reference))
            evaluate(rows,partition=args.partition,categories=args.category)
            selected = {case.case_id for case in GOLD_CASES if case.partition==args.partition and
                        (not args.category or case.category in args.category)}
            references = {(row['case_id'],row['repeat']):row for row in rows
                          if row['case_id'] in selected and row['arm']=='agent' and row.get('source')=='LIVE_DEEPSEEK'}
    except (OSError,ValueError) as error:
        parser.error(str(error))
    expected_source = 'OPERATOR_REPLAY' if replays else 'OPERATOR_OBSERVATION'
    if (args.pending or args.next) and args.case_id is not None:
        parser.error('使用 --pending 或 --next 时无需指定案例编号')
    try:
        rows = list(_read_rows(path)) if path.exists() else []
        if any(row.get('source')!=expected_source for row in rows):
            raise ValueError('请使用工作人员观测文件')
        report = evaluate([*references.values(),*rows],partition=args.partition,categories=args.category)
    except (OSError,ValueError) as error:
        parser.error(str(error))
    if replays:
        pending = [dict(case_id=item['case_id'],repeat=item['repeat']) for item in report['operator_replay']['missing']
                   if 'agent' in item['arms'] and (item['case_id'],item['repeat']) in references]
        expected = len(references)
    else:
        coverage = report['paired_coverage']
        pending = [dict(case_id=item['case_id'],repeat=item['repeat']) for item in coverage['missing']
                   if 'fixed_plus_staff' in item['arms']]
        expected = coverage['expected']
    if args.pending:
        print(json.dumps(dict(expected=expected,recorded=expected-len(pending),
                              pending=pending),ensure_ascii=False))
        return
    if args.next:
        if not pending:
            print('已无待登记的观测轮次。')
            return
        args.case_id, args.repeat = pending[0]['case_id'], pending[0]['repeat']
    case = next((case for case in GOLD_CASES if case.case_id==args.case_id
                 and case.partition==args.partition and (not args.category or case.category in args.category)),None)
    if case is None or not 1<=args.repeat<=case.repeats:
        parser.error('案例编号或重复序号与当前数据分组不符')
    if site and case.category=='authorization':
        parser.error('权限场景请直接填写网关操作证据编号')
    if any(row['case_id']==case.case_id and row['repeat']==args.repeat for row in rows):
        parser.error('该案例和轮次已有记录，请使用 --next 继续')
    model_row = references.get((case.case_id,args.repeat))
    if replays and model_row is None:
        parser.error('当前案例和轮次没有完整的真实模型观测')
    path.parent.mkdir(parents=True,exist_ok=True)
    try:
        row = record_case(case,args.repeat,agent_observation=model_row,guided=args.guided,site=site)
        with path.open('a+b') as output:
            # Lock the journal only during validation and append.
            output.seek(0)
            msvcrt.locking(output.fileno(),msvcrt.LK_LOCK,1)
            try:
                existing = [json.loads(line) for line in output.read().decode('utf-8').splitlines()
                            if line.strip()]
                if any(saved.get('source')!=expected_source for saved in existing):
                    raise ValueError('请使用独立的工作人员观测文件')
                evaluate([*references.values(),*existing,row],partition=args.partition,categories=args.category)
                output.seek(0,os.SEEK_END)
                output.write((json.dumps(row,ensure_ascii=False)+'\n').encode('utf-8'))
                output.flush()
                os.fsync(output.fileno())
            finally:
                output.seek(0)
                msvcrt.locking(output.fileno(),msvcrt.LK_UNLCK,1)
    except (ValueError,EOFError,sqlite3.Error) as error:
        parser.error(str(error))
    print(f'已记录 {case.case_id} 第 {args.repeat} 次演练。')


if __name__=='__main__':
    main()
