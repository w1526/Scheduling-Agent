"""Public workflow facade composing focused business modules.

Existing callers keep using Workflow; every mutation shares WorkflowBase.mutate
so cross-module operations remain atomic, audited and idempotent.
"""
from copy import deepcopy
import json
from .engine import InputError, admission, canonical, evaluate, timestamp
from .scheduling import check_snapshot, require
from .workflow_contracts import WorkflowError, PERMISSIONS
from .workflow_base import WorkflowBase
from .task_automation import TaskAutomationMixin
from .planning import PlanningMixin, confirmation_blockers, effective_worker_replies, shared_worker_replies
from .service_workflow import ServiceMixin
from .completion_workflow import CompletionMixin
from .evidence_workflow import EvidenceMixin
from .feedback_workflow import FeedbackMixin
from .calculation_comparison import CalculationComparisonMixin
from .personnel_workflow import PersonnelMixin
from .quote_workflow import QuoteMixin, quote_readiness
from .coordination.simulation import SimulationMixin
from .coordination.changes import RequestChangesMixin
from .coordination.queries import CoordinationQueryMixin
from .coordination.store import CoordinationStoreMixin
from .coordination.conversation import CoordinationConversationMixin
from .notifications import NotificationMixin
from .intake import IntakeMixin
from .map_workflow import MapMixin
from .accounts import AccountMixin
from .agent_workflow import AgentMixin


class Workflow(TaskAutomationMixin, AgentMixin, AccountMixin, IntakeMixin, MapMixin, PlanningMixin, ServiceMixin, CompletionMixin,
               EvidenceMixin, FeedbackMixin, CalculationComparisonMixin, PersonnelMixin, QuoteMixin, SimulationMixin, RequestChangesMixin,
               CoordinationQueryMixin, CoordinationStoreMixin, CoordinationConversationMixin,
               NotificationMixin, WorkflowBase):
    def import_snapshot(self,payload,actor):
        snapshot=deepcopy(payload['snapshot']);check_snapshot(snapshot)
        # Validate all fit envelopes even when a task legitimately needs business confirmation.
        for entry in snapshot['tasks']:evaluate(entry['fit_input'])
        def operation(db):
            row=db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
            revision=row['revision'] if row else 0
            if payload.get('expected_revision')!=revision:raise WorkflowError('VERSION_CONFLICT','site snapshot changed')
            if row and json.loads(row['snapshot'])['site_id']!=snapshot['site_id']:raise InputError('one site per database')
            # An imported snapshot may not erase tasks referenced by active commitments.
            ids={e['fit_input']['task']['task_id'] for e in snapshot['tasks']}
            for saved in db.execute("SELECT body FROM intake_submissions WHERE status='APPROVED' OR kind='WORKER'"):
                approved=json.loads(saved['body'])
                if approved['status'] != 'APPROVED' and 'worker_evidence' not in approved:continue
                present=approved['entity_id'] in (snapshot['workers'] if approved['kind']=='WORKER' else ids)
                require(present,'导入资料必须保留已审核的人员和任务，不能覆盖删除登记记录')
            active=db.execute("SELECT task_id FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED')").fetchall()
            require(all(a['task_id'] in ids for a in active),'cancel active assignments before removing their tasks')
            db.execute('INSERT OR REPLACE INTO workflow_state VALUES(1,?,?)',(revision+1,canonical(snapshot)))
            db.execute("UPDATE proposals SET status='INVALIDATED' WHERE status='PROPOSED'")
            affected=[]
            for assignment in self.locked(db):
                row_status=db.execute('SELECT status FROM assignments WHERE id=?',(assignment['assignment_id'],)).fetchone()[0]
                if row_status=='COMPLETED':continue
                # A changed snapshot never silently rewrites a commitment; surface it for review.
                affected.append(assignment['assignment_id'])
            if affected:self.enqueue(db,'NOTICE',dict(message='资料更新后需复核已有安排；失效条件须取消或重排',assignment_ids=affected))
            return dict(revision=revision+1,status='IMPORTED',review_required=affected)
        return self.mutate('snapshot',payload,actor,operation)


    def inspect(self,actor):
        self.allow(actor,'read')
        account=self.account(actor)
        if account and account['role']=='CAREGIVER':return self.caregiver_state(actor)
        admin = (account and account['role']=='ADMIN') or 'ADMIN' in self.operators.get(actor, ())
        with self.connect() as db:
            db.execute('BEGIN')
            row=db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
            snapshot=json.loads(row['snapshot']) if row else None
            now_s = self.now()
            now = timestamp(now_s)
            checks={}
            tasks={}
            for entry in (snapshot or {}).get('tasks',[]):
                task=entry['fit_input']['task']
                tasks[task['task_id']]=task
                checks[task['task_id']]={}
                if len(task['roles'])==1:
                    for worker in entry['fit_input']['workers']:
                        status,reasons,_,_=admission(worker,task,task['roles'][0],now)
                        checks[task['task_id']][worker['worker_id']]=dict(status=status,reasons=reasons)
            travel=db.execute('SELECT body FROM auto_travel_runs ORDER BY rowid DESC LIMIT 1').fetchone()
            commit_jobs = {(r['proposal_id'], r['proposal_version']): dict(status=r['status'], code=r['code'])
                           for r in db.execute('SELECT * FROM proposal_commit_jobs')}
            confirmations = [json.loads(r['body']) for r in db.execute('SELECT body FROM confirmations ORDER BY rowid')]
            receipts = {receipt['confirmation_id']: receipt for receipt in confirmations}
            shared = shared_worker_replies(db)
            latest = {}
            for receipt in confirmations:
                key = receipt['proposal_id'], receipt.get('proposal_version')
                latest.setdefault(key,{})[receipt['task_id'],receipt['kind'],receipt['person_id']]=receipt
            pending = {r['task_id'] for r in db.execute("SELECT task_id FROM request_changes WHERE status IN ('SUBMITTED','RETURNED')")}
            proposals = []
            for saved in db.execute('SELECT * FROM proposals ORDER BY rowid'):
                result = json.loads(saved['result'])
                key = saved['id'], result.get('proposal_version')
                record = dict(proposal_id=saved['id'], status=saved['status'], result=result, auto_commit=commit_jobs.get(key))
                if row and saved['status']=='PROPOSED' and saved['revision']==row['revision'] and timestamp(result['expires_at'])>now:
                    own = latest.get(key,{})
                    worker_replies = dict(effective_worker_replies(result,shared,own))
                    record['reused_worker_confirmations'] = [c for c in worker_replies.values()
                                                             if c['proposal_id'] != saved['id']]
                    record['confirmation_blockers'] = confirmation_blockers(result,tasks,{**own, **worker_replies},pending,now)
                elif result.get('reused_worker_confirmation_ids'):
                    record['reused_worker_confirmations'] = [receipts[cid] for cid in result['reused_worker_confirmation_ids']]
                proposals.append(record)
            return dict(revision=row['revision'] if row else 0,site_id=json.loads(row['snapshot'])['site_id'] if row else None,
                automatic_travel=self.automatic_travel,auto_travel_report=json.loads(travel['body']) if travel else None,
                intake=[self.task_review_summary(json.loads(r['body'])) for r in db.execute('SELECT body FROM intake_submissions ORDER BY rowid')],
                snapshot=snapshot,admission_checks=checks,server_time=now_s,
                confirmations=confirmations,
                assignments=[dict(json.loads(r['body']),status=r['status']) for r in db.execute('SELECT * FROM assignments ORDER BY rowid')],
                services=self.service_history(db), feedback=self.feedback_workbench(db),
                personnel=self.personnel_overview(db, snapshot),
                bound_worker_ids=[r['worker_id'] for r in db.execute(
                    "SELECT worker_id FROM accounts WHERE role='CAREGIVER' AND worker_id IS NOT NULL"
                )] if admin else [],
                pending_request_change_count=sum(1 for _ in self._pending_request_change_rows(db, now_s)) if admin else 0,
                manual_coordination_count=db.execute(
                    "SELECT COUNT(*) FROM coordination_cases WHERE status='HANDED_OFF'"
                ).fetchone()[0] if admin else 0,
                quote_readiness={entry['fit_input']['task']['task_id']:quote_readiness(snapshot,entry)
                                 for entry in (snapshot or {}).get('tasks',[]) if not entry.get('closed')},
                quotes=[json.loads(r['body']) for r in db.execute('SELECT body FROM task_quotes ORDER BY rowid')],
                proposals=proposals,
                outbox=[dict(r,body=json.loads(r['body'])) for r in db.execute('SELECT * FROM outbox ORDER BY rowid')],
                audit_count=db.execute('SELECT COUNT(*) FROM workflow_audit').fetchone()[0])


