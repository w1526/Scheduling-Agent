"""Metadata and budget reservations for outbound coordination requests."""

VERSION = 'p4-model-calls-1'


# 安装模型调用记录相关数据库结构。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS model_calls(
        id TEXT PRIMARY KEY, case_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        business_day TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, body TEXT NOT NULL)""")
    db.execute('CREATE INDEX IF NOT EXISTS model_calls_budget ON model_calls(business_day,case_id)')
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
