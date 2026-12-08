"""Durable coordination state, work queue, and business-side tool receipts."""

VERSION = 'p3-coordination-1'

STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS coordination_settings(
        id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL)""",
    "INSERT OR IGNORE INTO coordination_settings VALUES(1,0)",
    """CREATE TABLE IF NOT EXISTS coordination_cases(
        id TEXT PRIMARY KEY, site_id TEXT NOT NULL, submission_id TEXT NOT NULL, task_id TEXT NOT NULL,
        request_version INTEGER NOT NULL, version INTEGER NOT NULL, status TEXT NOT NULL,
        owner_mode TEXT NOT NULL, ownership_epoch INTEGER NOT NULL, body TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS active_coordination_request
       ON coordination_cases(site_id,submission_id,request_version) WHERE status!='CLOSED'""",
    """CREATE TABLE IF NOT EXISTS domain_events(
        id TEXT PRIMARY KEY, aggregate_type TEXT NOT NULL, aggregate_id TEXT NOT NULL,
        aggregate_version INTEGER NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL,
        processed_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS coordination_jobs(
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE, due_at TEXT NOT NULL,
        status TEXT NOT NULL, lease_owner TEXT, lease_until TEXT, attempts INTEGER NOT NULL,
        ownership_epoch INTEGER NOT NULL, body TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS coordination_jobs_due ON coordination_jobs(status,due_at)",
    """CREATE TABLE IF NOT EXISTS tool_operations(
        operation_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, tool_name TEXT NOT NULL,
        args_hash TEXT NOT NULL, status TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS coordination_steps(
        case_id TEXT NOT NULL, step_no INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(case_id,step_no))""",
    """CREATE TABLE IF NOT EXISTS coordination_questions(
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL, recipient_id TEXT NOT NULL, request_version INTEGER NOT NULL,
        question_hash TEXT NOT NULL, status TEXT NOT NULL, expires_at TEXT NOT NULL, body TEXT NOT NULL,
        UNIQUE(case_id,request_version,question_hash))""",
    """CREATE TABLE IF NOT EXISTS coordination_answers(
        id TEXT PRIMARY KEY, question_id TEXT NOT NULL UNIQUE, actor_id TEXT NOT NULL, body TEXT NOT NULL)""",
)


# 安装协调案件、事件等持久化结构并登记迁移版本。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    for statement in STATEMENTS:
        db.execute(statement)
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
