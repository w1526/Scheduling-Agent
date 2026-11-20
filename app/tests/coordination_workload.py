"""Read workload strata from the benchmark input and archived synthetic cases."""

from contextlib import closing
import json
import sqlite3
import stat

from fit_model.engine import timestamp


DIMENSIONS = ('worker_count','window_slack_minutes','worker_preference','hard_condition_count')


def _slack(window, duration):
    if not window.get('start') or type(duration) is not int:
        return None
    start = timestamp(window['start'])
    if window.get('latest_start'):
        minutes = (timestamp(window['latest_start'])-start).total_seconds()/60
    elif window.get('end'):
        minutes = (timestamp(window['end'])-start).total_seconds()/60-duration
    else:
        return None
    return minutes


def intake_workload(case):
    fields = case.expected
    return dict(worker_count=fields.get('worker_count'),
                window_slack_minutes=_slack(fields,fields.get('duration_minutes')),
                worker_preference=fields.get('specific_worker'),
                hard_condition_count=1 if fields.get('strength')=='HARD' and fields.get('required_category') else None)


def archived_coordination_workloads(cases, root):
    """Return only strata backed by all repetitions of the selected case."""
    root = root.resolve()
    if not root.is_dir():
        raise ValueError('coordination archive directory does not exist')
    result = {}
    for case in cases:
        profiles = []
        for repeat in range(1,case.repeats+1):
            directory = root/f'{case.case_id}-{repeat}'
            path = directory/'business.sqlite3'
            if not path.exists():
                continue
            reparse = any(getattr(entry.lstat(),'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                          for entry in (directory,path))
            if reparse or directory.is_symlink() or path.is_symlink() or path.resolve()!=path:
                raise ValueError('coordination evidence database must be inside the selected archive')
            profiles.append(_archived_workload(path))
        if len(profiles)==case.repeats and all(profile==profiles[0] for profile in profiles):
            result[case.case_id] = profiles[0]
    return result


def _archived_workload(path):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        snapshot_row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
        snapshot = json.loads(snapshot_row[0]) if snapshot_row else {}
        if snapshot.get('rules',{}).get('synthetic_demo') is not True:
            raise ValueError('workload evidence must come from a synthetic evaluation database')
        case_rows = db.execute('SELECT body FROM coordination_cases LIMIT 2').fetchall()
        if len(case_rows)!=1:
            raise ValueError('expected one coordination case per archived observation')
        case = json.loads(case_rows[0][0])
        record_row = db.execute('SELECT body FROM intake_submissions WHERE id=?',(case['submission_id'],)).fetchone()
        record = json.loads(record_row[0]) if record_row else {}
        if record.get('version')!=case['request_version']:
            raise ValueError('the archived request no longer matches the coordination case version')
        task = next((entry['fit_input']['task'] for entry in snapshot['tasks']
                     if entry['fit_input']['task']['task_id']==case['task_id']),None)
        if task is None:
            raise ValueError('the archived coordination task does not exist')
    roles = task['roles']
    window = dict(task['time_window'])
    if task.get('latest_start'):
        window['latest_start'] = task['latest_start']
    return dict(worker_count=sum(role['count'] for role in roles),
                window_slack_minutes=_slack(window,task['duration_minutes']),
                worker_preference='HARD' if task.get('required_worker_id') else 'SOFT' if task.get('preferred_worker_id') else 'NONE',
                hard_condition_count=sum(len(role.get(key,())) for role in roles
                                         for key in ('hard_preferences','professional_requirements','language_requirements')))
