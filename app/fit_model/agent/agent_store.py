"""Private conversation storage and stable, explicitly linked care recipients."""
import json
from uuid import uuid4
from ..matching.engine import canonical
from ..admission.intake import text
from ..core.workflow_contracts import WorkflowError
from .agent_contracts import agent_form_state, fail


# 判断提交的结束时间是否由系统推算。供 _agent_session、create_agent_session.operation 调用。
def has_derived_submission_end(record):
    origin = record.get('agent_origin') or {}
    fields = origin.get('fields') or {}
    return ((origin.get('sources') or {}).get('end', {}).get('kind') == 'DEFAULT_END'
            or bool(fields.get('latest_start') and not fields.get('end')))


class AgentStoreMixin:
    # 初始化需求助手的数据表。供 WorkflowBase.__init__ 调用。
    def init_agent_tables(self, db):
        db.executescript('''
        CREATE TABLE IF NOT EXISTS elder_profiles(id TEXT PRIMARY KEY,version INTEGER NOT NULL,body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS elder_access(elder_id TEXT,account_id TEXT,body TEXT NOT NULL,PRIMARY KEY(elder_id,account_id));
        CREATE TABLE IF NOT EXISTS agent_sessions(id TEXT PRIMARY KEY,owner TEXT NOT NULL,elder_id TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS agent_sessions_owner ON agent_sessions(owner,elder_id);
        CREATE TABLE IF NOT EXISTS agent_messages(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,role TEXT NOT NULL,body TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS agent_messages_session ON agent_messages(session_id);
        CREATE TABLE IF NOT EXISTS agent_service_time_preferences(
            elder_id TEXT NOT NULL, owner TEXT NOT NULL, service_key TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY(elder_id,owner,service_key));
        ''')

    # 读取老人档案并核验访问权限。供 _agent_session、agent_overview 调用。
    def _agent_profile(self, db, elder_id, actor):
        self.allow(actor, 'agent_read', db=db)
        row = db.execute('SELECT body FROM elder_profiles WHERE id=?', (elder_id,)).fetchone()
        access = actor == 'local-admin' or db.execute(
            'SELECT 1 FROM elder_access WHERE elder_id=? AND account_id=?', (elder_id, actor)).fetchone()
        account = self.account(actor, db=db)
        if account and account['role'] == 'ADMIN':
            access = True
        if not row or not access:
            raise WorkflowError('AGENT_FORBIDDEN', '无法访问这位服务对象的资料。', 403)
        return json.loads(row['body'])

    # 读取会话并检查访问条件。供 agent_session_state、resume_agent_message 调用。
    def _agent_session(self, db, session_id, actor):
        row = db.execute('SELECT * FROM agent_sessions WHERE id=?', (session_id,)).fetchone()
        if not row or row['owner'] != actor:
            raise WorkflowError('AGENT_FORBIDDEN', '无法访问这段对话。', 403)
        self._agent_profile(db, row['elder_id'], actor)
        session = dict(json.loads(row['body']), session_id=row['id'], elder_id=row['elder_id'],
                       version=row['version'], status=row['status'])
        # Earlier revision drafts stored the old computed end as an inherited field.
        end_source = session['sources'].get('end', {})
        if (session['status'] in ('DRAFT', 'PROCESSING') and session.get('revision_submission_id')
                and end_source.get('kind') == 'RETURNED_REQUEST'):
            saved = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'",
                               (session['revision_submission_id'],)).fetchone()
            if saved:
                record = json.loads(saved['body'])
                if record['version'] == session.get('revision_version') and has_derived_submission_end(record):
                    session['fields'].pop('end', None)
                    session['sources'].pop('end', None)
        return session

    # 保存需求助手会话状态。供 _run_agent_model、save_agent_draft.operation 调用。
    def _save_agent_session(self, db, session):
        db.execute('UPDATE agent_sessions SET version=?,status=?,body=? WHERE id=?',
                   (session['version'], session['status'], canonical(session), session['session_id']))

    # 读取会话的消息记录。供 agent_session_state、_run_agent_model 调用。
    def _agent_messages(self, db, session_id):
        return [json.loads(r['body']) for r in db.execute(
            'SELECT body FROM agent_messages WHERE session_id=? ORDER BY rowid', (session_id,))]

    # 向指定会话追加一条消息。供 _run_agent_model、create_agent_session.operation 调用。
    def _agent_add_message(self, db, session_id, role, content, message_id=None, **extra):
        message = dict(message_id=message_id or 'message-'+uuid4().hex, role=role,
                       text=content, sent_at=self.now(), **extra)
        db.execute('INSERT INTO agent_messages VALUES(?,?,?,?)',
                   (message['message_id'], session_id, role, canonical(message)))
        return message

    # 建立老人档案。在 agent_post 中注册为路由目标。
    def create_elder_profile(self, payload, actor):
        name, contact, phone, location = (text(payload, k, limit) for k, limit in
                                        [('name', 80), ('contact_name', 80), ('phone', 40), ('location', 300)])
        mode = payload.get('submitted_by')
        if mode not in ('SELF', 'FAMILY'):
            fail('请选择老人本人或家属登记。')
        relationship = text(payload, 'relationship', 80, mode == 'SELF')
        # 在数据库事务内建立老人档案。供 create_elder_profile 在写事务中执行。
        def operation(db):
            account = self.account(actor)
            staff = actor == 'local-admin' or bool(account and account['role'] == 'ADMIN')
            legacy = payload.get('legacy_elder_id')
            if legacy:
                if not staff or not isinstance(legacy, str):
                    fail('历史资料须由站点核对后关联。', 'AGENT_FORBIDDEN', 403)
                # An explicit ID, never a name/address match. No historical facts are promoted.
                found = db.execute("SELECT 1 FROM intake_submissions WHERE kind='TASK' AND json_extract(body,'$.elder_id')=?", (legacy,)).fetchone()
                snapshot = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
                in_snapshot = snapshot and any(e['fit_input']['task']['elder_id'] == legacy
                                              for e in json.loads(snapshot['snapshot']).get('tasks', []))
                if not found and not in_snapshot:
                    fail('未找到指定的历史老人编号。')
            elder_id = legacy or 'E-'+uuid4().hex
            if db.execute('SELECT 1 FROM elder_profiles WHERE id=?', (elder_id,)).fetchone():
                fail('该历史对象已经建立独立档案，请直接选择已有档案。')
            profile = dict(elder_id=elder_id, name=name, contact_name=contact, phone=phone, location=location,
                           submitted_by=mode, relationship=relationship, version=1,
                           created_by=actor, created_at=self.now(), evidence_status='SELF_REPORTED',
                           association='STAFF_LINKED' if legacy else 'NEW_PROFILE')
            db.execute('INSERT INTO elder_profiles VALUES(?,?,?)', (elder_id, 1, canonical(profile)))
            db.execute('INSERT INTO elder_access VALUES(?,?,?)',
                       (elder_id, actor, canonical(dict(scope='REQUEST', by=actor, at=self.now()))))
            return profile
        return self.mutate('agent_write', payload, actor, operation)

    # 授予指定账号访问老人档案的权限。供 agent_post 调用。
    def grant_elder_access(self, payload, actor):
        self.allow(actor, 'snapshot')
        # 在数据库事务内授予指定账号访问老人档案的权限。供 grant_elder_access 在写事务中执行。
        def operation(db):
            profile = self._agent_profile(db, payload.get('elder_id'), actor)
            username = text(payload, 'username', 80).lower()
            account = db.execute("SELECT id FROM accounts WHERE username=? AND role='FAMILY'", (username,)).fetchone()
            if not account:
                fail('请先让老人或家属注册需求助手账号，再绑定。')
            if payload.get('confirmed') is not True:
                fail('请核实该账号对这位老人资料的访问及提交权限。')
            if payload.get('revoke') is True:
                db.execute('DELETE FROM elder_access WHERE elder_id=? AND account_id=?',
                           (profile['elder_id'], account['id']))
                return dict(status='REVOKED', elder_id=profile['elder_id'])
            db.execute('INSERT OR REPLACE INTO elder_access VALUES(?,?,?)',
                       (profile['elder_id'], account['id'],
                        canonical(dict(scope='REQUEST', by=actor, at=self.now()))))
            return dict(status='GRANTED', elder_id=profile['elder_id'])
        return self.mutate('agent_write', payload, actor, operation)

    # 汇总需求助手可展示的档案和会话。供 agent_get 调用。
    def agent_overview(self, actor):
        self.allow(actor, 'agent_read')
        with self.connect() as db:
            profiles = []
            for row in db.execute('SELECT id FROM elder_profiles ORDER BY rowid'):
                try:
                    profiles.append(self._agent_profile(db, row['id'], actor))
                except WorkflowError:
                    continue
            sessions = []
            allowed = {p['elder_id'] for p in profiles}
            for row in db.execute('SELECT id,elder_id,version,status,body FROM agent_sessions WHERE owner=? ORDER BY rowid DESC', (actor,)):
                if row['elder_id'] in allowed:
                    body = json.loads(row['body'])
                    sessions.append(dict(session_id=row['id'], elder_id=row['elder_id'], version=row['version'],
                                         status=row['status'], created_at=body['created_at'],
                                         submission_id=body.get('submission_id')))
            return dict(profiles=profiles, sessions=sessions, model=self._agent_model.public_status(),
                        server_time=self.now(), mode='STAFF' if actor == 'local-admin' or
                        (self.account(actor) or {}).get('role') == 'ADMIN' else 'FAMILY')

    # 读取单次会话及其消息与表单状态。供 create_agent_session、agent_get 调用。
    def agent_session_state(self, session_id, actor):
        with self.connect() as db:
            db.execute('BEGIN')
            session = self._agent_session(db, session_id, actor)
            # Lease tokens and internal execution details never enter browser/model context.
            public = {k: v for k, v in session.items() if k not in ('pending','schedule_correction_message_id','history_recall')}
            public['processing'] = bool(session.get('pending'))
            public['messages'] = self._agent_messages(db, session_id)
            public['fields'], public['readiness'] = agent_form_state(session, public['messages'], self.now())
            public['profile'] = self._agent_profile(db, session['elder_id'], actor)
            public['model'] = self._agent_model.public_status()
            if session.get('submission_id'):
                saved = db.execute('SELECT body FROM intake_submissions WHERE id=?', (session['submission_id'],)).fetchone()
                if saved:
                    record = json.loads(saved['body'])
                    public['submission'] = {k: record[k] for k in ('submission_id', 'entity_id', 'status', 'version', 'reviews')}
                    revision, snapshot = self._agent_progress_snapshot(db)
                    public['progress'] = self._agent_project_request(db, record, actor, revision, snapshot, self.now())
            return public
