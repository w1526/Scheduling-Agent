"""Record service feedback and manage submissions that require review."""

import json
from uuid import uuid4

from ..matching.engine import InputError, canonical, feedback_mode, timestamp
from ..admission.intake import text
from ..planner.scheduling import require
from ..core.workflow_contracts import WorkflowError


# 判断当前服务是否满足评价条件并返回受阻原因。供 _personal_service_feedback、inspect 调用。
def feedback_block_reason(status, service):
    """Determine feedback eligibility from the existing service lifecycle."""
    if status != 'COMPLETED':
        return '服务尚未结束，确认全部完成后才可填写合作意愿。'
    closure = service.get('closure_status')
    if closure == 'CLOSED_INCOMPLETE':
        return '本次服务已按未全部完成结案，无需填写或核查合作意愿。'
    if closure == 'NEEDS_REVIEW':
        return '本次服务待核实，确认全部完成后才可登记或通过合作意愿反馈。'
    if service.get('completion') != 'COMPLETE' or closure != 'CONFIRMED':
        return '请先在服务记录中确认本次服务已全部完成。'
    return None


class FeedbackMixin:
    # 关闭未全部完成服务的待处理反馈。供 WorkflowBase.__init__、complete_service.operation 调用。
    def _close_incomplete_service_feedback(self, db, service_id=None, *, actor='system:feedback-backfill'):
        """Keep submitted answers while closing reviews that cannot take effect."""
        closed = db.execute("""UPDATE feedback_submissions
                               SET review_state='NOT_REQUIRED', version=version+1,
                                   body=json_set(body, '$.review_state', 'NOT_REQUIRED', '$.version', version+1)
                               WHERE review_state='PENDING_REVIEW' AND service_id IN (
                                   SELECT id FROM services WHERE status='COMPLETED'
                                     AND json_extract(body, '$.closure_status')='CLOSED_INCOMPLETE'
                                     AND (? IS NULL OR id=?)
                               )
                               RETURNING id, service_id""", (service_id, service_id)).fetchall()
        for row in closed:
            self.audit(db, actor, 'close_incomplete_service_feedback',
                       dict(feedback_id=row['id'], service_id=row['service_id']))

    # 把老人反馈转成有效证据并更新反馈回执。供 _activate_pending_elder_feedback、submit_service_feedback.operation 调用。
    def _activate_elder_feedback(self, db, receipt, actor):
        evidence = self.evidence_record(dict(
            service_id=receipt['service_id'], worker_id=receipt['worker_id'], source='SELF',
            answer=receipt['answer'], question_version=receipt['question_version'],
            occurred_at=receipt['occurred_at'] or receipt['recorded_at'],
            evidence_ref=receipt['id'], feedback_submission_id=receipt['id'],
        ), actor, 'feedback', db=db, effective_on_save=True)
        receipt.update(review_state='EFFECTIVE', evidence_version=evidence['record']['version'])

    # 用较新的反馈替代原有待处理反馈。供 _activate_pending_elder_feedback、submit_service_feedback.operation 调用。
    def _supersede_pending_elder_feedback(self, db, receipt, replacement_id):
        db.execute("""UPDATE feedback_submissions
                      SET review_state='SUPERSEDED', version=version+1,
                          body=json_set(body, '$.review_state', 'SUPERSEDED', '$.version', version+1,
                                        '$.superseded_by', ?)
                      WHERE service_id=? AND worker_id=? AND source='SELF' AND review_state='PENDING_REVIEW'
                        AND json_extract(body, '$.channel') IS NOT 'ONLINE'""",
                   (replacement_id, receipt['service_id'], receipt['worker_id']))

    # 在服务确认后激活待处理的老人反馈。供 WorkflowBase.__init__、complete_service.operation 调用。
    def _activate_pending_elder_feedback(self, db, service_id=None):
        """Bring forward staff registrations made before answers took effect on save."""
        rows = db.execute("""SELECT f.rowid AS entry_order, f.body
                             FROM feedback_submissions f JOIN services s ON s.id=f.service_id
                             WHERE f.source='SELF' AND f.review_state='PENDING_REVIEW'
                               AND json_extract(f.body, '$.channel') IS NOT 'ONLINE'
                               AND s.status='COMPLETED' AND json_extract(s.body, '$.completion')='COMPLETE'
                               AND json_extract(s.body, '$.closure_status')='CONFIRMED'
                               AND (? IS NULL OR s.id=?)
                             ORDER BY f.rowid DESC""", (service_id, service_id)).fetchall()
        handled = set()
        actor = 'system:feedback-backfill'
        for row in rows:
            receipt = json.loads(row['body'])
            key = receipt['service_id'], receipt['worker_id']
            if key in handled:
                continue
            handled.add(key)
            sequence = f'{key[0]}:{key[1]}:SELF:CONTINUE_SERVICE'
            previous = db.execute("""SELECT e.body, f.rowid AS entry_order FROM evidence e
                                     LEFT JOIN feedback_submissions f ON f.id=json_extract(e.body, '$.feedback_submission_id')
                                     WHERE e.kind='feedback' AND e.sequence=? ORDER BY e.version DESC LIMIT 1""",
                                  (sequence,)).fetchone()
            if previous is not None:
                evidence = json.loads(previous['body'])
                later = previous['entry_order'] is not None and previous['entry_order'] > row['entry_order']
                if evidence.get('revoked_at') or previous['entry_order'] is None:
                    later = timestamp(evidence.get('revoked_at') or evidence['recorded_at']) >= timestamp(receipt['recorded_at'])
                if later:
                    self._supersede_pending_elder_feedback(db, receipt, evidence['evidence_ref'])
                    self.audit(db, actor, 'supersede_pending_elder_feedback',
                               dict(feedback_id=receipt['id'], superseded_by=evidence['evidence_ref']))
                    continue
            try:
                self._activate_elder_feedback(db, receipt, actor)
            except InputError:
                # Keep records whose service or response no longer meets the existing evidence rules.
                continue
            receipt['version'] += 1
            db.execute('UPDATE feedback_submissions SET version=?,review_state=?,body=? WHERE id=?',
                       (receipt['version'], receipt['review_state'], canonical(receipt), receipt['id']))
            self._supersede_pending_elder_feedback(db, receipt, receipt['id'])
            self.audit(db, actor, 'activate_pending_elder_feedback',
                       dict(feedback_id=receipt['id'], evidence_version=receipt['evidence_version']))

    # 校验家庭端评价所用的本人或代理身份。供 _personal_service_feedback、submit_service_feedback.operation 调用。
    def _family_feedback_identity(self, db, actor, task):
        row = db.execute("""SELECT body FROM intake_submissions WHERE kind='TASK'
                            AND json_extract(body,'$.entity_id')=? AND json_extract(body,'$.owner_account_id')=?""",
                         (task['task_id'],actor)).fetchone()
        if row is None:
            return None
        record = json.loads(row['body'])
        try:
            self._check_change_owner(db,record,task,actor)
        except WorkflowError:
            return None
        mode = feedback_mode(task,timestamp(self.now()))
        data = record['data']
        if mode=='SELF' and data.get('submitted_by')=='SELF':
            return 'SELF',None
        if mode=='PROXY' and data.get('submitted_by')=='FAMILY' and data.get('contact_name')==task['proxy']['identity']:
            return 'PROXY',task['proxy']['identity']
        return None

    # 查找个人与指定服务反馈的关联信息。供 family_state、caregiver_state 调用。
    def _personal_service_feedback(self, db, actor, account):
        snapshot_row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
        if snapshot_row is None:
            return []
        snapshot = json.loads(snapshot_row['snapshot'])
        tasks = {entry['fit_input']['task']['task_id']:entry['fit_input']['task'] for entry in snapshot['tasks']}
        prior = {}
        for row in db.execute("SELECT body FROM feedback_submissions WHERE json_extract(body,'$.recorded_by')=? ORDER BY rowid",(actor,)):
            receipt = json.loads(row['body'])
            prior[receipt['service_id'],receipt['worker_id'],receipt['source']] = {
                key:receipt[key] for key in ('id','answer','review_state','occurred_at')}
        available = []
        for row in db.execute("SELECT id,version,body FROM services WHERE status='COMPLETED' ORDER BY rowid DESC"):
            service = json.loads(row['body'])
            if feedback_block_reason('COMPLETED', service):
                continue
            task = tasks.get(service['task']['task_id'],service['task'])
            worker_ids = list(dict.fromkeys(role['worker_id'] for role in service.get('actual_roles',[])))
            if account['role']=='CAREGIVER':
                worker_ids = [wid for wid in worker_ids if wid==account.get('worker_id')]
                identity = ('WORKER',None)
            else:
                identity = self._family_feedback_identity(db,actor,task)
            if identity is None:
                continue
            source, _ = identity
            for wid in worker_ids:
                available.append(dict(service_id=row['id'],expected_version=row['version'],worker_id=wid,source=source,
                    elder_name=service['task'].get('elder_name',''),worker_name=snapshot['workers'].get(wid,{}).get('name') or wid,
                    items=service.get('items',[]),ended_at=service['ended_at'],receipt=prior.get((row['id'],wid,source))))
        return available

    # 校验服务及评价人并保存反馈。供 do_POST 调用。
    def submit_service_feedback(self, payload, actor):
        # 在数据库事务内校验服务及评价人并保存反馈。供 submit_service_feedback 在写事务中执行。
        def operation(db):
            sid, wid = payload.get('service_id'), payload.get('worker_id')
            row = db.execute('SELECT * FROM services WHERE id=?', (sid,)).fetchone()
            require(row, '找不到本次服务记录，请先确认服务已全部完成。')
            if row['version'] != payload.get('expected_version'):
                raise WorkflowError('VERSION_CONFLICT', '服务记录已更新，请刷新后重试')
            service = json.loads(row['body'])
            blocked = feedback_block_reason(row['status'], service)
            require(blocked is None, blocked)
            require(wid in {role['worker_id'] for role in service.get('actual_roles', [])},
                    '请选择实际参与服务的护工')
            task = service['task']
            account = self.account(actor, db=db)
            role = account and account['role']
            source = payload.get('source')
            recorded_at = self.now()
            proxy_identity = None
            effective_on_save = False
            if role == 'CAREGIVER':
                if wid != account['worker_id'] or source != 'WORKER':
                    raise WorkflowError('FORBIDDEN', '护工只能提交本人反馈', 403)
                channel, respondent, occurred = 'ONLINE', actor, recorded_at
            elif role == 'FAMILY':
                _, snapshot = self.state(db)
                current = next((entry['fit_input']['task'] for entry in snapshot['tasks']
                                if entry['fit_input']['task']['task_id']==task['task_id']),task)
                identity = self._family_feedback_identity(db,actor,current)
                if not identity or source!=identity[0]:
                    raise WorkflowError('FORBIDDEN','请使用本次服务已核实的本人或代理账号',403)
                proxy_identity = identity[1]
                channel, respondent, occurred = 'ONLINE', actor, recorded_at
            elif source == 'SELF' and not any(key in payload for key in ('channel', 'respondent', 'occurred_at')):
                effective_on_save = True
                channel = respondent = occurred = None
            else:
                channel = payload.get('channel')
                require(channel in ('PHONE', 'IN_PERSON', 'MESSAGE'), '请选择真实答复渠道')
                respondent = text(payload, 'respondent', 120)
                occurred = text(payload, 'occurred_at', 50)
            require(source in ('SELF', 'PROXY', 'WORKER'), '请选择答复来源')
            require(timestamp(service['ended_at']) <= timestamp(occurred or recorded_at) <= timestamp(recorded_at),
                    '答复时间须在服务结束后且不能在未来')
            answer = payload.get('answer')
            require(answer in ('YES', 'NO', 'UNKNOWN', 'SKIPPED') and payload.get('question_version') == '1',
                    '请选择实际答复及问题版本')
            receipt = dict(id='feedback-' + uuid4().hex, service_id=sid, worker_id=wid,
                           elder_id=task['elder_id'], service_type=task['service_type'], source=source,
                           answer=answer, question_id='CONTINUE_SERVICE', question_version='1', version=1,
                           review_state='EFFECTIVE' if effective_on_save else 'PENDING_REVIEW',
                           capture_status='RECEIVED', channel=channel,
                           occurred_at=occurred, recorded_at=recorded_at, recorded_by=actor, respondent=respondent,
                           service_version=row['version'], note=text(payload, 'note', 2000, optional=channel in (None, 'ONLINE')),
                           proxy_identity=proxy_identity or text(payload,'proxy_identity',120,optional=source!='PROXY'))
            if effective_on_save:
                self._activate_elder_feedback(db, receipt, actor)
                self._supersede_pending_elder_feedback(db, receipt, receipt['id'])
            db.execute('INSERT INTO feedback_submissions VALUES(?,?,?,?,?,?,?)',
                       (receipt['id'], sid, wid, source, 1, receipt['review_state'], canonical(receipt)))
            return receipt
        return self.mutate('feedback_submit', payload, actor, operation)

    # 审核反馈并按决定处理其证据。供 do_POST 调用。
    def review_service_feedback(self, payload, actor):
        # 在数据库事务内审核反馈并按决定处理其证据。供 review_service_feedback 在写事务中执行。
        def operation(db):
            row = db.execute('SELECT * FROM feedback_submissions WHERE id=?', (payload.get('feedback_id'),)).fetchone()
            require(row, '找不到原始反馈')
            if row['review_state'] == 'NOT_REQUIRED':
                raise WorkflowError('VERSION_CONFLICT', '本次服务已按未全部完成结案，无需核查这条反馈，请刷新。')
            if row['version'] != payload.get('expected_version') or row['review_state'] != 'PENDING_REVIEW':
                raise WorkflowError('VERSION_CONFLICT', '原始反馈已核查、生效或更新，请刷新')
            receipt = json.loads(row['body'])
            decision = payload.get('decision')
            require(decision in ('VERIFY', 'REJECT'), '请选择核查结论')
            basis = text(payload, 'basis', 2000)
            if decision == 'VERIFY':
                require(payload.get('identity_verified') is True, '须核实真实答复人及来源')
                sid, wid, source = receipt['service_id'], receipt['worker_id'], receipt['source']
                sequence = f'{sid}:{wid}:{source}:CONTINUE_SERVICE'
                previous = db.execute("SELECT MAX(version) FROM evidence WHERE kind='feedback' AND sequence=?",
                                      (sequence,)).fetchone()[0]
                if previous is not None:
                    require(payload.get('revises_evidence_version') == previous,
                            '该来源已有核查证据，请先确认当前版本及修订依据')
                evidence = self.evidence_record(dict(
                    service_id=sid, worker_id=wid, source=source, answer=receipt['answer'],
                    question_version=receipt['question_version'], occurred_at=receipt['occurred_at'] or receipt['recorded_at'],
                    proxy_identity=receipt['proxy_identity'], evidence_ref=receipt['id'],
                    feedback_submission_id=receipt['id'], verification_basis=basis, version=(previous or 0)+1,
                    publish_now=payload.get('publish_now') is True, publication_reason=basis,
                ), actor, 'feedback', db=db)
                receipt['evidence_version'] = evidence['record']['version']
            status = 'VERIFIED' if decision == 'VERIFY' else 'REJECTED'
            receipt.update(version=row['version']+1, review_state=status, reviewed_at=self.now(),
                           reviewed_by=actor, verification_basis=basis)
            db.execute('UPDATE feedback_submissions SET version=?,review_state=?,body=? WHERE id=?',
                       (receipt['version'], status, canonical(receipt), row['id']))
            return receipt
        return self.mutate('feedback', payload, actor, operation)

    # 汇总站点可复核的服务反馈。供 inspect 调用。
    def feedback_workbench(self, db):
        receipts = [json.loads(row['body']) for row in db.execute('SELECT body FROM feedback_submissions ORDER BY rowid')]
        records = {'feedback': [], 'fulfillment': []}
        for row in db.execute("SELECT kind,sequence,body,published FROM evidence ORDER BY rowid"):
            records[row['kind']].append(dict(json.loads(row['body']), published=bool(row['published']),
                                             sequence=row['sequence']))
        return dict(receipts=receipts, evidence=records['feedback'], fulfillment=records['fulfillment'])
