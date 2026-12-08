"""Deterministic task compilation and automatic post-approval planning."""
import json
import logging
from datetime import timedelta
from uuid import uuid4
from ..matching.engine import timestamp
from .scheduling import require
from ..admission.intake_preferences import automatic_preferences, task_form_options
from ..matching.care_skills import item_requirements, reviewed_service_type, walking_clarifications, walking_languages
from ..core.workflow_contracts import BUSINESS_WORKER


_AUTOMATION_FAILURE_REASONS = {
    'SERVICE_MATCHING_UPDATED': '服务匹配条件已更新，请重试自动排班。',
    'ACTIVE_SERVICE_REVIEW_REQUIRED': '已有服务超过预计结束时间，尚未登记完工。请在超时安排中核实实际情况，再重试。',
    'EXISTING_ASSIGNMENT_REVIEW_REQUIRED': '已有正式安排未通过当前资源或资格检查。请复核正式安排，再重试。',
    'VERSION_CONFLICT': '计算期间站点资料已更新。请核对最新资料后重试。',
    'MAP_CONFIG_ERROR': '地图服务配置有误。请检查配置，或核实后手动登记通勤时间。',
    'MAP_RATE_LIMITED': '地图服务请求过多。请稍后重试，或核实后手动登记通勤时间。',
    'MAP_UNAVAILABLE': '暂时无法连接地图服务。请稍后重试，或核实后手动登记通勤时间。',
    'MAP_RESPONSE_INVALID': '地图服务返回的路线资料无效。请重新查询，或核实后手动登记通勤时间。',
    'MAP_NO_ROUTE': '地图未找到可通行路线。请核对落点、出行方式和通勤时间。',
    'MAP_POINT_TOO_FAR': '地图落点距道路过远。请选择实际出入口后重试。',
    'MAP_ROUTE_TOO_LONG': '地图计算的路线超出本站服务范围。请核对地点和通勤时间。',
    'MAP_TOO_MANY_POINTS': '需要查询的地点过多。请补齐已核实的通勤资料后重试。',
    'TRAVEL_PREPARATION_BUSY': '系统正在检查通勤资料，等当前检查完成后可重新自动排班。',
    'SOLVER_UNAVAILABLE': '生成排班建议时，自动排班组件未能加载。请联系站点管理员恢复组件，也可以先用排班管理里的精确网格搜索生成建议。',
}

_AUTOMATION_STAGES = {
    'MATCHING': '计算护工匹配',
    'TRAVEL': '检查通勤资料',
    'PLANNING': '生成排班建议',
}

logger = logging.getLogger(__name__)


# 读取本次自动排班所关联的通勤准备报告。供 task_review_summary、_run_task_automation 调用。
def saved_travel_report(db, key):
    row = db.execute("""SELECT result FROM workflow_requests WHERE kind='travel_auto' AND key GLOB ?
                        ORDER BY rowid DESC LIMIT 1""", ('schedule-travel-'+key+'-*',)).fetchone()
    return json.loads(row['result']) if row else None


# 把申请编成待审核条件、默认值和需澄清问题。供 task_review_summary、review_intake.operation 调用。
def compile_task(record, now, *, automatic=None):
    from ..agent.agent_contracts import readiness
    data = record['data']
    ready = readiness(data, now)
    if automatic is None:
        automatic = automatic_preferences(record)
    options, unresolved = task_form_options(record, automatic)
    input_issues = ready['missing'] + ready['issues']
    issues = input_issues + ['需要向提交人澄清：' + value for value in unresolved]
    origin = record.get('agent_origin') or {}
    item_source = origin.get('sources', {}).get('items', {})
    item_excerpt = item_source.get('excerpt') or ''
    latest_review = next((review for review in reversed(record.get('reviews', []))
                          if review['decision']=='APPROVE'), {})
    reviewed_items = record.get('reviewed_items', latest_review.get('verified_items'))
    items = reviewed_items or data['items']
    item_review = not reviewed_items and item_source.get('kind')=='MODEL_CANDIDATE' and any(
        item not in item_excerpt for item in items)
    skills = list(item_requirements(items).values()) if data.get('skill_matching') else []
    questions = walking_clarifications(items, data.get('service_type')) if skills else []
    if item_review:
        issues.append('服务项目措辞与引用原话不一致，请核对后填写。')
    issues.extend(questions)
    return dict(ready=not issues, issues=issues, input_issues=input_issues, unresolved_requirements=unresolved,
                item_review=dict(items=items,excerpt=item_excerpt or '、'.join(items),
                                 question=questions[0] if questions else None)
                if item_review or questions else None,
                defaults=dict(worker_count=options.get('worker_count', 1), priority=1,
                payment_status='NOT_REQUIRED', equipment_status='NOT_REQUIRED'),
                service_type=reviewed_service_type(items, data['service_type']) if skills else data['service_type'],
                preferences=options['preferences'],
                language_requirements=list(dict.fromkeys(options['language_requirements']+walking_languages(items))),
                professional_requirements=options['professional_requirements'],
                skill_requirements=skills)


class TaskAutomationMixin:
    # 汇总审核所需资料并展示自动排班进度。供 inspect 调用。
    def task_review_summary(self, record, db=None):
        if record['kind']!='TASK':
            return record
        automatic = automatic_preferences(record)
        view = dict(record,system_review=compile_task(record,self.now(),automatic=automatic))
        if record.get('agent_origin'):
            view['automatic_preferences'] = automatic
        job = record.get('automation')
        if job and job['status'] == 'NEEDS_ATTENTION':
            stage = _AUTOMATION_STAGES.get(job.get('failure_stage'))
            reason = _AUTOMATION_FAILURE_REASONS.get(job.get('code'))
            if not reason:
                reason = (f'审核已通过，系统在「{stage}」时中止。' if stage else
                          '审核已通过，自动排班中止。旧记录未保存具体出错原因。')
            view['automation'] = dict(job, failure_reason=reason)
            if db is not None and job.get('code') in ('AUTOMATION_FAILED', 'SOLVER_UNAVAILABLE') and job.get('failure_stage') != 'MATCHING':
                key = f"intake-plan-{record['submission_id']}-{job['version']}"
                report = saved_travel_report(db, key) or {}
                location = record['data'].get('location')
                # The report covers the whole site. Only show issues involving this request.
                view['automation']['travel_issues'] = [
                    issue for issue in report.get('issues', [])
                    if location and location in (issue.get('location'), issue.get('source'), issue.get('target'))]
        return view

    # 校验入口参数并启动或重试指定申请的自动排班。供 review_intake 调用。
    def run_task_automation(self, payload, actor):
        retry_version = payload.get('retry_version')
        if 'retry_version' in payload:
            require(type(retry_version) is int and retry_version > 0, '请刷新后重试自动排班')
        return self._run_task_automation(payload['submission_id'], actor, retry_version=retry_version)

    # 查找待执行或租约到期的自动排班作业并恢复。在 run_business_jobs 中作为回调使用。
    def _recover_task_automation(self, limit=8):
        """The approved intake record is the durable job, committed with the review."""
        with self.connect() as db:
            ids = [row['id'] for row in db.execute(
                """SELECT id FROM intake_submissions WHERE kind='TASK' AND status='APPROVED'
                   AND (json_extract(body,'$.automation.status')='QUEUED'
                        OR (json_extract(body,'$.automation.status')='RUNNING'
                            AND coalesce(julianday(json_extract(body,'$.automation.lease_until')),0)
                                <= julianday(?))) ORDER BY rowid LIMIT ?""", (self.now(), limit))]
        return [self._run_task_automation(sid, BUSINESS_WORKER, recovery=True) for sid in ids]

    # 领取作业、重算匹配、生成排班草案并记回处理结果。由 run_task_automation 或 _recover_task_automation 调用，再经 recompute 与 plan_with_travel 生成建议。
    def _run_task_automation(self, sid, actor, *, recovery=False, retry_version=None):
        self.allow(actor, 'automation_recover' if recovery else 'intake_review')
        lease_id = uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()
            require(row is not None, '申请不存在')
            record=json.loads(row['body']); job=record.get('automation')
            if recovery and (record['status'] != 'APPROVED' or job is None):
                return record
            require(record['status']=='APPROVED' and job is not None, '该申请不在自动排班流程中')
            if retry_version is not None:
                if retry_version != job['version'] or job['status'] not in ('NO_SUGGESTION', 'NEEDS_ATTENTION'):
                    return record
                task_id = record['entity_id']
                require(not db.execute("""SELECT 1 FROM assignments WHERE task_id=?
                                   AND status NOT IN ('CANCELLED','REPLACED')""", (task_id,)).fetchone(),
                        '该需求已有正式安排或服务记录，请查看原安排')
                _, snapshot = self.state(db)
                entry = next((e for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == task_id), None)
                require(entry and not entry.get('closed'), '找不到仍待安排的需求')
                require(not entry.get('pending_request_change'), '该需求已有待处理的变更，请先处理原变更')
                task = entry['fit_input']['task']
                now = timestamp(self.now())
                require(max(timestamp(task['time_window']['start']), now) + timedelta(minutes=task['duration_minutes'])
                        <= timestamp(task['time_window']['end']), '剩余时间不足以完成服务，请先更新服务时间')
                job['version'] += 1
                job.pop('proposal_id', None)
                job.pop('finished_at', None)
            elif job['status'] in ('PROPOSED','NO_SUGGESTION') or (recovery and job['status']=='NEEDS_ATTENTION'):
                return record
            if job['status']=='RUNNING' and job.get('lease_until') and timestamp(job['lease_until'])>timestamp(self.now()):
                return record
            job.update(status='RUNNING', lease_id=lease_id, attempts=job.get('attempts', 0)+1,
                       lease_until=(timestamp(self.now())+timedelta(minutes=3)).isoformat())
            job.pop('code', None)
            job.pop('failure_stage', None)
            job.pop('assignment_id', None)
            job['message'] = '审核已通过，正在自动计算匹配与排班。'
            self._store_intake(db,record)
        stage = 'PLANNING'
        key = f"intake-plan-{sid}-{job['version']}"
        try:
            # Stable key also recovers a crash after proposal creation but before recording its ID.
            with self.connect() as db:
                saved=db.execute("SELECT result FROM workflow_requests WHERE kind='solve' AND key=?",(key,)).fetchone()
            if saved:
                proposal=json.loads(saved['result'])
            else:
                stage = 'MATCHING'
                self.recompute(dict(task_id=record['entity_id']),actor)
                stage = 'TRAVEL' if self.automatic_travel else 'PLANNING'
                proposal=self.plan_with_travel(dict(request_id=key, backend='CP_SAT'),actor)
            update=dict(status='PROPOSED' if any(a['task_id']==record['entity_id'] for a in proposal['assignments']) else 'NO_SUGGESTION',
                        proposal_id=proposal['proposal_id'], message='已自动计算匹配并生成排班建议，等待双方确认。' if any(a['task_id']==record['entity_id'] for a in proposal['assignments']) else '已完成自动计算，暂未找到可用安排，请处理人员、时间或资源条件。')
        except Exception as exc:
            code = getattr(exc, 'code', None)
            known = isinstance(code, str) and code in _AUTOMATION_FAILURE_REASONS
            if not known or code == 'SOLVER_UNAVAILABLE':
                logger.exception('Automatic scheduling failed for task %s (job version %s)',
                                 record['entity_id'], job['version'])
            update=dict(status='NEEDS_ATTENTION', code=code if known else 'AUTOMATION_FAILED',
                        failure_stage=stage, message='审核已通过，自动排班暂未完成。')
            if code == 'ACTIVE_SERVICE_REVIEW_REQUIRED':
                update['assignment_id'] = getattr(exc, 'assignment_id', None)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            record=json.loads(db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()['body'])
            current = record.get('automation') or {}
            if current.get('lease_id') != lease_id or current['version'] != job['version']:
                return record
            if update.get('failure_stage') == 'TRAVEL' and saved_travel_report(db, key):
                update['failure_stage'] = 'PLANNING'
            current.pop('lease_id', None)
            current.pop('lease_until', None)
            current.update(update, finished_at=self.now())
            self._store_intake(db,record)
            if current.get('event_id'):
                db.execute("UPDATE outbox SET status=?,attempts=attempts+1 WHERE id=? AND kind='RESCHEDULE'",
                           ('PENDING' if update['status']=='NEEDS_ATTENTION' else 'DELIVERED', current['event_id']))
            if update['status']=='NO_SUGGESTION':
                self._emit_coordination_trigger(db,record,'NO_SUGGESTION',f'intake-unassigned-{sid}-{current["version"]}',
                                                update['proposal_id'])
            elif update['status']=='PROPOSED':
                snapshot = self.state(db)[1]
                task = next((entry['fit_input']['task'] for entry in snapshot['tasks']
                             if entry['fit_input']['task']['task_id']==record['entity_id']),{})
                if task.get('preferred_worker_id') and not task.get('required_worker_id'):
                    self._emit_coordination_trigger(db,record,'PREFERRED_WORKER_UNAVAILABLE',
                                                    f'intake-preference-{sid}-{current["version"]}',update['proposal_id'])
            self.audit(db,actor,'intake_automation',dict(submission_id=sid,**update))
        return record
