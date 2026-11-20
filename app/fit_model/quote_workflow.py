"""Versioned fee disclosure and recorded agreement for chargeable services."""

import json

from .engine import canonical, feedback_mode, timestamp
from .intake import integer, text
from .scheduling import payment_ready, require
from .workflow_contracts import WorkflowError


def quote_terms(payload):
    return dict(payee=text(payload, 'payee', 120), amount_fen=integer(payload, 'amount_fen', 1, 100_000_000),
                currency='CNY', basis=text(payload, 'basis', 1000))


def quote_readiness(snapshot, entry):
    task = entry['fit_input']['task']
    quote = task.get('payment_quote') or {}
    status = quote.get('status')
    if quote and (quote.get('plan_version')!=task['plan_version'] or status=='SUPERSEDED'):
        return 'REQUOTE_REQUIRED'
    if payment_ready(snapshot,entry):
        if status=='CONFIRMED':
            return status
        if snapshot['rules'].get('charge_mode')=='DEMO_FREE' and entry['payment_status']=='NOT_REQUIRED':
            return 'DEMO_FREE'
        return 'PAYMENT_REVIEWED'
    if status in ('PENDING_CONFIRMATION','DECLINED'):
        return status
    return 'QUOTE_REQUIRED' if snapshot['rules'].get('charge_mode')=='QUOTE_REQUIRED' else 'PAYMENT_REVIEW'


class QuoteMixin:
    def _quote_task(self, db, payload):
        revision, snapshot = self._intake_snapshot(db, payload)
        task_id = payload.get('task_id')
        entry = next((e for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == task_id), None)
        require(entry and not entry.get('closed'), '请选择有效的已审核需求')
        require(not db.execute("""SELECT 1 FROM assignments WHERE task_id=? AND
                               status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED')""", (task_id,)).fetchone(),
                '正式安排的费用变更须由站点核实并走正式变更流程')
        return revision, snapshot, entry, entry['fit_input']['task']

    def _save_quote_state(self, db, snapshot, entry, task, record):
        self._apply_quote_state(entry, task, record)
        db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1', (canonical(snapshot),))
        self.bump(db)

    def record_quote(self, payload, actor):
        def operation(db):
            revision, snapshot, entry, task = self._quote_task(db, payload)
            task_id = task['task_id']
            old = db.execute('SELECT MAX(quote_version) FROM task_quotes WHERE task_id=?', (task_id,)).fetchone()[0] or 0
            if payload.get('expected_quote_version') != old:
                raise WorkflowError('VERSION_CONFLICT', '报价已更新，请核对最新版本')
            record = self._open_quote(db, task, quote_terms(payload), actor, old)
            self._save_quote_state(db, snapshot, entry, task, record)
            return record
        return self.mutate('intake_review', payload, actor, operation)

    def _open_quote(self, db, task, terms, actor, old, *, change_id=None):
        task_id = task['task_id']
        record = dict(terms, task_id=task_id, plan_version=task['plan_version'], quote_version=old+1,
                      status='PENDING_CONFIRMATION', quoted_by=actor, quoted_at=self.now())
        if change_id:
            record['change_id'] = change_id
        db.execute('INSERT INTO task_quotes VALUES(?,?,?)', (task_id, old+1, canonical(record)))
        return record

    @staticmethod
    def _apply_quote_state(entry, task, record):
        entry['payment_status'] = 'PASS' if record['status'] == 'CONFIRMED' else 'REVIEW'
        task['payment_quote'] = {key: record[key] for key in ('quote_version', 'plan_version', 'status')}

    def confirm_quote(self, payload, actor):
        def operation(db):
            revision, snapshot, entry, task = self._quote_task(db, payload)
            task_id = task['task_id']
            row = db.execute('SELECT body FROM task_quotes WHERE task_id=? ORDER BY quote_version DESC LIMIT 1',
                             (task_id,)).fetchone()
            require(row, '请先登记报价')
            record = json.loads(row['body'])
            if (payload.get('quote_version') != record['quote_version'] or
                    record['plan_version'] != task['plan_version'] or record['status'] != 'PENDING_CONFIRMATION'):
                raise WorkflowError('VERSION_CONFLICT', '请核对当前需求与待确认报价')
            now = self.now()
            source, channel = payload.get('source'), payload.get('channel')
            respondent = text(payload, 'respondent', 120)
            occurred = text(payload, 'occurred_at', 50)
            require(payload.get('verified') is True and channel in ('PHONE', 'IN_PERSON', 'MESSAGE'),
                    '须核实答复人身份、授权及实际答复来源')
            require(timestamp(record['quoted_at']) <= timestamp(occurred) <= timestamp(now),
                    '答复须发生在本次报价后，且时间不能在未来')
            mode = feedback_mode(task, timestamp(now))
            require(source in ('SELF', 'PROXY') and (source == mode or
                    (source == 'SELF' and mode == 'UNKNOWN' and task.get('review_mode') == 'DECISION_ONLY'
                     and not task.get('proxy'))), '请核对本人或有效代理身份')
            if source == 'PROXY':
                require(respondent == task['proxy']['identity'], '代理身份与已核实资料不一致')
            require(payload.get('decision') in ('ACCEPT', 'DECLINE'), '请选择当事人实际答复')
            record.update(status='CONFIRMED' if payload['decision'] == 'ACCEPT' else 'DECLINED',
                          confirmation=dict(source=source, channel=channel, respondent=respondent,
                                            occurred_at=occurred, recorded_by=actor, recorded_at=now,
                                            note=text(payload, 'note', 1000), capture_method='ADMIN_RECORDED'))
            db.execute('UPDATE task_quotes SET body=? WHERE task_id=? AND quote_version=?',
                       (canonical(record), task_id, record['quote_version']))
            self._save_quote_state(db, snapshot, entry, task, record)
            if record['status'] == 'CONFIRMED':
                for saved in db.execute("SELECT body FROM intake_submissions WHERE kind='TASK' AND status='APPROVED' "
                                        "AND json_extract(body,'$.entity_id')=?", (task_id,)):
                    submission = json.loads(saved['body'])
                    job = submission.get('automation')
                    if job is not None:
                        submission['automation'] = dict(version=job['version']+1, status='QUEUED',
                                                        message='费用告知已确认，等待重新计算。')
                        self._store_intake(db, submission)
            return record
        return self.mutate('intake_review', payload, actor, operation)
