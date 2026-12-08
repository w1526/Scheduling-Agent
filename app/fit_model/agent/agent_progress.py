"""Read-only, object-scoped projections of real intake, scheduling and service records."""
import json

from ..matching.engine import timestamp
from ..core.workflow_contracts import WorkflowError


PHASES = {
    'PENDING': ('待站点审核', '需求申请已经保存，站点审核后才能进入排班。'),
    'RETURNED': ('待补充资料', '站点已退回申请，请按意见补充原申请。'),
    'APPROVED': ('已审核，等待安排', '您的需求已通过审核，正在等待站点安排护工。'),
    'PROPOSED': ('已有建议，等待确认', '这是待确认的排班建议，各方接受并正式锁定后才算已安排。'),
    'COMMITTED': ('已正式安排', '正式安排已锁定，实际开始情况以护工提交的记录为准。'),
    'IN_PROGRESS': ('服务进行中', '已保存实际开始记录，尚未提交实际结束记录。'),
    'PAUSED': ('服务已暂停', '服务暂停中，尚未记录实际结束，不表示人员已释放。'),
    'PENDING_CONFIRMATION': ('已结束，待确认完成', '护工已提交完成记录，站点会联系老人或有权代为确认的人。'),
    'NEEDS_REVIEW': ('完成情况待核实', '服务有未全部完成、异议或异常，等待站点核实处理。'),
    'CONFIRMED': ('已确认完成', '服务已有明确的完成确认或核实结论。'),
    'CLOSED_INCOMPLETE': ('已按未全部完成结案', '本次已按未全部完成结案，不计为全部完成。'),
    'HISTORICAL_UNKNOWN': ('历史已结束，确认依据待核对', '历史记录没有明确的完成确认状态，不能据此认定已确认完成。'),
    'ARRANGEMENT_CANCELLED': ('安排已取消', '这次正式安排已取消，不表示需求申请已关闭。'),
    'ARRANGEMENT_REPLACED': ('旧安排已替换', '这次安排已被新的正式安排替换，旧记录保留供核对。'),
    'CANCELLED': ('需求已关闭', '需求已有明确的关闭记录，历史申请和安排仍保留。'),
    'EXPIRED': ('过期未安排', '站点已将过期且未安排的需求明确归档。'),
    'UNKNOWN': ('当前状态待核对', '现有记录不足以确定后续状态，请联系站点核对，不自动推断完成或关闭。'),
}
OPERATION_KINDS = frozenset(('agent_write', 'agent_draft', 'agent_message', 'agent_submit'))


# 选取允许展示的记录字段。供 _agent_assignment_progress、_agent_current_proposal 调用。
def select(record, keys):
    return {key: record[key] for key in keys if key in record}


# 判断指定时间是否已经到期。供 _agent_assignment_progress、_agent_current_proposal 调用。
def due(value, now):
    if not value:
        return False
    try:
        return timestamp(value) <= timestamp(now)
    except (ValueError, TypeError):
        return False


# 构造带责任方和关联记录的待办事项。供 _agent_assignment_progress、_agent_project_request 调用。
def followup(code, title, detail, owner='STATION', **references):
    return dict(code=code, title=title, detail=detail, owner=owner, **references)


class AgentProgressMixin:
    # 判断操作者是否具有站点侧查看权限。供 _agent_request_visible、_agent_project_request 调用。
    def _agent_progress_staff(self, actor, db=None):
        return actor == 'local-admin' or (self.account(actor, db=db) or {}).get('role') == 'ADMIN'

    # 判断操作者能否查看这份需求。供 agent_request_progress、family_state 调用。
    def _agent_request_visible(self, record, actor, db=None):
        origins = [record.get('agent_origin', {})] + record.get('agent_origin_history', [])
        return self._agent_progress_staff(actor, db=db) or any(origin.get('actor') == actor for origin in origins)

    # 读取生成进度视图所需的快照。供 agent_request_history、agent_request_progress 调用。
    def _agent_progress_snapshot(self, db):
        row = db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
        return (row['revision'], json.loads(row['snapshot'])) if row else (0, {})

    # 从正式安排和服务记录推导履约进度。供 _agent_project_request 调用。
    def _agent_assignment_progress(self, db, row, snapshot, now):
        saved = json.loads(row['body'])
        result = select(saved, ('start', 'end', 'location', 'actual_start', 'actual_end',
                                'confirmed_at', 'cancelled_at', 'cancellation_reason'))
        result.update(assignment_id=row['id'], status=row['status'], participants=[])
        for role in saved.get('roles', []):
            worker = snapshot.get('workers', {}).get(role['worker_id'], {})
            result['participants'].append(dict(name=worker.get('name') or role['worker_id'], role='执行护理'))
        for role in saved.get('supervision', []):
            worker = snapshot.get('workers', {}).get(role['supervisor_id'], {})
            result['participants'].append(dict(name=worker.get('name') or role['supervisor_id'], role='现场监督'))
        service = db.execute('SELECT * FROM services WHERE assignment_id=?', (row['id'],)).fetchone()
        phase = {'CANCELLED': 'ARRANGEMENT_CANCELLED', 'REPLACED': 'ARRANGEMENT_REPLACED'}.get(row['status'], row['status'])
        phase = phase if phase in PHASES else 'UNKNOWN'
        followups = []
        if service:
            body = json.loads(service['body'])
            view = select(body, ('started_at', 'ended_at', 'completion', 'items', 'completion_note'))
            view.update(service_id=service['id'], version=service['version'], status=service['status'],
                        closure_status=body.get('closure_status') or 'HISTORICAL_UNKNOWN',
                        completion_history=[select(item, ('decision', 'status', 'source', 'occurred_at', 'recorded_at', 'note'))
                                            for item in body.get('completion_history', [])])
            result['service'] = view
            if service['status'] == 'COMPLETED':
                valid_closures = ('PENDING_CONFIRMATION', 'NEEDS_REVIEW', 'CONFIRMED', 'CLOSED_INCOMPLETE', 'HISTORICAL_UNKNOWN')
                phase = view['closure_status'] if view['closure_status'] in valid_closures else 'UNKNOWN'
            elif service['status'] in ('IN_PROGRESS', 'PAUSED'):
                phase = service['status']
                if due(body.get('expected_end') or saved.get('expected_actual_end') or saved.get('end'), now):
                    followups.append(followup('FINISH_UNREPORTED', '完成情况待核实',
                        '已经超过预计结束时间，尚无实际完工记录；不自动补写完工或释放人员。', service_id=service['id']))
            elif service['status'] != 'NOT_STARTED':
                phase = 'UNKNOWN'
            if body.get('exceptions'):
                followups.append(followup('SERVICE_EXCEPTION', '服务异常待站点处理', '已有实际异常记录，请联系站点核实处理。',
                                           service_id=service['id']))
            if phase in ('PENDING_CONFIRMATION', 'NEEDS_REVIEW', 'HISTORICAL_UNKNOWN', 'UNKNOWN'):
                followups.append(followup(phase, PHASES[phase][0], PHASES[phase][1], service_id=service['id']))
        elif row['status'] == 'COMPLETED':
            phase = 'HISTORICAL_UNKNOWN'
            followups.append(followup(phase, PHASES[phase][0], PHASES[phase][1]))
        if row['status'] == 'COMMITTED' and (not service or service['status'] == 'NOT_STARTED') and due(saved.get('start'), now):
            followups.append(followup('START_UNREPORTED', '实际服务情况待核对',
                '已到约定开始时间，尚无实际开始记录，请联系站点核对。'))
            if due(saved.get('end'), now):
                followups.append(followup('FINISH_UNREPORTED', '完成情况待核实',
                    '约定结束时间已过，但没有实际完工记录，不能据此认定服务已完成。'))
        result.update(phase=phase, label=PHASES[phase][0], explanation=PHASES[phase][1], followups=followups)
        return result

    # 查找当前需求仍有效的排班草案。供 _agent_project_request 调用。
    def _agent_current_proposal(self, db, task_id, revision, now):
        for row in db.execute("SELECT * FROM proposals WHERE status='PROPOSED' AND revision=? ORDER BY rowid DESC", (revision,)):
            body = json.loads(row['body'])
            if not any(entry['fit_input']['task']['task_id'] == task_id for entry in body.get('snapshot', {}).get('tasks', [])):
                continue
            result = json.loads(row['result'])
            if not result.get('expires_at') or due(result['expires_at'], now):
                continue
            assignment = next((item for item in result.get('assignments', []) if item['task_id'] == task_id), None)
            view = select(result, ('proposal_id', 'proposal_version', 'expires_at', 'solver_status'))
            view['status'] = 'PROPOSED'
            view['has_suggestion'] = bool(assignment)
            if assignment:
                view['suggested_time'] = select(assignment, ('start', 'end'))
                view['explanation'] = PHASES['PROPOSED'][1]
            else:
                view['explanation'] = ('本次求解尚未得出可用方案，不能认定无人可用。' if result.get('solver_status') == 'UNKNOWN' else
                                       '本次方案尚未为这项需求形成安排；求解结果不能作为正式安排或通知送达的依据。')
            return view
        return None

    # 汇总一份申请的审核、排班、履约及待办状态。供 agent_request_history、agent_request_progress 调用。
    def _agent_project_request(self, db, record, actor, revision, snapshot, now):
        task_id = record['entity_id']
        entry = next((item for item in snapshot.get('tasks', []) if item['fit_input']['task']['task_id'] == task_id), None)
        phase = record['status'] if record['status'] in PHASES else 'UNKNOWN'
        closure = record.get('closure') or (entry or {}).get('closed')
        arrangements = [self._agent_assignment_progress(db, row, snapshot, now) for row in db.execute(
            'SELECT * FROM assignments WHERE task_id=? ORDER BY rowid', (task_id,))]
        relevant = [item for item in arrangements if item['status'] not in ('CANCELLED', 'REPLACED')]
        proposal = None
        followups = []
        if relevant:
            active = [item for item in relevant if item['status'] in ('COMMITTED', 'IN_PROGRESS', 'PAUSED')]
            current = (active or relevant)[-1]
            phase = current['phase']
            followups.extend(current['followups'])
        elif closure:
            phase = closure['status'] if closure.get('status') in ('CANCELLED', 'EXPIRED') else 'UNKNOWN'
        elif phase == 'APPROVED':
            if entry is None:
                phase = 'UNKNOWN'
            else:
                proposal = self._agent_current_proposal(db, task_id, revision, now)
                if proposal and proposal['has_suggestion']:
                    phase = 'PROPOSED'
        if phase in ('PENDING', 'RETURNED', 'APPROVED', 'PROPOSED', 'UNKNOWN'):
            title = {'PENDING': '等待站点审核', 'RETURNED': '按退回意见补充原申请',
                     'APPROVED': '等待站点排班', 'PROPOSED': '等待各方确认并正式锁定', 'UNKNOWN': '请站点核对当前状态'}[phase]
            followups.append(followup(phase, title, PHASES[phase][1], 'USER' if phase == 'RETURNED' else 'STATION'))
        if phase in ('PENDING', 'RETURNED', 'APPROVED', 'PROPOSED') and due(record['data'].get('end'), now):
            followups.append(followup('WINDOW_ELAPSED', '需求时间范围已过',
                '填写的最晚服务时间已过，请联系站点确认是改时间还是关闭需求。'))
        for item in followups:
            item.update(submission_id=record['submission_id'], task_id=task_id)
        result = dict(submission_id=record['submission_id'], task_id=task_id, elder_id=record['elder_id'],
                      phase=phase, label=PHASES[phase][0], explanation=PHASES[phase][1],
                      submitted_at=record['submitted_at'], updated_at=record['updated_at'],
                      intake=dict(status=record['status'], version=record['version'],
                                  reviews=[select(item, ('decision', 'reason', 'reviewed_at')) for item in record.get('reviews', [])]),
                      request=select(record['data'], ('service_type', 'items', 'start', 'end', 'duration_minutes', 'location')),
                      arrangements=arrangements, proposal=proposal, followups=followups,
                      can_revise=record['status'] == 'RETURNED' and
                          (self._agent_progress_staff(actor, db=db) or record.get('agent_origin', {}).get('actor') == actor),
                      notification=dict(channel='NOT_CONNECTED', message='当前系统没有接通真实通知渠道，请向站点核实实际通知情况。'))
        if record.get('automation'):
            result['automation']=select(record['automation'],('status','message','proposal_id'))
            if phase=='APPROVED' and record['automation'].get('message'):
                result['explanation']=record['automation']['message']
        if closure:
            result['closure'] = select(closure, ('status', 'at', 'reason'))
        return result

    # 分页读取老人名下的需求进度。供 agent_followups 调用。
    def agent_request_history(self, elder_id, actor, *, limit=20, before=None):
        if type(limit) is not int or not 1 <= limit <= 50 or (before is not None and (type(before) is not int or before < 1)):
            raise WorkflowError('AGENT_INVALID_PAGE', '请使用有效的记录分页范围。', 422)
        with self.connect() as db:
            db.execute('BEGIN')
            self._agent_profile(db, elder_id, actor)
            sql = "SELECT rowid,body FROM intake_submissions WHERE kind='TASK' AND json_extract(body,'$.elder_id')=?"
            args = [elder_id]
            if not self._agent_progress_staff(actor, db=db):
                sql += " AND (json_extract(body,'$.agent_origin.actor')=? OR EXISTS (SELECT 1 FROM json_each(intake_submissions.body,'$.agent_origin_history') AS origin WHERE json_extract(origin.value,'$.actor')=?))"
                args.extend((actor, actor))
            if before is not None:
                sql += ' AND rowid<?'
                args.append(before)
            rows = db.execute(sql + ' ORDER BY rowid DESC LIMIT ?', args + [limit + 1]).fetchall()
            revision, snapshot = self._agent_progress_snapshot(db)
            now = self.now()
            items = [self._agent_project_request(db, json.loads(row['body']), actor, revision, snapshot, now) for row in rows[:limit]]
            return dict(elder_id=elder_id, items=items, next_cursor=rows[limit-1]['rowid'] if len(rows) > limit else None,
                        followups=[item for request in items for item in request['followups']],
                        revision=revision, server_time=now)

    # 查询指定申请当前的业务进度。供 agent_get 调用。
    def agent_request_progress(self, submission_id, actor):
        self.allow(actor, 'agent_read')
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'", (submission_id,)).fetchone()
            record = json.loads(row['body']) if row else {}
            if not record or not self._agent_request_visible(record, actor):
                raise WorkflowError('AGENT_FORBIDDEN', '无法访问这份需求记录。', 403)
            self._agent_profile(db, record['elder_id'], actor)
            revision, snapshot = self._agent_progress_snapshot(db)
            return dict(self._agent_project_request(db, record, actor, revision, snapshot, self.now()),
                        revision=revision, server_time=self.now())

    # 从需求历史汇总待跟进事项。在 agent_get 中注册为路由目标。
    def agent_followups(self, elder_id, actor, *, limit=20, before=None):
        page = self.agent_request_history(elder_id, actor, limit=limit, before=before)
        return dict(elder_id=elder_id, items=page['followups'], next_cursor=page['next_cursor'],
                    revision=page['revision'], server_time=page['server_time'])

    # 按请求标识查找助手操作结果以支持断线恢复。供 agent_get 调用。
    def agent_operation_result(self, kind, request_id, actor):
        self.allow(actor, 'agent_read')
        if kind not in OPERATION_KINDS or not isinstance(request_id, str) or not 0 < len(request_id) <= 200:
            raise WorkflowError('AGENT_INVALID_OPERATION', '请使用有效的助手操作编号。', 422)
        unknown = dict(status='NOT_FOUND', message='暂未查到已保存的操作结果；这不代表操作确定失败，请稍后核对。')
        with self.connect() as db:
            db.execute('BEGIN')
            row = db.execute('SELECT body,result FROM workflow_requests WHERE kind=? AND key=?', (kind, request_id)).fetchone()
            if not row:
                return unknown
            body = json.loads(row['body'])
            if body.get('actor') != actor:
                return unknown
            saved = json.loads(row['result'])
            result = dict(status='RECORDED', kind=kind, request_id=request_id)
            if saved.get('session_id'):
                session = self._agent_session(db, saved['session_id'], actor)
                result.update(session_id=session['session_id'], elder_id=session['elder_id'],
                              session_status=session['status'], processing=bool(session.get('pending')))
            else:
                elder_id = saved.get('elder_id') or body.get('payload', {}).get('elder_id')
                if not elder_id:
                    return unknown
                self._agent_profile(db, elder_id, actor)
                result['elder_id'] = elder_id
            return result
