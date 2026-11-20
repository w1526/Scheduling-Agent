"""WorkflowBase: isolated workflow responsibility; writes use the shared transaction boundary."""
from datetime import datetime, timezone
from pathlib import Path
from time import sleep
import json
import sqlite3
from .engine import canonical
from .storage import RunStore
from .scheduling import require
from .migrations.p1 import migrate
from .migrations.p2 import migrate as migrate_simulations
from .migrations.request_changes import migrate as migrate_request_changes
from .migrations.coordination import migrate as migrate_coordination
from .migrations.model_calls import migrate as migrate_model_calls
from .migrations.coordination_receipts import migrate as migrate_coordination_receipts
from .migrations.policy_releases import migrate as migrate_policy_releases
from .workflow_contracts import (
    BUSINESS_WORKER, BUSINESS_WORKER_PERMISSIONS, COORDINATOR, COORDINATOR_PERMISSIONS, PERMISSIONS, WorkflowError,
)


def sqlite_busy(error):
    return getattr(error, 'sqlite_errorcode', 0) & 0xff == sqlite3.SQLITE_BUSY


class WorkflowConnection(sqlite3.Connection):
    def execute(self, sql, parameters=(), /):
        if sql != 'BEGIN IMMEDIATE':
            return super().execute(sql, parameters)
        # Retry only before application writes begin. A transaction with an
        # ambiguous result must be resolved through its operation receipt.
        for delay in (0.05, 0.15, 0.35, None):
            try:
                super().execute('PRAGMA busy_timeout=500')
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as error:
                if delay is None or not sqlite_busy(error):
                    raise
            finally:
                super().execute('PRAGMA busy_timeout=15000')
            sleep(delay)


class WorkflowBase:
    def __init__(self,path,operators=None,clock=None,map_client=None,automatic_travel=True,agent_model=None):
        self.path=str(path);Path(self.path).parent.mkdir(parents=True,exist_ok=True)
        self.operators=operators or {'local-admin':{'ADMIN'}}
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self._map_client=map_client
        self.automatic_travel=automatic_travel
        from .agent_model import ChatModel
        self._agent_model=agent_model if agent_model is not None else ChatModel.from_config()
        self.runs=RunStore(path)
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS workflow_state(id INTEGER PRIMARY KEY CHECK(id=1),revision INTEGER NOT NULL,snapshot TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS workflow_audit(id INTEGER PRIMARY KEY,actor TEXT NOT NULL,at TEXT NOT NULL,action TEXT NOT NULL,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS workflow_requests(kind TEXT,key TEXT,body TEXT,result TEXT,PRIMARY KEY(kind,key));
            CREATE TABLE IF NOT EXISTS proposals(id TEXT PRIMARY KEY,revision INTEGER,body TEXT,result TEXT,status TEXT);
            CREATE TABLE IF NOT EXISTS confirmations(id TEXT PRIMARY KEY,proposal_id TEXT,body TEXT);
            CREATE TABLE IF NOT EXISTS assignments(id TEXT PRIMARY KEY,task_id TEXT,status TEXT,body TEXT);
            CREATE TABLE IF NOT EXISTS services(id TEXT PRIMARY KEY,assignment_id TEXT UNIQUE,status TEXT,version INTEGER,body TEXT);
            CREATE TABLE IF NOT EXISTS service_events(id TEXT PRIMARY KEY,service_id TEXT,body TEXT);
            CREATE TABLE IF NOT EXISTS evidence(kind TEXT,sequence TEXT,version INTEGER,published INTEGER,body TEXT,PRIMARY KEY(kind,sequence,version));
            CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,kind TEXT,status TEXT,attempts INTEGER,body TEXT);
            CREATE TABLE IF NOT EXISTS intake_submissions(id TEXT PRIMARY KEY,kind TEXT,status TEXT,body TEXT);
            CREATE INDEX IF NOT EXISTS intake_kind_status ON intake_submissions(kind,status);
            CREATE TABLE IF NOT EXISTS worker_certificates(id TEXT PRIMARY KEY,mime TEXT NOT NULL,content BLOB NOT NULL,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS worker_profile_versions(submission_id TEXT,version INTEGER,body TEXT NOT NULL,PRIMARY KEY(submission_id,version));
            CREATE TABLE IF NOT EXISTS map_estimates(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS auto_travel_runs(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,body TEXT NOT NULL);
            ''')
            self.init_accounts(db)
            self.init_agent_tables(db)
            for row in db.execute("SELECT id,body FROM intake_submissions WHERE kind='WORKER'"):
                record = json.loads(row['body'])
                db.execute('INSERT OR IGNORE INTO worker_profile_versions VALUES(?,?,?)', (row['id'], record['version'], row['body']))
            self._upgrade_admission_flow(db)
            self._upgrade_language_flow(db)
        with self.connect() as db:
            migrate(db, self.now())
        with self.connect() as db:
            migrate_simulations(db, self.now())
        with self.connect() as db:
            migrate_request_changes(db, self.now())
        with self.connect() as db:
            migrate_coordination(db, self.now())
        with self.connect() as db:
            migrate_model_calls(db, self.now())
        with self.connect() as db:
            migrate_coordination_receipts(db, self.now())
        with self.connect() as db:
            migrate_policy_releases(db, self.now())
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._activate_pending_elder_feedback(db)


    def connect(self):
        db=sqlite3.connect(self.path,timeout=15,factory=WorkflowConnection)
        db.row_factory=sqlite3.Row
        return db


    def now(self):return self.clock().isoformat()


    def allow(self,actor,action,db=None):
        if actor == COORDINATOR:
            if action in COORDINATOR_PERMISSIONS:
                return
            raise WorkflowError('FORBIDDEN', 'coordination actor lacks permission', 403)
        if actor == BUSINESS_WORKER:
            if action in BUSINESS_WORKER_PERMISSIONS:
                return
            raise WorkflowError('FORBIDDEN','automation actor lacks permission',403)
        account=self.account(actor,db=db)
        roles=set(self.operators.get(actor,()))
        if account:roles.add(account['role'])
        if account and account['role']=='CAREGIVER' and action in ('read','intake_submit'):return
        if actor=='public-intake' and action=='intake_submit':return
        if not (roles & PERMISSIONS[action]):
            raise WorkflowError('FORBIDDEN','operator lacks permission',403)


    def state(self,db):
        row=db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
        if not row:raise WorkflowError('NOT_INITIALIZED','import a confirmed site snapshot first',422)
        return row['revision'],json.loads(row['snapshot'])


    def bump(self,db):
        db.execute('UPDATE workflow_state SET revision=revision+1 WHERE id=1')
        db.execute("UPDATE proposals SET status='INVALIDATED' WHERE status='PROPOSED'")


    def audit(self,db,actor,action,body):
        db.execute('INSERT INTO workflow_audit(actor,at,action,body) VALUES(?,?,?,?)',(actor,self.now(),action,canonical(body)))


    def mutate(self,action,payload,actor,operation,key_name='request_id'):
        self.allow(actor,action)
        require(isinstance(payload,dict),'object required')
        key=payload.get(key_name);require(isinstance(key,str) and key.strip(),f'{key_name} required')
        body=canonical(dict(actor=actor,payload=payload))
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT body,result FROM workflow_requests WHERE kind=? AND key=?',(action,key)).fetchone()
            if row:
                if row['body']!=body:raise WorkflowError('IDEMPOTENCY_CONFLICT','key already used for different content')
                return json.loads(row['result'])
            result=operation(db)
            self.audit(db,actor,action,payload)
            db.execute('INSERT INTO workflow_requests VALUES(?,?,?,?)',(action,key,body,canonical(result)))
            return result


