"""Review a scheduling conflict before publishing an ordinary confirmation draft."""
from copy import deepcopy
from datetime import timedelta
import json
from uuid import uuid4

from ..matching.engine import canonical, evaluate, timestamp
from .review_reason import resolve_reason
from ..planner.scheduling import LOCAL, activities, require, solve, validate


REASONS = {
    'DISPLACED': '原建议使用的护工或时段已分配给另一项服务',
    'NO_OVERLAP': '同一护工的两个服务时段重叠', 'AVAILABILITY': '服务超出护工可用时段',
    'TRAVEL': '两次服务之间的路程或间隔不足', 'ENDPOINT_TRAVEL': '服务前后的通勤时间不足',
    'DAILY_WORK': '超出每日可工作时长', 'WEEKLY_WORK': '超出每周可工作时长',
    'CONTINUOUS_WORK': '连续服务时间过长', 'CURRENT_POSITION_TRAVEL': '护工从当前位置无法按时到场',
    'NO_ADMISSION_CANDIDATE': '没有符合该任务资格和服务条件的护工',
}
def historic_constraints(history):
    for entry in history:
        for condition in entry.get('constraints',[entry]):
            yield entry['assignment'],condition


def people(a):
    return {person['worker_id'] for person in activities(a)}


def arrangement(a):
    return (timestamp(a['start']), timestamp(a['end']), sorted((r['role_id'],r['worker_id']) for r in a['roles']),
            sorted((s['worker_id'],s['supervisor_id']) for s in a['supervision']))


def allowed(a, history):
    for old,review in historic_constraints(history):
        rule=review['rule']
        if arrangement(a) == arrangement(old):
            return False
        if rule == 'OTHER_WORKER' and people(a) & people(old):
            return False
        if rule == 'LATER' and timestamp(a['start']) <= timestamp(old['start']):
            return False
        if rule == 'EARLIER' and timestamp(a['start']) >= timestamp(old['start']):
            return False
        if rule == 'WINDOW' and (timestamp(a['start']) < timestamp(review['start']) or
                                 timestamp(a['end']) > timestamp(review['end'])):
            return False
    return True


def save(db, body, revision, status):
    body['version'] += 1
    body.update(status=status, revision=revision)
    db.execute('INSERT OR REPLACE INTO conflict_reviews VALUES(?,?,?,?,?)',
               (body['task_id'],revision,body['version'],status,canonical(body)))


def migrate_conflict_reviews(db):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conflict_reviews'").fetchone():
        return
    db.execute('''CREATE TABLE conflict_reviews(task_id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                  version INTEGER NOT NULL, status TEXT NOT NULL, body TEXT NOT NULL)''')
    # Recheck a pre-upgrade baseline against today's site, even if its invitations expired.
    prior=db.execute('''SELECT result FROM proposals WHERE json_extract(result,'$.mode')='BASELINE'
                        ORDER BY rowid DESC LIMIT 1''').fetchone()
    if prior:
        for item in json.loads(prior[0]).get('unassigned',[]):
            save(db,dict(task_id=item['task_id'],version=0,history=[]),-1,'QUEUED')


def eligible(snapshot, locked, now):
    fixed = {a['task_id'] for a in locked}
    return {task['task_id']:task for e in snapshot['tasks'] for task in [e['fit_input']['task']]
            if not e.get('closed') and not e.get('pending_request_change') and task['task_id'] not in fixed
            and timestamp(task['time_window']['end']) > timestamp(now)}


class ConflictReviewMixin:
    def queue_displaced_tasks(self, db, proposal):
        source=db.execute("""SELECT body FROM conflict_reviews WHERE status='CONFIRMING'
            AND json_extract(body,'$.published')=?""",(proposal['proposal_id'],)).fetchone()
        if not source:
            return
        review=json.loads(source[0])
        revision,snapshot=self.state(db)
        remaining=eligible(snapshot,self.locked(db,[]),self.now())
        for previous in review['baseline']:
            tid=previous['task_id']
            if tid not in remaining:
                continue
            row=db.execute('SELECT body FROM conflict_reviews WHERE task_id=?',(tid,)).fetchone()
            body=json.loads(row[0]) if row else dict(task_id=tid,history=[],version=0)
            body.update(codes=['DISPLACED'],workers=sorted(people(previous)),baseline=[],plan=None,
                        published=None,follow_up=True,task_version=remaining[tid]['plan_version'],
                        alternatives=[],trials=[],note=None)
            save(db,body,revision,'RETURNED' if body.get('status')=='RETURNED' else 'QUEUED')

    @staticmethod
    def _change_options(snapshot,fits,locked,now,body,keep,times,drafts):
        """Try one consent-sensitive change at a time, without saving a hypothetical fit."""
        tid=body['task_id']
        trial=deepcopy(snapshot)
        entry=next(e for e in trial['tasks'] if e['fit_input']['task']['task_id']==tid)
        task=entry['fit_input']['task']
        required=task.get('required_worker_id')
        original=task['time_window']
        fixed={a['task_id']:a for a in [*body['baseline'],*keep.values(),*drafts] if a['task_id']!=tid}
        held={a['task_id'] for a in locked}
        fixed={k:v for k,v in fixed.items() if k not in held}
        preserved={c['task_id'] for c in times}|fixed.keys()|held|{tid}
        for e in trial['tasks']:
            if e['fit_input']['task']['task_id'] not in preserved:
                e['closed']=True
        options=[]
        checks=[]
        def search(kind):
            candidate_fits=dict(fits)
            candidate_fits[tid]=evaluate(entry['fit_input'])
            def permitted(a):
                if a['task_id']!=tid:
                    return True
                if kind=='WORKER' and required in people(a):
                    return False
                if kind=='TIME' and (timestamp(original['start'])<=timestamp(a['start']) and
                                      timestamp(a['end'])<=timestamp(original['end'])):
                    return False
                return allowed(a,body['history'])
            result=solve(trial,candidate_fits,locked,now,required_task_id=tid,keep_assignments=fixed.values(),
                         keep_times=times,candidate_allowed=permitted)
            target=next((a for a in result['assignments'] if a['task_id']==tid),None)
            if target and result['validation']['valid']:
                patch=(dict(worker_id=target['roles'][0]['worker_id']) if kind=='WORKER' else
                       dict(start=target['start'],end=target['end']))
                options.append(dict(kind=kind,assignment=target,patch=patch))
            else:
                checks.append(('原时段换护工' if kind=='WORKER' else '当天调整时间')+
                              ('：未找到符合全部条件的安排。' if result['search_complete'] else '：本轮试算达到上限。'))
        if required and sum(r['count'] for r in task['roles'])==1:
            del task['required_worker_id']
            search('WORKER')
            task['required_worker_id']=required
        start=timestamp(original['start']).astimezone(LOCAL)
        midnight=start.replace(hour=0,minute=0,second=0,microsecond=0)
        end=midnight+timedelta(days=1)
        if end>timestamp(now) and timestamp(original['end'])<=end:
            task['time_window']=dict(start=midnight.isoformat(),end=end.isoformat())
            search('TIME')
        return options,checks

    def record_schedule_conflicts(self, db, result):
        revision,snapshot = self.state(db)
        tasks = eligible(snapshot,self.locked(db,[]),self.now())
        for issue in result['unassigned']:
            tid = issue['task_id']
            checks = issue.get('conflict_checks',[]) + issue.get('position_checks',[])
            codes = sorted(set(issue['reasons'] + [c['code'] for c in checks]) & REASONS.keys())
            if not codes or tid not in tasks:
                continue
            row = db.execute('SELECT body FROM conflict_reviews WHERE task_id=?',(tid,)).fetchone()
            body = json.loads(row[0]) if row else dict(task_id=tid,version=0,history=[])
            if body.get('revision') == revision and body.get('status')!='INACTIVE':
                continue
            involved=set()
            for check in checks:
                detail=check['detail']
                worker=detail.get('worker_id') if isinstance(detail,dict) else detail.split('/')[0]
                if check['code'] in REASONS and worker in snapshot['workers']:
                    involved.add(worker)
            body['workers']=sorted(involved)
            body.update(codes=codes, baseline=result['assignments'], plan=None, task_version=tasks[tid]['plan_version'])
            save(db,body,revision,'RETURNED' if body.get('status')=='RETURNED' else 'QUEUED')

    def conflict_list(self, actor):
        self.allow(actor,'coordination_manage')
        with self.connect() as db:
            db.execute('BEGIN')
            if not db.execute('SELECT 1 FROM workflow_state').fetchone():
                return []
            revision,snapshot = self.state(db)
            locked=self.locked(db,[])
            tasks = eligible(snapshot,locked,self.now())
            all_tasks={e['fit_input']['task']['task_id']:e['fit_input']['task'] for e in snapshot['tasks']}
            rows = db.execute("SELECT body FROM conflict_reviews WHERE revision=? AND status!='INACTIVE' ORDER BY task_id",(revision,))
            result = []
            for row in rows:
                body=json.loads(row[0])
                tid=body['task_id']
                if tid not in tasks:
                    continue
                task=tasks[tid]
                def display(a):
                    return dict(elder=all_tasks.get(a['task_id'],{}).get('elder_name') or a['task_id'],
                                start=a['start'],end=a['end'],workers=[snapshot['workers'].get(w,{}).get('name') or w for w in sorted(people(a))])
                plan=body.get('plan') or {}
                assignments=plan.get('assignments',[])
                proposed={a['task_id'] for a in assignments}
                intake=db.execute("""SELECT id,json_extract(body,'$.version') FROM intake_submissions
                    WHERE kind='TASK' AND status='APPROVED' AND json_extract(body,'$.entity_id')=?
                    ORDER BY rowid DESC LIMIT 1""",(tid,)).fetchone()
                response=db.execute("""SELECT json_extract(body,'$.status') FROM reschedule_conversations
                    WHERE task_id=? AND review_version=?""",(tid,body['version'])).fetchone()
                result.append(dict(task_id=tid,elder=task.get('elder_name') or task['elder_id'],window=task['time_window'],
                    family_response=response[0] if response else None,
                    duration=task['duration_minutes'],required_worker=(snapshot['workers'].get(task.get('required_worker_id'),{}).get('name')
                    or task.get('required_worker_id')),change_target=dict(id=intake[0],version=intake[1]) if intake else None,
                    overlapping=[display(a) for a in locked if people(a).intersection(body['workers'])
                        and timestamp(a['start'])<timestamp(task['time_window']['end'])
                        and timestamp(a['end'])>timestamp(task['time_window']['start'])],
                    alternatives=[dict(kind=o['kind'],patch=o['patch'],**display(o['assignment'])) for o in body.get('alternatives',[])],
                    trials=body.get('trials',[]),
                    version=body['version'],status=body['status'], reasons=[REASONS[c] for c in body['codes']],
                    workers=[snapshot['workers'].get(w,{}).get('name') or w for w in body['workers']],
                    proposal_id=body.get('published'), note=body.get('note'), history=[dict(reason=h['reason'],rule=h['rule'],
                    interpretation=h.get('interpretation'),start=h.get('start'),end=h.get('end'),previous=display(h['assignment'])) for h in body['history']],
                    assignments=[display(a) for a in assignments],omitted=[display(a) for a in body['baseline'] if assignments and a['task_id'] not in proposed]))
            return result

    def _process_conflict_review(self):
        with self.connect() as db:
            db.execute('BEGIN')
            state=db.execute('SELECT revision,snapshot FROM workflow_state').fetchone()
            if not state:
                return
            row=db.execute("""SELECT body FROM conflict_reviews WHERE status!='INACTIVE' AND
                (revision!=? OR status='QUEUED' OR (status='NO_PLAN' AND json_type(body,'$.alternatives') IS NULL)
                 OR (status='CHANGE_NEEDED' AND json_type(body,'$.offer_checked') IS NULL)
                 OR (status='WAIT_CHANGE' AND NOT EXISTS (
                    SELECT 1 FROM request_changes WHERE task_id=conflict_reviews.task_id AND status IN ('SUBMITTED','RETURNED')))
                 OR (status='CONFIRMING' AND julianday(json_extract(body,'$.expires_at'))<=julianday(?)) OR
                 (status='REVIEW' AND julianday(json_extract(body,'$.first_start'))<=julianday(?)))
                ORDER BY revision, rowid LIMIT 1""",(state[0],self.now(),self.now())).fetchone()
            if not row:
                return
            body=json.loads(row[0])
            revision,snapshot,now=self.context(db)
            locked=self.locked(db,[])
            tid=body['task_id']
            active=tid in eligible(snapshot,locked,now)
            pending=any(e.get('pending_request_change') and e['fit_input']['task']['task_id']==tid for e in snapshot['tasks'])
            drafts=[a for r in db.execute("SELECT result FROM proposals WHERE revision=? AND status='PROPOSED'",(revision,))
                    for p in [json.loads(r[0])] if timestamp(p['expires_at'])>timestamp(now) for a in p['assignments']]
        body.update(alternatives=[],trials=[],note=None)
        plan=None
        status='WAIT_CHANGE' if pending else 'INACTIVE'
        if active or (body['status']=='CONFIRMING' and revision!=body['revision']):
            fits={e['fit_input']['task']['task_id']:self.runs.save(e['fit_input']) for e in snapshot['tasks']}
            if revision!=body['revision']:
                baseline=solve(snapshot,fits,locked,now)
                with self.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    current=db.execute('SELECT revision,snapshot FROM workflow_state').fetchone()
                    if tuple(current)!=tuple(state):
                        return
                    self.record_schedule_conflicts(db,baseline)
                    live=db.execute('SELECT version FROM conflict_reviews WHERE task_id=?',(tid,)).fetchone()
                    if active and live[0]==body['version'] and body.get('codes'):
                        # An earlier review still needs a live confirmation draft, even if
                        # the new baseline can now fit the task without displacing anyone.
                        body.update(baseline=baseline['assignments'],plan=None,published=None)
                        save(db,body,revision,'RETURNED' if body['status']=='RETURNED' else 'QUEUED')
                        return
            else:
                conditions=[c for _,c in historic_constraints(body['history'])]
                times=[c for c in conditions if c['rule']=='KEEP_TIME']
                keep={a['task_id']:a for h in conditions if h['rule']=='KEEP_OTHERS'
                      for a in h.get('preserved',[]) if a['task_id'] in eligible(snapshot,locked,now)}
                scope=snapshot
                if body.get('follow_up'):
                    keep.update((a['task_id'],a) for a in drafts if a['task_id']!=tid)
                    keep.update((a['task_id'],a) for a in body['baseline'] if a['task_id']!=tid and a['task_id'] not in keep)
                    protected=keep.keys()|{c['task_id'] for c in times}|{tid}|{a['task_id'] for a in locked}
                    scope=dict(snapshot,tasks=[e for e in snapshot['tasks'] if e['fit_input']['task']['task_id'] in protected])
                plan=solve(scope,fits,locked,now,required_task_id=tid,keep_assignments=keep.values(),keep_times=times,
                           candidate_allowed=lambda a: a['task_id']!=tid or allowed(a,body['history']))
                ok=plan['validation']['valid'] and any(a['task_id']==tid for a in plan['assignments'])
                status='REVIEW' if ok else 'NO_PLAN'
                if not ok:
                    body['alternatives'],body['trials']=self._change_options(snapshot,fits,locked,now,body,keep,times,drafts)
                    if body['alternatives']:
                        status='CHANGE_NEEDED'
                    body['note']=('本轮搜索达到上限，可重新试算。' if not plan['search_complete'] else
                        '按原服务时段、护工要求和已确认的安排，本轮没有找到符合条件的方案。')
                    plan=None
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            live=db.execute('SELECT version FROM conflict_reviews WHERE task_id=?',(tid,)).fetchone()
            current=db.execute('SELECT revision,snapshot FROM workflow_state').fetchone()
            if live[0]!=body['version'] or tuple(current)!=tuple(state):
                return
            body.update(plan=plan,published=None,first_start=min((a['start'] for a in (plan or {}).get('assignments',[])),default=None))
            if plan and not body['history']:
                # Within approved windows and personnel constraints, an additive plan can
                # follow normal confirmation directly if it leaves every earlier slot intact.
                assignments={a['task_id']:a for a in plan['assignments']}
                unchanged=all(a['task_id'] in assignments and arrangement(a)==arrangement(assignments[a['task_id']])
                              for a in body['baseline'])
                if unchanged and not self._incompatible_drafts(db,plan,snapshot,locked,now,revision):
                    for row in db.execute("SELECT result FROM proposals WHERE revision=? AND status='PROPOSED'",(revision,)):
                        draft=json.loads(row[0])
                        if (not draft.get('replace_assignment_ids') and timestamp(draft['expires_at'])>timestamp(now)
                            and {a['task_id']:arrangement(a) for a in draft['assignments']}==
                                {k:arrangement(a) for k,a in assignments.items()}):
                            body.update(plan=draft,published=draft['proposal_id'],expires_at=draft['expires_at'])
                            save(db,body,revision,'CONFIRMING')
                            return
                    self._publish_conflict(db,body,revision,snapshot,locked,now,{'source':'automatic_conflict_resolution'})
                    self.audit(db,'system:conflict-review','conflict_to_confirmation',dict(task_id=tid,proposal_id=body['published']))
                    return
            save(db,body,revision,status)
            if status=='CHANGE_NEEDED':
                body['offer_checked']=True
                db.execute('UPDATE conflict_reviews SET body=? WHERE task_id=?',(canonical(body),tid))
                self._publish_reschedule_offer(db,body,snapshot)

    def review_conflict(self,payload,actor):
        constraints=None
        if payload.get('action')=='return':
            self.allow(actor,'coordination_manage')
            reason=payload.get('reason')
            require(isinstance(reason,str) and 0<len(reason.strip())<=500,'请填写退回原因（最多500字）')
            with self.connect() as db:
                db.execute('BEGIN')
                replay=db.execute("SELECT 1 FROM workflow_requests WHERE kind='coordination_manage' AND key=?",
                                  (payload.get('request_id'),)).fetchone()
                if not replay:
                    row=db.execute("SELECT body FROM conflict_reviews WHERE task_id=?",(payload.get('task_id'),)).fetchone()
                    require(row is not None,'冲突任务不存在')
                    context=json.loads(row[0])
                    revision,snapshot=self.state(db)
                    require(context['status']=='REVIEW' and context['version']==payload.get('version')
                            and context['revision']==revision,'方案已更新，请刷新')
            if not replay:
                constraints=resolve_reason(reason,context,snapshot,self._agent_model)
        def operation(db):
            row=db.execute('SELECT body FROM conflict_reviews WHERE task_id=?',(payload.get('task_id'),)).fetchone()
            require(row is not None,'冲突任务不存在')
            body=json.loads(row[0]);tid=body['task_id']
            revision,snapshot,now=self.context(db)
            locked=self.locked(db,[])
            require(body['version']==payload.get('version') and revision==body['revision'] and tid in eligible(snapshot,locked,now),
                    '任务或方案已经更新，请刷新')
            action=payload.get('action')
            if action=='retry':
                require(body['status'] in ('RETURNED','NO_PLAN','CHANGE_NEEDED'),'当前方案不需要重排')
                body.update(alternatives=[],trials=[])
                save(db,body,revision,'QUEUED')
            else:
                require(body['status']=='REVIEW','仅待审核方案可以确认或退回')
                plan=body['plan']
                if action=='return':
                    reason=payload.get('reason','')
                    entry=dict(reason=reason.strip(),rule=constraints[0]['rule'],constraints=constraints,
                               interpretation='；'.join(c['label'] for c in constraints),at=now,actor=actor,
                               assignment=next(a for a in plan['assignments'] if a['task_id']==tid))
                    entry['plan_assignments']=plan['assignments']
                    body['history'].append(entry)
                    body['plan']=None
                    save(db,body,revision,'RETURNED')
                else:
                    require(action=='approve','未知的审核操作')
                    self._publish_conflict(db,body,revision,snapshot,locked,now,payload)
            return dict(status=body['status'],version=body['version'])
        return self.mutate('coordination_manage',payload,actor,operation)

    def _publish_conflict(self,db,body,revision,snapshot,locked,now,payload):
        plan=body['plan']
        self.check_active_release(db)
        require(validate(snapshot,plan['assignments'],locked,now)['valid'],'当前资源已变化，请重新计算')
        pid='proposal-'+uuid4().hex
        expires=min(timestamp(now)+timedelta(minutes=30),*(timestamp(a['start']) for a in plan['assignments'])).isoformat()
        require(timestamp(expires)>timestamp(now),'建议开始时间已到，请重新试算')
        plan.update(proposal_id=pid,proposal_version=1,revision=revision,created_at=now,expires_at=expires,
            confirmation_status='NOT_CONFIRMED',commit_status='NOT_COMMITTED',replace_assignment_ids=[],
            impact=dict(replaces=[],retains=[a['assignment_id'] for a in locked]))
        for previous_id in self._incompatible_drafts(db,plan,snapshot,locked,now,revision):
            require(not db.execute("SELECT 1 FROM conflict_reviews WHERE status='CONFIRMING' AND json_extract(body,'$.published')=?",(previous_id,)).fetchone(),
                    '另一条已通过审核的方案正在等待确认，请先处理该方案')
            db.execute("UPDATE proposals SET status='INVALIDATED' WHERE id=?",(previous_id,))
        db.execute('INSERT INTO proposals VALUES(?,?,?,?,?)',(pid,revision,canonical(dict(snapshot=snapshot,locked=locked,request=payload)),canonical(plan),'PROPOSED'))
        body.update(published=pid,expires_at=expires)
        save(db,body,revision,'CONFIRMING')

    @staticmethod
    def _incompatible_drafts(db,plan,snapshot,locked,now,revision):
        conflicts=[]
        selected={a['task_id']:a for a in plan['assignments']}
        for previous in db.execute("SELECT id,result FROM proposals WHERE status='PROPOSED' AND revision=?",(revision,)).fetchall():
            other=json.loads(previous['result'])
            if timestamp(other['expires_at'])<=timestamp(now):
                continue
            shared=[a for a in other['assignments'] if a['task_id'] in selected]
            retained=[a for a in other['assignments'] if a['task_id'] not in selected]
            incompatible=any(arrangement(a)!=arrangement(selected[a['task_id']]) for a in shared)
            if incompatible or not validate(snapshot,[*plan['assignments'],*retained],locked,now)['valid']:
                conflicts.append(previous['id'])
        return conflicts
