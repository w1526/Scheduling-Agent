"""Preview record ages for retention review without exporting record contents."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

from .backup import PROJECT


# 生成从有效 JSON 列提取时间的查询表达式。在模块初始化时为 inventory 构造盘点用的时间表达式。
def json_time(column, key):
    return f"CASE WHEN json_valid({column}) THEN json_extract({column}, '$.{key}') END"


# SQL expressions and table names below are fixed for the supported schema.
BUSINESS_GROUPS = {
    'originals': {
        'agent_messages': ('agent_messages', json_time('body', 'sent_at'), 'sent_at'),
        'redaction_mappings': ('agent_message_privacy AS privacy LEFT JOIN agent_messages AS message '
                               'ON message.id=privacy.message_id', json_time('message.body', 'sent_at'), 'source_sent_at'),
        'coordination_answers': ('coordination_answers', json_time('body', 'received_at'), 'received_at'),
    },
    'evidence': {
        'feedback_submissions': ('feedback_submissions', json_time('body', 'recorded_at'), 'recorded_at'),
        'evidence': ('evidence', json_time('body', 'occurred_at'), 'occurred_at'),
    },
    'operations': {
        'workflow_audit': ('workflow_audit', 'at', 'at'),
        'model_calls': ('model_calls', 'created_at', 'created_at'),
        'tool_operations': ('tool_operations', 'created_at', 'created_at'),
        'simulations': ('simulations', json_time('body', 'as_of'), 'as_of'),
        'notification_receipts': ('notification_receipts', 'at', 'at'),
    },
}
CHECKPOINT_TABLES = ('checkpoints', 'writes')
OPEN_CASES = "SELECT id FROM coordination_cases WHERE status<>'CLOSED'"
OPEN_QUESTIONS = f'SELECT id FROM coordination_questions WHERE case_id IN ({OPEN_CASES})'
OPEN_SESSIONS = """SELECT id FROM agent_sessions WHERE status IN ('DRAFT','PROCESSING')
                    OR (status='SUBMITTED' AND json_extract(CASE WHEN json_valid(body) THEN body END,'$.submission_id')
                        IN (SELECT id FROM intake_submissions WHERE status IN ('PENDING','RETURNED')))"""
CASE_COLUMNS = {'coordination_cases':{'id','status'}}
QUESTION_COLUMNS = {**CASE_COLUMNS,'coordination_questions':{'id','case_id'}}
SESSION_COLUMNS = {'agent_sessions':{'id','status','body'},'intake_submissions':{'id','status'}}
OPEN_WORK_LINKS = {
    'agent_messages': ({**SESSION_COLUMNS,'agent_messages':{'session_id'}},f'session_id IN ({OPEN_SESSIONS})'),
    'redaction_mappings': ({**SESSION_COLUMNS,'agent_messages':{'session_id'}},f'message.session_id IN ({OPEN_SESSIONS})'),
    'coordination_answers': ({**QUESTION_COLUMNS,'coordination_answers':{'question_id'}},
                             f'question_id IN ({OPEN_QUESTIONS})'),
    'model_calls': ({**CASE_COLUMNS,'model_calls':{'case_id'}},f'case_id IN ({OPEN_CASES})'),
    'tool_operations': ({**CASE_COLUMNS,'tool_operations':{'case_id'}},f'case_id IN ({OPEN_CASES})'),
    'notification_receipts': ({**QUESTION_COLUMNS,'notification_receipts':{'message_id','evidence_ref'}},
                              f'(message_id IN ({OPEN_QUESTIONS}) OR evidence_ref IN ({OPEN_CASES}))'),
    'simulations': ({'coordination_cases':{'status','body'},'simulations':{'id'}},"""id IN (
        SELECT refs.value FROM coordination_cases AS c,
            json_each(CASE WHEN json_valid(c.body) THEN c.body END,'$.attempted_simulation_ids') AS refs
        WHERE c.status<>'CLOSED')"""),
}


# 以只读方式打开待盘点数据库。供 inventory 调用。
def open_inventory(path):
    path = Path(path).resolve()
    if not path.is_relative_to(PROJECT) or not path.is_file():
        raise ValueError('须指定项目内已存在的 SQLite 文件')
    return closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True))


# 按类别统计留存记录及期限影响。供 retention.main 调用。
def inventory(business, checkpoint=None, *, as_of, policies=None):
    if as_of.utcoffset() is None:
        raise ValueError('核对时点须带时区')
    policies = policies or {}
    if not set(policies) <= set(BUSINESS_GROUPS) or any(
            type(days) is not int or not 1 <= days <= 36500 for days in policies.values()):
        raise ValueError('留存预览期限须为 1 至 36500 天，并使用报告支持的类别')

    as_of = as_of.astimezone(timezone.utc)
    groups = {}
    with open_inventory(business) as db:
        db.execute('BEGIN')
        tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if 'workflow_state' not in tables:
            raise ValueError('所选文件不包含站点业务表')
        linked_columns = {table for dependencies,_ in OPEN_WORK_LINKS.values() for table in dependencies}
        columns = {table:{row[1] for row in db.execute(f'PRAGMA table_info({table})')}
                   for table in linked_columns & tables}
        for category, entries in BUSINESS_GROUPS.items():
            days = policies.get(category)
            cutoff = (as_of-timedelta(days=days)).isoformat() if days is not None else None
            rows = {}
            for name, (source, date_expression, basis) in entries.items():
                needed = {'agent_message_privacy', 'agent_messages'} if name=='redaction_mappings' else {name}
                if not needed <= tables:
                    rows[name] = {'available': False}
                    continue
                dependencies, link = OPEN_WORK_LINKS.get(name,({},None))
                has_links = link is not None and all(keys<=columns.get(table,set()) for table,keys in dependencies.items())
                link_expression = link if has_links else 'NULL'
                total, dated, first, last, older, linked, linked_older = db.execute(f'''
                    SELECT count(*), count(ts), date(min(ts)), date(max(ts)),
                           count(CASE WHEN ts < julianday(?) THEN 1 END), count(CASE WHEN linked THEN 1 END),
                           count(CASE WHEN linked AND ts < julianday(?) THEN 1 END)
                    FROM (SELECT CASE WHEN stamp GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
                                     THEN julianday(stamp) END AS ts, linked
                          FROM (SELECT {date_expression} AS stamp, {link_expression} AS linked FROM {source}))
                ''', (cutoff,cutoff)).fetchone()
                rows[name] = dict(available=True, total=total, date_unknown=total-dated, date_basis=basis,
                                  oldest_utc_date=first, newest_utc_date=last,
                                  older_than_cutoff=older if cutoff is not None else None,
                                  linked_to_open_work=linked if has_links else None,
                                  older_linked_to_open_work=linked_older if has_links and cutoff is not None else None)
            groups[category] = dict(days=days, cutoff_utc=cutoff, records=rows)
        nonclosed_cases = (db.execute("SELECT count(*) FROM coordination_cases WHERE status<>'CLOSED'").fetchone()[0]
                           if 'coordination_cases' in tables else None)
    checkpoint_rows = None
    if checkpoint is not None:
        with open_inventory(checkpoint) as db:
            db.execute('BEGIN')
            tables = {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if 'checkpoints' not in tables:
                raise ValueError('所选文件不包含 LangGraph 检查点表')
            checkpoint_rows = {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                               for table in CHECKPOINT_TABLES if table in tables}
    return dict(as_of_utc=as_of.isoformat(), status='REVIEW_ONLY', groups=groups,
                nonclosed_coordination_cases=nonclosed_cases,
                checkpoint_row_counts=checkpoint_rows)


# 执行留存盘点并输出预览。由本模块的命令行入口调用。
def main():
    parser = argparse.ArgumentParser(description='按类别统计留存记录并预览期限影响。')
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--checkpoint', type=Path)
    parser.add_argument('--as-of', type=datetime.fromisoformat, default=None)
    parser.add_argument('--older-than', action='append', default=[], metavar='CATEGORY=DAYS',
                        help='可重复指定 originals、evidence 或 operations 的预览期限')
    args = parser.parse_args()
    try:
        policies = {}
        for item in args.older_than:
            category, sep, days = item.partition('=')
            if not sep or category in policies:
                raise ValueError('期限使用 CATEGORY=DAYS，每个类别仅指定一次')
            policies[category] = int(days)
        report = inventory(args.db, args.checkpoint, as_of=args.as_of or datetime.now(timezone.utc), policies=policies)
    except (OSError, OverflowError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'留存预览未完成：{error}\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__=='__main__':
    main()
