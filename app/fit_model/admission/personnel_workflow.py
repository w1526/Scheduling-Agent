"""Qualification validity and impact tracking for the approved personnel profile."""

from datetime import timedelta
import json

from ..matching.engine import canonical, timestamp, valid
from ..planner.scheduling import activities, availability_covers


ACTIVE = ('COMMITTED', 'IN_PROGRESS', 'PAUSED')


class PersonnelMixin:
    # 找出人员资料变化会影响的正式安排。供 _process_personnel_jobs、personnel_overview 调用。
    def _personnel_impacts(self, db, worker_id, *, availability=None, valid_until=None):
        rows = db.execute("SELECT id,status,body FROM assignments WHERE status IN (?,?,?)", ACTIVE)
        due = timestamp(valid_until) if valid_until else None
        result = []
        for row in rows:
            assignment = json.loads(row['body'])
            activity = next((item for item in activities(assignment) if item['worker_id'] == worker_id), None)
            if activity is None:
                continue
            start, end = timestamp(activity['start']), timestamp(activity['end'])
            impact = dict(assignment_id=row['id'], task_id=assignment['task_id'], status=row['status'],
                          start=assignment['start'], end=assignment['end'])
            if activity['started']:
                impact.update(actual_start=activity['start'], expected_actual_end=activity['end'])
            if availability is not None:
                impact['availability_conflict'] = not availability_covers(availability, start, end)
                impact['qualification_expires_before_end'] = bool(due and due < end)
            result.append(impact)
        return result

    # 按人员版本登记需要重算的作业。供 review_intake.operation、_review_existing_worker_skills.operation 调用。
    def _schedule_personnel_recompute(self, db, worker, resource, at):
        wid, version = worker['worker_id'], resource['version']
        expiry = worker['reviewed_profile']['valid_until']
        db.executemany("INSERT OR IGNORE INTO personnel_recompute_jobs VALUES(?,?,?,?,'QUEUED','{}')",
                       [(wid, version, 'PROFILE_UPDATE', at), (wid, version, 'PROFILE_EXPIRY', expiry)])

    # 消费待处理的人员重算作业并记录结果。在 run_business_jobs 中作为回调使用。
    def _process_personnel_jobs(self, limit=8):
        with self.connect() as db:
            jobs = db.execute("""SELECT * FROM personnel_recompute_jobs WHERE status='QUEUED'
                                 AND julianday(due_at)<=julianday(?) ORDER BY julianday(due_at) LIMIT ?""",
                              (self.now(), limit)).fetchall()
        for job in jobs:
            wid, version, reason = job['worker_id'], job['worker_version'], job['reason']
            with self.connect() as db:
                db.execute('BEGIN')
                revision, snapshot, now = self.context(db)
                current = snapshot['workers'].get(wid, {})
                locked = {row['task_id'] for row in db.execute(
                    "SELECT task_id FROM assignments WHERE status IN (?,?,?,'COMPLETED')", ACTIVE)}
            status, runs = 'SUPERSEDED', {}
            if current.get('version') == version:
                status = 'COMPLETE'
                for entry in snapshot['tasks']:
                    data = entry['fit_input']
                    task = data['task']
                    if entry.get('closed') or task['task_id'] in locked or timestamp(task['time_window']['end']) <= timestamp(now):
                        continue
                    if any(w['worker_id'] == wid for w in data['workers']):
                        runs[task['task_id']] = self.runs.save(data)['run_id']
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if self.state(db)[0] != revision:
                    continue
                impacts = self._personnel_impacts(db, wid) if status == 'COMPLETE' else []
                result = dict(revision=revision, runs=runs, affected_assignments=impacts, completed_at=self.now())
                update = db.execute("""UPDATE personnel_recompute_jobs SET status=?,body=? WHERE worker_id=?
                                    AND worker_version=? AND reason=? AND status='QUEUED'""",
                                    (status, canonical(result), wid, version, reason))
                if update.rowcount and impacts and reason == 'PROFILE_EXPIRY':
                    self.enqueue(db, 'NOTICE', dict(message='人员已核验资格到期，请人工复核已有安排',
                                                    worker_id=wid, assignment_ids=[a['assignment_id'] for a in impacts]))

    # 汇总站点人员资料及关联的排班情况。供 inspect 调用。
    def personnel_overview(self, db, snapshot):
        if not snapshot:
            return []
        records = {item['entity_id']: item for item in (
            json.loads(row['body']) for row in db.execute("SELECT body FROM intake_submissions WHERE kind='WORKER'"))}
        now = timestamp(self.now())
        people = []
        for wid, resource in snapshot['workers'].items():
            record = records.get(wid, {})
            profile = record.get('worker_evidence', {}).get('reviewed_profile', {})
            skills = profile.get('care_skill_review', {})
            until = profile.get('valid_until')
            due = timestamp(until) if until else None
            state = ('UNVERIFIED' if not due else 'EXPIRED' if due <= now else
                     'EXPIRING' if due <= now + timedelta(days=30) else 'CURRENT')
            jobs = [dict(reason=row['reason'], status=row['status'], **json.loads(row['body']))
                    for row in db.execute('SELECT reason,status,body FROM personnel_recompute_jobs '
                                          'WHERE worker_id=? AND worker_version=? ORDER BY rowid', (wid, resource['version']))]
            impacts = self._personnel_impacts(db, wid, availability=resource['availability'], valid_until=until)
            refusals = []
            for entry in snapshot['tasks']:
                worker = next((item for item in entry['fit_input']['workers'] if item['worker_id'] == wid), {})
                willingness = [facts.get('willingness', {}) for facts in worker.get('admission', {}).values()]
                if any(fact.get('value') is False and valid(fact, now) for fact in willingness):
                    refusals.append(entry['fit_input']['task']['task_id'])
            people.append(dict(worker_id=wid, qualification_status=state, valid_until=until,
                               profile_status=record.get('status'), profile_version=record.get('version'),
                               service_types=profile.get('skills', []),
                               care_skills=[skill for skill in skills.get('confirmed', []) if skill not in skills.get('excluded', [])],
                               skill_exclusions=skills.get('excluded', []), recomputations=jobs,
                               recorded_refusals=refusals, affected_assignments=impacts))
        return people
