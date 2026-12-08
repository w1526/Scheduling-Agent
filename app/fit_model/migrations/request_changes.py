"""Independent request change history with a single submitted change per request."""

VERSION = 'p2-request-changes-1'


# 安装需求变更与版本记录相关数据库结构。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS request_changes(
        id TEXT PRIMARY KEY, submission_id TEXT NOT NULL, task_id TEXT NOT NULL,
        version INTEGER NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL)""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS submitted_change_per_request
        ON request_changes(submission_id) WHERE status IN ('SUBMITTED','RETURNED')""")
    db.execute("""CREATE TABLE IF NOT EXISTS request_versions(
        submission_id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(submission_id,version))""")
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
