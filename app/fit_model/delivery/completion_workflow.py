"""Attested family completion replies and explicit administrative resolutions."""
import json
from uuid import uuid4
from ..matching.engine import InputError, canonical, timestamp, valid
from ..core.workflow_contracts import WorkflowError
from ..web.public_errors import FieldInputError


PENDING_CLOSURES = ('PENDING_CONFIRMATION', 'NEEDS_REVIEW')
REPLY_SOURCE_MESSAGES = {
    'SELF': '已有资料对应老人本人。',
    'PROXY': '已有资料对应授权代理。若实际答复人有变化，请补充代理授权。',
}
MISSING_REPLY_IDENTITY = '缺少有效的答复人身份资料。请核实实际答复人的身份，有代理时请核实授权。'


# 计算已核实证据实际可用的时间范围。供 reply_identity_window 调用。
def evidence_window(record):
    fields = ('occurred_at', 'recorded_at', 'valid_from', 'valid_until')
    if (not isinstance(record, dict) or record.get('status') != 'VERIFIED'
            or any(not record.get(key) for key in fields)):
        return None
    start = max(timestamp(record[key]) for key in fields[:-1])
    if valid(record, start):
        return start, timestamp(record['valid_until'])
    return None


# 根据身份核实、授权或排班答复确定可用身份及期限。供 completion_reply_identity 调用。
def reply_identity_window(task, verification, receipt):
    if verification:
        expires = verification.get('valid_until')
        return verification['source'], None, timestamp(expires) if expires else None, '代理授权在实际答复时已到期。'
    expression = task.get('expression') or {}
    window = evidence_window(expression)
    if not window:
        return None
    start, end = window
    schedule_evidence = bool(
        receipt and task.get('review_mode') == 'DECISION_ONLY'
        and receipt.get('confirmation_id') == expression.get('evidence_ref')
        and receipt.get('task_id') == task.get('task_id') and receipt.get('person_id') == task.get('elder_id')
        and receipt.get('kind') == 'ELDER' and receipt.get('capture_method') in ('ADMIN_RECORDED', 'FAMILY_ONLINE'))
    if expression.get('value') == 'CAN_EXPRESS':
        # The scheduling window limits reusing a reply for dispatch, not a later call with the elder.
        if schedule_evidence and receipt.get('mode') == 'SELF':
            return 'SELF', start, None, ''
        return 'SELF', start, end, '已有的本人答复核实资料在实际答复时已到期。'
    if expression.get('value') == 'CANNOT_EXPRESS':
        proxy = task.get('proxy') or {}
        proxy_window = evidence_window(proxy)
        if proxy_window and proxy.get('value') is True and proxy.get('identity') and proxy.get('basis'):
            proxy_start, proxy_end = proxy_window
            start, end = max(start, proxy_start), min(end, proxy_end)
            if start >= end:
                return None
            message = ('排班确认资料没有覆盖这次答复，请核实代理在实际答复时的授权。'
                       if schedule_evidence and receipt.get('mode') == 'PROXY'
                       else '已有资料未覆盖实际答复时间，请核实代理授权。')
            return 'PROXY', start, end, message
    return None


# 按实际答复时间判定答复人身份并给出提示。供 inspect、verify_completion_identity.operation 调用。
def completion_reply_identity(task, at, verification=None, receipt=None):
    window = reply_identity_window(task, verification, receipt)
    if not window:
        return dict(source='UNKNOWN', message=MISSING_REPLY_IDENTITY)
    source, start, end, expired = window
    reply_window = dict(source=source, starts_at=start.isoformat() if start else None,
                        ends_at=end.isoformat() if end else None, message=REPLY_SOURCE_MESSAGES[source],
                        before_message=MISSING_REPLY_IDENTITY, expired_message=expired)
    if start and at < start:
        return dict(source='UNKNOWN', message=MISSING_REPLY_IDENTITY, reply_window=reply_window)
    if end and at >= end:
        return dict(source='UNKNOWN', message=expired, reply_window=reply_window)
    return dict(source=source, message=REPLY_SOURCE_MESSAGES[source], reply_window=reply_window)


# 将字段校验失败关联到具体表单项。供 pending_service、completion_verification 调用。
def require_field(condition, field, message):
    if not condition:
        raise FieldInputError(field, message)


# 按版本读取已经完工且仍待处理的服务。供 verify_completion_identity.operation、complete_service.operation 调用。
def pending_service(db, payload):
    row = db.execute('SELECT * FROM services WHERE id=?', (payload.get('service_id'),)).fetchone()
    require_field(row is not None and row['status'] == 'COMPLETED', 'service_id', '请选择已登记实际结束时间的服务记录。')
    if payload.get('expected_version') != row['version']:
        raise WorkflowError('VERSION_CONFLICT', '服务记录已更新，请刷新后重试')
    body = json.loads(row['body'])
    require_field(body.get('closure_status', 'PENDING_CONFIRMATION') in PENDING_CLOSURES, 'service_id',
                  '这条服务已经结案，请刷新后选择仍待处理的记录。')
    return row, body


# 校验本人或代理核实信息并形成身份记录。供 verify_completion_identity.operation、complete_service.operation 调用。
def completion_verification(payload, now, actor, version, *, reply_time=None):
    source = payload.get('source')
    require_field(source in ('SELF', 'PROXY'), 'source', '请选择已核实的实际答复人身份。')
    respondent = payload.get('respondent')
    require_field(isinstance(respondent, str) and 0 < len(respondent.strip()) <= 120,
                  'respondent', '请填写有效的答复人姓名。')
    evidence = payload.get('evidence')
    if evidence is not None:
        require_field(isinstance(evidence, str) and len(evidence.strip()) <= 500,
                      'evidence', '身份核实备注须在五百字以内。')
    channel = payload.get('channel')
    require_field(channel in ('PHONE', 'IN_PERSON', 'MESSAGE'), 'channel', '请选择实际核实方式。')
    require_field(payload.get('verified') is True, 'verified', '请核实身份及所需授权后再勾选。')
    basis = expires = None
    if source == 'PROXY':
        basis = payload.get('proxy_basis')
        require_field(isinstance(basis, str) and 0 < len(basis.strip()) <= 500, 'proxy_basis', '请填写已核实的代理授权依据。')
        expires = payload.get('valid_until')
        if expires not in (None, ''):
            try:
                expiry = timestamp(expires)
            except InputError as exc:
                raise FieldInputError('valid_until', '请选择代理授权到期的日期和时间。') from exc
            require_field(expiry > (reply_time or now), 'valid_until',
                          '实际答复时间已超出代理授权期限。' if reply_time else '代理授权已到期，请核实仍然有效的授权。')
            expires = expiry.isoformat()
    verification = dict(event_id='reply-identity-' + uuid4().hex, type='VERIFY_COMPLETION_IDENTITY',
                        source=source, respondent=respondent.strip(), channel=channel,
                        recorded_at=now.isoformat(), actor=actor, proxy_basis=basis.strip() if basis else None,
                        valid_until=expires or None, service_version=version)
    if evidence:
        verification['evidence'] = evidence.strip()
    return verification


# 保存完工答复身份核实事件。供 verify_completion_identity.operation、complete_service.operation 调用。
def save_completion_verification(db, service_id, body, verification):
    body['completion_identity_verification'] = verification
    db.execute('INSERT INTO service_events VALUES(?,?,?)',
               (verification['event_id'], service_id, canonical(verification)))


class CompletionMixin:
    # 单独核实指定服务的完工答复人并更新版本。在 workflow_routes 中注册为路由目标。
    def verify_completion_identity(self, payload, actor):
        # 在数据库事务内单独核实指定服务的完工答复人并更新版本。供 verify_completion_identity 在写事务中执行。
        def operation(db):
            row, body = pending_service(db, payload)
            now = timestamp(self.now())
            verification = completion_verification(payload, now, actor, row['version'] + 1)
            save_completion_verification(db, row['id'], body, verification)
            body['version'] = verification['service_version']
            db.execute('UPDATE services SET version=?,body=? WHERE id=?', (body['version'], canonical(body), row['id']))
            return dict(service_id=row['id'], version=body['version'], verification=verification,
                        completion_identity=completion_reply_identity({}, now, verification))
        return self.mutate('completion_identity', payload, actor, operation)

    # 登记实际完工答复或异常处置，更新结案状态并处理关联评价。在 workflow_routes 中注册为路由目标。
    def complete_service(self, payload, actor):
        # 在数据库事务内登记实际完工答复或异常处置，更新结案状态并处理关联评价。供 complete_service 在写事务中执行。
        def operation(db):
            row, body = pending_service(db, payload)
            assignment = db.execute('SELECT body FROM assignments WHERE id=?', (row['assignment_id'],)).fetchone()
            assignment_version = json.loads(assignment['body']).get('assignment_version') if assignment else None
            if 'assignment_version' in payload and payload['assignment_version'] != assignment_version:
                raise WorkflowError('VERSION_CONFLICT', '服务安排版本已更新，请刷新后重试')
            current = body.get('closure_status', 'PENDING_CONFIRMATION')
            decision = payload.get('decision')
            require_field(decision in ('CONFIRM', 'DISPUTE', 'RESOLVE_COMPLETE', 'CLOSE_INCOMPLETE'), 'decision', '请选择有效的处理方式。')
            for key, label in (('note', '实际答复或异常处理依据'), ('respondent', '实际答复人或依据提供人')):
                require_field(isinstance(payload.get(key), str) and 0 < len(payload[key].strip()) <= 2000,
                              key, f'请填写{label}，限两千字以内。')
            require_field(payload.get('verified') is True, 'verified', '请核实实际答复或处理依据后再勾选。')
            require_field(payload.get('channel') in ('PHONE', 'IN_PERSON', 'MESSAGE'), 'channel', '请选择实际核实来源。')
            occurred = payload.get('occurred_at')
            try:
                reply_time = timestamp(occurred)
            except InputError as exc:
                raise FieldInputError('occurred_at', '请重新选择实际答复的日期和时间。') from exc
            now = timestamp(self.now())
            require_field(timestamp(body['ended_at']) <= reply_time <= now, 'occurred_at',
                          '实际答复时间须在本次服务的实际结束时间之后，且不能晚于现在。')
            verification = body.get('completion_identity_verification')
            source = payload.get('source')
            if decision != 'CLOSE_INCOMPLETE':
                require_field(source in ('SELF', 'PROXY'), 'source', '请选择实际答复人是老人本人还是授权代理。')
            proof = payload.get('identity_verification')
            if proof is not None:
                require_field(decision != 'CLOSE_INCOMPLETE' and isinstance(proof, dict), 'decision',
                              '请核对处理方式和答复人身份核实内容。')
                verification = completion_verification(
                    dict(source=source, respondent=payload['respondent'],
                         channel=payload['channel'], verified=payload['verified'],
                         evidence=proof.get('evidence'), proxy_basis=proof.get('proxy_basis'),
                         valid_until=proof.get('valid_until')), now, actor, row['version'] + 1, reply_time=reply_time)
            proxy_basis = None
            if source == 'SELF' and decision != 'CLOSE_INCOMPLETE':
                # The administrator's attestation covers the actual call with the elder.
                if verification and (verification['source'] != 'SELF' or verification['respondent'] != payload['respondent'].strip()):
                    verification = None
            if source == 'PROXY' and decision != 'CLOSE_INCOMPLETE':
                task, receipt = {}, None
                if not verification:
                    _, snapshot = self.state(db)
                    task = next((e['fit_input']['task'] for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] == body['task_id']), {})
                    ref = (task.get('expression') or {}).get('evidence_ref')
                    if ref and task.get('review_mode') == 'DECISION_ONLY':
                        saved = db.execute('SELECT body FROM confirmations WHERE id=?', (ref,)).fetchone()
                        receipt = json.loads(saved['body']) if saved else None
                identity = completion_reply_identity(task, reply_time, verification, receipt)
                require_field(identity['source'] == 'PROXY', 'proxy_basis',
                              identity['message'] if identity.get('reply_window', {}).get('source') == 'PROXY'
                              else '请填写代理在本次实际答复时的授权依据。')
                if verification:
                    require_field(payload['respondent'].strip() == verification['respondent'], 'respondent',
                                  '答复人姓名与已有授权代理不一致，请核对姓名或补充代理授权。')
                    proxy_basis = verification['proxy_basis']
                else:
                    require_field(payload['respondent'].strip() == task['proxy']['identity'], 'respondent',
                                  '填写的代理身份与已核实资料不一致，请核对实际答复人和已登记的代理身份。')
                    proxy_basis = task['proxy']['basis']
            if decision == 'CONFIRM':
                require_field(current == 'PENDING_CONFIRMATION', 'decision', '这条服务有异常，请选择管理员核实后的实际处理方式。')
            if decision in ('CONFIRM', 'RESOLVE_COMPLETE'):
                require_field(body.get('completion') == 'COMPLETE', 'decision', '服务记录为部分完成或未完成，请核实后选择相应处理方式。')
                require_field(set(body.get('items', [])) == set(body['task']['items']), 'decision',
                              '实际完成项目与约定项目不一致，请核对项目后选择处理方式。')
                if decision == 'RESOLVE_COMPLETE':
                    require_field(current == 'NEEDS_REVIEW', 'decision', '这条服务当前待确认，请按实际答复选择处理方式。')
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
            if proxy_basis:
                record['proxy_basis'] = proxy_basis
            if verification and decision != 'CLOSE_INCOMPLETE':
                record['identity_verification_id'] = verification['event_id']
            if proof is not None:
                save_completion_verification(db, row['id'], body, verification)
            body.setdefault('completion_history', []).append(record)
            body.update(closure_status=target, version=row['version'] + 1)
            db.execute('UPDATE services SET version=?,body=? WHERE id=?', (body['version'], canonical(body), row['id']))
            db.execute('INSERT INTO service_events VALUES(?,?,?)', (record['confirmation_id'], row['id'], canonical(record)))
            self.enqueue(db, 'NOTICE', dict(service_id=row['id'], message={'CONFIRMED':'服务已确认完成', 'NEEDS_REVIEW':'服务完成存在异议，待管理员核实', 'CLOSED_INCOMPLETE':'服务已按未全部完成结案'}[target]))
            fulfillment = payload.get('fulfillment')
            if fulfillment is not None:
                require_field(isinstance(fulfillment, dict) and target in ('CONFIRMED', 'CLOSED_INCOMPLETE'),
                              'fulfillment', '请先确定完成或结案结论，再登记履约评价。')
                self.allow(actor, 'review', db=db)
                self.evidence_record(dict(fulfillment, service_id=row['id'],
                    evidence_ref=record['confirmation_id'], reason=record['note']), actor, 'fulfillment', db=db)
            self.bump(db)
            if target == 'CONFIRMED':
                self._activate_pending_elder_feedback(db, row['id'])
            elif target == 'CLOSED_INCOMPLETE':
                self._close_incomplete_service_feedback(db, row['id'], actor=actor)
            return body
        return self.mutate('completion', payload, actor, operation)
