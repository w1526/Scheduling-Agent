"""Persistent accounts and opaque, expiring browser sessions."""
from datetime import timedelta
from hashlib import pbkdf2_hmac, sha256
from hmac import compare_digest
import json
import re
import secrets
from uuid import uuid4

from .engine import canonical, timestamp
from .planning import active_proposals, shared_worker_replies, worker_invitation


class AccountMixin:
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

    def account(self, actor, db=None):
        if db is not None:
            row=db.execute('SELECT id,username,role,worker_id FROM accounts WHERE id=?',(actor,)).fetchone()
            return dict(row) if row else None
        with self.connect() as db:
            row=db.execute('SELECT id,username,role,worker_id FROM accounts WHERE id=?',(actor,)).fetchone()
            return dict(row) if row else None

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

    def session_account(self, token):
        with self.connect() as db:
            row=db.execute('SELECT account_id,expires FROM account_sessions WHERE token_hash=?',(sha256(token.encode()).hexdigest(),)).fetchone()
        return self.account(row['account_id']) if row and timestamp(row['expires'])>timestamp(self.now()) else None

    def logout(self, token):
        with self.connect() as db:
            db.execute('DELETE FROM account_sessions WHERE token_hash=?',(sha256(token.encode()).hexdigest(),))

    def _clean_family_profile(self, data):
        from .workflow_contracts import WorkflowError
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

    def save_family_profile(self,payload,actor):
        from .workflow_contracts import WorkflowError
        clean=self._clean_family_profile(payload.get('basic_profile'))
        def operation(db):
            row=db.execute('SELECT version FROM family_account_profiles WHERE account_id=?',(actor,)).fetchone()
            version=row['version'] if row else 0
            if type(payload.get('expected_version')) is not int or payload['expected_version']!=version:
                raise WorkflowError('VERSION_CONFLICT','基本资料已更新，请刷新后核对。',409)
            profile=dict(clean,version=version+1,updated_at=self.now())
            db.execute('INSERT OR REPLACE INTO family_account_profiles VALUES(?,?,?)',(actor,version+1,canonical(profile)))
            return profile
        return self.mutate('family_profile',payload,actor,operation)

    def family_state(self, actor):
        from .workflow_contracts import WorkflowError
        account=self.account(actor)
        if not account or account['role']!='FAMILY':
            raise WorkflowError('FORBIDDEN','请登录老人及家属账号',403)
        with self.connect() as db:
            records=[json.loads(row['body']) for row in db.execute("SELECT body FROM intake_submissions WHERE kind='TASK' ORDER BY rowid")]
            records=[r for r in records if r.get('owner_account_id')==actor and not r.get('agent_origin')]
            profile=db.execute('SELECT body FROM family_account_profiles WHERE account_id=?',(actor,)).fetchone()
            feedback=self._personal_service_feedback(db,actor,account)
        return dict(account=account,basic_profile=json.loads(profile['body']) if profile else None,intake=records,revision=0,snapshot=None,services=[],assignments=[],
                    proposals=[],confirmations=[],outbox=[],admission_checks={},audit_count=0,server_time=self.now(),service_feedback=feedback)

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
            seen = set()
            for p in active_proposals(db, revision, now) if revision else []:
                for a in p['assignments']:
                    executing=any(r['worker_id']==wid for r in a['roles'])
                    if not executing and not any(s['supervisor_id']==wid for s in a.get('supervision',[])):continue
                    key = worker_invitation(a, wid)
                    if key in seen:
                        continue
                    seen.add(key)
                    task=next((e['fit_input']['task'] for e in snapshot.get('tasks',[]) if e['fit_input']['task']['task_id']==a['task_id']),{})
                    reply = shared.get(key)
                    pending.append(dict(proposal_id=p['proposal_id'],proposal_version=p['proposal_version'],task_id=a['task_id'],
                        start=a['start'],end=a['end'],location=a['location'],elder_name=task.get('elder_name','待站点补充'),
                        items=task.get('items',[]),duty='执行护理' if executing else '现场监督',expires_at=p['expires_at'],
                        decision=reply['decision'] if reply and timestamp(reply['valid_until']) > now else 'UNKNOWN',
                        recorded_at=reply['recorded_at'] if reply else None,
                        reply_valid_until=reply['valid_until'] if reply else None))
            return dict(account=account,intake=profiles,assignments=sorted(assignments,key=lambda a:a['start']),
                        pending_confirmations=pending,server_time=self.now(),service_feedback=self._personal_service_feedback(db,actor,account))

    def check_profile_owner(self, db, actor, sid):
        from .workflow_contracts import WorkflowError
        account=self.account(actor)
        if account and account['role']=='CAREGIVER':
            row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(sid,)).fetchone()
            if not row or json.loads(row['body'])['entity_id']!=account['worker_id']:
                raise WorkflowError('FORBIDDEN','只能访问本人档案',403)
