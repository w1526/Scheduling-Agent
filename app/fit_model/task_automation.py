"""Deterministic task compilation and automatic post-approval planning."""
import json
from datetime import timedelta
from uuid import uuid4
from .engine import timestamp
from .scheduling import require
from .intake_preferences import automatic_preferences
from .care_skills import item_requirements
from .workflow_contracts import BUSINESS_WORKER


_AUTOMATION_FAILURE_REASONS = {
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
}


def compile_task(record, now, *, automatic=None):
    from .agent_contracts import readiness
    data = record['data']
    ready = readiness(data, now)
    if automatic is None:
        automatic = automatic_preferences(record)
    languages, qualifications, unresolved = [], [], []
    for r in automatic['pending']:
        if r.get('category') in ('LANGUAGE', 'QUALIFICATION') and r.get('kind') == 'HARD' and r.get('normalized_value'):
            (languages if r['category'] == 'LANGUAGE' else qualifications).append(r['normalized_value'])
        elif r.get('kind') in ('HARD', 'UNSPECIFIED'):
            unresolved.append(r['value'])
    input_issues = ready['missing'] + ready['issues']
    issues = input_issues + ['需要向提交人澄清：' + value for value in unresolved]
    origin = record.get('agent_origin') or {}
    fields = origin.get('fields', {})
    item_source = origin.get('sources', {}).get('items', {})
    item_excerpt = item_source.get('excerpt') or ''
    item_review = item_source.get('kind')=='MODEL_CANDIDATE' and any(
        item not in item_excerpt for item in data['items'])
    if item_review:
        issues.append('服务项目措辞与引用原话不一致，请核对后填写。')
    return dict(ready=not issues, issues=issues, input_issues=input_issues, unresolved_requirements=unresolved,
                item_review=dict(items=data['items'],excerpt=item_excerpt) if item_review else None,
                defaults=dict(worker_count=fields.get('worker_count', 1), priority=1,
                payment_status='NOT_REQUIRED', equipment_status='NOT_REQUIRED'),
                preferences=automatic['choices'], language_requirements=languages, professional_requirements=qualifications,
                skill_requirements=list(item_requirements(data['items']).values()) if data.get('skill_matching') else [])


class TaskAutomationMixin:
    def task_review_summary(self, record):
        if record['kind']!='TASK':
            return record
        automatic = automatic_preferences(record)
        view = dict(record,system_review=compile_task(record,self.now(),automatic=automatic))
        if record.get('agent_origin'):
            view['automatic_preferences'] = automatic
        job = record.get('automation')
        if job and job['status'] == 'NEEDS_ATTENTION':
            reason = _AUTOMATION_FAILURE_REASONS.get(job.get('code'), '自动排班处理异常。请重试，若再次失败请联系站点管理员。')
            view['automation'] = dict(job, failure_reason=reason)
        return view

    def run_task_automation(self, payload, actor):
        return self._run_task_automation(payload['submission_id'], actor)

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

    def _run_task_automation(self, sid, actor, *, recovery=False):
        self.allow(actor, 'automation_recover' if recovery else 'intake_review')
        lease_id = uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()
            require(row is not None, '申请不存在')
            record=json.loads(row['body']); job=record.get('automation')
            require(record['status']=='APPROVED' and job is not None, '该申请不在自动排班流程中')
            if job['status'] in ('PROPOSED','NO_SUGGESTION') or (recovery and job['status']=='NEEDS_ATTENTION'):
                return record
            if job['status']=='RUNNING' and job.get('lease_until') and timestamp(job['lease_until'])>timestamp(self.now()):
                return record
            job.update(status='RUNNING', lease_id=lease_id, attempts=job.get('attempts', 0)+1,
                       lease_until=(timestamp(self.now())+timedelta(minutes=3)).isoformat())
            job.pop('code', None)
            job['message'] = '审核已通过，正在自动计算匹配与排班。'
            self._store_intake(db,record)
        try:
            # Stable key also recovers a crash after proposal creation but before recording its ID.
            key='intake-plan-'+sid+'-'+str(job['version'])
            with self.connect() as db:
                saved=db.execute("SELECT result FROM workflow_requests WHERE kind='solve' AND key=?",(key,)).fetchone()
            if saved:
                proposal=json.loads(saved['result'])
            else:
                self.recompute(dict(task_id=record['entity_id']),actor)
                proposal=self.plan_with_travel(dict(request_id=key, backend='CP_SAT'),actor)
            update=dict(status='PROPOSED' if any(a['task_id']==record['entity_id'] for a in proposal['assignments']) else 'NO_SUGGESTION',
                        proposal_id=proposal['proposal_id'], message='已自动计算匹配并生成排班建议，等待双方确认。' if any(a['task_id']==record['entity_id'] for a in proposal['assignments']) else '已完成自动计算，暂未找到可用安排，请处理人员、时间或资源条件。')
        except Exception as exc:
            code = getattr(exc, 'code', None)
            update=dict(status='NEEDS_ATTENTION', code=code if isinstance(code,str) and code in _AUTOMATION_FAILURE_REASONS else 'AUTOMATION_FAILED',
                        message='审核已通过，自动排班暂未完成。')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            record=json.loads(db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()['body'])
            current = record['automation']
            if current.get('lease_id') != lease_id or current['version'] != job['version']:
                return record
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
