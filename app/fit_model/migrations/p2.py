"""Isolated coordination simulations and operation receipts."""

VERSION = 'p2-coordination-simulation-1'


# 创建协调试算回执表及输入索引。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?', (VERSION,)).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS simulations(
        id TEXT PRIMARY KEY, actor TEXT NOT NULL, operation_id TEXT NOT NULL,
        operation_hash TEXT NOT NULL, input_hash TEXT NOT NULL, expires_at TEXT NOT NULL,
        body TEXT NOT NULL, UNIQUE(actor,operation_id))""")
    db.execute('CREATE INDEX IF NOT EXISTS simulations_input ON simulations(input_hash)')
    db.execute('INSERT INTO schema_migrations VALUES(?,?)', (VERSION, applied_at))
