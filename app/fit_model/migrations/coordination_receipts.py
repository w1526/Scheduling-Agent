"""Auditable stages for messages delivered to the local inbox."""

VERSION = 'p4-notification-receipts-1'


# 安装协调操作回执相关数据库结构。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS notification_receipts(
        message_id TEXT NOT NULL, channel TEXT NOT NULL, stage TEXT NOT NULL, actor TEXT NOT NULL,
        evidence_ref TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY(message_id,channel,stage,actor))""")
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
