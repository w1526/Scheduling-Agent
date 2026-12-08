"""Read only the selected request and derive bounded coordination facts."""

from datetime import timedelta
import json

from ..matching.engine import evaluate, timestamp
from ..core.workflow_contracts import WorkflowError
from ..planner.scheduling import LOCAL, interval
from .diagnostics import diagnose
from .simulation import PATCH_FIELDS


class CoordinationQueryMixin:
    # 汇总协调所需的任务、人员及案件上下文。供 _decide、_execute_step 调用。
    def coordination_request_context(self, submission_id, expected_request_version, actor, calculation_id=None):
        self.allow(actor, 'coordination_simulate')
        with self.connect() as db:
            db.execute('BEGIN')
            record = self._simulation_submission(db, submission_id, expected_request_version)
            revision, snapshot, now = self.context(db)
            task_id = record['entity_id']
            entry = next((entry for entry in snapshot['tasks'] if entry['fit_input']['task']['task_id'] == task_id), None)
            if entry is None or entry.get('closed'):
                raise WorkflowError('NOT_FOUND', '需求已收尾或不在当前快照', 404)
            task = entry['fit_input']['task']
            proposal, calculated_entry = self._coordination_calculation(db, revision, task_id, calculation_id, now)
            evidence = []
            source_status = (record.get('agent_origin') or {}).get('sources', {})
            for key in ('start', 'end', 'duration_minutes'):
                provenance = source_status.get(key, {})
                if provenance.get('message_id'):
                    evidence.append(dict(field=key, kind=provenance.get('kind'),
                                         ref=provenance['message_id']))
            patch_fields = PATCH_FIELDS if sum(role['count'] for role in task['roles'])==1 else PATCH_FIELDS-{'worker_id'}
            if task.get('required_worker_id'):
                patch_fields = patch_fields-{'worker_id'}
            diagnosis = self._formal_diagnosis(proposal, calculated_entry, now)
            preference = self._coordination_preference(snapshot,entry)
            if preference:
                diagnosis['fact_refs'].append(preference['ref'])
                if not preference['fits_original_window']:
                    diagnosis['reasons'].append('PREFERRED_WORKER_WINDOW_UNAVAILABLE')
                if proposal:
                    assignment = next((item for item in proposal['assignments'] if item['task_id']==task_id),None)
                    if assignment and len(assignment['roles'])==1:
                        alternate = assignment['roles'][0]['worker_id']
                        if alternate!=preference['worker_id']:
                            preference['alternate_worker_id'] = alternate
            return dict(task_id=task_id, submission_id=submission_id, request_version=record['version'],
                        plan_version=task['plan_version'], revision=revision, as_of=now, site_id=snapshot['site_id'],
                        task=dict(service_type=task['service_type'], time_window=task['time_window'],
                                  duration_minutes=task['duration_minutes'],
                                  required_worker_id=task.get('required_worker_id')),
                        condition_sources=evidence, prior_version_lock_paused=bool(entry.get('pending_request_change')),
                        adjustable=[dict(field=key, authorization='ASK_BEFORE_SUBMITTING') for key in sorted(patch_fields)],
                        diagnosis=diagnosis, worker_preference=preference,
                        trial_windows=self._coordination_trial_windows(snapshot,entry,now)
                        if 'NO_FEASIBLE_COMBINATION_ON_GRID' in diagnosis['reasons'] else [])

    # 生成供试算的候选服务时间窗。供 coordination_request_context 调用。
    @staticmethod
    def _coordination_trial_windows(snapshot, entry, now):
        task = entry['fit_input']['task']
        if sum(role['count'] for role in task['roles'])!=1:
            return []
        start,end = (timestamp(task['time_window'][key]) for key in ('start','end'))
        duration = timedelta(minutes=task['duration_minutes'])
        day_start = start.astimezone(LOCAL).replace(hour=0,minute=0,second=0,microsecond=0)
        day_end = day_start+timedelta(days=1)
        earliest = max(day_start,timestamp(now))
        windows = set()
        for worker_id in entry['expected_worker_ids']:
            if task.get('required_worker_id') and worker_id!=task['required_worker_id']:
                continue
            worker = snapshot['workers'].get(worker_id)
            if worker is None:
                continue
            spans = worker['availability']
            for begin, finish in map(interval,spans) if spans else [(day_start, day_end)]:
                left = max(earliest,begin)
                right = min(day_end,finish)
                before = min(start,right)
                after = max(end,left)
                if left+duration<=before:
                    windows.add((left,before))
                if after+duration<=right:
                    windows.add((after,right))
        # 为 sorted 计算候选时窗与原时窗端点的距离，并用时间对打破平局。
        ordered = sorted(windows,key=lambda pair:(min(abs(pair[0]-end),abs(pair[1]-start)),pair))
        return [dict(start=left.isoformat(),end=right.isoformat()) for left,right in ordered[:3]]

    # 整理需求中的护工偏好条件。供 coordination_request_context、_consume_coordination_trigger 调用。
    @staticmethod
    def _coordination_preference(snapshot, entry):
        task = entry['fit_input']['task']
        worker_id = task.get('preferred_worker_id')
        if not worker_id or task.get('required_worker_id'):
            return None
        worker = snapshot['workers'].get(worker_id)
        if not worker or worker_id not in entry['expected_worker_ids']:
            return None
        start,end = (timestamp(task['time_window'][key]) for key in ('start','end'))
        duration = timedelta(minutes=task['duration_minutes'])
        day_start = start.astimezone(LOCAL).replace(hour=0,minute=0,second=0,microsecond=0)
        day_end = day_start+timedelta(days=1)
        fits = False
        later = []
        spans = worker['availability']
        for left,right in map(interval,spans) if spans else [(start, max(end,day_end))]:
            fits |= max(start,left)+duration<=min(end,right)
            new_start,new_end = max(end,left),min(day_end,right)
            if new_start+duration<=new_end:
                later.append((new_start,new_end))
        next_window = min(later) if later else None
        return dict(worker_id=worker_id,fits_original_window=fits,ref='AVAILABILITY:'+worker_id+':'+str(worker['version']),
                    alternate_window=dict(start=next_window[0].isoformat(),end=next_window[1].isoformat()) if next_window else None)

    # 获取协调所依据的计算信息。供 coordination_request_context、_consume_coordination_trigger 调用。
    @staticmethod
    def _coordination_calculation(db, revision, task_id, calculation_id, now):
        if calculation_id is not None and not isinstance(calculation_id, str):
            raise WorkflowError('INVALID_CALCULATION', '排班计算编号格式无效', 422)
        rows = db.execute("""SELECT id,body,result FROM proposals WHERE revision=? AND status='PROPOSED'
                             AND (? IS NULL OR id=?) ORDER BY rowid DESC""",
                          (revision, calculation_id, calculation_id))
        for row in rows:
            result = json.loads(row['result'])
            if timestamp(result['expires_at']) <= timestamp(now):
                continue
            if any(item['task_id'] == task_id for item in result['assignments'] + result['unassigned']):
                entries = json.loads(row['body'])['snapshot']['tasks']
                entry = next(item for item in entries if item['fit_input']['task']['task_id']==task_id)
                return result, entry
        if calculation_id is not None:
            raise WorkflowError('CALCULATION_UNAVAILABLE', '排班计算不属于当前需求或快照已更新', 404)
        return None, None

    # 基于正式计算结果诊断待协调原因。供 coordination_request_context、_consume_coordination_trigger 调用。
    @staticmethod
    def _formal_diagnosis(proposal, entry, now):
        result = dict(code='DATA_REQUIRED', scope='FORMAL_SITE_PLAN', as_of=now, calculation_id=None,
                      fact_refs=[], certain=False, reasons=['FORMAL_CALCULATION_MISSING'])
        if proposal is None:
            return result
        task_id = entry['fit_input']['task']['task_id']
        result.update(calculation_id=proposal['proposal_id'], fact_refs=[proposal['proposal_id']],
                      as_of=proposal['created_at'], solver_status=proposal['solver_status'],
                      search_complete=proposal['search_complete'], reasons=next(
                          (row['reasons'] for row in proposal['unassigned'] if row['task_id']==task_id), []))
        if any(a['task_id']==task_id for a in proposal['assignments']):
            return dict(result, code='ALREADY_PROPOSED', certain=True)
        # A formal search can omit a request by design. It is never a forced-coverage proof.
        code = diagnose(task_id, proposal, target_fit=evaluate(entry['fit_input']), missing_routes=[])
        if code in ('NO_CANDIDATE_IN_DOMAIN', 'PROVEN_INFEASIBLE_IN_SCOPE'):
            code = 'NEEDS_LIMITED_SIMULATION'
        return dict(result, code=code, certain=code in ('ADMISSION_BLOCKED', 'SEARCH_LIMIT'))
