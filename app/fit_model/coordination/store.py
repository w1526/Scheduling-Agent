"""Authoritative coordination cases, ownership fencing and durable wakeups."""

from datetime import date, timedelta
import json
from uuid import uuid4

from ..matching.engine import canonical, timestamp
from ..admission.intake import text
from ..planner.scheduling import require
from ..core.workflow_contracts import COORDINATOR, WorkflowError
from .conversation import reply_deadline
from .policy import POLICIES, STABLE, resolve_policy


SCHEMA_VERSION = 'coordination-state-1'
RUNNABLE = ('NEW', 'RUNNING', 'WAITING_USER', 'WAITING_STAFF')
CASE_STATUSES = frozenset((*RUNNABLE, 'READY_FOR_WORKFLOW', 'HANDED_OFF', 'CLOSED', 'PAUSED'))
LEASE_SECONDS = 90


class CoordinationStoreMixin:
    # 读取当前启用的协调策略。供 coordination_policy_releases、serve_site 调用。
    @staticmethod
    def _active_coordination_policy(db):
        row = db.execute("SELECT version FROM policy_releases WHERE status='ACTIVE'").fetchone()
        return row['version'] if row else STABLE

    # 列出协调策略发布记录。供 get_page 调用。
    def coordination_policy_releases(self, actor, *, available_versions=POLICIES):
        self.allow(actor,'coordination_manage')
        with self.connect() as db:
            db.execute('BEGIN')
            site = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
            synthetic = bool(site and json.loads(site['snapshot'])['rules'].get('synthetic_demo') is True)
            rows = db.execute('SELECT id,status,body FROM policy_releases ORDER BY id DESC')
            return dict(active_version=self._active_coordination_policy(db),
                        available_versions=[version for version in POLICIES if version in available_versions] if synthetic else [],
                        history=[dict(json.loads(row['body']),id=row['id'],status=row['status']) for row in rows])

    # 校验并发布协调策略版本。供 do_POST 调用。
    def release_coordination_policy(self, payload, actor, *, available_versions=POLICIES):
        # 在数据库事务内校验并发布协调策略版本。供 release_coordination_policy 在写事务中执行。
        def operation(db):
            require(self.state(db)[1]['rules'].get('synthetic_demo') is True,
                    '策略发布仅可在隔离合成站点操作')
            previous = self._active_coordination_policy(db)
            if previous!=payload.get('expected_policy_version'):
                raise WorkflowError('VERSION_CONFLICT','协调策略已更新，请刷新后核对')
            policy = resolve_policy(text(payload,'policy_version',100))
            require(policy.version in available_versions,'该策略尚未通过云端协调验收')
            require(policy.version!=previous,'请选择不同的协调策略')
            require(payload.get('reviewed') is True,'请确认已核对该策略的评估证据')
            release = dict(version=policy.version,previous_version=previous,schema_version=SCHEMA_VERSION,
                           prompt_version=policy.prompt_version,tool_schema_version=policy.tool_schema_version,
                           data_policy=policy.data_policy,model=policy.model,budget_profile='demo-v1',
                           budgets=policy.budgets(),
                           reviewed_by=actor,reviewed_at=self.now(),evidence_ref=text(payload,'evidence_ref',500),
                           reason=text(payload,'reason',500))
            db.execute("UPDATE policy_releases SET status='SUPERSEDED' WHERE status='ACTIVE'")
            cursor = db.execute("""INSERT INTO policy_releases(version,previous_version,status,body)
                VALUES(?,?,'ACTIVE',?)""",(policy.version,previous,canonical(release)))
            result = dict(release,id=cursor.lastrowid,status='ACTIVE')
            self.audit(db,actor,'coordination_policy_released',result)
            return result
        return self.mutate('coordination_manage',payload,actor,operation)

    # 查询协调操作是否已有持久化记录。供 get_page 调用。
    def coordination_operation_recorded(self, action, object_key, object_id, request_id, actor):
        self.allow(actor,action)
        if not 0<len(request_id)<=160:
            raise WorkflowError('INVALID_INPUT','操作编号无效',422)
        with self.connect() as db:
            row = db.execute('SELECT body FROM workflow_requests WHERE kind=? AND key=?',
                             (action,request_id)).fetchone()
            body = json.loads(row['body']) if row else {}
            return dict(recorded=body.get('actor')==actor and body['payload'].get(object_key)==object_id)

    # 读取工作台对应的协调操作回执。供 get_page 调用。
    def coordination_workbench_receipt(self, operation, request_id, actor):
        self.allow(actor,'coordination_manage')
        if not 0<len(request_id)<=160:
            raise WorkflowError('INVALID_INPUT','操作编号无效',422)
        with self.connect() as db:
            row = db.execute('SELECT body,result FROM workflow_requests WHERE kind=? AND key=?',
                             ('coordination_manage',request_id)).fetchone()
        if row is None:
            return {'recorded':False}
        body = json.loads(row['body'])
        if body.get('actor')!=actor:
            return {'recorded':False}
        payload, result = body['payload'], json.loads(row['result'])
        if operation=='create':
            if 'case_id' not in payload and result.get('case_id') and result.get('submission_id')==payload.get('submission_id'):
                return dict(recorded=True,case_id=result['case_id'])
            return {'recorded':False}
        if operation=='settings':
            return dict(recorded=type(result.get('paused')) is bool and result['paused']==payload.get('paused'))
        return dict(recorded='previous_version' in result and result.get('version')==payload.get('policy_version'))

    # 读取当前操作者有权查看的案件状态。供 get_page、do_POST 调用。
    def coordination_case_state(self, case_id, actor):
        account = self.account(actor)
        family = account and account['role']=='FAMILY'
        caregiver = account and account['role']=='CAREGIVER'
        self.allow(actor, 'coordination_answer' if family or caregiver else 'coordination_manage')
        with self.connect() as db:
            case = self._coordination_case(db, case_id)
            if family:
                row = db.execute('SELECT body FROM intake_submissions WHERE id=?',(case['submission_id'],)).fetchone()
                if row is None:
                    raise WorkflowError('NOT_FOUND','找不到协调个案',404)
                self._check_change_owner(db,json.loads(row['body']),{},actor)
            query = 'SELECT body,status FROM coordination_questions WHERE case_id=?'
            values = (case_id,)
            if family or caregiver:
                query += ' AND recipient_id=?'
                values += (actor,)
            questions = [dict(json.loads(row['body']), status=row['status'])
                         for row in db.execute(query+' ORDER BY rowid',values)]
            if caregiver and not questions:
                raise WorkflowError('NOT_FOUND','找不到本人协调消息',404)
            now = timestamp(self.now())
            paused = self._coordination_paused(db)
            for question in questions:
                deadline, cause = reply_deadline(question)
                question.update(expires_at=deadline.isoformat(), expiry_reason=cause)
                if question['status']=='AVAILABLE':
                    if deadline<=now:
                        question['reply_block_reason'] = 'DEADLINE_REACHED'
                    elif paused or case['owner_mode']!='AUTOMATIC' or case['pending_question_id']!=question['question_id']:
                        question['reply_block_reason'] = 'COORDINATION_PAUSED'
                elif (question['status']=='CANCELLED' and case['pending_question_id']==question['question_id']
                      and case['stop_reason'] in ('NO_ANSWER_BEFORE_DEADLINE','SERVICE_WINDOW_STARTED')):
                    question['reply_block_reason'] = 'DEADLINE_REACHED'
                question['receipts'] = [dict(row) for row in db.execute(
                    """SELECT stage,channel,at,actor FROM notification_receipts
                       WHERE message_id=? ORDER BY rowid""",(question['question_id'],))]
                if any(receipt['stage']=='EXPIRED' for receipt in question['receipts']):
                    question['reply_block_reason'] = 'DEADLINE_REACHED'
                for receipt in question['receipts']:
                    if family or caregiver or receipt['stage'] not in ('CANCELLED','EXPIRED'):
                        receipt.pop('actor')
                if not (family or caregiver):
                    reply = db.execute('SELECT body FROM coordination_answers WHERE question_id=?',
                                       (question['question_id'],)).fetchone()
                    if reply:
                        question['answer'] = json.loads(reply['body'])
            visible_case = dict(case)
            visible_case.pop('handoff_summary', None)
            if family or caregiver:
                visible_case.pop('closure', None)
            result = dict(case=self._caregiver_case_view(case) if caregiver else visible_case,
                          questions=questions, globally_paused=paused)
            if not (family or caregiver):
                result['staff_summary'] = case.get('handoff_summary') or self._staff_case_summary(db, case)
            return result

    # 生成站点人员使用的案件摘要。供 coordination_case_state、_save_coordination_case 调用。
    def _staff_case_summary(self, db, case):
        simulations = []
        for simulation_id in case['attempted_simulation_ids']:
            row = db.execute('SELECT body FROM simulations WHERE id=?', (simulation_id,)).fetchone()
            if row is None:
                continue
            trial = json.loads(row['body'])
            simulations.append(dict(id=simulation_id, code=trial['code'], expires_at=trial['expires_at'],
                                    reason_codes=trial['reason_codes'], reserved=False,
                                    site_impact=trial.get('site_impact'),
                                    site_alternative=trial.get('site_alternative'),
                                    options=[dict(start=a['start'], end=a['end'],
                                                  workers=[role['worker_id'] for role in a['roles']])
                                             for a in trial['assignments']]))
        awaiting = []
        for row in db.execute("""SELECT body FROM coordination_questions
                                  WHERE case_id=? AND status='AVAILABLE' ORDER BY rowid""", (case['case_id'],)):
            question = json.loads(row['body'])
            item = {key: question[key] for key in ('question_id', 'question', 'recipient_id', 'expires_at')}
            deadline, cause = reply_deadline(question)
            item.update(expires_at=deadline.isoformat(), expiry_reason=cause)
            item['recipient_role'] = question.get('recipient_role', 'FAMILY')
            if question.get('latest_end_hint'):
                item['latest_end_hint'] = question['latest_end_hint']
            awaiting.append(item)
        change = None
        if case['pending_change_id']:
            row = db.execute('SELECT id,status FROM request_changes WHERE id=?', (case['pending_change_id'],)).fetchone()
            if row:
                change = dict(row)
        trigger_reply = None
        if case.get('trigger_confirmation_id'):
            row = db.execute('SELECT body FROM confirmations WHERE id=?', (case['trigger_confirmation_id'],)).fetchone()
            if row:
                reply = json.loads(row['body'])
                trigger_reply = {key: reply[key] for key in ('confirmation_id', 'kind', 'condition', 'recorded_at')}
        delivery_failures = [dict(row) for row in db.execute("""SELECT channel,stage,at FROM notification_receipts
            WHERE stage='FAILED' AND evidence_ref=? ORDER BY rowid DESC LIMIT 10""", (case['case_id'],))]
        return dict(goal=case['goal'], stop_reason=case['stop_reason'], fact_refs=case['fact_refs'],
                    simulations=simulations, awaiting=awaiting, change=change, trigger_reply=trigger_reply,
                    delivery_failures=delivery_failures, captured_at=self.now())

    # 裁剪护工可查看的案件信息。供 coordination_case_state、coordination_case_list 调用。
    @staticmethod
    def _caregiver_case_view(case):
        return {key:case[key] for key in ('case_id','task_id','request_version','status')}

    # 列出当前账号可见的协调案件。供 get_page 调用。
    def coordination_case_list(self, actor, limit=30, *, status=None, created_from=None, created_to=None, cursor=None):
        account = self.account(actor)
        family = account and account['role']=='FAMILY'
        caregiver = account and account['role']=='CAREGIVER'
        self.allow(actor, 'coordination_answer' if family or caregiver else 'coordination_manage')
        if type(limit) is not int or not 1<=limit<=100:
            raise WorkflowError('INVALID_INPUT', '个案查询数量应为 1 至 100 条', 422)
        with self.connect() as db:
            if not (family or caregiver):
                return self._staff_coordination_page(db, limit, status, created_from, created_to, cursor)
            if any(value is not None for value in (status, created_from, created_to, cursor)):
                raise WorkflowError('FORBIDDEN', '仅站点工作人员可以筛选管理个案', 403)
            if family:
                rows = db.execute("""SELECT c.body, i.body AS submission FROM coordination_cases c
                                     JOIN intake_submissions i ON i.id=c.submission_id
                                     WHERE json_extract(i.body,'$.owner_account_id')=?
                                     ORDER BY c.rowid DESC LIMIT ?""",(actor,limit)).fetchall()
            else:
                rows = db.execute("""SELECT c.body FROM coordination_cases c WHERE EXISTS
                                     (SELECT 1 FROM coordination_questions q WHERE q.case_id=c.id AND q.recipient_id=?)
                                     ORDER BY c.rowid DESC LIMIT ?""",(actor,limit)).fetchall()
            visible = []
            for row in rows:
                if family:
                    try:
                        self._check_change_owner(db,json.loads(row['submission']),{},actor)
                    except WorkflowError:
                        continue
                case = json.loads(row['body'])
                case.pop('handoff_summary', None)
                case.pop('closure', None)
                visible.append(self._caregiver_case_view(case) if caregiver else case)
            return dict(cases=visible, globally_paused=self._coordination_paused(db))

    # 生成站点工作台的分页案件结果。供 coordination_case_list 调用。
    def _staff_coordination_page(self, db, limit, status, created_from, created_to, cursor):
        if status is not None and status not in CASE_STATUSES:
            raise WorkflowError('INVALID_INPUT', '个案状态无效', 422)
        if cursor is not None and (type(cursor) is not int or not 0 < cursor < 2**63):
            raise WorkflowError('INVALID_INPUT', '个案分页位置无效', 422)
        try:
            first = date.fromisoformat(created_from).isoformat() if created_from is not None else None
            last = date.fromisoformat(created_to).isoformat() if created_to is not None else None
        except (ValueError, TypeError) as error:
            raise WorkflowError('INVALID_INPUT', '建案日期应为年月日', 422) from error
        if first and last and first > last:
            raise WorkflowError('INVALID_INPUT', '开始日期不能晚于结束日期', 422)
        rows = db.execute("""SELECT rowid, body FROM coordination_cases
            WHERE site_id=(SELECT json_extract(snapshot,'$.site_id') FROM workflow_state WHERE id=1)
              AND (? IS NULL OR rowid < ?) AND (? IS NULL OR status = ?)
              AND (? IS NULL OR date(json_extract(body,'$.created_at'), '+8 hours') >= ?)
              AND (? IS NULL OR date(json_extract(body,'$.created_at'), '+8 hours') <= ?)
            ORDER BY rowid DESC LIMIT ?""",
            (cursor, cursor, status, status, first, first, last, last, limit+1)).fetchall()
        cases = [json.loads(row['body']) for row in rows[:limit]]
        for case in cases:
            case.pop('handoff_summary', None)
            case.pop('closure', None)
        return dict(cases=cases,
                    next_cursor=rows[limit-1]['rowid'] if len(rows)>limit else None,
                    globally_paused=self._coordination_paused(db))

    # 按编号读取协调案件。供 coordination_case_state、_verify_coordination_lease 调用。
    @staticmethod
    def _coordination_case(db, case_id):
        row = db.execute('SELECT body FROM coordination_cases WHERE id=?', (case_id,)).fetchone()
        if row is None:
            raise WorkflowError('NOT_FOUND', '找不到协调个案', 404)
        return json.loads(row['body'])

    # 保存案件状态及版本。供 _fail、_activate 调用。
    def _save_coordination_case(self, db, case, **updates):
        if updates.get('status') == 'HANDED_OFF':
            updates['handoff_summary'] = self._staff_case_summary(db, dict(case, **updates))
        elif updates.get('status') == 'NEW':
            case.pop('handoff_summary', None)
        case.update(updates, version=case['version']+1, updated_at=self.now())
        db.execute("""UPDATE coordination_cases SET version=?,status=?,owner_mode=?,ownership_epoch=?,body=?
                      WHERE id=?""", (case['version'], case['status'], case['owner_mode'], case['ownership_epoch'],
                                      canonical(case), case['case_id']))

    # 将协调事件写入待处理队列。供 _wake_for_request_review、_publish_coordination_question 调用。
    def _queue_coordination_event(self, db, case, event_type, event_id, *, due_at=None, data=None):
        payload = dict(type=event_type, **(data or {}))
        created = db.execute("""INSERT OR IGNORE INTO domain_events VALUES(?,'COORDINATION',?,?,?,?,NULL)""",
                             (event_id, case['case_id'], case['version'], event_type, canonical(payload)))
        if created.rowcount:
            db.execute("""INSERT INTO coordination_jobs VALUES(?,?,?,?,'QUEUED',NULL,NULL,0,?,?)""",
                       ('job-'+event_id, case['case_id'], event_id, due_at or self.now(),
                        case['ownership_epoch'], canonical(payload)))
        return event_id

    # 审核结果就绪时唤醒等待中的协调案件。供 review_request_change.operation、withdraw_request_change.operation 调用。
    def _wake_for_request_review(self, db, change):
        rows = db.execute("""SELECT body FROM coordination_cases WHERE submission_id=? AND status='WAITING_STAFF'
                             AND owner_mode='AUTOMATIC' AND json_extract(body,'$.pending_change_id')=?""",
                          (change['submission_id'], change['id'])).fetchall()
        for row in rows:
            case = json.loads(row['body'])
            self._queue_coordination_event(db, case, 'CHANGE_REVIEWED', change['id']+'-'+change['status'],
                                           data={'change_id':change['id']})

    # 为指定需求创建协调案件。供 _consume_coordination_trigger、do_POST 调用。
    def create_coordination_case(self, payload, actor, *, connection=None, handoff_reason=None):
        # 在数据库事务内为指定需求创建协调案件。供 create_coordination_case 在写事务中执行。
        def operation(db):
            sid = text(payload, 'submission_id', 160)
            expected = payload.get('expected_request_version')
            require(type(expected) is int, '需求版本必填')
            record, revision, snapshot, entry = self._change_target(db, sid, expected)
            require(not entry.get('pending_request_change'), '需求正在等待人工重审')
            task = entry['fit_input']['task']
            require(timestamp(task['time_window']['start']) > timestamp(self.now()), '服务窗口已开始')
            trigger = payload.get('trigger')
            require(trigger in ('NO_SUGGESTION', 'DECLINED', 'PREFERRED_WORKER_UNAVAILABLE',
                                'CONSTRAINT_CONFLICT', 'CONDITIONAL_ACCEPTANCE'), '该情形应走普通业务流程')
            reason = text(payload, 'goal', 500)
            paused = self._coordination_paused(db)
            require(not paused or actor != COORDINATOR, '协调功能已暂停')
            manual_reason = 'GLOBAL_PAUSE' if paused else handoff_reason
            existing = db.execute("""SELECT body FROM coordination_cases WHERE site_id=? AND submission_id=?
                                   AND request_version=? AND status!='CLOSED'""",
                                  (snapshot['site_id'], sid, expected)).fetchone()
            conditional = actor == COORDINATOR and trigger == 'CONDITIONAL_ACCEPTANCE'
            if existing:
                case = json.loads(existing['body'])
                if conditional:
                    self._save_coordination_case(db, case, trigger=trigger,
                        trigger_confirmation_id=payload['trigger_confirmation_id'], trigger_condition_reviewed=False,
                        status='HANDED_OFF', owner_mode='MANUAL', stop_reason='CONDITIONAL_PROPOSAL_REPLY',
                        pending_question_id=None, ownership_epoch=case['ownership_epoch']+1)
                    self._cancel_case_work(db, case['case_id'], actor)
                elif manual_reason and actor != COORDINATOR and case['owner_mode'] != 'MANUAL':
                    self._save_coordination_case(db, case, status='HANDED_OFF', owner_mode='MANUAL',
                        stop_reason=manual_reason, pending_question_id=None,
                        ownership_epoch=case['ownership_epoch']+1)
                    self._cancel_case_work(db, case['case_id'], actor)
                    self.audit(db, actor, 'coordination_handoff', dict(case_id=case['case_id'], code=manual_reason))
                return case
            scope = ['start', 'latest_start', 'end', 'duration_minutes']
            if not task.get('required_worker_id') and sum(role['count'] for role in task['roles']) == 1:
                scope.append('worker_id')
            now = self.now()
            policy = resolve_policy(self._active_coordination_policy(db))
            status = 'HANDED_OFF' if manual_reason else 'NEW'
            owner_mode = 'MANUAL' if manual_reason else 'AUTOMATIC'
            case = dict(case_id='coord-'+uuid4().hex, site_id=snapshot['site_id'], submission_id=sid,
                        task_id=record['entity_id'], request_version=expected, snapshot_revision=revision,
                        version=1, schema_version=SCHEMA_VERSION, status=status, owner_mode=owner_mode,
                        ownership_epoch=1, allowed_patch_fields=scope, trigger=trigger, goal=reason,
                        created_by=actor, created_at=now, updated_at=now, pending_question_id=None,
                        pending_change_id=None, fact_refs=[], attempted_simulation_ids=[], step_count=0,
                        tool_call_count=0, budget_profile='demo-v1', policy_version=policy.version,
                        prompt_version=policy.prompt_version, model_route=None, stop_reason=manual_reason)
            if conditional:
                case['trigger_confirmation_id'] = payload['trigger_confirmation_id']
                if manual_reason:
                    case['trigger_condition_reviewed'] = False
            if manual_reason:
                case['handoff_summary'] = self._staff_case_summary(db,case)
            db.execute('INSERT INTO coordination_cases VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (case['case_id'], case['site_id'], sid, case['task_id'], expected, 1, status,
                        owner_mode, 1, canonical(case)))
            if manual_reason:
                self.audit(db, actor, 'coordination_handoff', dict(case_id=case['case_id'], code=manual_reason))
            else:
                self._queue_coordination_event(db, case, 'CASE_CREATED', case['case_id']+'-created')
            return case
        if connection is not None:
            return operation(connection)
        return self.mutate('coordination_manage', payload, actor, operation)

    # 为排班异常或答复条件登记协调触发事件。供 _run_task_automation、confirm.operation 调用。
    @staticmethod
    def _emit_coordination_trigger(db, submission, event_type, event_id, proposal_id):
        if not submission.get('owner_account_id') and event_type != 'CONDITIONAL_ACCEPTANCE':
            return
        payload = dict(proposal_id=proposal_id)
        db.execute("""INSERT OR IGNORE INTO domain_events VALUES(?,'INTAKE',?,?,?,?,NULL)""",
                   (event_id, submission['submission_id'], submission['version'], event_type, canonical(payload)))

    # 消费触发事件并推进协调案件。供 run_once 调用。
    def _consume_coordination_trigger(self, *, handoff_reason=None):
        """Classify a recorded business event before creating any model work."""
        from ..matching.engine import InputError

        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._coordination_paused(db):
                return False
            event = db.execute("""SELECT * FROM domain_events WHERE aggregate_type='INTAKE'
                                  AND processed_at IS NULL ORDER BY rowid LIMIT 1""").fetchone()
            if event is None:
                return False
            code = 'NOT_ELIGIBLE'
            try:
                record, revision, snapshot, entry = self._change_target(db,event['aggregate_id'],event['aggregate_version'])
                if event['type'] in ('DECLINED','CONDITIONAL_ACCEPTANCE'):
                    code = event['type']
                else:
                    proposal_id = json.loads(event['payload'])['proposal_id']
                    require((record.get('automation') or {}).get('proposal_id') == proposal_id,
                            '自动排班已重新计算')
                    proposal, calculated = self._coordination_calculation(db,revision,record['entity_id'],proposal_id,self.now())
                    diagnosis = self._formal_diagnosis(proposal,calculated,self.now())
                    preferred = self._coordination_preference(snapshot,entry)
                    if preferred and not preferred['fits_original_window']:
                        code = 'PREFERRED_WORKER_UNAVAILABLE'
                    elif diagnosis['code']=='NEEDS_LIMITED_SIMULATION' and any(
                            reason in ('NO_FEASIBLE_COMBINATION_ON_GRID','NOT_ASSIGNED_REASON_UNCONFIRMED','CURRENT_POSITION_TRAVEL')
                            for reason in diagnosis['reasons']):
                        code = 'NO_SUGGESTION'
                        task = entry['fit_input']['task']
                        roles = task['roles']
                        # The verified time window is already a constraint. Classify
                        # the conflict when a constrained search also found no combination.
                        constrained = (task.get('required_worker_id') or sum(role['count'] for role in roles)>1 or any(
                            role.get('hard_preferences') or role.get('professional_requirements') or role.get('language_requirements')
                            for role in roles))
                        if constrained and 'NO_FEASIBLE_COMBINATION_ON_GRID' in diagnosis['reasons']:
                            code = 'CONSTRAINT_CONFLICT'
                if code in ('DECLINED','CONDITIONAL_ACCEPTANCE','NO_SUGGESTION','PREFERRED_WORKER_UNAVAILABLE','CONSTRAINT_CONFLICT'):
                    owner = record.get('owner_account_id')
                    if owner or code != 'CONDITIONAL_ACCEPTANCE':
                        require((self.account(owner,db=db) or {}).get('role')=='FAMILY', '原提交账号已失效')
                        self._check_change_owner(db,record,entry['fit_input']['task'],owner)
                    self.create_coordination_case(dict(submission_id=record['submission_id'],
                        expected_request_version=record['version'],trigger=code,trigger_confirmation_id=event['id'],
                        goal='在当前服务条件和授权范围内核对可调整选项'), COORDINATOR, connection=db,
                        handoff_reason=handoff_reason)
            except (InputError, WorkflowError) as error:
                code = getattr(error,'code','NOT_ELIGIBLE')
            db.execute('UPDATE domain_events SET processed_at=? WHERE id=?',(self.now(),event['id']))
            self.audit(db, COORDINATOR, 'coordination_trigger_checked', dict(event_id=event['id'], code=code))
            return True

    # 查询协调处理是否处于暂停状态。供 coordination_case_state、coordination_case_list 调用。
    @staticmethod
    def _coordination_paused(db):
        return bool(db.execute('SELECT paused FROM coordination_settings WHERE id=1').fetchone()[0])

    # 领取一个待处理协调作业并取得租约。供 run_once 调用。
    def _claim_coordination_job(self):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._coordination_paused(db):
                return None
            now = self.now()
            row = db.execute("""SELECT j.* FROM coordination_jobs j JOIN coordination_cases c ON c.id=j.case_id
                              WHERE c.owner_mode='AUTOMATIC' AND c.ownership_epoch=j.ownership_epoch
                                AND c.status IN ('NEW','RUNNING','WAITING_USER','WAITING_STAFF')
                                AND (julianday(j.due_at)<=julianday(?) OR EXISTS(
                                    SELECT 1 FROM coordination_questions q, json_each(q.body,'$.options') opt
                                    WHERE q.case_id=j.case_id AND q.status='AVAILABLE'
                                      AND j.event_id=q.id||'-timeout'
                                      AND json_extract(q.body,'$.expiry_reason') IS NULL
                                      AND julianday(json_extract(opt.value,'$.start'))<=julianday(?)))
                                AND (j.status='QUEUED' OR (j.status='LEASED' AND julianday(j.lease_until)<=julianday(?)))
                                AND NOT EXISTS(SELECT 1 FROM coordination_jobs other
                                    WHERE other.case_id=j.case_id AND other.id!=j.id AND other.status='LEASED'
                                    AND julianday(other.lease_until)>julianday(?))
                              ORDER BY julianday(j.due_at),j.rowid LIMIT 1""", (now, now, now, now)).fetchone()
            if row is None:
                return None
            job = dict(row)
            job.update(lease_owner=uuid4().hex, lease_until=(timestamp(now)+timedelta(seconds=LEASE_SECONDS)).isoformat(),
                       attempts=job['attempts']+1)
            db.execute("UPDATE coordination_jobs SET status='LEASED',lease_owner=?,lease_until=?,attempts=? WHERE id=?",
                       (job['lease_owner'], job['lease_until'], job['attempts'], job['id']))
            job['event'] = json.loads(job.pop('body'))
            return job

    # 核对作业租约是否仍属当前执行者。供 _fail、_invoke 调用。
    def _verify_coordination_lease(self, db, job):
        case = self._coordination_case(db, job['case_id'])
        row = db.execute("SELECT lease_owner,lease_until,status FROM coordination_jobs WHERE id=?", (job['id'],)).fetchone()
        if (self._coordination_paused(db) or case['owner_mode'] != 'AUTOMATIC' or
                case['ownership_epoch'] != job['ownership_epoch'] or not row or row['status'] != 'LEASED' or
                row['lease_owner'] != job['lease_owner'] or timestamp(row['lease_until']) <= timestamp(self.now())):
            raise WorkflowError('OWNERSHIP_CHANGED', '协调执行已暂停、超时或被接管')
        return case

    # 登记本次作业的最终处理状态。供 run_once、_fail 调用。
    def _settle_coordination_job(self, db, job, status):
        db.execute("UPDATE coordination_jobs SET status=?,lease_owner=NULL,lease_until=NULL WHERE id=? AND lease_owner=?",
                   (status, job['id'], job['lease_owner']))
        db.execute('UPDATE domain_events SET processed_at=? WHERE id=?', (self.now(), job['event_id']))

    # 处理对协调案件的人工控制动作。供 do_POST 调用。
    def coordination_control(self, payload, actor):
        # 在数据库事务内处理对协调案件的人工控制动作。供 coordination_control 在写事务中执行。
        def operation(db):
            action = payload.get('action')
            require(action in ('PAUSE','HANDOFF','RESUME','CLOSE'), '协调操作无效')
            case = self._coordination_case(db, text(payload, 'case_id', 160))
            if type(payload.get('expected_version')) is not int or case['version'] != payload['expected_version']:
                raise WorkflowError('VERSION_CONFLICT', '个案已更新，请刷新后操作', current_version=case['version'])
            require(case['status'] != 'CLOSED', '个案已经关闭')
            reason = text(payload, 'reason', 500)
            extra = {}
            if action == 'RESUME':
                require(case['owner_mode'] != 'AUTOMATIC' and not self._coordination_paused(db), '当前无法恢复自动协调')
                resolve_policy(case['policy_version'],case['prompt_version'])
                self._change_target(db, case['submission_id'], case['request_version'])
                if case.get('trigger_confirmation_id') and not case.get('trigger_condition_reviewed'):
                    require(payload.get('condition_reviewed') is True, '恢复前请核实当事人条件及可调整范围')
                    extra['trigger_condition_reviewed'] = True
                status, owner = 'NEW', 'AUTOMATIC'
            else:
                status, owner = {'PAUSE':('PAUSED','PAUSED'), 'HANDOFF':('HANDED_OFF','MANUAL'),
                                 'CLOSE':('CLOSED','MANUAL')}[action]
            if action == 'CLOSE':
                extra['closure'] = dict(closed_by=actor, closed_at=self.now(), reason=reason)
            self._save_coordination_case(db, case, status=status, owner_mode=owner,
                                         ownership_epoch=case['ownership_epoch']+1,
                                         stop_reason='STAFF_CLOSED' if action=='CLOSE' else reason,
                                         pending_question_id=None, **extra)
            self._cancel_case_work(db, case['case_id'], actor)
            if action == 'RESUME':
                self._queue_coordination_event(db, case, 'CASE_RESUMED', f"{case['case_id']}-resume-{case['ownership_epoch']}")
            return case
        return self.mutate('coordination_manage', payload, actor, operation)

    # 取消案件尚未执行的工作。供 _fail、_activate 调用。
    def _cancel_case_work(self, db, case_id, actor):
        db.execute("UPDATE coordination_jobs SET status='CANCELLED' WHERE case_id=? AND status IN ('QUEUED','LEASED')", (case_id,))
        questions = db.execute("SELECT id,body FROM coordination_questions WHERE case_id=? AND status='AVAILABLE'",
                               (case_id,)).fetchall()
        db.execute("UPDATE coordination_questions SET status='CANCELLED' WHERE case_id=? AND status='AVAILABLE'", (case_id,))
        now = timestamp(self.now())
        for question in questions:
            deadline, _ = reply_deadline(json.loads(question['body']))
            stage = 'EXPIRED' if deadline<=now else 'CANCELLED'
            self._notification_receipt(db, question['id'], 'IN_APP', stage, actor, case_id)

    # 设置协调处理的暂停或恢复状态。供 do_POST 调用。
    def set_coordination_pause(self, payload, actor):
        # 在数据库事务内设置协调处理的暂停或恢复状态。供 set_coordination_pause 在写事务中执行。
        def operation(db):
            paused = payload.get('paused')
            require(type(paused) is bool, '请选择启用或暂停')
            text(payload, 'reason', 500)
            db.execute('UPDATE coordination_settings SET paused=? WHERE id=1', (int(paused),))
            if paused:
                rows = db.execute("""SELECT body FROM coordination_cases WHERE owner_mode='AUTOMATIC'
                                     AND status IN ('NEW','RUNNING','WAITING_USER','WAITING_STAFF')""").fetchall()
                for row in rows:
                    case = json.loads(row['body'])
                    self._save_coordination_case(db, case, status='PAUSED', owner_mode='PAUSED',
                                                 ownership_epoch=case['ownership_epoch']+1,
                                                 pending_question_id=None, stop_reason='GLOBAL_PAUSE')
                    self._cancel_case_work(db, case['case_id'], actor)
            return {'paused': paused}
        return self.mutate('coordination_manage', payload, actor, operation)
