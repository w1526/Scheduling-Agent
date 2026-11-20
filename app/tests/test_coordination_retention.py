import json
import sqlite3
from contextlib import closing
from datetime import datetime

import pytest

from fit_model.coordination import retention


def test_retention_preview_compares_cutoff_without_exporting_contents(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, 'PROJECT', tmp_path)
    business, checkpoint = tmp_path/'business.sqlite3', tmp_path/'checkpoints.sqlite3'
    with closing(sqlite3.connect(business)) as db, db:
        db.executescript('''
            CREATE TABLE workflow_state(id INTEGER);
            CREATE TABLE agent_messages(id TEXT, body TEXT);
            CREATE TABLE agent_message_privacy(message_id TEXT);
            CREATE TABLE coordination_cases(status TEXT);
            CREATE TABLE evidence(body TEXT);
            CREATE TABLE workflow_audit(at TEXT);
            INSERT INTO coordination_cases VALUES ('WAITING_USER'), ('CLOSED');
            INSERT INTO agent_message_privacy VALUES ('before'), ('missing');
            INSERT INTO evidence VALUES ('{"occurred_at":"2026-10-11T12:00:00Z"}');
            INSERT INTO workflow_audit VALUES ('2026-10-15T12:00:00Z');
        ''')
        db.executemany('INSERT INTO agent_messages VALUES (?,?)', [
            ('before', json.dumps(dict(sent_at='2026-11-06T07:59:59+08:00', text='PRIVATE EXAMPLE'))),
            ('equal', json.dumps(dict(sent_at='2026-11-06T08:00:00+08:00'))),
            ('unknown', 'invalid legacy record'),
        ])
    with closing(sqlite3.connect(checkpoint)) as db, db:
        db.executescript('CREATE TABLE checkpoints(payload TEXT); INSERT INTO checkpoints VALUES (\'CHECKPOINT BODY\');')
    before = [path.read_bytes() for path in (business, checkpoint)]

    report = retention.inventory(business, checkpoint, as_of=datetime.fromisoformat('2026-11-16T08:00:00+08:00'),
                                 policies={'originals': 10, 'evidence': 30})

    originals = report['groups']['originals']['records']
    assert originals['agent_messages']['total'] == 3
    assert originals['agent_messages']['older_than_cutoff'] == 1
    assert originals['agent_messages']['date_unknown'] == 1
    assert originals['redaction_mappings']['date_unknown'] == 1
    assert originals['redaction_mappings']['older_than_cutoff'] == 1
    assert originals['coordination_answers'] == {'available': False}
    assert report['groups']['evidence']['records']['evidence']['older_than_cutoff'] == 1
    assert report['groups']['operations']['records']['workflow_audit']['older_than_cutoff'] is None
    assert originals['agent_messages']['linked_to_open_work'] is None
    assert report['checkpoint_row_counts'] == {'checkpoints': 1}
    assert report['nonclosed_coordination_cases'] == 1
    assert 'PRIVATE EXAMPLE' not in json.dumps(report) and 'CHECKPOINT BODY' not in json.dumps(report)
    assert [path.read_bytes() for path in (business, checkpoint)] == before

    with pytest.raises(ValueError, match='支持的类别'):
        retention.inventory(business, as_of=datetime.fromisoformat('2026-11-16T08:00:00+08:00'),
                            policies={'checkpoints': 7})


def test_retention_preview_counts_old_records_linked_to_unfinished_work(tmp_path,monkeypatch):
    monkeypatch.setattr(retention,'PROJECT',tmp_path)
    business = tmp_path/'business.sqlite3'
    with closing(sqlite3.connect(business)) as db, db:
        db.executescript('''
            CREATE TABLE workflow_state(id INTEGER);
            CREATE TABLE intake_submissions(id TEXT, status TEXT);
            CREATE TABLE agent_sessions(id TEXT, status TEXT, body TEXT);
            CREATE TABLE agent_messages(id TEXT, session_id TEXT, body TEXT);
            CREATE TABLE agent_message_privacy(message_id TEXT);
            CREATE TABLE coordination_cases(id TEXT, status TEXT, body TEXT);
            CREATE TABLE coordination_questions(id TEXT, case_id TEXT);
            CREATE TABLE coordination_answers(question_id TEXT, body TEXT);
            CREATE TABLE notification_receipts(message_id TEXT, evidence_ref TEXT, at TEXT);
            CREATE TABLE simulations(id TEXT, body TEXT);
            CREATE TABLE model_calls(case_id TEXT, created_at TEXT);
            CREATE TABLE tool_operations(case_id TEXT, created_at TEXT);
            INSERT INTO intake_submissions VALUES ('returned','RETURNED'),('approved','APPROVED');
            INSERT INTO agent_sessions VALUES ('draft','DRAFT','{}'),
                ('redo','SUBMITTED','{"submission_id":"returned"}'),
                ('finished','SUBMITTED','{"submission_id":"approved"}');
            INSERT INTO agent_messages VALUES
                ('draft-old','draft','{"sent_at":"2026-10-10T00:00:00Z","text":"SYNTHETIC RAW TEXT"}'),
                ('draft-new','draft','{"sent_at":"2026-11-15T00:00:00Z"}'),
                ('returned-old','redo','{"sent_at":"2026-10-10T00:00:00Z"}'),
                ('approved-old','finished','{"sent_at":"2026-10-10T00:00:00Z"}');
            INSERT INTO agent_message_privacy VALUES ('draft-old'),('returned-old'),('approved-old'),('missing');
            INSERT INTO coordination_cases VALUES
                ('paused','PAUSED','{"attempted_simulation_ids":["shared"]}'),
                ('manual','HANDED_OFF','{"attempted_simulation_ids":["shared"]}'),
                ('closed','CLOSED','{"attempted_simulation_ids":["stale"]}');
            INSERT INTO coordination_questions VALUES ('waiting','paused'),('answered','closed');
            INSERT INTO coordination_answers VALUES ('waiting','{"received_at":"2026-10-10T00:00:00Z"}'),
                ('answered','{"received_at":"2026-10-10T00:00:00Z"}');
            INSERT INTO notification_receipts VALUES ('waiting','','2026-10-10T00:00:00Z'),
                ('answered','','2026-10-10T00:00:00Z'),('failure','manual','2026-11-15T00:00:00Z');
            INSERT INTO simulations VALUES ('shared','{"as_of":"2026-10-10T00:00:00Z"}'),
                ('stale','{"as_of":"2026-10-10T00:00:00Z"}');
            INSERT INTO model_calls VALUES ('paused','2026-10-10T00:00:00Z'),('closed','2026-10-10T00:00:00Z');
            INSERT INTO tool_operations SELECT * FROM model_calls;
        ''')
    before = business.read_bytes()
    as_of = datetime.fromisoformat('2026-11-16T08:00:00+08:00')
    report = retention.inventory(business,as_of=as_of,policies={'originals':10,'operations':10})
    rows = {name:row for group in report['groups'].values() for name,row in group['records'].items()}
    expected = dict(agent_messages=(3,2),redaction_mappings=(2,2),coordination_answers=(1,1),
                    notification_receipts=(2,1),simulations=(1,1),model_calls=(1,1),tool_operations=(1,1))
    for name, (linked,older) in expected.items():
        assert rows[name]['linked_to_open_work']==linked
        assert rows[name]['older_linked_to_open_work']==older
    assert rows['redaction_mappings']['date_unknown']==1
    assert report['nonclosed_coordination_cases']==2
    assert 'SYNTHETIC RAW TEXT' not in json.dumps(report)
    assert business.read_bytes()==before
    no_cutoff = retention.inventory(business,as_of=as_of)['groups']['operations']['records']['simulations']
    assert no_cutoff['linked_to_open_work']==1 and no_cutoff['older_linked_to_open_work'] is None
