"""Regression coverage for the additive migration, worker identity, and quote gate."""

import sqlite3

import pytest

from fit_model.migrations import p1
from fit_model.scheduling import payment_ready
from fit_model.workflow_contracts import BUSINESS_WORKER, WorkflowError
from tests.test_intake import ADMIN, NOW, approve, submit, w


def test_p1_migration_is_atomic_and_replayable(tmp_path, monkeypatch):
    with sqlite3.connect(tmp_path / 'migration.sqlite3') as db:
        db.execute('CREATE TABLE legacy (body TEXT NOT NULL)')
        db.execute("INSERT INTO legacy VALUES ('preserve')")
        db.commit()
        with monkeypatch.context() as patch:
            patch.setattr(p1, 'STATEMENTS', (*p1.STATEMENTS, 'INVALID STATEMENT'))
            with pytest.raises(sqlite3.OperationalError), db:
                p1.migrate(db, NOW)
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('legacy',)]
        with db:
            p1.migrate(db, NOW)
        with db:
            p1.migrate(db, NOW)
        assert db.execute('SELECT version FROM schema_migrations').fetchall() == [(p1.VERSION,)]
        assert db.execute('SELECT body FROM legacy').fetchall() == [('preserve',)]


def test_background_identity_cannot_act_as_reviewer_or_recorder(w):
    for action in ('automation_recover', 'solve', 'travel_auto', 'commit'):
        w.allow(BUSINESS_WORKER, action)
    for action in ('intake_review', 'confirm', 'snapshot', 'completion', 'review', 'agent_submit'):
        with pytest.raises(WorkflowError) as denied:
            w.allow(BUSINESS_WORKER, action)
        assert denied.value.status == 403


def test_chargeable_task_waits_for_current_quote_confirmation(w):
    w.setup_intake(dict(request_id='setup', site_id='QUOTE_TEST', rules_version='v1',
                        grid_minutes=15, buffer_minutes=5, rest_minutes=30, max_continuous_minutes=240,
                        travel_counts_as_work=True, evidence_ref='TEST', verified=True,
                        charge_mode='QUOTE_REQUIRED'), ADMIN)
    record = submit(w, 'TASK', 'task')
    approve(w, record)

    def status():
        state = w.inspect(ADMIN)
        snapshot = state['snapshot']
        return state['revision'], payment_ready(snapshot, snapshot['tasks'][0])

    revision, ready = status()
    assert not ready
    quote = w.record_quote(dict(request_id='quote', expected_revision=revision, task_id=record['entity_id'],
                                expected_quote_version=0, payee='演示站点', amount_fen=2500,
                                basis='一小时生活照护'), ADMIN)
    revision, ready = status()
    assert not ready
    confirmation = dict(request_id='confirm-quote', expected_revision=revision, task_id=record['entity_id'],
                        quote_version=1, source='SELF', channel='PHONE', respondent='测试老人',
                        occurred_at=NOW, decision='ACCEPT', verified=True, note='本人明确接受该报价')
    with pytest.raises(WorkflowError):
        w.confirm_quote(dict(confirmation, quote_version=0), ADMIN)
    assert w.confirm_quote(confirmation, ADMIN)['status'] == 'CONFIRMED'
    assert w.confirm_quote(confirmation, ADMIN)['quote_version'] == quote['quote_version']
    assert status()[1]
    snapshot = w.inspect(ADMIN)['snapshot']
    entry = snapshot['tasks'][0]
    entry['fit_input']['task']['plan_version'] += 1
    assert not payment_ready(snapshot, entry)
