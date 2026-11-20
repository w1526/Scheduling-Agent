"""Measure business-loop acceptance on a reproducible, isolated exercise."""

import json

from fit_model.calculation_comparison import _candidates, _effective_evidence
from fit_model.engine import timestamp


def _rate(count, denominator):
    return dict(count=count,denominator=denominator,rate=count/denominator if denominator else None)


def _recorded_run(db, run_id):
    row = db.execute('SELECT rowid,input_json,output_json FROM runs WHERE run_id=?',(run_id,)).fetchone()
    if row is None:
        raise ValueError(f'Unknown recorded calculation {run_id}')
    data, result = (json.loads(value) for value in row[1:])
    return row[0],data,_effective_evidence(data,_candidates(result))


def measure_closure(workflow, *, publication_runs=(), revision_runs=()):
    """Audit explicit evidence-to-calculation pairs and report observed service counts.

    Each pair is (before_run, after_run, kind, sequence, source, previous_version, new_version).
    None means that the evidence must be absent from the effective calculation inputs.
    """
    with workflow.connect() as db:
        db.execute('BEGIN')
        services = workflow.service_history(db)
        feedback = workflow.feedback_workbench(db)['receipts']
        now = timestamp(workflow.now())
        assignments = [json.loads(row['body']) for row in db.execute(
            "SELECT body FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED','COMPLETED')")]
        due = {item['assignment_id'] for item in assignments if timestamp(item['end'])<=now}
        executed = {item['assignment_id'] for item in services if any(
            event['type']=='START' for event in item['execution_events'])}
        ended = [item for item in services if item.get('ended_at')]
        checked = {'CONFIRMED','CLOSED_INCOMPLETE'}
        answers = [item for item in feedback if item.get('answer') in ('YES','NO')]

        def changes(pairs, *, publication):
            matches = 0
            for before_id,after_id,kind,sequence,source,old,new in pairs:
                if publication and (old is not None or new is None):
                    raise ValueError('Publication requires previously absent evidence')
                if not publication and (old is None or (new is not None and new<=old)):
                    raise ValueError('Revision requires a superseding version or revocation')
                before_order,before_input,before = _recorded_run(db,before_id)
                after_order,after_input,after = _recorded_run(db,after_id)
                task_id = before_input['task']['task_id']
                if task_id!=after_input['task']['task_id']:
                    raise ValueError('Evidence comparison needs calculations of the same task')
                if after_order<=before_order or timestamp(after_input['as_of'])<timestamp(before_input['as_of']):
                    raise ValueError('Evidence comparison must be in calculation order')
                if db.execute("""SELECT 1 FROM runs WHERE rowid>? AND rowid<?
                                 AND json_extract(input_json,'$.task.task_id')=? LIMIT 1""",
                              (before_order,after_order,task_id)).fetchone():
                    raise ValueError('Use consecutive calculations of the same task')
                expected_version = new if new is not None else old+1
                saved = db.execute('SELECT body,published FROM evidence WHERE kind=? AND sequence=? AND version=?',
                                   (kind,sequence,expected_version)).fetchone()
                if saved is None or not saved['published']:
                    continue
                record = json.loads(saved['body'])
                if timestamp(record['recorded_at'])>timestamp(after_input['as_of']):
                    continue
                if new is None and record['status']!='REVOKED':
                    continue
                key = kind,record.get('sequence_id',record['service_id']),source or ''
                before_version = before.get(key,{}).get('version')
                after_version = after.get(key,{}).get('version')
                if (before_version,after_version)!=(old,new):
                    continue
                matches += 1
            return _rate(matches,len(pairs))

        return dict(execution=_rate(len(due & executed),len(due)),
                    completion_review=_rate(sum(item.get('closure_status') in checked for item in ended),len(ended)),
                    feedback_review=_rate(sum(item.get('review_state')=='VERIFIED' for item in answers),len(answers)),
                    feedback_skipped=sum(item.get('answer') in ('SKIPPED','UNKNOWN') for item in feedback),
                    publication_use=changes(publication_runs,publication=True),
                    revision_propagation=changes(revision_runs,publication=False))
