"""Back up business and checkpoint databases together and restore a verified isolated copy."""

import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
from shutil import copyfile
import sqlite3
from uuid import uuid4


PROJECT = Path(__file__).resolve().parents[3]
BUSINESS_TABLES = ('workflow_state','intake_submissions','request_versions','request_changes','proposals',
                   'confirmations','assignments','services','service_events','feedback_submissions','evidence',
                   'coordination_cases','coordination_questions','coordination_answers','notification_receipts','workflow_audit')
DATABASE_TABLES = {'business':BUSINESS_TABLES, 'checkpoints':('checkpoints','writes')}
DATABASE_MARKERS = {'business':'workflow_state','checkpoints':'checkpoints'}


# 列出指定数据库中的表名。供 _database_summary、preview_restore 调用。
def _table_names(db, schema='main'):
    return {name for name, in db.execute(f"SELECT name FROM {schema}.sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


# 统计备份或恢复校验所需的数据库摘要。供 backup_coordination、_verify_archive 调用。
def _database_summary(db, kind):
    if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
        raise ValueError(f'{kind} 数据库未通过完整性校验')
    tables = _table_names(db)
    if DATABASE_MARKERS[kind] not in tables:
        raise ValueError(f'{kind} 数据库类型不符')
    return dict(table_count=len(tables),key_rows={table:db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in DATABASE_TABLES[kind] if table in tables})


# 检查输出目录是否可用于独立备份或恢复。供 backup_coordination、restore_coordination 调用。
def isolated_output(path):
    output = Path(path).resolve()
    for directory in (PROJECT / 'audit', PROJECT / 'app' / 'artifacts'):
        allowed = directory.resolve()
        if allowed.is_relative_to(PROJECT) and output.is_relative_to(allowed):
            return output
    raise ValueError('输出目录须位于项目 audit 或 app/artifacts 内')


# 成套备份业务库和协调检查点并生成清单。供 backup.main 调用。
def backup_coordination(business, checkpoints, output):
    sources = {'business': Path(business).resolve(), 'checkpoints': Path(checkpoints).resolve()}
    output = isolated_output(output)
    if len(set(sources.values())) != len(sources):
        raise ValueError('业务库与检查点库须为两个文件')
    for source in sources.values():
        if not source.is_relative_to(PROJECT) or not source.is_file():
            raise ValueError('必须指定项目内已经存在的业务库和检查点库')

    created = datetime.now(timezone.utc)
    batch_id = f"coordination-{created:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    batch = output / batch_id
    batch.mkdir(parents=True)
    files = {kind: batch / (kind + '.sqlite3') for kind in sources}
    manifest_path = batch / 'manifest.json'
    manifest = dict(batch_id=batch_id, created_at=created.isoformat(), databases={})
    try:
        with ExitStack() as locks:
            for source in sorted(sources.values()):
                lock = locks.enter_context(closing(sqlite3.connect(source.as_uri() + '?mode=rw', uri=True, timeout=2)))
                lock.execute('BEGIN IMMEDIATE')
            for kind, source in sources.items():
                destination = files[kind]
                with (closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original,
                      closing(sqlite3.connect(destination)) as copy):
                    original.backup(copy)
                    inventory = _database_summary(copy,kind)
                with destination.open('rb') as data:
                    digest = file_digest(data, 'sha256').hexdigest()
                manifest['databases'][kind] = dict(file=destination.name, sha256=digest,
                    source=source.relative_to(PROJECT).as_posix(), integrity='ok', inventory=inventory)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    except (OSError, sqlite3.Error, ValueError):
        for created_file in (manifest_path, *files.values()):
            created_file.unlink(missing_ok=True)
        batch.rmdir()
        raise
    return manifest_path


# 读取并检查备份批次清单。供 restore_coordination、preview_restore 调用。
def _read_batch(manifest_path):
    manifest_path = Path(manifest_path).resolve()
    if not manifest_path.is_relative_to(PROJECT) or manifest_path.name != 'manifest.json':
        raise ValueError('必须指定项目内的备份清单 manifest.json')
    batch = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or manifest.get('batch_id') != batch.name:
        raise ValueError('备份批次与清单不一致')
    databases = manifest.get('databases')
    if not isinstance(databases, dict) or set(databases) != {'business', 'checkpoints'}:
        raise ValueError('清单须同时包含业务库与检查点库')
    sources = {}
    for kind,entry in databases.items():
        source = batch/f'{kind}.sqlite3'
        if (not isinstance(entry,dict) or entry.get('file')!=source.name or entry.get('integrity')!='ok'
                or source.resolve()!=source or not source.is_file()):
            raise ValueError(f'{kind} 备份的文件或完整性声明无效')
        sources[kind] = source,entry
    return manifest,sources


# 通过摘要和数据库内容核对备份文件。供 restore_coordination、preview_restore 调用。
def _verify_archive(path, kind, entry):
    with path.open('rb') as stream:
        if file_digest(stream,'sha256').hexdigest()!=entry.get('sha256'):
            raise ValueError(f'{kind} 备份 SHA-256 不匹配')
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        summary = _database_summary(db,kind)
    if 'inventory' in entry and entry['inventory']!=summary:
        raise ValueError(f'{kind} 备份的记录数量与清单不一致')


# 将通过验证的备份恢复到独立目录。供 backup.main 调用。
def restore_coordination(manifest_path, output):
    output = isolated_output(output)
    if output.exists():
        raise ValueError('恢复须使用新的隔离目录')
    _,sources = _read_batch(manifest_path)

    staging = output.with_name(f'.restore-{uuid4().hex}')
    file_names = {'business': 'business.sqlite3', 'checkpoints': 'business-checkpoints.sqlite3'}
    staging.mkdir(parents=True)
    try:
        for kind, name in file_names.items():
            source,entry = sources[kind]
            dest = staging / name
            copyfile(source, dest)
            _verify_archive(dest,kind,entry)
        if output.exists():
            raise ValueError('恢复须使用新的隔离目录')
        staging.rename(output)
    finally:
        if staging.is_dir():
            for name in file_names.values():
                (staging / name).unlink(missing_ok=True)
            staging.rmdir()
    return output


# 比较备份与当前数据以预览恢复影响。供 backup.main 调用。
def preview_restore(manifest_path,current):
    """Compare a validated backup against a consistent, read-only current business snapshot."""
    manifest,sources = _read_batch(manifest_path)
    for kind,(path,entry) in sources.items():
        _verify_archive(path,kind,entry)
    current = Path(current).resolve()
    if not current.is_relative_to(PROJECT) or not current.is_file():
        raise ValueError('须指定项目内已存在的当前业务库')
    archived,_ = sources['business']
    result = {}
    audit_range = None
    with closing(sqlite3.connect(current.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('ATTACH DATABASE ? AS archived',(archived.as_uri()+'?mode=ro&immutable=1',))
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        current_tables,archived_tables = (_table_names(db,schema) for schema in ('main','archived'))
        if 'workflow_state' not in current_tables:
            raise ValueError('所选当前文件不包含站点业务表')
        sites = [db.execute(f"SELECT json_extract(snapshot,'$.site_id') FROM {schema}.workflow_state WHERE id=1").fetchone()
                 for schema in ('main','archived')]
        if not sites[0] or not sites[0][0] or sites[0]!=sites[1]:
            raise ValueError('当前业务库与备份须属于同一站点')
        for table in BUSINESS_TABLES:
            if table not in current_tables|archived_tables:
                continue
            counts = [db.execute(f'SELECT count(*) FROM {schema}.{table}').fetchone()[0] if table in tables else None
                      for schema,tables in (('main',current_tables),('archived',archived_tables))]
            entry = dict(current_rows=counts[0],backup_rows=counts[1],current_only_or_changed=None)
            result[table] = entry
            if None in counts:
                entry['current_only_or_changed'] = counts[0] or 0
                continue
            columns = [[row[1] for row in db.execute(f'PRAGMA {schema}.table_info({table})')]
                       for schema in ('main','archived')]
            if columns[0]!=columns[1]:
                continue
            difference = f'SELECT * FROM main.{table} EXCEPT SELECT * FROM archived.{table}'
            entry['current_only_or_changed'] = db.execute(f'SELECT count(*) FROM ({difference})').fetchone()[0]
            if table=='workflow_audit' and 'at' in columns[0]:
                oldest,newest = db.execute(f"""SELECT strftime('%Y-%m-%dT%H:%M:%fZ',min(julianday(at))),
                    strftime('%Y-%m-%dT%H:%M:%fZ',max(julianday(at))) FROM ({difference})""").fetchone()
                audit_range = dict(first_utc=oldest,last_utc=newest)
    return dict(status='REVIEW_ONLY',batch_id=manifest['batch_id'],backup_created_at=manifest.get('created_at'),
                current_audit_date_range=audit_range,tables=result)


# 解析命令行参数并执行备份、预览或恢复。由本模块的命令行入口调用。
def main():
    parser = argparse.ArgumentParser(description='停机备份双库，或校验后恢复到新的隔离目录。')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--db', type=Path)
    mode.add_argument('--restore-manifest', type=Path)
    mode.add_argument('--preview-manifest', type=Path)
    parser.add_argument('--checkpoint', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--current-db', type=Path)
    args = parser.parse_args()
    if bool(args.checkpoint) != bool(args.db):
        parser.error('--checkpoint 必须与 --db 一起使用')
    if args.preview_manifest:
        if not args.current_db or args.output:
            parser.error('预览只需 --preview-manifest 与 --current-db')
    elif not args.output or args.current_db:
        parser.error('备份或恢复须指定 --output')
    try:
        if args.preview_manifest:
            print(json.dumps(preview_restore(args.preview_manifest,args.current_db),ensure_ascii=False,indent=2))
        elif args.restore_manifest:
            print(restore_coordination(args.restore_manifest, args.output))
        else:
            print(backup_coordination(args.db, args.checkpoint, args.output))
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f'备份或恢复未完成：{error}\n')


if __name__ == '__main__':
    main()
