"""PlanningMixin: isolated workflow responsibility; writes use the shared transaction boundary."""
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4
from ..matching.engine import InputError, canonical, feedback_mode, timestamp
from .scheduling import activities, interval, require, solve, validate
from ..core.workflow_contracts import BUSINESS_WORKER, WorkflowError


# 为指定护工的服务邀请生成可比对标识。供 worker_invitations、caregiver_state 调用。
def worker_invitation(assignment, worker_id):
    roles = tuple(sorted(r['role_id'] for r in assignment['roles'] if r['worker_id'] == worker_id))
    supervision = tuple(sorted((s['role_id'], s['worker_id'], s['supervisor_id'])
                               for s in assignment['supervision']
                               if worker_id in (s['worker_id'], s['supervisor_id'])))
    return (assignment['task_id'], worker_id, assignment['plan_version'],
            timestamp(assignment['start']), timestamp(assignment['end']), assignment['location'], roles, supervision)


# 汇总草案中各护工邀请的标识。供 shared_worker_replies、effective_worker_replies 调用。
def worker_invitations(proposal):
    return {(a['task_id'], 'WORKER', p['worker_id']): worker_invitation(a, p['worker_id'])
            for a in proposal['assignments'] for p in activities(a)}


# 计算草案可接受答复的截止时刻。供 active_proposals、invitation_details 调用。
def proposal_reply_deadline(proposal):
    return min([proposal['expires_at'], *(a['start'] for a in proposal['assignments'])], key=timestamp)


# 筛选当前站点版本下仍可答复的草案。供 _family_schedule、caregiver_state 调用。
def active_proposals(db, revision, now):
    proposals = (json.loads(row['result']) for row in db.execute(
        "SELECT result FROM proposals WHERE revision=? AND status='PROPOSED' ORDER BY rowid DESC", (revision,)))
    return [proposal for proposal in proposals if timestamp(proposal_reply_deadline(proposal)) > now]


# 判定家庭端可用的本人或代理答复方式。供 _family_schedule、inspect 调用。
def family_confirmation_mode(submission, task, now):
    if not submission or not submission.get('owner_account_id') or submission.get('elder_id') != task['elder_id']:
        return None
    data = submission['data']
    mode = feedback_mode(task, now)
    if data.get('submitted_by') == 'SELF' and (
            mode == 'SELF' or (mode == 'UNKNOWN' and task.get('review_mode') == 'DECISION_ONLY'
                               and not task.get('expression'))):
        return 'SELF'
    if (mode == 'PROXY' and data.get('submitted_by') == 'FAMILY'
            and data.get('contact_name') == task['proxy']['identity']):
        return 'PROXY'


# 读取经审核可用于确认排班的需求申请。供 _family_schedule、inspect 调用。
def approved_confirmation_submissions(db, owner=None):
    return {record['entity_id']: record for row in db.execute(
        """SELECT body FROM intake_submissions WHERE kind='TASK' AND status='APPROVED'
           AND (? IS NULL OR json_extract(body,'$.owner_account_id')=?)""", (owner, owner))
        for record in (json.loads(row['body']),)}


# 汇总不同草案间可复用的护工答复。供 caregiver_state、inspect 调用。
def shared_worker_replies(db, worker_id=None):
    # A formal assignment ends the prior invitation, even if later cancelled.
    last_commit = {}
    for row in db.execute('SELECT task_id,body FROM assignments'):
        committed_at = json.loads(row['body']).get('confirmed_at')
        if committed_at:
            at = timestamp(committed_at)
            last_commit[row['task_id']] = max(last_commit.get(row['task_id'], at), at)
    invitations = {}
    replies = {}
    for row in db.execute("""SELECT p.id,p.result,p.status,c.body FROM confirmations c JOIN proposals p ON p.id=c.proposal_id
                             WHERE p.status!='COMMITTED' AND json_extract(c.body,'$.kind')='WORKER'
                               AND (? IS NULL OR json_extract(c.body,'$.person_id')=?) ORDER BY c.rowid""", (worker_id, worker_id)):
        receipt = json.loads(row['body'])
        task_id = receipt['task_id']
        if row['status'] != 'PROPOSED' and task_id in last_commit and timestamp(receipt['recorded_at']) <= last_commit[task_id]:
            continue
        if row['id'] not in invitations:
            proposal = json.loads(row['result'])
            invitations[row['id']] = proposal['proposal_version'], worker_invitations(proposal)
        version, keys = invitations[row['id']]
        key = keys.get((task_id, 'WORKER', receipt['person_id']))
        if key is not None and receipt.get('proposal_version') == version:
            replies[key] = receipt
    return replies


# 合并本草案和相同邀请的有效护工答复。供 inspect、commit.operation 调用。
def effective_worker_replies(proposal, shared, own):
    for person, key in worker_invitations(proposal).items():
        receipt = shared.get(key) or own.get(person)
        if receipt is not None:
            yield person, receipt


# 列出仍缺的答复、需求变更等锁定障碍。供 inspect、commit.operation 调用。
def confirmation_blockers(proposal, tasks, latest, pending, now):
    assignments = proposal['assignments']
    blockers = [dict(task_id=a['task_id'], reason='REQUEST_CHANGE_PENDING') for a in assignments
                if a['task_id'] in pending]
    for assignment in assignments:
        task_id = assignment['task_id']
        if task_id in pending:
            continue
        task = tasks.get(task_id)
        if task is None:
            blockers.append(dict(task_id=task_id, reason='TASK_MISSING'))
            continue
        wanted = [('ELDER', task['elder_id'])] + [('WORKER', person['worker_id']) for person in activities(assignment)]
        for kind, person in wanted:
            confirmation = latest.get((task_id, kind, person))
            if confirmation is None or confirmation['decision']=='UNKNOWN':
                reason = 'MISSING'
            elif confirmation['decision']!='ACCEPT':
                reason = confirmation['decision']
            elif timestamp(confirmation['valid_until'])<=now:
                reason = 'EXPIRED'
            elif kind=='ELDER' and (confirmation.get('mode')!=feedback_mode(task,now)
                                    or (confirmation.get('mode')=='PROXY'
                                        and confirmation.get('proxy_identity')!=task['proxy']['identity'])):
                reason = 'RESPONDENT_CHANGED'
            else:
                continue
            blockers.append(dict(task_id=task_id, kind=kind, person_id=person, reason=reason))
    return blockers


class PlanningMixin:
    # 读取已占用的正式安排作为求解与复核约束。供 PlanningMixin.plan、commit.operation 调用。
    def locked(self,db,exclude=()):
        _,snapshot=self.state(db)
        from .scheduling import LOCAL
        windows=[interval(e['fit_input']['task']['time_window']) for e in snapshot['tasks']]
        if not windows:return []
        low=min(s for s,e in windows).astimezone(LOCAL)
        low=(low-timedelta(days=low.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
        high=max(e for s,e in windows).astimezone(LOCAL)
        high=(high+timedelta(days=7-high.weekday())).replace(hour=0,minute=0,second=0,microsecond=0)
        result=[]
        for r in db.execute("SELECT id,body FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED') ORDER BY id"):
            if r['id'] in exclude:continue
            a=json.loads(r['body'])
            if timestamp(a.get('actual_start',a['start']))<high and low<timestamp(a.get('actual_end',a['end'])):result.append(a)
        return result


    # 构造包含当前证据、版本和时钟的排班输入。供 PlanningMixin.plan、coordination_request_context 调用。
    def context(self,db):
        revision,snapshot=self.state(db);now=self.now()
        records={'feedback':[],'fulfillment':[]}
        for row in db.execute('SELECT kind,body FROM evidence WHERE published=1'):
            record=json.loads(row['body'])
            # Publication time prevents a historical as-of from seeing evidence before delivery.
            if timestamp(record['recorded_at'])<=timestamp(now):records[row['kind']].append(record)
        for entry in snapshot['tasks']:
            data=entry['fit_input'];data['as_of']=now
            for kind in records:data.setdefault(kind,[]).extend(records[kind])
            digest=sha256(canonical(data).encode()).hexdigest()[:24]
            data['request_id']='workflow-'+digest;data['snapshot_id']='workflow-'+digest
        return revision,snapshot,now


    # 检查进行中服务是否妨碍释放或改排资源。供 PlanningMixin.plan、simulate_request 调用。
    def check_active_release(self,db):
        # A forecast is not a finish receipt. Once it has elapsed, no new
        # commitment may assume that an unfinished service released its people.
        now=timestamp(self.now())
        for row in db.execute("SELECT id,body FROM assignments WHERE status IN ('IN_PROGRESS','PAUSED')"):
            a=json.loads(row['body'])
            if timestamp(a.get('expected_actual_end',a['end']))<=now:
                raise WorkflowError('ACTIVE_SERVICE_REVIEW_REQUIRED',
                                    'unfinished service has passed its expected end; record its actual finish or handle the overrun: '+row['id'],
                                    assignment_id=row['id'])


    # 在当前快照上求解、复核并保存排班草案。由 plan_with_travel 调用，交给 solve 求解并在事务中保存草案。
    def plan(self,payload,actor,replan=False,travel_preparation=None):
        self.allow(actor,'solve')
        with self.connect() as db:
            self.check_active_release(db)
            revision,snapshot,now=self.context(db)
            replace=payload.get('replace_assignment_ids',[]) if replan else []
            require(isinstance(replace,list) and len(replace)==len(set(replace)),'unique replacement assignment IDs required')
            baseline=[]
            for aid in replace:
                row=db.execute('SELECT * FROM assignments WHERE id=?',(aid,)).fetchone()
                if not row or row['status']!='COMMITTED':raise WorkflowError('INVALID_REPLAN_SCOPE','only not-started committed assignments may be replaced')
                a=json.loads(row['body']);require(timestamp(a['start'])>timestamp(now),'cannot replan already due service')
                baseline.append(a)
            locked=self.locked(db,replace)
            active_ids={r['id'] for r in db.execute("SELECT id FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED')")}
            active=[a for a in locked if a['assignment_id'] in active_ids]
            actual=[a for a in locked if a['assignment_id'] not in active_ids]
            report=validate(snapshot,active,actual,now,allow_started=True)
            if not report['valid']:
                raise WorkflowError('EXISTING_ASSIGNMENT_REVIEW_REQUIRED','Existing commitments fail current checks; cancel, include future commitments in replan, or handle the active service. '+canonical(report))
        fits={e['fit_input']['task']['task_id']:self.runs.save(e['fit_input']) for e in snapshot['tasks']}
        result=solve(snapshot,fits,locked,now,'REPLAN' if replan else 'BASELINE',baseline,payload.get('budget_seconds',3),payload.get('max_nodes',50000),backend=payload.get('backend','EXACT_GRID'))
        result.update(proposal_id='proposal-'+uuid4().hex,proposal_version=1,revision=revision,created_at=now,
                      expires_at=(timestamp(now)+timedelta(minutes=30)).isoformat(),confirmation_status='NOT_CONFIRMED',commit_status='NOT_COMMITTED',
                      replace_assignment_ids=replace,impact=dict(replaces=replace,retains=[a['assignment_id'] for a in locked]))
        if travel_preparation is not None:result['travel_preparation']=travel_preparation
        # 复核求解期间的站点版本并保存排班草案。供 plan 在写事务中执行。
        def operation(db):
            if self.state(db)[0]!=revision:raise WorkflowError('VERSION_CONFLICT','resources changed while solving; retry')
            db.execute('INSERT INTO proposals VALUES(?,?,?,?,?)',(result['proposal_id'],revision,canonical(dict(snapshot=snapshot,locked=locked,request=payload)),canonical(result),'PROPOSED'))
            if not replan:
                self.record_schedule_conflicts(db, result)
            return result
        return self.mutate('solve',payload,actor,operation)


    # 读取指定草案并核验当前版本及有效状态。供 confirm.operation、commit.operation 调用。
    def proposal(self,db,pid):
        row=db.execute('SELECT * FROM proposals WHERE id=?',(pid,)).fetchone()
        if not row:raise WorkflowError('UNKNOWN_PROPOSAL','proposal not found',404)
        result=json.loads(row['result'])
        if row['status']!='PROPOSED' or row['revision']!=self.state(db)[0]:raise WorkflowError('STALE_PROPOSAL','use a new proposal')
        if timestamp(result['expires_at'])<=timestamp(self.now()):raise WorkflowError('EXPIRED_PROPOSAL','proposal expired')
        return result


    # 登记家庭或护工对具体草案的答复并排队尝试锁定。由 do_POST 根据家庭或护工确认路由调用，答复写入后由 _process_confirmation_jobs 尝试锁定。
    def confirm(self,payload,actor):
        account=self.account(actor)
        caregiver=bool(account and account['role']=='CAREGIVER')
        family=bool(account and account['role']=='FAMILY')
        personal=caregiver or family
        if caregiver:
            if payload.get('kind')!='WORKER' or payload.get('person_id')!=account['worker_id'] or payload.get('mode')!='SELF':
                raise WorkflowError('FORBIDDEN','只能确认本人的护理安排',403)
            payload=dict(payload,confirmation_source='ONLINE',confirmation_note='护工登录后本人答复',external_evidence_ref='')
        elif family:
            payload={key:payload[key] for key in ('request_id','proposal_id','proposal_version','task_id','decision','condition') if key in payload}
        elif account and payload.get('kind')=='WORKER':
            raise WorkflowError('FORBIDDEN','请由护工本人登录护工端确认安排',403)
        # 在数据库事务内登记家庭或护工对具体草案的答复并排队尝试锁定。供 confirm 在写事务中执行。
        def operation(db):
            proposal=self.proposal(db,payload['proposal_id']); now=timestamp(self.now())
            require(payload.get('proposal_version')==proposal['proposal_version'],'confirmation must bind proposal version')
            a=next((a for a in proposal['assignments'] if a['task_id']==payload.get('task_id')),None)
            require(a is not None,'confirmation task is not in proposal')
            deadline=proposal_reply_deadline(proposal)
            if timestamp(deadline)<=now:
                raise WorkflowError('EXPIRED_PROPOSAL','草案中的服务已到开始时间，请查看最新安排')
            revision,snapshot=self.state(db);task=next(e['fit_input']['task'] for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==a['task_id'])
            details=payload
            if family:
                submission=approved_confirmation_submissions(db,actor).get(a['task_id'])
                mode=family_confirmation_mode(submission,task,now)
                if not mode:
                    raise WorkflowError('FORBIDDEN','请由这项需求关联的老人本人或已核实的授权代理答复',403)
                details=dict(payload,kind='ELDER',person_id=task['elder_id'],mode=mode,confirmation_source='ONLINE',
                             confirmation_note='老人本人在线答复' if mode=='SELF' else '已核实的授权代理在线答复',
                             valid_until=deadline)
                if mode=='PROXY':
                    details['proxy_identity']=task['proxy']['identity']
            if db.execute("SELECT 1 FROM request_changes WHERE task_id=? AND status IN ('SUBMITTED','RETURNED')",
                          (a['task_id'],)).fetchone():
                raise WorkflowError('REQUEST_CHANGE_PENDING','该需求变更待处理，暂不可确认旧方案')
            require(details.get('decision') in ('ACCEPT','BACKUP','DECLINE','UNKNOWN','CONDITIONAL'),'invalid decision')
            confirmation_id='confirm-'+uuid4().hex
            source=details.get('confirmation_source')
            if source is not None:
                require(source in (('ONLINE',) if personal else ('PHONE','IN_PERSON','MESSAGE')),'请选择实际确认来源：电话、当面或消息')
                note=details.get('confirmation_note')
                require(isinstance(note,str) and 0<len(note.strip())<=1000,'请简要说明与谁核实、对方如何答复（最多1000字）')
                external=details.get('external_evidence_ref','')
                require(isinstance(external,str) and len(external.strip())<=300,'补充材料编号最多300字，可留空')
                ref=confirmation_id
            else:
                # Preserve older integrations and stored evidence references.
                ref=details.get('evidence_ref')
                require(isinstance(ref,str) and ref.strip(),'请选择实际确认来源并填写确认情况，无需自行编写凭据编号')
            require(now<timestamp(details['valid_until']),'确认有效期已过，请重新生成排班建议')
            if details.get('kind')=='ELDER':
                require(details.get('person_id')==task['elder_id'],'elder mismatch')
                mode=feedback_mode(task,now)
                if mode=='UNKNOWN' and task.get('review_mode')=='DECISION_ONLY' and details.get('mode')=='SELF' and (family or source in ('PHONE','IN_PERSON','MESSAGE')):
                    from ..admission.intake import evidence
                    task['expression']=evidence(self.now(),task['time_window']['end'],ref,value='CAN_EXPRESS')
                    db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),))
                    mode='SELF'
                if mode=='UNKNOWN' and task.get('review_mode')=='DECISION_ONLY' and details.get('mode')=='PROXY' and source in ('PHONE','IN_PERSON','MESSAGE'):
                    from ..admission.intake import evidence, text
                    identity=text(payload,'proxy_identity',120);basis=text(payload,'proxy_basis',500)
                    task['expression']=evidence(self.now(),task['time_window']['end'],ref,value='CANNOT_EXPRESS')
                    task['proxy']=evidence(self.now(),task['time_window']['end'],ref,value=True,identity=identity,basis=basis)
                    db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),))
                    mode='PROXY'
                require(mode in ('SELF','PROXY') and details.get('mode')==mode,'confirmed expression/proxy mode required')
                if mode=='PROXY':require(details.get('proxy_identity')==task['proxy']['identity'],'proxy identity mismatch')
            elif details.get('kind')=='WORKER':
                require(details.get('person_id') in {a['worker_id'] for a in activities(a)},'worker not assigned')
                if source is not None:require(payload.get('mode')=='SELF','请联系护工本人核实答复，不能使用老人代理身份代替护工确认')
            else:raise InputError('kind must be ELDER or WORKER')
            record=dict(details,confirmation_id=confirmation_id,evidence_ref=ref,recorded_at=self.now(),recorded_by=actor,
                        capture_method='FAMILY_ONLINE' if family else 'CAREGIVER_ONLINE' if caregiver else 'ADMIN_RECORDED' if source is not None else 'LEGACY_REFERENCE')
            if source is not None:
                record.update(confirmation_note=note.strip(),external_evidence_ref=external.strip())
            if payload['decision']=='CONDITIONAL':
                from ..admission.intake import text
                require(source is not None, '请记录附条件答复的实际来源')
                record['condition'] = text(payload, 'condition', 1000)
            db.execute('INSERT INTO confirmations VALUES(?,?,?)',(record['confirmation_id'],proposal['proposal_id'],canonical(record)))
            affected = [proposal]
            if record['kind'] == 'WORKER' and record['decision'] != 'DECLINE':
                who = (record['task_id'], 'WORKER', record['person_id'])
                key = worker_invitation(a, record['person_id'])
                affected = [draft for draft in active_proposals(db, revision, now)
                            if worker_invitations(draft).get(who) == key]
            db.executemany("""INSERT INTO proposal_commit_jobs VALUES(?,?,1,'QUEUED',NULL)
                              ON CONFLICT(proposal_id,proposal_version) DO UPDATE SET
                                generation=generation+1,status='QUEUED',code=NULL""",
                           [(draft['proposal_id'], draft['proposal_version']) for draft in affected])
            if payload['decision']=='DECLINE':
                # Current explicit refusal changes scoped admission, not historical relationship score.
                for entry in snapshot['tasks']:
                    if entry['fit_input']['task']['task_id']!=a['task_id']:continue
                    for worker in entry['fit_input']['workers']:
                        if details['kind']=='WORKER' and worker['worker_id']!=details['person_id']:continue
                        if details['kind']=='ELDER' and worker['worker_id'] not in {r['worker_id'] for r in a['roles']}:continue
                        selected_roles={r['role_id'] for r in a['roles'] if r['worker_id']==worker['worker_id']}
                        for rid in selected_roles:
                            facts=worker.setdefault('admission',{}).setdefault(rid,{})
                            name='willingness' if details['kind']=='WORKER' else 'elder_acceptance'
                            if name not in facts:
                                from ..admission.intake import evidence
                                facts[name]=evidence(self.now(),task['time_window']['end'],ref,
                                    task_id=task['task_id'],plan_version=task['plan_version'],role_id=rid,value=False)
                            rec=facts[name]
                            rec.update(value=False,version=rec['version']+1,recorded_at=self.now(),occurred_at=self.now(),evidence_ref=ref)
                if details['kind']=='WORKER':
                    for grant in snapshot['workers'][details['person_id']].get('supervision_grants',[]):
                        if grant.get('task_id')==a['task_id']:
                            grant.update(willing=False,version=grant['version']+1,recorded_at=self.now(),occurred_at=self.now(),evidence_ref=ref)
                db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),));self.bump(db)
            if payload['decision'] in ('DECLINE','CONDITIONAL'):
                submitted = db.execute("""SELECT body FROM intake_submissions WHERE kind='TASK' AND status='APPROVED'
                                          AND json_extract(body,'$.entity_id')=?""", (a['task_id'],)).fetchone()
                if submitted:
                    trigger = 'DECLINED' if payload['decision']=='DECLINE' else 'CONDITIONAL_ACCEPTANCE'
                    self._emit_coordination_trigger(db,json.loads(submitted['body']),trigger,confirmation_id,
                                                    proposal['proposal_id'])
            return record
        return self.mutate('family_confirm' if family else 'caregiver_confirm' if caregiver else 'confirm',payload,actor,operation)

    # 消费双方答复触发的作业并尝试正式提交草案。在 run_business_jobs 中作为回调使用。
    def _process_confirmation_jobs(self, limit=8):
        """Consume confirmation events with a stable commit key and fenced settlement."""
        with self.connect() as db:
            jobs = db.execute("""SELECT j.*, p.status AS proposal_status
                                 FROM proposal_commit_jobs j JOIN proposals p ON p.id=j.proposal_id
                                 WHERE j.status='QUEUED' ORDER BY j.rowid LIMIT ?""", (limit,)).fetchall()
        for job in jobs:
            pid, version = job['proposal_id'], job['proposal_version']
            status, code = 'COMMITTED', None
            if job['proposal_status'] != 'COMMITTED':
                try:
                    self.commit(dict(proposal_id=pid, proposal_version=version,
                                     commit_key=f'auto-commit-{pid}-{version}'), BUSINESS_WORKER)
                except WorkflowError as error:
                    code = error.code
                    status = 'WAITING' if code == 'CONFIRMATION_REQUIRED' else 'NEEDS_ATTENTION'
                except InputError:
                    status, code = 'NEEDS_ATTENTION', 'VALIDATION_FAILED'
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                # Manual or competing commit may have succeeded in the meantime.
                if db.execute("SELECT 1 FROM proposals WHERE id=? AND status='COMMITTED'", (pid,)).fetchone():
                    status, code = 'COMMITTED', None
                updated = db.execute("""UPDATE proposal_commit_jobs SET status=?,code=? WHERE proposal_id=?
                                        AND proposal_version=? AND generation=? AND status='QUEUED'""",
                                     (status, code, pid, version, job['generation']))
                if updated.rowcount:
                    self.audit(db, BUSINESS_WORKER, 'proposal_auto_commit',
                               dict(proposal_id=pid, proposal_version=version, status=status, code=code))

    # 复核答复和资源冲突，在同一事务内生成正式安排及通知。供 _process_confirmation_jobs 调用。
    def commit(self,payload,actor):
        # 在数据库事务内复核答复和资源冲突，在同一事务内生成正式安排及通知。供 commit 在写事务中执行。
        def operation(db):
            proposal=self.proposal(db,payload['proposal_id'])
            self.check_active_release(db)
            require(payload.get('proposal_version')==proposal['proposal_version'],'proposal version mismatch')
            if proposal['solver_status'] not in ('OPTIMAL','FEASIBLE') or not proposal['assignments']:raise WorkflowError('NO_CONFIRMABLE_SOLUTION','no validated assignments')
            pending = {row['task_id'] for row in db.execute(
                "SELECT task_id FROM request_changes WHERE status IN ('SUBMITTED','RETURNED')")}
            latest={}
            for row in db.execute('SELECT body FROM confirmations WHERE proposal_id=? ORDER BY rowid',(proposal['proposal_id'],)):
                c=json.loads(row['body'])
                if c.get('proposal_version') == proposal['proposal_version']:
                    latest[c['task_id'],c['kind'],c['person_id']]=c
            worker_replies = dict(effective_worker_replies(proposal, shared_worker_replies(db), latest))
            latest.update(worker_replies)
            revision,snapshot,now_s=self.context(db)
            tasks={entry['fit_input']['task']['task_id']: entry['fit_input']['task'] for entry in snapshot['tasks']}
            blockers=confirmation_blockers(proposal,tasks,latest,pending,timestamp(now_s))
            if blockers:
                first=blockers[0]
                if first['reason']=='REQUEST_CHANGE_PENDING':
                    raise WorkflowError('REQUEST_CHANGE_PENDING','该需求变更待处理，暂不可锁定旧方案')
                if first['reason']=='TASK_MISSING':
                    raise WorkflowError('RESOURCE_CONFLICT','草案中的需求已失效，请重新生成建议')
                if first['reason']=='RESPONDENT_CHANGED':
                    raise WorkflowError('CONFIRMATION_STALE','elder/proxy mode changed')
                raise WorkflowError('CONFIRMATION_REQUIRED',f"{first['task_id']}/{first['kind']}/{first['person_id']}")
            replaced=proposal['replace_assignment_ids']
            for aid in replaced:
                row=db.execute('SELECT status FROM assignments WHERE id=?',(aid,)).fetchone()
                if not row or row['status']!='COMMITTED':raise WorkflowError('RESOURCE_CONFLICT','replacement no longer available')
            report=validate(snapshot,proposal['assignments'],self.locked(db,replaced),now_s)
            if not report['valid']:raise WorkflowError('RESOURCE_CONFLICT',canonical(report))
            # Whole submitted proposal is the transaction boundary, including replacement cancellation.
            for aid in replaced:db.execute("UPDATE assignments SET status='REPLACED' WHERE id=?",(aid,))
            output=[]
            for selected in proposal['assignments']:
                a=dict(selected,assignment_id='assignment-'+uuid4().hex,assignment_version=1,proposal_id=proposal['proposal_id'],confirmed_by=actor,confirmed_at=now_s)
                db.execute('INSERT INTO assignments VALUES(?,?,?,?)',(a['assignment_id'],a['task_id'],'COMMITTED',canonical(a)))
                output.append(a)
                self.enqueue(db,'NOTICE',dict(assignment_id=a['assignment_id'],message='正式安排待通知'))
            inherited = [receipt['confirmation_id'] for receipt in worker_replies.values()
                         if receipt['proposal_id'] != proposal['proposal_id']]
            if inherited:
                proposal['reused_worker_confirmation_ids'] = inherited
            self.bump(db)
            db.execute("UPDATE proposals SET status='COMMITTED',result=? WHERE id=?",
                       (canonical(proposal), proposal['proposal_id']))
            self.queue_displaced_tasks(db,proposal)
            return dict(status='COMMITTED',assignments=output,replaced=replaced,revision=revision+1,notification_status='PENDING',validation=report)
        return self.mutate('commit',payload,actor,operation,'commit_key')


    # 取消可撤销的正式安排并登记通知。在 workflow_routes 中注册为路由目标。
    def cancel(self,payload,actor):
        # 在数据库事务内取消可撤销的正式安排并登记通知。供 cancel 在写事务中执行。
        def operation(db):
            row=db.execute('SELECT * FROM assignments WHERE id=?',(payload['assignment_id'],)).fetchone()
            require(row is not None and row['status']=='COMMITTED','only not-started commitments may be cancelled')
            require(payload.get('reason'),'cancellation reason required')
            record=json.loads(row['body'])
            record.update(cancelled_at=self.now(),cancelled_by=actor,cancellation_reason=payload['reason'])
            db.execute("UPDATE assignments SET status='CANCELLED',body=? WHERE id=?",(canonical(record),row['id']))
            self.bump(db);self.enqueue(db,'NOTICE',dict(assignment_id=row['id'],message='安排取消待通知',reason=payload['reason']))
            return dict(status='CANCELLED',assignment_id=row['id'])
        return self.mutate('cancel',payload,actor,operation)


    # 检查并处理到期或需维护的排班状态。在 workflow_routes 中注册为路由目标。
    def housekeeping(self,payload,actor):
        """Close obsolete demand without inventing service completion or deleting history."""
        # 在数据库事务内检查并处理到期或需维护的排班状态。供 housekeeping 在写事务中执行。
        def operation(db):
            revision,snapshot=self.state(db);now=self.now();closed=[];expired=[]
            tid=payload.get('task_id')
            if tid:
                require(isinstance(payload.get('reason'),str) and 0<len(payload['reason'].strip())<=1000,'请填写收尾原因（最多1000字）')
                require(any(e['fit_input']['task']['task_id']==tid for e in snapshot['tasks']),'找不到该需求')
            protected={r['task_id'] for r in db.execute("SELECT task_id FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED')")}
            for entry in snapshot['tasks']:
                task=entry['fit_input']['task'];task_id=task['task_id']
                if entry.get('closed') or (tid and task_id!=tid):continue
                if task_id in protected:
                    if tid:raise WorkflowError('ACTIVE_ASSIGNMENT','请先处理该需求的正式安排；已有完成记录的需求保留为服务历史')
                    continue
                if not tid and timestamp(task['time_window']['end'])>timestamp(now):continue
                closure=dict(status='CANCELLED' if tid else 'EXPIRED',at=now,by=actor,
                    reason=payload['reason'].strip() if tid else '服务窗口已结束且没有有效正式安排，归档为过期未安排')
                entry['closed']=closure;closed.append(task_id)
                for row in db.execute("SELECT id,body FROM intake_submissions WHERE kind='TASK'").fetchall():
                    record=json.loads(row['body'])
                    if record['entity_id']!=task_id:continue
                    record.update(status=closure['status'],closure=closure,updated_at=now,version=record['version']+1)
                    db.execute('UPDATE intake_submissions SET status=?,body=? WHERE id=?',(closure['status'],canonical(record),row['id']))
            for row in db.execute("SELECT id,result FROM proposals WHERE status='PROPOSED'").fetchall():
                if timestamp(json.loads(row['result'])['expires_at'])<=timestamp(now):
                    db.execute("UPDATE proposals SET status='EXPIRED' WHERE id=?",(row['id'],));expired.append(row['id'])
            if closed:
                db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),));self.bump(db)
            return dict(closed_task_ids=closed,expired_proposal_ids=expired,revision=revision+bool(closed))
        return self.mutate('housekeeping',payload,actor,operation)


