"""Draft, submit, review and withdraw a version-bound change to an unlocked request."""

from copy import deepcopy
from datetime import timedelta
import json
from uuid import uuid4

from ..matching.engine import InputError, canonical, feedback_mode, timestamp
from ..matching.care_skills import item_requirements, reviewed_service_type, walking_clarifications, walking_languages
from ..admission.intake import SERVICE_TYPES, evidence, integer, lines, text
from ..admission.intake_preferences import reviewed_preferences
from ..matching.languages import split_requirements
from ..admission.quote_workflow import quote_terms
from ..planner.scheduling import require
from ..core.workflow_contracts import WorkflowError
from .simulation import PATCH_FIELDS, apply_hypothesis

SERVICE_CHANGE_FIELDS = frozenset({'worker_count', 'items', 'location', 'service_type',
                                   'professional_requirements', 'language_requirements', 'verified_preferences'})
MANUAL_CHANGE_FIELDS = PATCH_FIELDS | SERVICE_CHANGE_FIELDS | {'quote'}


class RequestChangesMixin:
    # 读取变更涉及的申请、版本和快照任务。供 request_change_overview、_open_coordination_question 调用。
    def _change_target(self, db, submission_id, version):
        require(isinstance(submission_id, str) and type(version) is int, '需求编号和版本必填')
        submission = self._simulation_submission(db, submission_id, version)
        revision, snapshot = self.state(db)
        entry = next((entry for entry in snapshot['tasks'] if
                      entry['fit_input']['task']['task_id'] == submission['entity_id']), None)
        require(entry is not None and not entry.get('closed'), '该需求已收尾')
        return submission, revision, snapshot, entry

    # 验证变更发起人身份及其代理资格。供 _load_change、request_change_state 调用。
    def _check_change_owner(self, db, submission, task, actor, payload=None):
        account = self.account(actor, db=db)
        if account and account['role'] == 'FAMILY':
            if submission.get('owner_account_id') != actor:
                raise WorkflowError('FORBIDDEN', '只能操作本人有权处理的需求', 403)
            if submission.get('agent_origin'):
                self._agent_profile(db, submission['elder_id'], actor)
            if payload is None:
                return
        elif payload is None:
            return
        else:
            require(payload.get('identity_verified') is True and payload.get('channel') in (
                'PHONE', 'IN_PERSON', 'MESSAGE'), '代录须核实本人或代理并记录真实渠道')
        if payload is None:
            return
        source = payload.get('source')
        current = feedback_mode(task, timestamp(self.now()))
        if source == 'PROXY':
            require(current == 'PROXY' and payload.get('respondent') == task['proxy']['identity'],
                    '代理身份已失效或与已核实资料不符')
        elif source == 'SELF':
            if account and account['role'] == 'FAMILY':
                require(submission['data']['submitted_by'] == 'SELF' and current != 'PROXY', '请使用有权的老人本人账号')
            else:
                require(current != 'PROXY', '请由已核实的有效代理提交')
        else:
            raise WorkflowError('FORBIDDEN', '请选择本人或有效代理', 403)

    # 读取变更单并核对版本与允许状态。供 _returned_change、submit_request_change.operation 调用。
    def _load_change(self, db, payload, statuses, actor):
        require(type(payload.get('expected_version')) is int, '变更单版本必填')
        row = db.execute("""SELECT c.body, i.body AS submission FROM request_changes c
                            JOIN intake_submissions i ON i.id=c.submission_id WHERE c.id=?""",
                         (payload.get('change_id'),)).fetchone()
        if row is None:
            raise WorkflowError('NOT_FOUND', '找不到变更单', 404)
        change = json.loads(row['body'])
        self._check_change_owner(db, json.loads(row['submission']), {}, actor)
        if change['version'] != payload.get('expected_version') or change['status'] not in statuses:
            raise WorkflowError('VERSION_CONFLICT', '变更单已更新，请刷新后处理', current_version=change['version'])
        return change

    # 获取有权查看的变更单详情。供 get_page 调用。
    def request_change_state(self, change_id, actor):
        self.allow(actor, 'request_change_submit')
        with self.connect() as db:
            row = db.execute("""SELECT changes.body AS change, submissions.body AS submission
                                FROM request_changes changes JOIN intake_submissions submissions
                                ON changes.submission_id=submissions.id WHERE changes.id=?""", (change_id,)).fetchone()
            if row is None:
                raise WorkflowError('NOT_FOUND', '找不到变更单', 404)
            self._check_change_owner(db, json.loads(row['submission']), {}, actor)
            return json.loads(row['change'])

    # 汇总指定申请的需求变更记录。供 get_page 调用。
    def request_change_overview(self, submission_id, actor):
        self.allow(actor, 'request_change_submit')
        with self.connect() as db:
            row = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'", (submission_id,)).fetchone()
            if row is None:
                raise WorkflowError('NOT_FOUND', '找不到服务需求', 404)
            submission = json.loads(row['body'])
            self._check_change_owner(db, submission, {}, actor)
            pending_id = None
            try:
                _, _, _, entry = self._change_target(db, submission_id, submission['version'])
                pending_id = entry.get('pending_request_change')
                editable = timestamp(entry['fit_input']['task']['time_window']['start']) > timestamp(self.now())
            except (WorkflowError, InputError):
                editable = False
            changes = db.execute("""SELECT body FROM request_changes WHERE submission_id=?
                ORDER BY (status IN ('SUBMITTED','RETURNED')) DESC, rowid DESC LIMIT 20""", (submission_id,))
            return dict(submission_id=submission_id, task_id=submission['entity_id'], version=submission['version'], editable=editable,
                        pending_change_id=pending_id, current_version_lock_paused=pending_id is not None,
                        changes=[json.loads(change['body']) for change in changes])

    # 列出站点待审核的需求变更。供 get_page 调用。
    def request_change_review_queue(self, actor):
        self.allow(actor, 'intake_review')
        with self.connect() as db:
            rows = self._pending_request_change_rows(db, self.now())
            return dict(changes=[dict(row, editable=bool(row['editable'])) for row in rows])

    # 查询尚待处理的变更记录。供 request_change_review_queue、inspect 调用。
    @staticmethod
    def _pending_request_change_rows(db, now):
        return db.execute("""SELECT c.id, c.submission_id, c.task_id,
                json_extract(c.body,'$.base_version') AS base_version,
                COALESCE(json_extract(c.body,'$.submission_confirmation.at'),
                         json_extract(c.body,'$.updated_at')) AS submitted_at,
                julianday(json_extract(e.value,'$.fit_input.task.time_window.start')) > julianday(?) AS editable
            FROM workflow_state s, json_each(s.snapshot,'$.tasks') e
            JOIN request_changes c ON c.id=json_extract(e.value,'$.pending_request_change')
            JOIN intake_submissions i ON i.id=c.submission_id
            WHERE s.id=1 AND c.status='SUBMITTED' AND i.kind='TASK' AND i.status='APPROVED'
              AND json_extract(e.value,'$.closed') IS NULL
              AND json_extract(i.body,'$.version')=json_extract(c.body,'$.base_version')
            ORDER BY julianday(submitted_at),c.rowid""", (now,))

    # 更新变更状态、时间和版本并存储。供 submit_request_change.operation、review_request_change.operation 调用。
    def _save_change(self, db, change, status):
        change.update(status=status, updated_at=self.now(), version=change['version']+1)
        db.execute('UPDATE request_changes SET version=?,status=?,body=? WHERE id=?',
                   (change['version'], status, canonical(change), change['id']))

    # 核实变更内容与引用的试算一致。供 save_request_change.operation、submit_request_change.operation 调用。
    def _validate_change_simulation(self, db, change, revision):
        if not change.get('simulation_id'):
            return
        row = db.execute('SELECT body FROM simulations WHERE id=?', (change['simulation_id'],)).fetchone()
        require(row is not None, '试算记录不存在')
        simulation = json.loads(row['body'])
        require(simulation['assignments'], '须有经过校验的试算候选')
        now = timestamp(self.now())
        if (simulation['submission_id'] != change['submission_id'] or simulation['patch'] != change['patch'] or
                simulation['request_version'] != change['base_version'] or simulation['revision'] != revision or
                min(timestamp(simulation['expires_at']), timestamp(simulation['assignments'][0]['start'])) <= now):
            raise WorkflowError('STALE_SIMULATION', '试算已过期或资料变化，请重新核对')

    # 读取任务最近一版报价。供 _apply_approved_change、save_request_change.operation 调用。
    @staticmethod
    def _change_quote(db, task_id):
        row = db.execute('SELECT body FROM task_quotes WHERE task_id=? ORDER BY quote_version DESC LIMIT 1',
                         (task_id,)).fetchone()
        return json.loads(row['body']) if row else None

    # 应用服务项目变化并记录前后差异。供 _apply_approved_change、save_request_change.operation 调用。
    def _apply_service_change(self, task, patch, until, reference):
        fields = SERVICE_CHANGE_FIELDS & patch.keys()
        if not fields:
            return {}
        role, = task['roles'] if len(task['roles']) == 1 else (None,)
        role_fields = fields - {'items', 'location'}
        require(not role_fields or (role and role['role_id'] == 'care'), '多角色需求的角色条件须由工作人员重新受理')
        difference = {}

        # 写入已变化的字段并登记差异。供 _apply_service_change 调用。
        def update(container, key, value, label=None):
            if container.get(key) != value:
                difference[label or key] = dict(before=container.get(key), after=value)
                container[key] = value

        if 'items' in fields:
            update(task, 'items', lines(patch, 'items'))
            if task.get('skill_matching') and 'items' in difference:
                require(role and role['role_id'] == 'care', '多角色需求的角色条件须由工作人员重新受理')
                update(role, 'capabilities', list(item_requirements(task['items'])))
        if 'location' in fields:
            update(task, 'location', text(patch, 'location', 300))
        if 'worker_count' in fields:
            update(role, 'count', integer(patch, 'worker_count', 1, 5), 'worker_count')
        service_type = task['service_type']
        if 'service_type' in fields:
            service_type = text(patch, 'service_type', 40)
            require(service_type in SERVICE_TYPES, '服务类型不支持')
            if not task.get('skill_matching'):
                role['capabilities'] = list(dict.fromkeys(
                    [service_type, *[item for item in role['capabilities'] if item != task['service_type']]]))
        if task.get('skill_matching') and fields & {'items', 'service_type'}:
            questions = walking_clarifications(task['items'], service_type)
            require(not questions, ' '.join(questions))
            service_type = reviewed_service_type(task['items'], service_type)
        update(task, 'service_type', service_type)
        item_languages = walking_languages(task['items']) if role and task.get('skill_matching') else []
        if fields & {'professional_requirements', 'language_requirements'} or (item_languages and 'items' in fields):
            languages = lines(patch, 'language_requirements', True) if 'language_requirements' in fields else role['language_requirements']
            professional, language = split_requirements(
                lines(patch, 'professional_requirements', True) if 'professional_requirements' in fields else role['professional_requirements'],
                languages + item_languages)
            update(role, 'professional_requirements', professional)
            update(role, 'language_requirements', language)
        if 'verified_preferences' in fields:
            # 把条件选项转换为可比较的排序结果。供 _apply_service_change 比较修改前后的偏好条件。
            def choices(records):
                return sorted((dict(dimension_id=item['dimension_id'], target=target, kind=item['kind'])
                               # 为 sorted 提供维度编号，便于比较变更前后的选项。
                               for item in records for target in item['targets']), key=lambda item: item['dimension_id'])

            old = choices(role.get('preferences', []) + role.get('hard_preferences', []))
            soft, hard = reviewed_preferences(dict(patch, preferences_verified=True), task, self.now(), until, reference, evidence)
            new = choices(soft + hard)
            if old != new:
                difference['verified_preferences'] = dict(before=old, after=new)
                role.update(preferences=soft, hard_preferences=hard, preference_collection_status='COLLECTED' if new else 'NOT_COLLECTED')
        return difference

    # 按变更后的指定或偏好设置护工条件。供 _apply_approved_change、save_request_change.operation 调用。
    @staticmethod
    def _set_change_worker(entry, patch, *, limited):
        task = entry['fit_input']['task']
        if 'worker_id' in patch:
            worker_id = patch['worker_id']
            require((worker_id is None and not limited) or
                    (isinstance(worker_id, str) and worker_id in entry['expected_worker_ids']),
                    '请选择本站候选范围内的护工')
            require(not limited or not task.get('required_worker_id') or task['required_worker_id'] == worker_id,
                    '更换现有指定护工须由工作人员重审')
            if worker_id is None:
                task.pop('required_worker_id', None)
            else:
                task['required_worker_id'] = worker_id
        count = sum(role['count'] for role in task['roles'])
        require(count == 1 or not task.get('required_worker_id'), '多人服务须明确移除原单人指定')
        if count != 1:
            task.pop('preferred_worker_id', None)
            task.pop('preferred_worker_source', None)

    # 保存需求变更草稿。供 _execute_step、do_POST 调用。
    def save_request_change(self, payload, actor, *, connection=None, verified_conflict_option=False):
        # 在数据库事务内保存需求变更草稿。供 save_request_change 在写事务中执行。
        def operation(db):
            sid, base_version = payload.get('submission_id'), payload.get('expected_request_version')
            submission, revision, _, entry = self._change_target(db, sid, base_version)
            task = entry['fit_input']['task']
            self._check_change_owner(db, submission, task, actor)
            patch = payload.get('patch')
            limited = (connection is not None and not verified_conflict_option) or bool(payload.get('simulation_id'))
            returned = None
            if payload.get('replaces_change_id'):
                require(not limited, '退回变更须由当事人或工作人员补充')
                returned = self._returned_change(db, payload['replaces_change_id'],
                    payload.get('replaces_change_version'), entry, actor)
            require(isinstance(patch, dict) and bool(patch) and set(patch) <= (PATCH_FIELDS if limited else MANUAL_CHANGE_FIELDS),
                    '变更字段不受支持')
            source_ref = text(payload, 'source_ref', 500)
            revised = deepcopy(entry)
            apply_hypothesis(revised, {key: patch[key] for key in (PATCH_FIELDS - {'worker_id'}) & patch.keys()}, self.now())
            new_task = revised['fit_input']['task']
            difference = self._apply_service_change(new_task, patch, new_task['time_window']['end'], source_ref)
            self._set_change_worker(revised, patch, limited=limited)
            for key, label in (('time_window', 'time_window'), ('duration_minutes', 'duration_minutes'),
                               ('required_worker_id', 'worker_id'), ('preferred_worker_id', 'preferred_worker_id')):
                if task.get(key) != new_task.get(key):
                    difference[label] = dict(before=task.get(key), after=new_task.get(key))
            base_quote_version = None
            if 'quote' in patch:
                require(isinstance(patch['quote'], dict), '报价格式不正确')
                quote = quote_terms(patch['quote'])
                current_quote = self._change_quote(db, task['task_id'])
                base_quote_version = current_quote['quote_version'] if current_quote else 0
                before = {key: current_quote[key] for key in quote} if current_quote else None
                if before != quote:
                    difference['quote'] = dict(before=before, after=quote)
            require(bool(difference), '变更内容与当前需求相同')
            now = self.now()
            change = dict(id='change-'+uuid4().hex, submission_id=sid, task_id=task['task_id'],
                          base_version=base_version, base_plan_version=task['plan_version'], version=1,
                          status='DRAFT', patch=patch, difference=difference, simulation_id=payload.get('simulation_id'),
                          source_ref=source_ref, proposed_by=actor, created_at=now, updated_at=now,
                          requires_review=True, prior_version_lock_paused=False)
            if returned:
                change.update(replaces_change_id=returned['id'], replaces_change_version=returned['version'])
            if base_quote_version is not None:
                change['base_quote_version'] = base_quote_version
            self._validate_change_simulation(db, change, revision)
            db.execute('INSERT INTO request_changes VALUES(?,?,?,?,?,?)',
                       (change['id'], sid, task['task_id'], 1, 'DRAFT', canonical(change)))
            return change
        if connection is not None:
            return operation(connection)
        return self.mutate('request_change_submit', payload, actor, operation)

    # 确认退回的变更仍对应当前任务。供 save_request_change.operation、submit_request_change.operation 调用。
    def _returned_change(self, db, change_id, version, entry, actor):
        if entry.get('pending_request_change') != change_id:
            raise WorkflowError('VERSION_CONFLICT', '原退回变更已更新，请刷新后核对')
        return self._load_change(db, dict(change_id=change_id, expected_version=version), ('RETURNED',), actor)

    # 将变更草稿提交审核。在 do_POST 中注册为路由目标。
    def submit_request_change(self, payload, actor, *, connection=None):
        # 在数据库事务内将变更草稿提交审核。供 submit_request_change 在写事务中执行。
        def operation(db):
            change = self._load_change(db, payload, ('DRAFT',), actor)
            submission, revision, snapshot, entry = self._change_target(db, change['submission_id'], change['base_version'])
            task = entry['fit_input']['task']
            self._check_change_owner(db, submission, task, actor, payload)
            require(payload.get('declaration') is True, '须核对差异并明确提交重审')
            returned = None
            if change.get('replaces_change_id'):
                returned = self._returned_change(db, change['replaces_change_id'],
                    change['replaces_change_version'], entry, actor)
            else:
                require(not entry.get('pending_request_change'), '该需求已有待审变更')
            self._validate_change_simulation(db, change, revision)
            online = (self.account(actor, db=db) or {}).get('role') == 'FAMILY'
            occurred = self.now() if online else text(payload, 'occurred_at', 50)
            require(timestamp(change['created_at']) <= timestamp(occurred) <= timestamp(self.now()),
                    '确认时间须在差异生成后且不能在未来')
            attestation = dict(actor=actor, source=payload['source'], at=self.now(),
                               evidence_ref=text(payload, 'evidence_ref', 500),
                               occurred_at=occurred, channel='ONLINE' if online else payload['channel'],
                               respondent=actor if online else text(payload, 'respondent', 120),
                               capture_method='FAMILY_ONLINE' if online else 'ADMIN_RECORDED')
            change.update(submission_confirmation=attestation, prior_version_lock_paused=True)
            entry['pending_request_change'] = change['id']
            db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1', (canonical(snapshot),))
            if returned:
                returned.update(superseded_by=change['id'], prior_version_lock_paused=False)
                self._save_change(db, returned, 'SUPERSEDED')
                siblings = db.execute("""SELECT body FROM request_changes WHERE submission_id=? AND status='DRAFT'
                    AND id<>? AND json_extract(body,'$.replaces_change_id')=?""",
                    (change['submission_id'], change['id'], returned['id'])).fetchall()
                for row in siblings:
                    sibling = json.loads(row['body'])
                    sibling['superseded_by'] = change['id']
                    self._save_change(db, sibling, 'SUPERSEDED')
            self._save_change(db, change, 'SUBMITTED')
            return change
        if connection is not None:
            return operation(connection)
        return self.mutate('request_change_submit', payload, actor, operation)

    # 登记审核决定并在批准时应用变更。在 do_POST 中注册为路由目标。
    def review_request_change(self, payload, actor):
        # 在数据库事务内登记审核决定并在批准时应用变更。供 review_request_change 在写事务中执行。
        def operation(db):
            change = self._load_change(db, payload, ('SUBMITTED',), actor)
            submission, revision, snapshot, entry = self._change_target(db, change['submission_id'], change['base_version'])
            require(entry.get('pending_request_change') == change['id'], '需求已进入其他处理流程')
            decision = payload.get('decision')
            require(decision in ('APPROVE', 'RETURN'), '请选择通过或退回')
            change['review'] = dict(decision=decision, reason=text(payload, 'reason', 1000),
                                    reviewed_by=actor, reviewed_at=self.now())
            if decision == 'RETURN':
                self._save_change(db, change, 'RETURNED')
                self._wake_for_request_review(db, change)
                return change
            self._validate_change_simulation(db, change, revision)
            self._apply_approved_change(db, submission, entry, change, actor, payload)
            db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1', (canonical(snapshot),))
            self.bump(db)
            self._save_change(db, change, 'APPROVED')
            self._wake_for_request_review(db, change)
            for row in db.execute("SELECT body FROM request_changes WHERE submission_id=? AND status='DRAFT'",
                                  (change['submission_id'],)).fetchall():
                draft = json.loads(row['body'])
                if draft['base_version'] == change['base_version']:
                    draft['superseded_by'] = change['id']
                    self._save_change(db, draft, 'SUPERSEDED')
            return change
        return self.mutate('intake_review', payload, actor, operation)

    # 保存原版本并将批准内容落实到需求与排班输入。供 review_request_change.operation 调用。
    def _apply_approved_change(self, db, submission, entry, change, actor, payload):
        db.execute('INSERT OR IGNORE INTO request_versions VALUES(?,?,?)',
                   (submission['submission_id'], submission['version'], canonical(dict(submission=submission, entry=entry))))
        task = entry['fit_input']['task']
        patch = change['patch']
        time_patch = {key: patch[key] for key in (PATCH_FIELDS - {'worker_id'}) & patch.keys()}
        apply_hypothesis(entry, time_patch, self.now())
        require(timestamp(task['time_window']['start']) > timestamp(self.now()), '新版本服务窗口须仍在未来')
        submission_version = submission['version']+1
        plan_version = task['plan_version']+1
        until = text(payload, 'valid_until', 50)
        require(timestamp(until) >= timestamp(task['time_window']['end']), '重审核实有效期须覆盖新服务窗口')
        old_plan_version = task['plan_version']
        task.update(plan_version=plan_version, current_plan_version=plan_version, confirmed_by=actor, confirmed_at=self.now(),
                    request_review=evidence(self.now(), until, change['id'], value=True))
        if SERVICE_CHANGE_FIELDS & patch.keys():
            require(payload.get('requirements_verified') is True, '请核实新版本的服务项目与执行条件')
            self._apply_service_change(task, patch, until, change['id'])
        self._set_change_worker(entry, patch, limited=bool(change['simulation_id']))
        for role in task['roles']:
            for condition in role.get('preferences', []) + role.get('hard_preferences', []):
                if condition.get('plan_version') == old_plan_version:
                    condition['plan_version'] = plan_version
        for worker in entry['fit_input']['workers']:
            for facts in worker.get('admission', {}).values():
                for key in ('willingness', 'elder_acceptance'):
                    if facts.get(key, {}).get('value') is True:
                        facts.pop(key)
                for name, fact in facts.items():
                    records = fact.values() if name in ('capabilities', 'professional', 'language') else (fact,)
                    for scoped_fact in records:
                        if scoped_fact.get('task_id') == task['task_id'] and scoped_fact.get('plan_version') == old_plan_version:
                            scoped_fact['plan_version'] = plan_version
        entry.pop('pending_request_change', None)
        if task.get('payment_quote'):
            if task['payment_quote']['status']!='SUPERSEDED':
                change['superseded_quote_version'] = task['payment_quote']['quote_version']
            task['payment_quote']['status'] = 'SUPERSEDED'
            entry['payment_status'] = 'REVIEW'
        if 'quote' in patch:
            current_quote = self._change_quote(db, task['task_id'])
            latest_version = current_quote['quote_version'] if current_quote else 0
            if latest_version != change['base_quote_version']:
                raise WorkflowError('VERSION_CONFLICT', '报价在变更审核前已更新，请重新核对差异', 409)
            quote = self._open_quote(db, task, quote_terms(patch['quote']), actor, latest_version, change_id=change['id'])
            self._apply_quote_state(entry, task, quote)
            change['new_quote_version'] = quote['quote_version']
        submission['data'].update(start=task['time_window']['start'], end=task['time_window']['end'],
                                  duration_minutes=task['duration_minutes'], location=task['location'],
                                  service_type=task['service_type'], items=task['items'])
        submission['reviewed_items'] = task['items']
        self._queue_changed_request(db, submission, change)
        submission.update(version=submission_version, updated_at=self.now())
        self._store_intake(db, submission)
        db.execute('INSERT INTO request_versions VALUES(?,?,?)',
                   (submission['submission_id'], submission_version, canonical(dict(submission=submission, entry=entry))))
        change.update(new_request_version=submission_version, new_plan_version=plan_version,
                      prior_version_lock_paused=False)

    # 撤回尚可撤销的需求变更。在 do_POST 中注册为路由目标。
    def withdraw_request_change(self, payload, actor):
        # 在数据库事务内撤回尚可撤销的需求变更。供 withdraw_request_change 在写事务中执行。
        def operation(db):
            change = self._load_change(db, payload, ('DRAFT', 'SUBMITTED', 'RETURNED'), actor)
            submission, _, snapshot, entry = self._change_target(db, change['submission_id'], change['base_version'])
            task = entry['fit_input']['task']
            self._check_change_owner(db, submission, task, actor, payload)
            require(payload.get('declaration') is True, '请明确撤回该变更')
            change['withdrawal'] = dict(by=actor, at=self.now(), reason=text(payload, 'reason', 1000))
            if entry.get('pending_request_change') == change['id']:
                entry.pop('pending_request_change')
                db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1', (canonical(snapshot),))
                db.execute("""UPDATE proposals SET status='INVALIDATED' WHERE status='PROPOSED' AND EXISTS(
                    SELECT 1 FROM json_each(proposals.result,'$.assignments')
                    WHERE json_extract(value,'$.task_id')=?)""", (task['task_id'],))
                self._queue_changed_request(db, submission, change)
                self._store_intake(db, submission)
            change['prior_version_lock_paused'] = False
            self._save_change(db, change, 'WITHDRAWN')
            self._wake_for_request_review(db, change)
            return change
        return self.mutate('request_change_submit', payload, actor, operation)

    # 为变更后的需求登记新一轮自动排班。供 _apply_approved_change、withdraw_request_change.operation 调用。
    def _queue_changed_request(self, db, submission, change):
        job = submission.get('automation') or {}
        event_id = self.enqueue(db, 'RESCHEDULE', dict(submission_id=submission['submission_id'], change_id=change['id']))
        change['outbox_event_id'] = event_id
        submission['automation'] = dict(version=job.get('version', 0)+1, status='QUEUED', event_id=event_id,
                                        message='需求变更已处理，等待重新计算和确认。')
