"""Persistent accounts and opaque, expiring browser sessions."""
from datetime import timedelta
from hashlib import pbkdf2_hmac, sha256
from hmac import compare_digest
import json
import re
import secrets
from uuid import uuid4

from ..matching.engine import canonical, timestamp
from ..planner.planning import (active_proposals, approved_confirmation_submissions, family_confirmation_mode,
                                proposal_reply_deadline, shared_worker_replies, worker_invitation)


# 整理护工收到的排班邀请详情。供 _family_schedule、caregiver_state 调用。
def invitation_details(proposal, assignment, reply, now):
    return dict(proposal_id=proposal['proposal_id'], proposal_version=proposal['proposal_version'],
                task_id=assignment['task_id'], start=assignment['start'], end=assignment['end'],
                location=assignment['location'], expires_at=proposal_reply_deadline(proposal),
                decision=reply['decision'] if reply and timestamp(reply['valid_until']) > now else 'UNKNOWN',
                recorded_at=reply['recorded_at'] if reply else None,
                reply_valid_until=reply['valid_until'] if reply else None)


class AccountMixin:
    # 初始化账号、会话及个人资料表。供 WorkflowBase.__init__ 调用。
    def init_accounts(self, db):
        db.executescript('''
        CREATE TABLE IF NOT EXISTS accounts(
            id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
            salt TEXT NOT NULL, role TEXT NOT NULL, worker_id TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS family_account_profiles(account_id TEXT PRIMARY KEY,version INTEGER NOT NULL,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS account_sessions(
            token_hash TEXT PRIMARY KEY, account_id TEXT NOT NULL, expires TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS login_attempts(username TEXT PRIMARY KEY, failures INTEGER, until TEXT);
        CREATE TABLE IF NOT EXISTS worker_certificate_owners(photo_id TEXT,account_id TEXT,PRIMARY KEY(photo_id,account_id));
        ''')

    # 按账号标识读取身份信息。供 create_account、login 调用。
    def account(self, actor, db=None):
        if db is not None:
            row=db.execute('SELECT id,username,role,worker_id FROM accounts WHERE id=?',(actor,)).fetchone()
            return dict(row) if row else None
        with self.connect() as db:
            row=db.execute('SELECT id,username,role,worker_id FROM accounts WHERE id=?',(actor,)).fetchone()
            return dict(row) if row else None

    # 校验注册信息并建立账号。供 do_POST 调用。
    def create_account(self, payload, role='CAREGIVER', actor=None):
        from .workflow_contracts import WorkflowError
        if role not in ('ADMIN','CAREGIVER','FAMILY'):
            raise WorkflowError('INVALID_ACCOUNT','账号类型不支持',422)
        username=payload.get('username','').strip().lower()
        password=payload.get('password','')
        if not re.fullmatch(r'[a-z0-9_@.\-]{3,80}',username):
            raise WorkflowError('INVALID_ACCOUNT','账号须为 3–80 位字母、数字或 _ @ . -',422)
        if not isinstance(password,str) or not re.fullmatch(r'(?=.*[A-Za-z])(?=.*[0-9]).{7,128}',password):
            raise WorkflowError('INVALID_PASSWORD','密码须超过 6 位，且包含字母和数字（最多 128 位）',422)
        profile=self._clean_family_profile(payload['basic_profile']) if role=='FAMILY' and 'basic_profile' in payload else None
        salt=secrets.token_hex(16)
        digest=pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),260000).hex()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if role=='ADMIN' and db.execute("SELECT 1 FROM accounts WHERE role='ADMIN'").fetchone():
                raise WorkflowError('ADMIN_EXISTS','管理账号已经初始化，请登录',403)
            wid=None
            if role=='CAREGIVER':
                wid='W-'+uuid4().hex[:10]
                if payload.get('worker_id'):
                    self.allow(actor,'snapshot')
                    wid=payload['worker_id']
                    saved=db.execute("SELECT 1 FROM intake_submissions WHERE kind='WORKER' AND json_extract(body,'$.entity_id')=?",(wid,)).fetchone()
                    row=db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
                    if not saved and (not row or wid not in json.loads(row['snapshot'])['workers']):
                        raise WorkflowError('UNKNOWN_WORKER','找不到该人员档案',422)
            if db.execute('SELECT 1 FROM accounts WHERE username=? OR worker_id=?',(username,wid)).fetchone():
                raise WorkflowError('ACCOUNT_EXISTS','账号或人员档案已绑定',409)
            aid='account-'+uuid4().hex
            db.execute('INSERT INTO accounts VALUES(?,?,?,?,?,?)',(aid,username,digest,salt,role,wid))
            if profile is not None:
                profile.update(version=1,updated_at=self.now())
                db.execute('INSERT INTO family_account_profiles VALUES(?,?,?)',(aid,1,canonical(profile)))
            self.audit(db,actor or aid,'account_create',dict(account_id=aid,username=username,role=role,worker_id=wid))
        return self.account(aid)

    # 验证登录凭据并签发会话。供 do_POST 调用。
    def login(self, payload):
        from .workflow_contracts import WorkflowError
        username=str(payload.get('username','')).strip().lower()
        password=payload.get('password','')
        if not isinstance(password,str) or len(password)>128:
            raise WorkflowError('LOGIN_FAILED','账号或密码不正确',401)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            attempt=db.execute('SELECT * FROM login_attempts WHERE username=?',(username,)).fetchone()
            if attempt and attempt['failures']>=10 and timestamp(attempt['until'])>timestamp(self.now()):
                raise WorkflowError('LOGIN_LIMIT','尝试次数过多，请 15 分钟后重试',429)
            row=db.execute('SELECT * FROM accounts WHERE username=?',(username,)).fetchone()
            salt=row['salt'] if row else '0'*32
            digest=pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),260000).hex()
            valid=bool(row and compare_digest(digest,row['password']))
            if not valid:
                failures=(attempt['failures'] if attempt and timestamp(attempt['until'])>timestamp(self.now()) else 0)+1
                until=(timestamp(self.now())+timedelta(minutes=15)).isoformat()
                db.execute('INSERT OR REPLACE INTO login_attempts VALUES(?,?,?)',(username,failures,until))
            else:
                db.execute('DELETE FROM login_attempts WHERE username=?',(username,))
                token=secrets.token_urlsafe(32)
                expires=(timestamp(self.now())+timedelta(hours=12)).isoformat()
                db.execute('DELETE FROM account_sessions WHERE expires<?',(self.now(),))
                db.execute('INSERT INTO account_sessions VALUES(?,?,?)',(sha256(token.encode()).hexdigest(),row['id'],expires))
        if not valid:raise WorkflowError('LOGIN_FAILED','账号或密码不正确',401)
        return token,self.account(row['id'])

    # 从会话令牌读取有效账号。供 current_account 调用。
    def session_account(self, token):
        with self.connect() as db:
            row=db.execute('SELECT account_id,expires FROM account_sessions WHERE token_hash=?',(sha256(token.encode()).hexdigest(),)).fetchone()
        return self.account(row['account_id']) if row and timestamp(row['expires'])>timestamp(self.now()) else None

    # 注销指定登录会话。供 do_POST 调用。
    def logout(self, token):
        with self.connect() as db:
            db.execute('DELETE FROM account_sessions WHERE token_hash=?',(sha256(token.encode()).hexdigest(),))

    # 校验并整理家属填写的个人资料。供 create_account、save_family_profile 调用。
    def _clean_family_profile(self, data):
        from .workflow_contracts import WorkflowError
        # 生成指明出错字段的资料校验异常。供 _clean_family_profile 调用。
        def invalid(message):raise WorkflowError('INVALID_FAMILY_PROFILE',message,422)
        if not isinstance(data,dict):invalid('请填写基本资料。')
        clean={}
        for key,label,limit in [('elder_name','老人姓名',80),('contact_name','联系人姓名',80),('phone','联系电话',40),
                                ('location','常用服务地址',300),('relationship','与老人的关系',80)]:
            value=data.get(key,'')
            if not isinstance(value,str) or len(value)>limit:invalid(label+'格式或长度不正确。')
            clean[key]=value.strip()
            if key in ('elder_name','contact_name','phone') and not clean[key]:invalid('请填写'+label+'。')
        if not re.fullmatch(r'1[3-9][0-9]{9}',clean['phone']):invalid('联系电话须为 11 位大陆手机号码。')
        clean['submitted_by']=data.get('submitted_by','SELF')
        if clean['submitted_by'] not in ('SELF','FAMILY'):invalid('请选择老人本人或家属。')
        if clean['submitted_by']=='FAMILY' and not clean['relationship']:invalid('请填写与老人的关系。')
        if clean['submitted_by']=='SELF':clean['relationship']=''
        return clean

    # 保存家属账号下的个人资料。供 do_POST 调用。
    def save_family_profile(self,payload,actor):
        from .workflow_contracts import WorkflowError
        clean=self._clean_family_profile(payload.get('basic_profile'))
        # 在数据库事务内保存家属账号下的个人资料。供 save_family_profile 在写事务中执行。
        def operation(db):
            row=db.execute('SELECT version FROM family_account_profiles WHERE account_id=?',(actor,)).fetchone()
            version=row['version'] if row else 0
            if type(payload.get('expected_version')) is not int or payload['expected_version']!=version:
                raise WorkflowError('VERSION_CONFLICT','基本资料已更新，请刷新后核对。',409)
            profile=dict(clean,version=version+1,updated_at=self.now())
            db.execute('INSERT OR REPLACE INTO family_account_profiles VALUES(?,?,?)',(actor,version+1,canonical(profile)))
            return profile
        return self.mutate('family_profile',payload,actor,operation)

    # 汇总老人或家属账号可查看的申请与安排。供 get_page 调用。
    def family_state(self, actor):
        from .workflow_contracts import WorkflowError
        account=self.account(actor)
        if not account or account['role']!='FAMILY':
            raise WorkflowError('FORBIDDEN','请登录老人及家属账号',403)
        with self.connect() as db:
            db.execute('BEGIN')
            records=[]
            accessible_elders={row['elder_id'] for row in db.execute("""SELECT a.elder_id FROM elder_access a
                JOIN elder_profiles p ON p.id=a.elder_id WHERE a.account_id=?""", (actor,))}
            for row in db.execute("""SELECT body FROM intake_submissions WHERE kind='TASK'
                AND json_extract(body,'$.owner_account_id')=? ORDER BY rowid DESC""", (actor,)):
                record=json.loads(row['body'])
                origin=record.get('agent_origin')
                if origin:
                    if record['elder_id'] not in accessible_elders or not self._agent_request_visible(record,actor,db=db):
                        continue
                    # Show the request and review history without including the archived conversation.
                    record={key: record[key] for key in ('submission_id','entity_id','kind','status','version',
                            'submitted_at','updated_at','data','reviews','closure') if key in record}
                    record['reviews']=[{key: review.get(key) for key in ('decision','reason','reviewed_at')}
                                       for review in record.get('reviews',())]
                    record.update(source='ASSISTANT',can_revise=origin.get('actor')==actor and record['status']=='RETURNED')
                records.append(record)
            profile=db.execute('SELECT body FROM family_account_profiles WHERE account_id=?',(actor,)).fetchone()
            feedback=self._personal_service_feedback(db,actor,account)
            pending, schedules=self._family_schedule(db,actor)
        return dict(account=account,basic_profile=json.loads(profile['body']) if profile else None,intake=records,revision=0,snapshot=None,services=[],assignments=[],
                    proposals=[],confirmations=[],outbox=[],admission_checks={},audit_count=0,server_time=self.now(),service_feedback=feedback,
                    pending_confirmations=pending,family_schedules=schedules)

    # 整理该家庭可见的排班建议与正式安排。供 family_state 调用。
    def _family_schedule(self, db, actor):
        row=db.execute('SELECT snapshot,revision FROM workflow_state WHERE id=1').fetchone()
        if not row:
            return [], []
        snapshot=json.loads(row['snapshot'])
        owned=approved_confirmation_submissions(db,actor)
        tasks={t['task_id']: t for e in snapshot['tasks'] for t in (e['fit_input']['task'],)
               if t['task_id'] in owned and t['elder_id']==owned[t['task_id']].get('elder_id')}
        if not tasks:
            return [], []
        now=timestamp(self.now())
        pending_changes={r['task_id'] for r in db.execute(
            "SELECT task_id FROM request_changes WHERE status IN ('SUBMITTED','RETURNED')")}

        # 提取家庭端排班记录的展示字段。供 _family_schedule 调用。
        def summary(a, task):
            workers=list(dict.fromkeys(r['worker_id'] for r in a['roles']))
            return dict(elder_name=task.get('elder_name',''),items=task.get('items',[]),
                        workers=[snapshot['workers'].get(wid,{}).get('name') or '已安排的护工' for wid in workers])

        invitations=[]
        for proposal in active_proposals(db,row['revision'],now):
            replies={}
            for saved in db.execute('SELECT body FROM confirmations WHERE proposal_id=? ORDER BY rowid',
                                    (proposal['proposal_id'],)):
                reply=json.loads(saved['body'])
                if reply['kind']=='ELDER' and reply.get('proposal_version')==proposal['proposal_version']:
                    replies[reply['task_id'],reply['person_id']]=reply
            for a in proposal['assignments']:
                task=tasks.get(a['task_id'])
                if not task or a['task_id'] in pending_changes:
                    continue
                mode=family_confirmation_mode(owned[a['task_id']],task,now)
                if not mode:
                    continue
                reply=replies.get((a['task_id'],task['elder_id']))
                if reply and (reply.get('mode')!=mode or
                              (mode=='PROXY' and reply.get('proxy_identity')!=task['proxy']['identity'])):
                    reply=None
                invitations.append(dict(invitation_details(proposal,a,reply,now),**summary(a,task),mode=mode))
        schedules=[]
        for saved in db.execute("""SELECT a.task_id,a.status,a.body,json_extract(s.body,'$.closure_status') AS closure_status
                                   FROM assignments a LEFT JOIN services s ON s.assignment_id=a.id ORDER BY a.rowid DESC"""):
            task=tasks.get(saved['task_id'])
            if task:
                a=json.loads(saved['body'])
                schedules.append(dict(summary(a,task),assignment_id=a['assignment_id'],start=a['start'],end=a['end'],
                                      location=a['location'],status=saved['status'],closure_status=saved['closure_status']))
        return invitations, schedules

    # 汇总当前护工的邀请、正式安排与服务进度。供 inspect、get_page 调用。
    def caregiver_state(self, actor):
        from .workflow_contracts import WorkflowError
        account=self.account(actor)
        if not account or account['role']!='CAREGIVER':raise WorkflowError('FORBIDDEN','请登录护工账号',403)
        wid=account['worker_id']
        with self.connect() as db:
            db.execute('BEGIN')
            row=db.execute('SELECT snapshot,revision FROM workflow_state WHERE id=1').fetchone()
            snapshot=json.loads(row['snapshot']) if row else {}
            profiles=[json.loads(r['body']) for r in db.execute("SELECT body FROM intake_submissions WHERE kind='WORKER'")]
            profiles=[p for p in profiles if p['entity_id']==wid]
            assignments=[]
            for r in db.execute('SELECT * FROM assignments'):
                a=json.loads(r['body'])
                if not (any(p['worker_id']==wid for p in a['roles']) or any(p['supervisor_id']==wid for p in a.get('supervision',[]))):continue
                task=next((e['fit_input']['task'] for e in snapshot.get('tasks',[]) if e['fit_input']['task']['task_id']==a['task_id']),{})
                saved_service=db.execute('SELECT body FROM services WHERE assignment_id=?',(a['assignment_id'],)).fetchone()
                svc=json.loads(saved_service['body']) if saved_service else {}
                assignments.append(dict(assignment_id=a['assignment_id'],task_id=a['task_id'],start=a['start'],end=a['end'],location=a['location'],
                    status=r['status'],elder_name=task.get('elder_name','待站点补充'),items=task.get('items',[]),
                    service_version=svc.get('version',0),closure_status=svc.get('closure_status'),completion=svc.get('completion'),
                    actual_start=svc.get('started_at'),actual_end=svc.get('ended_at'),completion_note=svc.get('completion_note'),
                    completion_history=[{k:c.get(k) for k in ('status','note','recorded_at')} for c in svc.get('completion_history',[])],
                    duty='执行护理' if any(p['worker_id']==wid for p in a['roles']) else '现场监督'))
            pending=[]
            revision=row['revision'] if row else 0
            now = timestamp(self.now())
            shared = shared_worker_replies(db, wid)
            pending_changes={r['task_id'] for r in db.execute(
                "SELECT task_id FROM request_changes WHERE status IN ('SUBMITTED','RETURNED')")}
            seen = set()
            for p in active_proposals(db, revision, now) if revision else []:
                for a in p['assignments']:
                    if a['task_id'] in pending_changes:
                        continue
                    executing=any(r['worker_id']==wid for r in a['roles'])
                    if not executing and not any(s['supervisor_id']==wid for s in a.get('supervision',[])):continue
                    key = worker_invitation(a, wid)
                    if key in seen:
                        continue
                    seen.add(key)
                    task=next((e['fit_input']['task'] for e in snapshot.get('tasks',[]) if e['fit_input']['task']['task_id']==a['task_id']),{})
                    reply = shared.get(key)
                    pending.append(dict(invitation_details(p,a,reply,now),elder_name=task.get('elder_name','待站点补充'),
                        items=task.get('items',[]),duty='执行护理' if executing else '现场监督'))
            # 为 sorted 提供开始时间，按时间展示个人服务安排。
            return dict(account=account,intake=profiles,assignments=sorted(assignments,key=lambda a:a['start']),
                        pending_confirmations=pending,server_time=self.now(),service_feedback=self._personal_service_feedback(db,actor,account))

    # 检查操作者是否可以访问指定申请资料。供 profile_history、submit_intake.operation 调用。
    def check_profile_owner(self, db, actor, sid):
        from .workflow_contracts import WorkflowError
        account=self.account(actor)
        if account and account['role']=='CAREGIVER':
            row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()
            if not row or json.loads(row['body'])['entity_id']!=account['worker_id']:
                raise WorkflowError('FORBIDDEN','只能访问本人档案',403)
