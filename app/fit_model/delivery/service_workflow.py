"""ServiceMixin: isolated workflow responsibility; writes use the shared transaction boundary."""
from datetime import timedelta
import json
from uuid import uuid4
from ..matching.engine import InputError, canonical, timestamp, task_issues
from ..planner.scheduling import activities, availability_covers, interval, require, validate
from ..planner.dispatch import check_dispatch_state, position_check
from ..core.workflow_contracts import WorkflowError
from ..web.public_errors import ServiceValidationError, service_start_message


class ServiceMixin:
    # 汇总服务记录及其历史事件。供 inspect 调用。
    def service_history(self, db):
        services = {row['id']: dict(json.loads(row['body']), execution_events=[])
                    for row in db.execute('SELECT id,body FROM services ORDER BY rowid')}
        for row in db.execute('SELECT service_id,body FROM service_events ORDER BY rowid'):
            event = json.loads(row['body'])
            service = services.get(row['service_id'])
            if service is not None and event.get('type') in ('START', 'PAUSE', 'RESUME', 'FINISH', 'EXCEPTION'):
                service['execution_events'].append({
                    key: event[key] for key in ('event_id', 'type', 'actor', 'occurred_at', 'recorded_at',
                                                'service_version', 'facts', 'responsible_person') if key in event
                })
        return list(services.values())

    # 核验并更新护工当前调度位置与可用状态。在 workflow_routes 中注册为路由目标。
    def update_dispatch(self,payload,actor):
        """Record an attested location/departure; never infer a departure from a plan."""
        # 在数据库事务内核验并更新护工当前调度位置与可用状态。供 update_dispatch 在写事务中执行。
        def operation(db):
            revision,snapshot=self.state(db)
            if payload.get('expected_revision')!=revision:raise WorkflowError('VERSION_CONFLICT','人员或位置资料已更新，请刷新后重试')
            wid=payload.get('worker_id');worker=snapshot['workers'].get(wid)
            require(worker is not None,'请选择已审核的护理人员')
            require(payload.get('verified') is True,'请核实实际位置或实际出发事实')
            require(payload.get('status') in ('AT_LOCATION','IN_TRANSIT'),'请选择在某地点或已经出发在途')
            for key in ('location','observed_at','available_at','evidence_ref'):
                require(isinstance(payload.get(key),str) and 0<len(payload[key].strip())<=300,'请填写有效的 '+key)
            now=timestamp(self.now());observed=timestamp(payload['observed_at'])
            require(observed<=now,'位置或出发事实不能发生在未来')
            old=worker.get('dispatch_state')
            require(not old or timestamp(old['observed_at'])<=observed,'不能用较早的位置覆盖更新的记录')
            for row in db.execute("SELECT body FROM assignments WHERE status IN ('IN_PROGRESS','PAUSED')"):
                require(wid not in {a['worker_id'] for a in activities(json.loads(row['body']))},'该人员仍在服务中，请先记录实际结束')
            record=dict(status=payload['status'],location=payload['location'].strip(),observed_at=observed.isoformat(),
                        available_at=timestamp(payload['available_at']).isoformat(),evidence_ref=payload['evidence_ref'].strip(),
                        confirmed_by=actor,recorded_at=self.now(),version=(old or {}).get('version',0)+1)
            if record['status']=='IN_TRANSIT':
                record['destination']=payload.get('destination')
                require(timestamp(record['available_at'])>now,'请填写晚于当前时间的预计到达时间')
            check_dispatch_state(record)
            worker['dispatch_state']=record
            db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),));self.bump(db)
            return dict(status='SAVED',worker_id=wid,dispatch_state=record,revision=revision+1)
        return self.mutate('dispatch',payload,actor,operation)


    # 依据实际服务事件更新参与人员的位置和可用时间。供 event.operation 调用。
    def service_position(self,db,snapshot,assignment,when,available,status,actor,evidence):
        for participant in activities(assignment):
            worker=snapshot['workers'][participant['worker_id']];old=worker.get('dispatch_state',{})
            if old and timestamp(old['observed_at'])>timestamp(when):continue
            worker['dispatch_state']=dict(status=status,location=assignment['location'],observed_at=when,available_at=available,
                confirmed_by=actor,evidence_ref=evidence,recorded_at=self.now(),version=old.get('version',0)+1)
        db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1',(canonical(snapshot),))


    # 按事件类型检查正式安排、人员和版本，登记服务开始、完工或异常。护工开始或结束服务时，由 do_POST 经 workflow_routes 分发到此处。
    def event(self,payload,actor):
        # 在数据库事务内按事件类型检查正式安排、人员和版本，登记服务开始、完工或异常。供 event 在写事务中执行。
        def operation(db):
            now=self.now();when=timestamp(payload['occurred_at'])
            require(when<=timestamp(now),'future service event')
            row=db.execute('SELECT * FROM assignments WHERE id=?',(payload['assignment_id'],)).fetchone()
            require(row is not None,'unknown assignment')
            a=json.loads(row['body'])
            account=self.account(actor)
            caregiver=bool(account and account['role']=='CAREGIVER')
            if caregiver:
                if not any(r['worker_id']==account['worker_id'] for r in a['roles']):
                    raise WorkflowError('FORBIDDEN','只能记录本人执行的服务',403)
                require(payload.get('type') in ('START','FINISH'),'护工只能开始服务或提交完工')
            service=db.execute('SELECT * FROM services WHERE assignment_id=?',(row['id'],)).fetchone()
            version=service['version'] if service else 0
            if payload.get('expected_version')!=version:raise WorkflowError('VERSION_CONFLICT','service version changed')
            current=service['status'] if service else 'NOT_STARTED'
            kind=payload['type']; sid=service['id'] if service else 'service-'+uuid4().hex
            body=json.loads(service['body']) if service else dict(service_id=sid,assignment_id=row['id'],task_id=a['task_id'],plan_version=a['plan_version'])
            if service and payload['type']!='EXCEPTION':require(when>=timestamp(body['last_occurred_at']),'out-of-order service transition; record an exception instead')
            if kind=='START':
                require(current=='NOT_STARTED' and row['status']=='COMMITTED','service cannot start in current state')
                require(when>=timestamp(a['start']),'early service start requires a newly confirmed plan')
                people={x['worker_id'] for x in activities(a)}
                for active in db.execute("SELECT body FROM assignments WHERE status IN ('IN_PROGRESS','PAUSED')"):
                    require(not people.intersection(x['worker_id'] for x in activities(json.loads(active['body']))),'assigned personnel are still in another unfinished service')
                _,snapshot,now_s=self.context(db)
                entry=next(e for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==a['task_id'])
                task=entry['fit_input']['task'];workers={w['worker_id']:w for w in entry['fit_input']['workers']};roles={r['role_id']:r for r in task['roles']}
                # Keep the agreed plan immutable; reserve the complete duration from
                # the observed arrival and check the resulting real resource usage.
                expected_end=when+timedelta(minutes=task['duration_minutes'])
                observed=dict(a,start=payload['occurred_at'],end=expected_end.isoformat())
                # Validate admission at current time but allow the observed start up to now.
                check_time=min(timestamp(now_s),when).isoformat()
                others=self.locked(db,[row['id']])
                for participant in activities(a):
                    wid=participant['worker_id'];resource=snapshot['workers'][wid]
                    known=[dict(x,external=True) for x in resource['ledger']]+[x for other in others for x in activities(other) if x['worker_id']==wid]
                    arrival=position_check(snapshot,wid,resource,known,a['location'],when,when,observed_arrival=True)
                    if arrival['status']!='PASS':
                        raise ServiceValidationError('实际到场时间与已知位置或在途时间不符：'+canonical(arrival), '填写的到场时间与已知位置或路程不符，请核对真实到场时间；如需协助，请联系站点管理员。')
                report=validate(snapshot,[observed],others,check_time,check_positions=False)
                if not report['valid']:
                    failures=[c for c in report['checks'] if c['status']=='FAIL']
                    raise ServiceValidationError('actual service interval requires review or future replan: '+canonical(failures), service_start_message(failures))
                # A second current-time check prevents late backdating from bypassing a revocation.
                from ..planner.scheduling import admission_through, supervisor_ok
                require(all(admission_through(workers[r['worker_id']],task,roles[r['role_id']],when,expected_end,timestamp(now_s)) for r in a['roles']),'pre-service validation failed')
                require(all(supervisor_ok(snapshot,s['supervisor_id'],task,roles[s['role_id']],when,expected_end,timestamp(now_s)) for s in a['supervision']),'supervision currently invalid')
                if not caregiver:
                    require(payload.get('actual_roles')==a['roles'] and payload.get('actual_supervision')==a['supervision'],'actual personnel must match; record unapproved changes as EXCEPTION')
                body.update(actual_roles=a['roles'],actual_supervision=a['supervision'],started_at=payload['occurred_at'],expected_end=expected_end.isoformat(),task=task,items=[])
                a.update(actual_start=payload['occurred_at'],expected_actual_end=expected_end.isoformat())
                db.execute('UPDATE assignments SET body=? WHERE id=?',(canonical(a),row['id']))
                self.service_position(db,snapshot,a,payload['occurred_at'],expected_end.isoformat(),'SERVING',actor,payload['event_id'])
                target='IN_PROGRESS'
            elif kind in ('PAUSE','RESUME'):
                require(current==('IN_PROGRESS' if kind=='PAUSE' else 'PAUSED'),'invalid pause/resume transition')
                if kind=='RESUME':
                    from ..planner.scheduling import admission_through, supervisor_ok
                    _,snapshot,current_time=self.context(db)
                    task_entry=next(e for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==a['task_id'])
                    task=task_entry['fit_input']['task'];workers={w['worker_id']:w for w in task_entry['fit_input']['workers']};roles={r['role_id']:r for r in task['roles']}
                    require(task['plan_version']==a['plan_version'] and not task_issues(task),'plan changed during pause')
                    resume_time=timestamp(current_time);end=timestamp(a.get('expected_actual_end',a['end']))
                    require(resume_time<end and all(r['worker_id'] in workers and r['role_id'] in roles and admission_through(workers[r['worker_id']],task,roles[r['role_id']],resume_time,end,resume_time) for r in a['roles']),'resume requires current authorization and consent')
                    require(all(supervisor_ok(snapshot,x['supervisor_id'],task,roles[x['role_id']],resume_time,end,resume_time) for x in a['supervision']),'resume supervision not available')
                target='PAUSED' if kind=='PAUSE' else 'IN_PROGRESS'
            elif kind=='FINISH':
                require(current in ('IN_PROGRESS','PAUSED'),'service has not started')
                require(payload.get('completion') in ('COMPLETE','PARTIAL','NOT_COMPLETED'),'completion state required')
                require(isinstance(payload.get('items'),list) and all(isinstance(i,str) and i.strip() for i in payload['items']),'请逐项填写实际完成项目')
                if caregiver:
                    items=payload['items'];planned=body['task']['items']
                    require(len(items)==len(set(items)) and set(items)<=set(planned),'实际项目必须来自本次服务计划')
                    require(payload['completion']!='COMPLETE' or set(items)==set(planned),'全部完成须逐项确认全部服务内容')
                    require(payload['completion']!='NOT_COMPLETED' or not items,'未完成时不能勾选已完成项目')
                    require(payload['completion']!='PARTIAL' or bool(items),'部分完成须勾选实际完成的项目')
                    require(payload['completion']=='COMPLETE' or (isinstance(payload.get('note'),str) and 0<len(payload['note'].strip())<=2000),'请说明未全部完成的原因')
                require(caregiver or payload.get('evidence_ref'),'completion facts required')
                body.update(ended_at=payload['occurred_at'],completion=payload['completion'],items=payload['items'],completion_evidence=payload.get('evidence_ref') or payload['event_id'],submitted_by=actor,completion_note=payload.get('note',''))
                a.update(actual_start=body['started_at'],actual_end=payload['occurred_at'],actual=True)
                require(timestamp(a['actual_end'])>timestamp(a['actual_start']),'service duration must be positive')
                db.execute('UPDATE assignments SET body=? WHERE id=?',(canonical(a),row['id']))
                # An observed overrun must remain a fact. Surface resulting resource
                # conflicts rather than discarding the finish or silently moving work.
                _,snapshot,current_time=self.context(db)
                self.service_position(db,snapshot,a,payload['occurred_at'],payload['occurred_at'],'AT_LOCATION',actor,payload['event_id'])
                report=validate(snapshot,[],self.locked(db),current_time)
                low,high=interval(body['task']['time_window'])
                actual_start,actual_end=timestamp(a['actual_start']),timestamp(a['actual_end'])
                report['checks'].append(dict(code='ACTUAL_TIME_WINDOW',status='PASS' if low<=actual_start<actual_end<=high else 'FAIL',detail=a['task_id']))
                for participant in activities(a):
                    windows=snapshot['workers'].get(participant['worker_id'],{}).get('availability')
                    covered=availability_covers(windows,actual_start,actual_end)
                    report['checks'].append(dict(code='ACTUAL_AVAILABILITY',status='PASS' if covered else 'FAIL',detail=participant['worker_id']))
                failures=[c for c in report['checks'] if c['status']=='FAIL']
                body.update(resource_review_required=bool(failures),resource_validation=dict(valid=not failures,checks=failures))
                needs_review=bool(failures) or payload['completion']!='COMPLETE' or set(payload['items'])!=set(body['task']['items']) or bool(body.get('exceptions'))
                body['closure_status']='NEEDS_REVIEW' if needs_review else 'PENDING_CONFIRMATION'
                self.enqueue(db,'NOTICE',dict(service_id=sid,assignment_id=row['id'],message='服务已结束，等待核实处理' if needs_review else '护工已提交完工，等待老人或有效代理确认'))
                if failures:self.enqueue(db,'NOTICE',dict(assignment_id=row['id'],message='实际服务时间造成资源或服务窗口冲突，须复核后续安排',checks=failures))
                target='COMPLETED'
            elif kind=='EXCEPTION':
                require(payload.get('facts') and payload.get('responsible_person'),'facts and responsible person required')
                target=current;body.setdefault('exceptions',[]).append(dict(event_id=payload['event_id'],facts=payload['facts'],responsible_person=payload['responsible_person']))
                if current=='COMPLETED' and body.get('closure_status')=='PENDING_CONFIRMATION':
                    body['closure_status']='NEEDS_REVIEW'
                if 'task' not in body:
                    _,snap=self.state(db);body['task']=next(e['fit_input']['task'] for e in snap['tasks'] if e['fit_input']['task']['task_id']==a['task_id'])
            else:raise InputError('unsupported service event type')
            latest_time=max(when,timestamp(body.get('last_occurred_at',payload['occurred_at'])))
            body.update(last_occurred_at=latest_time.isoformat(),version=version+1,status=target)
            db.execute('INSERT OR REPLACE INTO services VALUES(?,?,?,?,?)',(sid,row['id'],target,version+1,canonical(body)))
            db.execute('INSERT INTO service_events VALUES(?,?,?)',
                       (payload['event_id'],sid,canonical(dict(payload,recorded_at=now,actor=actor,
                                                             service_version=version+1))))
            if kind!='EXCEPTION':
                db.execute('UPDATE assignments SET status=? WHERE id=?',(target,row['id']))
            self.bump(db)
            return body
        return self.mutate('event',payload,actor,operation,'event_id')


