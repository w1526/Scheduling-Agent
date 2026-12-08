"""Read a consistent site snapshot, then solve a hypothetical request in isolation."""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
import math
from time import monotonic
from uuid import uuid4

from ..agent.agent_contracts import field_value
from ..travel.auto_travel import required_pairs
from ..matching.engine import LANGUAGE_RULE_VERSION, RULE_VERSION, SCORE_VERSION, canonical, evaluate, timestamp
from ..planner.scheduling import OBJECTIVE_VERSION, require, solve, validate
from ..core.workflow_contracts import WorkflowError
from .diagnostics import diagnose


SCOPES = frozenset({'TARGET_ONLY', 'SITE_IMPACT'})
PATCH_FIELDS = frozenset({'start', 'latest_start', 'end', 'duration_minutes', 'worker_id'})
FORMAT_VERSION = 'coordination-simulation-7'


# 为标准化输入计算摘要。供 apply_hypothesis、simulate_request 调用。
def digest(value):
    return sha256(canonical(value).encode()).hexdigest()


# 在试算输入中应用假设条件。供 simulate_request、_apply_approved_change 调用。
def apply_hypothesis(entry, patch, now):
    data = entry['fit_input']
    task = data['task']
    window = task['time_window']
    start = field_value('start', patch.get('start', window['start']))
    end = field_value('end', patch.get('end', window['end']))
    duration = field_value('duration_minutes', patch.get('duration_minutes', task['duration_minutes']))
    require(start is not None and end is not None and duration is not None, '时间窗和时长均须明确')
    if 'latest_start' in patch:
        latest = field_value('latest_start', patch['latest_start'])
        require(latest is not None and timestamp(latest) >= timestamp(start), '最晚开始时间须覆盖最早开始')
        end = min(timestamp(end), timestamp(latest)+timedelta(minutes=duration)).isoformat()
    require(timestamp(end) > timestamp(now) and timestamp(start)+timedelta(minutes=duration) <= timestamp(end),
            '试算窗口须仍有效且能容纳完整服务')
    task.update(time_window=dict(start=start, end=end), duration_minutes=duration)
    if 'worker_id' in patch:
        worker_id = patch['worker_id']
        require(isinstance(worker_id, str) and worker_id in entry['expected_worker_ids'],
                '仅可在目标需求的现有候选域内限定护理人员')
        data['workers'] = [worker for worker in data['workers'] if worker['worker_id'] == worker_id]
        entry['expected_worker_ids'] = [worker_id]
    key = 'simulation-' + digest(data)[:24]
    data.update(request_id=key, snapshot_id=key)


class SimulationMixin:
    # 按操作标识读取试算回执。供 get_page 调用。
    def simulation_receipt(self, operation_id, actor):
        self.allow(actor, 'coordination_simulate')
        with self.connect() as db:
            row = db.execute('SELECT body FROM simulations WHERE actor=? AND operation_id=?',
                             (actor, operation_id)).fetchone()
            if row is None:
                raise WorkflowError('NOT_FOUND', '找不到试算回执', 404)
            return json.loads(row['body'])

    # 针对指定申请执行假设试算并记录可重用的结果。供 _execute_step 调用。
    def simulate_request(self, payload, actor, *, fence=None):
        self.allow(actor, 'coordination_simulate')
        require(isinstance(payload, dict) and not set(payload)-{
            'operation_id', 'submission_id', 'expected_request_version', 'scope', 'patch',
            'budget_seconds', 'max_nodes', 'backend', 'expected_revision'
        }, '试算参数不受支持')
        operation_id = payload.get('operation_id')
        require(isinstance(operation_id, str) and 0 < len(operation_id.strip()) <= 160, '试算操作编号必填')
        require(type(payload.get('expected_request_version')) is int, '需求版本必填')
        scope = payload.get('scope', 'TARGET_ONLY')
        patch = payload.get('patch', {})
        budget = payload.get('budget_seconds', 2)
        nodes = payload.get('max_nodes', 50_000)
        backend = payload.get('backend', 'EXACT_GRID')
        require(isinstance(scope, str) and scope in SCOPES, '试算范围无效')
        require(isinstance(patch, dict) and set(patch) <= PATCH_FIELDS, '该字段不允许自动试算调整')
        require(type(budget) in (int, float) and 0 <= budget <= 10 and math.isfinite(budget), '试算时限无效')
        require(type(nodes) is int and 0 <= nodes <= 100_000, '试算搜索上限无效')
        require(backend in ('EXACT_GRID', 'CP_SAT'), '试算算法无效')
        submission_id = payload.get('submission_id')
        require(isinstance(submission_id, str) and bool(submission_id), '请选择已审核需求')
        operation_hash = digest(payload)

        # 核对操作摘要并读取已完成的同次试算。供 simulate_request 调用。
        def receipt(db):
            saved = db.execute('SELECT operation_hash,body FROM simulations WHERE actor=? AND operation_id=?',
                               (actor, operation_id)).fetchone()
            if saved is None:
                return None
            if saved['operation_hash'] != operation_hash:
                raise WorkflowError('IDEMPOTENCY_CONFLICT', '操作编号已绑定其他试算输入')
            return json.loads(saved['body'])

        with self.connect() as db:
            db.execute('BEGIN')
            saved = receipt(db)
            if saved is not None:
                return saved
            record = self._simulation_submission(db, submission_id, payload['expected_request_version'])
            state = db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
            require(state is not None, '请先初始化站点资料')
            revision, snapshot, now = self.context(db)
            if payload.get('expected_revision', revision) != revision:
                raise WorkflowError('VERSION_CONFLICT', '站点快照已更新')
            task_id = record['entity_id']
            target = next((entry for entry in snapshot['tasks'] if entry['fit_input']['task']['task_id'] == task_id), None)
            require(target is not None and not target.get('closed'), '需求已收尾或缺少任务')
            locked = [json.loads(row['body']) for row in db.execute(
                """SELECT body FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED')
                   ORDER BY id""")]
            active_overrun = False
            try:
                self.check_active_release(db)
            except WorkflowError as error:
                if error.code != 'ACTIVE_SERVICE_REVIEW_REQUIRED':
                    raise
                active_overrun = True

        simulated = deepcopy(snapshot)
        locked_tasks = {a['task_id'] for a in locked}
        for entry in simulated['tasks']:
            tid = entry['fit_input']['task']['task_id']
            if tid == task_id:
                if patch:
                    apply_hypothesis(entry, patch, now)
            elif scope == 'TARGET_ONLY' and tid not in locked_tasks:
                entry['closed'] = True
        task = target['fit_input']['task']
        snapshot_hash, patch_hash = digest(dict(snapshot=snapshot, locked=locked)), digest(patch)
        input_hash = digest(dict(snapshot_hash=snapshot_hash, patch_hash=patch_hash, scope=scope, as_of=now,
                                 request_version=record['version'], task_id=task_id, backend=backend,
                                 objective_version=OBJECTIVE_VERSION, rules=[RULE_VERSION, LANGUAGE_RULE_VERSION, SCORE_VERSION],
                                 budget_seconds=budget, max_nodes=nodes, format_version=FORMAT_VERSION))
        with self.connect() as db:
            cached = db.execute("""SELECT body FROM simulations WHERE actor=? AND input_hash=?
                                   AND julianday(expires_at)>julianday(?) ORDER BY rowid DESC LIMIT 1""",
                                (actor, input_hash, now)).fetchone()
        result = json.loads(cached['body']) if cached else self._run_simulation(
            simulated, locked, now, task_id, scope, backend, budget, nodes, active_overrun)
        result.update(id='simulation-'+uuid4().hex, operation_id=operation_id, submission_id=submission_id,
                      task_id=task_id, request_version=record['version'], plan_version=task['plan_version'],
                      revision=revision, as_of=now, scope=scope, backend=backend, input_hash=input_hash,
                      snapshot_hash=snapshot_hash, patch_hash=patch_hash, patch=patch,
                      expires_at=(timestamp(now)+timedelta(minutes=10)).isoformat(), reserved=False,
                      requires_user_confirmation=bool(patch))
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if fence is not None:
                fence(db)
            saved = receipt(db)
            if saved is not None:
                return saved
            self._simulation_submission(db, submission_id, record['version'])
            live = db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
            if live != state or timestamp(result['expires_at']) <= timestamp(self.now()):
                raise WorkflowError('VERSION_CONFLICT', '试算期间站点资料已更新或试算已过期')
            db.execute('INSERT INTO simulations VALUES(?,?,?,?,?,?,?)',
                       (result['id'], actor, operation_id, operation_hash, input_hash, result['expires_at'], canonical(result)))
            self.audit(db, actor, 'coordination_simulation', {key: result[key] for key in (
                'id', 'task_id', 'request_version', 'code', 'scope', 'input_hash')})
        return result

    # 读取供试算使用的需求申请。供 simulate_request、coordination_request_context 调用。
    def _simulation_submission(self, db, submission_id, version):
        row = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'", (submission_id,)).fetchone()
        if row is None:
            raise WorkflowError('NOT_FOUND', '找不到需求', 404)
        record = json.loads(row['body'])
        if record['status'] != 'APPROVED' or record['version'] != version:
            raise WorkflowError('VERSION_CONFLICT', '仅可试算当前已审核且未锁定的版本')
        if db.execute("""SELECT 1 FROM assignments WHERE task_id=? AND
                          status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED')""",
                      (record['entity_id'],)).fetchone():
            raise WorkflowError('REQUEST_LOCKED', '需求已有正式安排，请转人工复核')
        return record

    # 在试算快照上评估匹配、排班及未排上原因。供 simulate_request 调用。
    @staticmethod
    def _run_simulation(snapshot, locked, now, target_id, scope, backend, budget, nodes, active_overrun):
        result = dict(code='SEARCH_LIMIT', solver_status='UNKNOWN', search_complete=False, assignments=[],
                      competing_assignments=[], missing_routes=[], reason_codes=[])
        if scope == 'SITE_IMPACT':
            result['site_impact'] = dict(solver_status='NOT_RUN', search_complete=False,
                                         target_selected=None, assigned_count=0, candidate_count=0)
        if not budget or not nodes:
            return result
        if active_overrun:
            return dict(result, code='DATA_REQUIRED', reason_codes=['ACTIVE_SERVICE_REVIEW_REQUIRED'])
        deadline = monotonic() + budget
        pairs = required_pairs(snapshot, [dict(a, status='COMMITTED') for a in locked], now)
        missing = sorted((src, dst) for src, dst in pairs if snapshot['travel'].get(src, {}).get(dst) is None)
        if missing:
            return dict(result, code='DATA_REQUIRED', missing_routes=[list(pair) for pair in missing],
                        reason_codes=['TRAVEL_DATA_MISSING'])
        fits = {entry['fit_input']['task']['task_id']: evaluate(entry['fit_input'])
                for entry in snapshot['tasks'] if not entry.get('closed')}
        fixed = validate(snapshot, [], locked, now)
        if not fixed['valid']:
            return dict(result, code='DATA_REQUIRED', reason_codes=sorted({
                check['code'] for check in fixed['checks'] if check['status'] != 'PASS'}))
        global_result = None
        left = deadline - monotonic()
        if left <= 0:
            return result
        if scope == 'SITE_IMPACT':
            global_result = solve(snapshot, fits, locked, now, budget_seconds=left, max_nodes=nodes, backend=backend,
                                  alternative_task_id=target_id)
            selected = [assignment['task_id'] for assignment in global_result['assignments']]
            require(not selected or global_result['validation']['valid'], '全站试算结果未通过独立校验')
            result['global_selected_task_ids'] = selected
            has_plan = global_result['solver_status'] in ('OPTIMAL','FEASIBLE')
            result['site_impact'] = dict(solver_status=global_result['solver_status'],
                                         search_complete=global_result['search_complete'],
                                         target_selected=target_id in selected if has_plan else None,
                                         assigned_count=len(selected), candidate_count=global_result.get('candidate_count',0))
            left, nodes = deadline-monotonic(), nodes-global_result.get('nodes', 0)
        if global_result and any(a['task_id']==target_id for a in global_result['assignments']):
            solved = global_result
        elif global_result and global_result.get('target_alternative'):
            alternative = global_result['target_alternative']
            alternative_ids = {assignment['task_id'] for assignment in alternative}
            result['site_alternative'] = dict(assigned_count=len(alternative),
                                              omitted_task_ids=sorted(set(selected)-alternative_ids))
            solved = dict(assignments=alternative, solver_status='FEASIBLE', search_complete=False,
                          unassigned=[], model_scope=global_result['model_scope'])
        elif left > 0 and nodes > 0:
            solved = solve(snapshot, fits, locked, now, budget_seconds=left, max_nodes=nodes, backend=backend,
                           required_task_id=target_id)
        else:
            return result
        choices = solved['assignments']
        if choices:
            require(validate(snapshot, choices, locked, now)['valid'], '试算结果未通过独立校验')
        return dict(result, code=diagnose(target_id, solved, target_fit=fits[target_id], missing_routes=[],
                                          global_result=global_result),
                    solver_status=solved['solver_status'], search_complete=solved['search_complete'],
                    assignments=[a for a in choices if a['task_id']==target_id],
                    competing_assignments=[a for a in choices if a['task_id']!=target_id],
                    global_selected_task_ids=result.get('global_selected_task_ids', []),
                    model_scope=solved.get('model_scope'), reason_codes=next(
                        (item['reasons'] for item in solved['unassigned'] if item['task_id']==target_id), []))
