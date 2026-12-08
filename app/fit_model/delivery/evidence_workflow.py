"""EvidenceMixin: isolated workflow responsibility; writes use the shared transaction boundary."""
from datetime import timedelta
import json
from ..matching.engine import canonical, feedback_mode, timestamp
from ..admission.intake import text
from ..planner.scheduling import require
from ..core.workflow_contracts import WorkflowError
from .feedback_workflow import feedback_block_reason


class EvidenceMixin:
    # 查询指定证据操作是否已记录。供 get_page 调用。
    def evidence_operation_recorded(self, operation, request_id, actor, *, feedback_id=None, kind=None):
        if not 0<len(request_id)<=160:
            raise WorkflowError('INVALID_INPUT','操作编号无效',422)
        if operation=='revoke' and kind not in ('feedback','fulfillment'):
            raise WorkflowError('INVALID_INPUT','请选择证据类型',422)
        action = {'submit':'feedback_submit','verify':'feedback','fulfillment':'review','publish':'publish',
                  'revoke':'feedback' if kind=='feedback' else 'review'}[operation]
        self.allow(actor,action)
        with self.connect() as db:
            row = db.execute('SELECT body,result FROM workflow_requests WHERE kind=? AND key=?',
                             (action,request_id)).fetchone()
        if row is None:
            return {'recorded':False}
        body = json.loads(row['body'])
        if body.get('actor')!=actor:
            return {'recorded':False}
        payload, result = body['payload'], json.loads(row['result'])
        if operation=='verify':
            return dict(recorded=feedback_id==payload.get('feedback_id')==result.get('id'))
        if operation=='fulfillment':
            record = result.get('record',{})
            return dict(recorded='outcome' in payload and 'sequence' not in payload and
                        record.get('service_id')==payload.get('service_id') and 'outcome' in record)
        if operation=='revoke':
            return dict(recorded=kind==payload.get('kind') and 'sequence' in payload and
                        result.get('record',{}).get('status')=='REVOKED')
        return {'recorded':True}

    # 暂存待发布的服务证据并关联发布事件。供 evidence_record.operation、revoke_evidence.operation 调用。
    def _stage_evidence(self, db, kind, sequence, record):
        for key in ('published_by','published_at','publication_reason'):
            record.pop(key,None)
        version = record['version']
        db.execute('INSERT INTO evidence VALUES(?,?,?,?,?)', (kind, sequence, version, 0, canonical(record)))
        outbox_id = self.enqueue(db, 'EVIDENCE', dict(kind=kind, sequence=sequence, version=version))
        return dict(status='PENDING_PUBLICATION', outbox_id=outbox_id, record=record)

    # 登记本次服务的反馈或履约证据。供 workflow_routes、_activate_elder_feedback 调用。
    def evidence_record(self,payload,actor,kind,*,db=None,effective_on_save=False):
        action='feedback' if kind=='feedback' else 'review'
        # 在数据库事务内登记本次服务的反馈或履约证据。供 evidence_record 在写事务中执行。
        def operation(db):
            row=db.execute('SELECT * FROM services WHERE id=?',(payload['service_id'],)).fetchone()
            require(row is not None,'找不到本次服务记录')
            service=json.loads(row['body']);task=service['task'];wid=payload['worker_id']
            if kind=='feedback':
                blocked = feedback_block_reason(row['status'], service)
                require(blocked is None, blocked)
            require(wid in {r['worker_id'] for r in service.get('actual_roles',[])},'evidence requires actual service participant')
            now=self.now();occurred=payload.get('occurred_at',now)
            require(timestamp(service['started_at'])<=timestamp(occurred)<=timestamp(now),'invalid evidence occurrence time')
            version = payload.get('version')
            evidence_ref = payload.get('evidence_ref')
            seq=f"{service['service_id']}:{wid}"
            record=dict(service_id=service['service_id'],sequence_id=seq,worker_id=wid,elder_id=task['elder_id'],service_type=task['service_type'],
                        status='VERIFIED',occurred_at=service.get('ended_at',occurred),
                        recorded_at=now,valid_from=now,valid_until=(timestamp(now)+timedelta(days=3650)).isoformat(),reported_at=occurred,recorded_by=actor)
            if kind=='feedback':
                require(evidence_ref and (effective_on_save or type(version) is int and version>0),
                        'evidence ref/version required')
                source=payload.get('source');answer=payload.get('answer')
                require(source in ('SELF','PROXY','WORKER'),'feedback source required')
                require(answer in ('YES','NO','UNKNOWN','SKIPPED'),'invalid feedback answer')
                require(payload.get('question_version')=='1','unsupported question version')
                # Evaluate expression/agency at collection time against current authoritative task.
                _,snap=self.state(db);current_task=next((e['fit_input']['task'] for e in snap['tasks'] if e['fit_input']['task']['task_id']==task['task_id']),None)
                require(current_task is not None,'找不到本次服务对应的需求记录')
                if source in ('SELF','PROXY'):
                    require(feedback_mode(current_task,timestamp(now))==source,'source not supported by current expression/proxy evidence')
                if source=='PROXY':
                    proxy=current_task['proxy'];require(payload.get('proxy_identity')==proxy['identity'],'invalid proxy identity')
                    record.update(proxy_eligible=True,proxy_identity=proxy['identity'],proxy_basis=proxy['basis'])
                record.update(source=source,question_id='CONTINUE_SERVICE',question_version='1',completed=True,
                              answer=answer,assistance_type=payload.get('assistance_type','NONE'))
                if not effective_on_save:
                    record.update(reviewed_by=actor, reviewed_at=now,
                                  verification_basis=payload.get('verification_basis') or evidence_ref)
                if payload.get('feedback_submission_id'):
                    record['feedback_submission_id'] = payload['feedback_submission_id']
                sequence=seq+':'+source+':CONTINUE_SERVICE'
            else:
                outcome=payload.get('outcome')
                require(outcome in ('SUCCESS','ATTRIBUTABLE_FAILURE','EXTERNAL_CAUSE','PENDING_REVIEW','NOT_DUE'),'invalid fulfillment conclusion')
                standard = text(payload, 'standard_version', 120, optional=True)
                reason = text(payload, 'reason', 2000)
                require(row['status']=='COMPLETED' or outcome in ('PENDING_REVIEW','NOT_DUE'),'cannot settle unfinished service')
                if outcome=='SUCCESS':require(service.get('completion')=='COMPLETE','partial completion cannot automatically count as success')
                if outcome=='SUCCESS':require(service.get('closure_status','CONFIRMED')=='CONFIRMED','尚未确认完成，不能登记按约成功')
                record.update(outcome=outcome,settled=outcome in ('SUCCESS','ATTRIBUTABLE_FAILURE','EXTERNAL_CAUSE'),
                              standard_version=standard,reason=reason, reviewed_by=actor, reviewed_at=now)
                sequence=seq
            previous = db.execute('SELECT version,body FROM evidence WHERE kind=? AND sequence=? '
                                  'ORDER BY version DESC LIMIT 1', (kind, sequence)).fetchone()
            current_version = previous['version'] if previous else 0
            next_version = current_version + 1
            if kind == 'fulfillment':
                expected = payload.get('expected_evidence_version', current_version)
                if type(expected) is not int or expected != current_version:
                    raise WorkflowError('VERSION_CONFLICT', '履约评价已更新，请刷新后核对最新记录。')
                version = payload.get('version', next_version)
                if 'evidence_ref' not in payload:
                    prior_ref = json.loads(previous['body']).get('evidence_ref') if previous else None
                    completion = (service.get('completion_history') or [{}])[-1]
                    evidence_ref = prior_ref or completion.get('confirmation_id') or service['service_id']
                require(evidence_ref and (effective_on_save or type(version) is int and version>0),
                        'evidence ref/version required')
            record['evidence_ref'] = evidence_ref
            if effective_on_save:
                record.update(version=next_version, effective_on_save=True, published_by=actor, published_at=now)
                db.execute('INSERT INTO evidence VALUES(?,?,?,?,?)', (kind, sequence, next_version, 1, canonical(record)))
                self.bump(db)
                return dict(status='PUBLISHED', record=record)
            require(version == next_version,'revision must increment current sequence; old events cannot overwrite newer records')
            record['version'] = version
            if payload.get('revoked') is True:record['status']='REVOKED'
            result = self._stage_evidence(db,kind,sequence,record)
            if payload.get('publish_now') is True:
                self.allow(actor, 'publish', db=db)
                record.update(published_by=actor, published_at=now,
                              publication_reason=payload.get('publication_reason') or record.get('reason') or record.get('verification_basis'))
                db.execute('UPDATE evidence SET published=1,body=? WHERE kind=? AND sequence=? AND version=?',
                           (canonical(record),kind,sequence,version))
                db.execute("UPDATE outbox SET status='DELIVERED',attempts=attempts+1 WHERE id=?", (result['outbox_id'],))
                self.bump(db)
                result.update(status='PUBLISHED', record=record)
            return result
        return operation(db) if db is not None else self.mutate(action,payload,actor,operation)

    # 撤销指定证据并记录依据。在 workflow_routes 中注册为路由目标。
    def revoke_evidence(self, payload, actor):
        kind = payload.get('kind')
        require(kind in ('feedback', 'fulfillment'), '请选择证据类型')
        action = 'feedback' if kind == 'feedback' else 'review'

        # 在数据库事务内撤销指定证据并记录依据。供 revoke_evidence 在写事务中执行。
        def operation(db):
            sequence = text(payload, 'sequence', 500)
            reason = text(payload, 'reason', 2000)
            row = db.execute('SELECT body,version FROM evidence WHERE kind=? AND sequence=? '
                             'ORDER BY version DESC LIMIT 1', (kind, sequence)).fetchone()
            require(row is not None, '找不到要撤销的证据')
            if row['version'] != payload.get('expected_version'):
                raise WorkflowError('VERSION_CONFLICT', '证据已更新，请查看最新版本')
            current = json.loads(row['body'])
            require(current['status'] != 'REVOKED', '最新版本已撤销')
            now = self.now()
            record = dict(current, version=row['version']+1, status='REVOKED', recorded_by=actor,
                          recorded_at=now, revoked_by=actor, revoked_at=now, revocation_reason=reason)
            record.pop('effective_on_save', None)
            return self._stage_evidence(db, kind, sequence, record)
        return self.mutate(action, payload, actor, operation)


    # 发布核对过的待处理证据并推进站点版本。在 workflow_routes 中注册为路由目标。
    def publish(self,payload,actor):
        # 在数据库事务内发布核对过的待处理证据并推进站点版本。供 publish 在写事务中执行。
        def operation(db):
            reason = text(payload, 'reason', 2000, optional=True)
            published_at = self.now()
            rows=db.execute("SELECT * FROM outbox WHERE kind='EVIDENCE' AND status='PENDING' ORDER BY rowid").fetchall()
            if 'expected_evidence' in payload:
                expected = payload['expected_evidence']
                require(isinstance(expected,list), '请重新读取待发布证据')
                actual = [json.loads(row['body']) for row in rows]
                if sorted(map(canonical,expected)) != sorted(map(canonical,actual)):
                    raise WorkflowError('VERSION_CONFLICT','待发布证据已变化，请刷新并重新核对发布范围')
            for row in rows:
                key=json.loads(row['body']);e=db.execute('SELECT body FROM evidence WHERE kind=? AND sequence=? AND version=?',(key['kind'],key['sequence'],key['version'])).fetchone()
                record=json.loads(e['body']);record.update(recorded_at=published_at,
                    published_by=actor,published_at=published_at,publication_reason=reason)
                db.execute('UPDATE evidence SET published=1,body=? WHERE kind=? AND sequence=? AND version=?',(canonical(record),key['kind'],key['sequence'],key['version']))
                db.execute("UPDATE outbox SET status='DELIVERED',attempts=attempts+1 WHERE id=?",(row['id'],))
            if rows:self.bump(db)
            return dict(status='PUBLISHED',count=len(rows))
        return self.mutate('publish',payload,actor,operation)


    # 取出指定任务的当前匹配输入并重新计算和保存结果。供 _run_task_automation 调用。
    def recompute(self,payload,actor):
        self.allow(actor,'read')
        with self.connect() as db:revision,snapshot,now=self.context(db)
        entry=next((e for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==payload['task_id']),None)
        require(entry is not None,'unknown task')
        result=self.runs.save(entry['fit_input'])
        return dict(revision=revision,result=result)


