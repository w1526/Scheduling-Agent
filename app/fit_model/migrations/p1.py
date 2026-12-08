"""Additive migration for the main workflow upgrade."""

VERSION = 'p1-workflow-1'

STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS agent_message_privacy(
        message_id TEXT NOT NULL REFERENCES agent_messages(id),
        map_version TEXT NOT NULL, payload_hash TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(message_id,map_version,payload_hash))""",
    """CREATE TABLE IF NOT EXISTS proposal_commit_jobs(
        proposal_id TEXT NOT NULL, proposal_version INTEGER NOT NULL,
        generation INTEGER NOT NULL, status TEXT NOT NULL, code TEXT,
        PRIMARY KEY(proposal_id,proposal_version))""",
    """CREATE TABLE IF NOT EXISTS feedback_submissions(
        id TEXT PRIMARY KEY,service_id TEXT NOT NULL,worker_id TEXT NOT NULL,source TEXT NOT NULL,
        version INTEGER NOT NULL,review_state TEXT NOT NULL,body TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS feedback_service_worker ON feedback_submissions(service_id,worker_id,source)""",
    """CREATE TABLE IF NOT EXISTS calculation_comparisons(
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL, before_run TEXT NOT NULL,
        after_run TEXT NOT NULL, body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS personnel_recompute_jobs(
        worker_id TEXT NOT NULL, worker_version INTEGER NOT NULL, reason TEXT NOT NULL,
        due_at TEXT NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(worker_id,worker_version,reason))""",
    """CREATE TABLE IF NOT EXISTS task_quotes(
        task_id TEXT NOT NULL, quote_version INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(task_id,quote_version))""",
)


# 建立业务升级所需的隐私、排班提交、反馈等数据表。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    db.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY,applied_at TEXT NOT NULL)')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    for statement in STATEMENTS:
        db.execute(statement)
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
