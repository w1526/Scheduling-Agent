"""Persist human-reviewed coordination policy changes without rewriting existing cases."""

VERSION = 'p5-policy-releases-1'


# 安装协调策略发布记录相关数据库结构。供 WorkflowBase.__init__ 调用。
def migrate(db, applied_at):
    db.execute('BEGIN IMMEDIATE')
    if db.execute('SELECT 1 FROM schema_migrations WHERE version=?',(VERSION,)).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS policy_releases(
        id INTEGER PRIMARY KEY,
        version TEXT NOT NULL,
        previous_version TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('ACTIVE','SUPERSEDED')),
        body TEXT NOT NULL
    )""")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS policy_releases_active ON policy_releases(status) WHERE status='ACTIVE'")
    db.execute('INSERT INTO schema_migrations VALUES(?,?)',(VERSION,applied_at))
