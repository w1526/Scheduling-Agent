"""Business-side questions and replies used by the coordination graph."""

from datetime import timedelta, timezone
import json
import re
from uuid import uuid4

from ..matching.engine import canonical, timestamp
from ..admission.intake import text
from ..planner.scheduling import require
from ..core.workflow_contracts import COORDINATOR, WorkflowError
from .simulation import digest
from .policy import resolve_policy


LOCAL = timezone(timedelta(hours=8))
QUESTION_WAIT = timedelta(minutes=5)
AFTERNOON_END = re.compile(r'^下午可以[，,\s]*但[，,\s]*(一|二|两|三|四|五|六|七|八|九|十|[1-9]|1[0-2])点(?:前|以前|之前)结束[。！!\s]*$')
EXPLICIT_REFUSALS = frozenset({
    '不改', '不接受', '不接受调整', '不接受这次调整', '不要调整', '撤回', '还是先别改了',
    '请保留原要求，协调到此为止',
})
KEEP_ORIGINAL_REQUEST = re.compile(r'^(不接受(?:这次)?调整|不要调整)[，,。]\s*请保留(?:我)?原(?:来(?:提交的)?)?(?:要求|需求)$')


# 判断答复是否明确拒绝。供 _activate 调用。
def explicitly_declines(text):
    answer = text.strip(' 。！!\t\n')
    return answer in EXPLICIT_REFUSALS or KEEP_ORIGINAL_REQUEST.fullmatch(answer) is not None


# 生成协调选项的指纹以识别重复方案。供 _open_coordination_question、_previous_option_fingerprints 调用。
def option_fingerprint(simulation):
    assignment = simulation['assignments'][0]
    return digest(dict(revision=simulation['revision'], patch=simulation['patch'],
        start=assignment['start'], end=assignment['end'],
        roles=sorted((person['role_id'],person['worker_id']) for person in assignment['roles']),
        supervision=sorted((item['role_id'],item['worker_id'],item['supervisor_id'])
                           for item in assignment.get('supervision', []))))


# 计算可答复的截止时间。供 coordination_case_state、_staff_case_summary 调用。
def reply_deadline(question):
    # Old messages may predate the option-start cap.
    boundaries = [(timestamp(question['expires_at']), question.get('expiry_reason'))]
    boundaries.extend((timestamp(option['start']), 'OPTION_START') for option in question.get('options', []))
    # 为 min 提供边界时刻，选择最早的答复期限。
    return min(boundaries, key=lambda boundary: boundary[0])


# 计算协调问题的有效期限。供 _open_coordination_question、_clarify_coordination_window 调用。
def question_deadline(now, task, additional=()):
    return min([(now+QUESTION_WAIT, 'QUESTION_WINDOW'),
                (timestamp(task['time_window']['start']), 'CURRENT_SERVICE_START'), *additional],
               # 为 min 提供边界时刻，确定协调问题的截止时间。
               key=lambda boundary: boundary[0])


class CoordinationConversationMixin:
    # 按问题、渠道和阶段登记通知回执并去重。供 _publish_coordination_question、_record_stale_reply 调用。
    def _notification_receipt(self, db, qid, channel, stage, actor, ref):
        db.execute('INSERT OR IGNORE INTO notification_receipts VALUES(?,?,?,?,?,?)',
                   (qid,channel,stage,actor,ref,self.now()))

    # 校验接收人和备选安排并发起协调选择题。供 _execute_step 调用。
    def _open_coordination_question(self, db, case, args):
        require(args['recipient'] in ('REQUESTER','SELECTED_CAREGIVER') and args['question_type'] == 'OPTION_CHOICE',
                '该提问类型或接收人不在当前个案范围')
        record, revision, snapshot, entry = self._change_target(db, case['submission_id'], case['request_version'])
        caregiver = args['recipient']=='SELECTED_CAREGIVER'
        options = args['options']
        require(isinstance(options, list) and 1 <= len(options) <= 3 and
                all(isinstance(item, str) for item in options) and len(set(options))==len(options),
                '请引用一至三个本个案的试算方案')
        refs = args['fact_refs']
        require(isinstance(refs, list) and all(isinstance(ref, str) and ref in case['fact_refs'] for ref in refs),
                '提问引用超出当前个案事实')
        count = db.execute('SELECT COUNT(*) FROM coordination_questions WHERE case_id=?', (case['case_id'],)).fetchone()[0]
        policy = resolve_policy(case['policy_version'],case['prompt_version'])
        require(count<policy.questions_per_case,'已达到个案提问次数上限')
        now = timestamp(self.now())
        choices = []
        boundaries = []
        fingerprints = set()
        selected_workers = set()
        task = entry['fit_input']['task']
        for simulation_id in options:
            require(simulation_id in case['attempted_simulation_ids'], '方案不属于当前个案')
            row = db.execute('SELECT body FROM simulations WHERE id=?', (simulation_id,)).fetchone()
            require(row is not None, '试算方案不存在')
            simulation = json.loads(row['body'])
            require(simulation['assignments'] and simulation['revision']==revision, '试算无可用候选或资源已更新')
            fingerprint = option_fingerprint(simulation)
            if fingerprint in fingerprints:
                continue
            fingerprints.add(fingerprint)
            a = simulation['assignments'][0]
            boundaries.extend(((timestamp(simulation['expires_at']), 'TRIAL_EXPIRES'),
                               (timestamp(a['start']), 'OPTION_START')))
            selected_workers.update(role['worker_id'] for role in a['roles'])
            choice = dict(option_id=simulation_id,start=a['start'],end=a['end'],reserved=False)
            if task.get('preferred_worker_id') and not caregiver:
                choice['keeps_preferred_worker'] = any(role['worker_id']==task['preferred_worker_id'] for role in a['roles'])
            if not caregiver:
                choice['charge_mode'] = ('FREE_DEMO' if snapshot['rules'].get('charge_mode')=='DEMO_FREE' and
                                         entry.get('payment_status')=='NOT_REQUIRED' else 'REVIEW_REQUIRED')
            choices.append(choice)
        if caregiver:
            require(len(selected_workers)==1,'只能询问本次所有选项中同一位拟安排护工')
            matched = db.execute("SELECT id FROM accounts WHERE role='CAREGIVER' AND worker_id=?",
                                 (next(iter(selected_workers)),)).fetchone()
            recipient = matched['id'] if matched else None
        else:
            recipient = record.get('owner_account_id')
        if not recipient or (self.account(recipient,db=db) or {}).get('role')!=('CAREGIVER' if caregiver else 'FAMILY'):
            raise WorkflowError('IN_APP_DELIVERY_FAILED','没有可验证的站内收件账号')
        if not caregiver:
            self._check_change_owner(db,record,entry['fit_input']['task'],recipient)
        question_hash = digest(dict(options=sorted(fingerprints),recipient=recipient))
        previous = db.execute("""SELECT question_hash,body FROM coordination_questions
            WHERE case_id=? AND request_version=? AND recipient_id=?""",(case['case_id'],case['request_version'],recipient))
        for row in previous:
            if row['question_hash']==question_hash or self._previous_option_fingerprints(db,row['body'])==fingerprints:
                raise WorkflowError('REPEATED_QUESTION','同一组方案已经询问')
        due, expiry_reason = question_deadline(now, task, boundaries)
        require(due > now, '服务窗口或试算已过期')
        question = dict(question_id='question-'+uuid4().hex, case_id=case['case_id'],
                        request_version=case['request_version'], recipient_id=recipient,
                        recipient_role='CAREGIVER' if caregiver else 'FAMILY',
                        question=('以下时段尚未预留。请告诉站点您是否有空考虑本次服务。' if caregiver else
                                  '以下试算尚未预留。您是否愿意考虑其中一个方案？'),
                        question_type='OPTION_CHOICE', options=choices, fact_refs=refs, channel='IN_APP',
                        external_channel='EXTERNAL_NOT_CONNECTED', created_at=now.isoformat(), expires_at=due.isoformat(),
                        expiry_reason=expiry_reason)
        if not caregiver:
            question['original_window'] = task['time_window']
        return self._publish_coordination_question(db,case,question,question_hash)

    # 读取案件先前使用过的选项指纹。供 _open_coordination_question 调用。
    @staticmethod
    def _previous_option_fingerprints(db, question_body):
        # Earlier questions used simulation IDs for deduplication. Recover their
        # business choices from the retained simulation receipts.
        options = json.loads(question_body).get('options', [])
        fingerprints = set()
        for option in options:
            row = db.execute('SELECT body FROM simulations WHERE id=?',(option['option_id'],)).fetchone()
            if row is None:
                return None
            trial = json.loads(row['body'])
            if not trial['assignments']:
                return None
            fingerprints.add(option_fingerprint(trial))
        return fingerprints

    # 发布协调问题并登记关联通知。供 _open_coordination_question、_clarify_coordination_window 调用。
    def _publish_coordination_question(self, db, case, question, question_hash):
        db.execute('INSERT INTO coordination_questions VALUES(?,?,?,?,?,?,?,?)',
                   (question['question_id'], case['case_id'], question['recipient_id'], case['request_version'], question_hash,
                    'AVAILABLE', question['expires_at'], canonical(question)))
        qid = question['question_id']
        self._notification_receipt(db,qid,'IN_APP','GENERATED',COORDINATOR,qid)
        outbox_id = self.enqueue(db, 'COORDINATION_QUESTION', dict(question_id=qid,case_id=case['case_id']))
        self._notification_receipt(db,qid,'IN_APP','QUEUED',COORDINATOR,outbox_id)
        self._notification_receipt(db,qid,'IN_APP','AVAILABLE',COORDINATOR,qid)
        self._notification_receipt(db,qid,'EXTERNAL','EXTERNAL_NOT_CONNECTED',COORDINATOR,qid)
        db.execute("UPDATE outbox SET status='DELIVERED',attempts=1 WHERE id=?",(outbox_id,))
        self._save_coordination_case(db, case, status='WAITING_USER', pending_question_id=question['question_id'])
        self._queue_coordination_event(db, case, 'QUESTION_TIMEOUT', question['question_id']+'-timeout',
                                       due_at=question['expires_at'], data=dict(question_id=question['question_id']))
        return question

    # 围绕服务时间窗创建澄清问题。供 _activate 调用。
    def _clarify_coordination_window(self, db, case, entry, answer):
        row = db.execute('SELECT body FROM coordination_questions WHERE id=?',(answer['question_id'],)).fetchone()
        original = json.loads(row['body'])
        days = {timestamp(option['start']).astimezone(LOCAL).date() for option in original['options']}
        known_end = None
        matched = AFTERNOON_END.fullmatch(answer['raw'].strip())
        if matched and len(days)==1:
            hour = matched[1]
            value = {'一':1,'二':2,'两':2,'三':3,'四':4,'五':5,'六':6,'七':7,'八':8,'九':9,'十':10}
            hour = value[hour] if hour in value else int(hour)
            hour = hour+12 if hour<12 else hour
            day = next(iter(days))
            known_end = f'{day.isoformat()}T{hour:02}:00:00+08:00'
        count = db.execute('SELECT COUNT(*) FROM coordination_questions WHERE case_id=?',(case['case_id'],)).fetchone()[0]
        policy = resolve_policy(case['policy_version'],case['prompt_version'])
        require(count<policy.questions_per_case,'已达到个案提问次数上限')
        now = timestamp(self.now())
        due, expiry_reason = question_deadline(now, entry['fit_input']['task'])
        require(due>now,'服务窗口已开始')
        question = dict(question_id='question-'+uuid4().hex,case_id=case['case_id'],request_version=case['request_version'],
                        recipient_id=answer['actor'],recipient_role='FAMILY',question_type='CLARIFY_WINDOW',options=[],fact_refs=[],
                        question='请核对这次可接受的最早开始时间和最晚结束时间，以便重新试算。',
                        latest_end_hint=known_end,channel='IN_APP',external_channel='EXTERNAL_NOT_CONNECTED',
                        created_at=now.isoformat(),expires_at=due.isoformat(),expiry_reason=expiry_reason)
        case['handled_answer_id'] = answer['answer_id']
        return self._publish_coordination_question(db,case,question,digest(dict(answer_id=answer['answer_id'])))

    # 读取授权对象可以回答的协调问题。供 do_POST 调用。
    def read_coordination_question(self, payload, actor):
        # 在数据库事务内读取授权对象可以回答的协调问题。供 read_coordination_question 在写事务中执行。
        def operation(db):
            qid = text(payload,'question_id',160)
            row = db.execute('SELECT * FROM coordination_questions WHERE id=?',(qid,)).fetchone()
            if row is None or row['recipient_id']!=actor or row['case_id']!=payload.get('case_id'):
                raise WorkflowError('NOT_FOUND','找不到站内消息',404)
            case = self._coordination_case(db,row['case_id'])
            submission = db.execute('SELECT body FROM intake_submissions WHERE id=?',(case['submission_id'],)).fetchone()
            if submission is None:
                raise WorkflowError('NOT_FOUND','找不到站内消息',404)
            if json.loads(row['body']).get('recipient_role','FAMILY')=='FAMILY':
                self._check_change_owner(db,json.loads(submission['body']),{},actor)
            self._notification_receipt(db,qid,'IN_APP','READ',actor,qid)
            saved = db.execute("""SELECT at FROM notification_receipts WHERE message_id=? AND channel='IN_APP'
                                  AND stage='READ' AND actor=?""",(qid,actor)).fetchone()
            return dict(question_id=qid,read_at=saved['at'])
        return self.mutate('coordination_answer',payload,actor,operation)

    # 验证答复人是否有权代表当前对象。供 _activate、_execute_step 调用。
    def _verify_coordination_respondent(self, db, record, task, answer):
        if answer.get('source')=='STAFF_VERIFIED':
            self._check_change_owner(db,record,task,answer['recorded_by'],answer['attestation'])
        else:
            self._check_change_owner(db,record,task,answer['actor'])

    # 校验并保存用户对协调问题的回复。供 do_POST 调用。
    def answer_coordination_question(self, payload, actor, *, staff_recorded=False):
        # 在数据库事务内校验并保存用户对协调问题的回复。供 answer_coordination_question 在写事务中执行。
        def operation(db):
            qid = text(payload, 'question_id', 160)
            row = db.execute('SELECT * FROM coordination_questions WHERE id=?', (qid,)).fetchone()
            if (row is None or (not staff_recorded and row['recipient_id']!=actor)
                    or payload.get('case_id', row['case_id'])!=row['case_id']):
                raise WorkflowError('NOT_FOUND', '找不到可答复的站内问题', 404)
            case = self._coordination_case(db, row['case_id'])
            question = json.loads(row['body'])
            if (self._coordination_paused(db) or case['owner_mode']!='AUTOMATIC' or row['status']!='AVAILABLE'
                    or case['pending_question_id']!=qid or reply_deadline(question)[0]<=timestamp(self.now())
                    or payload.get('expected_request_version')!=row['request_version']):
                raise WorkflowError('STALE_REPLY', '问题已过期或版本已更新')
            record, _, _, entry = self._change_target(db, case['submission_id'], case['request_version'])
            answer_type = payload.get('answer_type')
            require(answer_type in ('ACCEPT_OPTION','DECLINE','HANDOFF','CONDITIONAL','TIME_WINDOW'), '答复类型无效')
            option = payload.get('option_id')
            role = question.get('recipient_role','FAMILY')
            recipient = row['recipient_id']
            if (self.account(recipient,db=db) or {}).get('role')!=role:
                raise WorkflowError('FORBIDDEN','当前账号无权答复此问题',403)
            clarification = question.get('question_type')=='CLARIFY_WINDOW'
            require(answer_type in (('TIME_WINDOW','DECLINE','HANDOFF') if clarification else
                    ('ACCEPT_OPTION','DECLINE','HANDOFF') if role=='CAREGIVER' else
                    ('ACCEPT_OPTION','DECLINE','HANDOFF','CONDITIONAL')),'答复与本次问题类型不符')
            if answer_type == 'ACCEPT_OPTION':
                require(option in {item['option_id'] for item in question['options']}, '请选择已发送的试算选项')
            else:
                require(option is None, '该答复不适用选项编号')
            answer = dict(answer_id='answer-'+uuid4().hex, question_id=qid, actor=recipient, answer_type=answer_type,
                          option_id=option, raw=text(payload, 'reply', 2000,
                                                     optional=not staff_recorded and answer_type!='CONDITIONAL'),
                          source='IN_APP', source_role=role, received_at=self.now(), request_version=case['request_version'])
            if staff_recorded:
                channel = payload.get('channel')
                require(payload.get('identity_verified') is True and channel in ('PHONE','IN_PERSON','MESSAGE'),
                        '代录须核实答复人身份并记录实际渠道')
                answer.update(source='STAFF_VERIFIED',recorded_by=actor,attestation=dict(
                    identity_verified=True,channel=channel,source=payload.get('source'),
                    respondent=text(payload,'respondent',120),evidence_ref=text(payload,'evidence_ref',500)))
            if role=='FAMILY':
                self._verify_coordination_respondent(db,record,entry['fit_input']['task'],answer)
            if answer_type=='TIME_WINDOW':
                start = timestamp(text(payload,'earliest_start',50))
                end = timestamp(text(payload,'latest_end',50))
                duration = entry['fit_input']['task']['duration_minutes']
                require(start>=timestamp(self.now()) and start+timedelta(minutes=duration)<=end,
                        '可服务时段须仍有效并覆盖完整服务时长')
                hint = question.get('latest_end_hint')
                require(not hint or end<=timestamp(hint),'最晚结束不得超过已提出的限制')
                answer['time_window'] = dict(start=start.isoformat(),end=end.isoformat())
            db.execute('INSERT INTO coordination_answers VALUES(?,?,?,?)',
                       (answer['answer_id'], qid, recipient, canonical(answer)))
            db.execute("UPDATE coordination_questions SET status='ANSWERED' WHERE id=?", (qid,))
            self._notification_receipt(db,qid,answer.get('attestation',{}).get('channel','IN_APP'),
                                       'VERIFIED_REPLY' if staff_recorded else 'ANSWERED',actor,answer['answer_id'])
            db.execute("UPDATE coordination_jobs SET status='CANCELLED' WHERE event_id=? AND status='QUEUED'",
                       (qid+'-timeout',))
            self._queue_coordination_event(db, case, 'QUESTION_ANSWERED', answer['answer_id'],
                                           data=dict(answer_id=answer['answer_id'], question_id=qid))
            return {key: answer[key] for key in ('answer_id','question_id','answer_type','received_at','request_version')}
        try:
            return self.mutate('coordination_manage' if staff_recorded else 'coordination_answer',
                               payload, actor, operation)
        except WorkflowError as error:
            if error.code in ('STALE_REPLY','VERSION_CONFLICT','REQUEST_LOCKED'):
                with self.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    self._record_stale_reply(db, payload, actor, staff_recorded)
                    self.audit(db,actor,'coordination_reply_stale',dict(
                        question_id=payload.get('question_id'),code=error.code))
            raise

    # 记录过期或失效问题收到的答复。供 answer_coordination_question 调用。
    def _record_stale_reply(self, db, payload, actor, staff_recorded):
        qid, ref = payload.get('question_id'), payload.get('request_id')
        if not isinstance(ref, str) or not 0 < len(ref) <= 160:
            return
        question = db.execute('SELECT case_id,recipient_id,body FROM coordination_questions WHERE id=?', (qid,)).fetchone()
        if not question or question['case_id'] != payload.get('case_id', question['case_id']):
            return
        try:
            self.allow(actor, 'coordination_manage' if staff_recorded else 'coordination_answer', db=db)
            if not staff_recorded:
                if question['recipient_id'] != actor:
                    return
                if json.loads(question['body']).get('recipient_role', 'FAMILY') == 'FAMILY':
                    case = self._coordination_case(db, question['case_id'])
                    row = db.execute('SELECT body FROM intake_submissions WHERE id=?', (case['submission_id'],)).fetchone()
                    if row is None:
                        return
                    self._check_change_owner(db, json.loads(row['body']), {}, actor)
        except WorkflowError:
            return
        self._notification_receipt(db, qid, 'STAFF_RECORD' if staff_recorded else 'IN_APP', 'STALE', actor, ref)

    # 根据协调回复更新案件及后续处理。供 _activate、_decide 调用。
    @staticmethod
    def _coordination_reply(db, event):
        if event['type']!='QUESTION_ANSWERED':
            return None
        row = db.execute('SELECT body FROM coordination_answers WHERE id=? AND question_id=?',
                         (event['answer_id'],event['question_id'])).fetchone()
        if row is None:
            raise WorkflowError('STALE_REPLY', '站内答复记录缺失')
        return json.loads(row['body'])
