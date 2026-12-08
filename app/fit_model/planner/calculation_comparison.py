"""Explain changes between immutable fit calculations and optional formal proposals."""

from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4

from ..matching.engine import canonical, feedback_mode, history, timestamp
from .scheduling import require
from ..core.workflow_contracts import WorkflowError


# 提取运行结果中的候选人情况。供 compare_calculations.operation 调用。
def _candidates(result):
    return {(role['role_id'], row['worker_id']): dict(admission=group.upper(), scores=row.get('scores'),
                                                     sample_counts=row.get('sample_counts'),
                                                     reason_codes=row.get('reason_codes', []))
            for role in result.get('roles', [])
            for group in ('independent', 'supervised', 'pending', 'blocked') for row in role.get(group, [])}


# 按匹配输入提取有效证据。供 compare_calculations.operation 调用。
def _effective_evidence(data, candidates):
    """Use the same eligibility rules as fit evaluation, including proxy selection."""
    task, at = data['task'], timestamp(data['as_of'])
    eligible_workers = {wid for (_, wid), item in candidates.items() if item['scores'] is not None}
    mode = feedback_mode(task, at)
    effective = {}
    for worker in data['workers']:
        if worker['worker_id'] not in eligible_workers:
            continue
        for kind in ('feedback', 'fulfillment'):
            for record in history(data.get(kind, []), task, worker, at, kind):
                source = record.get('source')
                if kind == 'feedback' and source not in ('WORKER', mode):
                    continue
                key = kind, record.get('sequence_id', record['service_id']), source or ''
                effective[key] = dict(kind=kind, sequence=key[1], source=source,
                                      version=record['version'], evidence_ref=record['evidence_ref'],
                                      worker_id=record['worker_id'], occurred_at=record['occurred_at'])
    return effective


# 对照两次计算所依据的证据变化。供 compare_calculations.operation 调用。
def _evidence_changes(before, after, before_data, after_data):
    at = timestamp(after_data['as_of'])
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if new is not None:
            code = 'REVISED' if old else 'ADDED'
        else:
            versions = [r for r in after_data.get(key[0], []) if
                        r.get('sequence_id', r.get('service_id')) == key[1] and
                        (r.get('source') or '') == key[2] and type(r.get('version')) is int]
            # 供 max 按版本号选出最新记录。
            latest = max(versions, key=lambda r: r['version'], default={})
            if latest.get('status') == 'REVOKED':
                code = 'REVOKED'
            elif latest.get('version', 0) > old['version']:
                code = 'REVISED_OUT'
            elif timestamp(old['occurred_at']) < at - timedelta(days=90):
                code = 'OUTSIDE_HISTORY_WINDOW'
            else:
                code = 'NO_LONGER_ELIGIBLE'
        changes.append(dict(code=code, before=old, after=new))
    previous_at = timestamp(before_data['as_of'])
    expired = []
    if previous_at < at:
        for worker in after_data['workers']:
            for certificate in worker.get('certificates', []):
                until = certificate.get('valid_until')
                if certificate.get('status') == 'VERIFIED' and until and previous_at < timestamp(until) <= at:
                    expired.append(dict(worker_id=worker['worker_id'], evidence_ref=certificate.get('evidence_ref'),
                                        valid_until=until))
    return changes, expired


class CalculationComparisonMixin:
    # 列出可对照的计算批次及关联排班建议。供 get_page 调用。
    def calculation_runs(self, task_id, actor):
        self.allow(actor, 'read')
        with self.connect() as db:
            proposal_ids = {}
            for row in db.execute("""SELECT p.id, e.value AS entry FROM proposals p,
                                     json_each(p.body,'$.snapshot.tasks') e
                                     WHERE json_extract(e.value,'$.fit_input.task.task_id')=?
                                     ORDER BY p.rowid DESC LIMIT 50""", (task_id,)):
                data = json.loads(row['entry'])['fit_input']
                run_id = 'fit-' + sha256(canonical(data).encode()).hexdigest()[:24]
                proposal_ids.setdefault(run_id, row['id'])
            rows = db.execute("""SELECT output_json FROM runs WHERE json_extract(output_json,'$.task.task_id')=?
                                 ORDER BY julianday(json_extract(output_json,'$.as_of')) DESC,rowid DESC LIMIT 50""",
                              (task_id,))
            keys = ('run_id', 'as_of', 'rule_version', 'score_version')
            return [dict({key: result.get(key) for key in keys}, proposal_id=proposal_ids.get(result['run_id'])) for result in
                    (json.loads(row['output_json']) for row in rows)]

    # 对照两次匹配计算和可选排班结果并保存差异。在 workflow_routes 中注册为路由目标。
    def compare_calculations(self, payload, actor):
        # 在数据库事务内对照两次匹配计算和可选排班结果并保存差异。供 compare_calculations 在写事务中执行。
        def operation(db):
            # 读取指定一侧的运行输入与输出。供 compare_calculations.operation 调用。
            def load(side):
                row = db.execute('SELECT * FROM runs WHERE run_id=?', (payload.get(side+'_run_id'),)).fetchone()
                require(row is not None, '请选择已保存的计算')
                return json.loads(row['input_json']), json.loads(row['output_json'])

            old_data, old_result = load('before')
            new_data, new_result = load('after')
            task_id = old_data['task']['task_id']
            require(task_id == new_data['task']['task_id'], '只能对比同一任务的计算')
            require(timestamp(old_data['as_of']) <= timestamp(new_data['as_of']), '对比时间须按先后选择')
            old_candidates, new_candidates = _candidates(old_result), _candidates(new_result)
            candidates = [dict(role_id=role, worker_id=wid,
                               before=old_candidates.get((role, wid)), after=new_candidates.get((role, wid)))
                          for role, wid in sorted(old_candidates.keys() | new_candidates.keys())
                          if old_candidates.get((role, wid)) != new_candidates.get((role, wid))]
            old_evidence = _effective_evidence(old_data, old_candidates)
            new_evidence = _effective_evidence(new_data, new_candidates)
            evidence_changes, expirations = _evidence_changes(old_evidence, new_evidence, old_data, new_data)

            # 读取指定一侧关联的排班建议。供 compare_calculations.operation 调用。
            def schedule(side, data):
                proposal_id = payload.get(side+'_proposal_id')
                if not proposal_id:
                    return None
                row = db.execute('SELECT body,result FROM proposals WHERE id=?', (proposal_id,)).fetchone()
                require(row, '排班方案不存在')
                snapshot = json.loads(row['body'])['snapshot']
                matched = any(e['fit_input']['task']['task_id'] == task_id and e['fit_input'] == data
                              for e in snapshot['tasks'])
                require(matched, '方案与所选计算使用的输入不一致')
                proposal = json.loads(row['result'])
                return dict(proposal_id=proposal_id, backend=proposal['backend'], status=proposal['solver_status'],
                            search_complete=proposal['search_complete'], coverage=proposal['coverage_status'],
                            assignments=[a for a in proposal['assignments'] if a['task_id'] == task_id])

            before_schedule, after_schedule = schedule('before', old_data), schedule('after', new_data)
            require(bool(before_schedule) == bool(after_schedule), '请同时选择两次排班方案')

            # 整理单侧运行的版本和结果摘要。供 compare_calculations.operation 调用。
            def summary(data, result, effective):
                return dict(run_id=result['run_id'], input_hash=result['input_hash'], as_of=data['as_of'],
                            plan_version=data['task']['plan_version'], rule_version=result['rule_version'],
                            score_version=result['score_version'], effective_evidence=list(effective.values()))

            comparison = dict(id='comparison-'+uuid4().hex, task_id=task_id, created_at=self.now(),
                              before=summary(old_data, old_result, old_evidence),
                              after=summary(new_data, new_result, new_evidence), candidates=candidates,
                              evidence_changes=evidence_changes, certificate_expirations=expirations,
                              schedule=dict(before=before_schedule, after=after_schedule))
            db.execute('INSERT INTO calculation_comparisons VALUES(?,?,?,?,?)',
                       (comparison['id'], task_id, old_result['run_id'], new_result['run_id'], canonical(comparison)))
            return comparison
        return self.mutate('calculation_compare', payload, actor, operation)

    # 按编号读取已保存的计算对照结果。供 get_page 调用。
    def calculation_comparison(self, comparison_id, actor):
        self.allow(actor, 'read')
        with self.connect() as db:
            row = db.execute('SELECT body FROM calculation_comparisons WHERE id=?', (comparison_id,)).fetchone()
            if row is None:
                raise WorkflowError('NOT_FOUND', '找不到计算对比记录', 404)
            return json.loads(row['body'])
