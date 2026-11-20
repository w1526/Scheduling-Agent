"""Attested family completion replies and explicit administrative resolutions."""
import json
from uuid import uuid4
from .engine import canonical, feedback_mode, timestamp
from .scheduling import require
from .workflow_contracts import WorkflowError


class CompletionMixin:
    def complete_service(self, payload, actor):
        def operation(db):
            row = db.execute('SELECT * FROM services WHERE id=?', (payload['service_id'],)).fetchone()
            require(row is not None and row['status'] == 'COMPLETED', '请先提交实际服务结束记录')
            body = json.loads(row['body'])
            if payload.get('expected_version') != row['version']:
                raise WorkflowError('VERSION_CONFLICT', '服务记录已更新，请刷新后重试')
            assignment = db.execute('SELECT body FROM assignments WHERE id=?', (row['assignment_id'],)).fetchone()
            assignment_version = json.loads(assignment['body']).get('assignment_version') if assignment else None
            if 'assignment_version' in payload and payload['assignment_version'] != assignment_version:
                raise WorkflowError('VERSION_CONFLICT', '服务安排版本已更新，请刷新后重试')
            current = body.get('closure_status', 'PENDING_CONFIRMATION')
            require(current in ('PENDING_CONFIRMATION', 'NEEDS_REVIEW'), '本次服务已经结案，不能重复处理')
            decision = payload.get('decision')
            require(decision in ('CONFIRM', 'DISPUTE', 'RESOLVE_COMPLETE', 'CLOSE_INCOMPLETE'), '请选择有效的处理方式')
            for key in ('note', 'respondent'):
                require(isinstance(payload.get(key), str) and 0 < len(payload[key].strip()) <= 2000, '请填写实际答复及确认人')
            require(payload.get('verified') is True, '请核实实际答复或处理依据')
            require(payload.get('channel') in ('PHONE', 'IN_PERSON', 'MESSAGE'), '请选择核实来源')
            occurred = payload.get('occurred_at')
            require(isinstance(occurred, str) and timestamp(body['ended_at']) <= timestamp(occurred) <= timestamp(self.now()), '确认时间须在服务结束后且不能在未来')
            if decision in ('CONFIRM', 'DISPUTE', 'RESOLVE_COMPLETE'):
                _, snapshot = self.state(db)
                task = next(e['fit_input']['task'] for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == body['task_id'])
                source = payload.get('source')
                require(source in ('SELF', 'PROXY') and feedback_mode(task, timestamp(self.now())) == source, '请使用当前已核实的老人本人或有效代理身份')
                if source == 'PROXY':
                    require(payload['respondent'].strip() == task['proxy']['identity'], '代理身份与已核实资料不一致')
            if decision == 'CONFIRM':
                require(current == 'PENDING_CONFIRMATION', '异常服务须先由管理员核实处理')
            if decision in ('CONFIRM', 'RESOLVE_COMPLETE'):
                require(body.get('completion') == 'COMPLETE', '部分完成或未完成不能确认为全部完成')
                require(set(body.get('items', [])) == set(body['task']['items']), '实际项目与约定项目不一致，请核实后处理')
                if decision == 'RESOLVE_COMPLETE':
                    require(current == 'NEEDS_REVIEW', '只有待核实服务需要异常处理')
                target = 'CONFIRMED'
            elif decision == 'DISPUTE':
                target = 'NEEDS_REVIEW'
            else:
                target = 'CLOSED_INCOMPLETE'
            record = dict(confirmation_id='completion-' + uuid4().hex, decision=decision,
                          source=payload.get('source') if decision != 'CLOSE_INCOMPLETE' else 'ADMIN_REVIEW',
                          respondent=payload['respondent'].strip(), channel=payload['channel'],
                          note=payload['note'].strip(), occurred_at=occurred, recorded_at=self.now(), recorded_by=actor,
                          evidence_ref=payload.get('evidence_ref', ''), previous_status=current, status=target,
                          assignment_id=row['assignment_id'], assignment_version=assignment_version,
                          plan_version=body.get('plan_version'), service_version=row['version'],
                          capture_method='ADMIN_RECORDED')
            if payload.get('source') == 'PROXY' and decision != 'CLOSE_INCOMPLETE':
                record['proxy_basis'] = task['proxy']['basis']
            body.setdefault('completion_history', []).append(record)
            body.update(closure_status=target, version=row['version'] + 1)
            db.execute('UPDATE services SET version=?,body=? WHERE id=?', (body['version'], canonical(body), row['id']))
            db.execute('INSERT INTO service_events VALUES(?,?,?)', (record['confirmation_id'], row['id'], canonical(record)))
            self.enqueue(db, 'NOTICE', dict(service_id=row['id'], message={'CONFIRMED':'服务已确认完成', 'NEEDS_REVIEW':'服务完成存在异议，待管理员核实', 'CLOSED_INCOMPLETE':'服务已按未全部完成结案'}[target]))
            self.bump(db)
            if target == 'CONFIRMED':
                self._activate_pending_elder_feedback(db, row['id'])
            return body
        return self.mutate('completion', payload, actor, operation)
