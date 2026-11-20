"""Form-based intake and explicit, transactional review into the scheduling snapshot."""
from copy import deepcopy
import json
import re
import base64
from hashlib import sha256
from uuid import uuid4

from .engine import InputError, canonical, evaluate, timestamp, valid
from .languages import basic_language, normalize_languages, split_requirements
from .scheduling import check_snapshot, interval, require
from .workflow_contracts import WorkflowError
from .intake_preferences import reviewed_traits, reviewed_preferences, automatic_preferences
from .care_skills import INDIVIDUAL_SKILLS, SKILL_GROUPS, SKILLS, item_requirements, profile_skill_value

SERVICE_TYPES = {'LIFE_CARE', 'COMPANIONSHIP', 'MOBILITY_ASSISTANCE'}
# Open-ended intake validity, using a timestamp compatible with evidence consumers.
PERMANENT_VALID_UNTIL = '9999-12-31T23:59:59+00:00'


def text(data, key, limit=500, optional=False):
    value = data.get(key, '')
    require(isinstance(value, str) and len(value) <= limit, f'{key} 格式或长度不正确')
    value = value.strip()
    require(optional or value, f'请填写 {key}')
    return value


def integer(data, key, minimum=1, maximum=10080):
    value = data.get(key)
    require(type(value) is int and minimum <= value <= maximum, f'{key} 数值不正确')
    return value


def lines(data, key, optional=False):
    values = data.get(key, [])
    require(isinstance(values, list) and len(values) <= 30, f'{key} 必须为列表')
    require(all(isinstance(v, str) and v.strip() and len(v) <= 300 for v in values), f'{key} 内容不正确')
    require(optional or values, f'请填写 {key}')
    return list(dict.fromkeys(v.strip() for v in values))


def evidence(now, until, ref, **kwargs):
    return dict(status='VERIFIED', version=1, occurred_at=now, recorded_at=now,
                valid_from=now, valid_until=until, evidence_ref=ref, **kwargs)


def reviewed_care_skills(data, payload, prior, now, until, ref):
    groups = lines(payload, 'confirmed_skill_groups', optional=True) if 'confirmed_skill_groups' in payload else prior.get('groups', [])
    individual = lines(payload, 'confirmed_individual_skills', optional=True) if 'confirmed_individual_skills' in payload else prior.get('individual', [])
    exclusions = lines(payload, 'reviewed_skill_exclusions', optional=True) if 'reviewed_skill_exclusions' in payload else prior.get('reviewer_exclusions', [])
    require(set(groups) <= SKILL_GROUPS.keys(), '请选择有效的常规技能组')
    require(set(individual) <= set(INDIVIDUAL_SKILLS), '请选择有效的单项技能')
    require(set(exclusions) <= SKILLS, '请从清单中选择不能做或不接的服务')
    unavailable = set(exclusions) | set(data.get('skill_exclusions', []))
    confirmed = {skill for group in groups for skill in SKILL_GROUPS[group]} | set(individual)
    if 'confirmed_skill_groups' not in payload and 'confirmed_individual_skills' not in payload:
        confirmed = set(prior.get('confirmed', []))
    return evidence(now, until, ref, groups=groups, individual=individual, reviewer_exclusions=exclusions,
                    excluded=sorted(unavailable), confirmed=sorted(confirmed))


class IntakeMixin:
    def _upgrade_language_flow(self,db):
        """Reuse original approved language records, preserving applications and reviews."""
        row=db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
        if not row:return
        snapshot=json.loads(row['snapshot']);before=canonical(snapshot)
        approved_tasks={r['entity_id'] for r in (json.loads(row['body']) for row in db.execute("SELECT body FROM intake_submissions WHERE kind='TASK' AND status='APPROVED'"))}
        profiles={}
        for row_profile in db.execute('SELECT body FROM worker_profile_versions ORDER BY version'):
            record=json.loads(row_profile['body']);wid=record.get('entity_id')
            if record.get('status')!='APPROVED' or wid not in snapshot['workers']:continue
            if record.get('worker_evidence',{}).get('version')!=snapshot['workers'][wid]['version']:continue
            languages=record.get('data',{}).get('languages')
            if not isinstance(languages,list) or any(not isinstance(value,str) or not value.strip() for value in languages):continue
            reviews=[review for review in record.get('reviews',[]) if review.get('decision')=='APPROVE'
                     and review.get('review_mode')!='SKILLS_ONLY']
            if not reviews:continue
            review=reviews[-1]
            if not review.get('evidence_ref') or not review.get('reviewed_at') or not review.get('valid_until'):continue
            try:timestamp(review['reviewed_at']);timestamp(review['valid_until'])
            except InputError:continue
            profiles[wid]=evidence(review['reviewed_at'],review['valid_until'],review['evidence_ref'],worker_id=wid,
                values=normalize_languages(languages),source='REVIEWED_WORKER_PROFILE',source_submission_id=record['submission_id'],
                source_profile_version=record['version'],reviewed_by=review.get('reviewed_by'))
        updated_workers=[];updated_roles=[]
        for wid,language in profiles.items():
            if 'language_evidence' not in snapshot['workers'][wid]:
                snapshot['workers'][wid]['language_evidence']=deepcopy(language);updated_workers.append(wid)
        for entry in snapshot['tasks']:
            task=entry['fit_input']['task']
            if task['task_id'] not in approved_tasks or task.get('admission_policy')!='REVIEWED_PROFILE':continue
            for worker in entry['fit_input']['workers']:
                language=snapshot['workers'].get(worker['worker_id'],{}).get('language_evidence')
                if language is not None and 'language_evidence' not in worker:worker['language_evidence']=deepcopy(language)
            for role in task['roles']:
                legacy=[(value,basic_language(value)) for value in role['professional_requirements'] if basic_language(value)]
                if not legacy:continue
                professional,languages=split_requirements(role['professional_requirements'],role.get('language_requirements',[]))
                role['professional_requirements']=professional;role['language_requirements']=languages
                updated_roles.append(dict(task_id=task['task_id'],role_id=role['role_id'],languages=languages))
                for worker in entry['fit_input']['workers']:
                    facts=worker.get('admission',{}).get(role['role_id'],{})
                    for old,new in legacy:
                        record=facts.get('professional',{}).get(old)
                        if isinstance(record,dict):
                            existing=facts.setdefault('language',{}).get(new)
                            if existing is None or record.get('value') is False:facts['language'][new]=deepcopy(record)
        if canonical(snapshot)!=before:
            self._save_intake_snapshot(db,snapshot,row['revision'])
            self.audit(db,'system','upgrade_language_matching',dict(policy='REVIEWED_LANGUAGE_V1',workers=updated_workers,roles=updated_roles,
                       source='original approved worker-profile versions and task requirements'))

    def _upgrade_admission_flow(self, db):
        """Upgrade existing approved intake records without re-review or consent."""
        row = db.execute('SELECT revision,snapshot FROM workflow_state WHERE id=1').fetchone()
        if not row:return
        snapshot = json.loads(row['snapshot']); before = canonical(snapshot)
        records = [json.loads(r['body']) for r in db.execute('SELECT body FROM intake_submissions')]
        tasks = {r['entity_id']:r for r in records if r['kind']=='TASK' and r['status']=='APPROVED'}
        # An edited profile can be pending; only the last approved version is reusable.
        profiles = {}
        for r in db.execute('SELECT body FROM worker_profile_versions ORDER BY version'):
            record = json.loads(r['body'])
            if record['status']=='APPROVED':profiles[record['entity_id']]=record
        for entry in snapshot['tasks']:
            task = entry['fit_input']['task']; original = tasks.get(task['task_id'])
            if original and len(task['roles'])==1 and task['roles'][0]['role_id']=='care':
                task['admission_policy']='REVIEWED_PROFILE'
            for worker in entry['fit_input']['workers']:
                record = profiles.get(worker['worker_id'])
                if not record or 'reviewed_profile' in worker:continue
                source = record.get('worker_evidence', {})
                if source.get('version') != snapshot['workers'].get(worker['worker_id'],{}).get('version'):continue
                if source.get('reviewed_profile'):
                    worker['reviewed_profile'] = deepcopy(source['reviewed_profile'])
                    continue
                reviews = [r for r in record.get('reviews',[]) if r['decision']=='APPROVE' and r.get('review_mode')!='SKILLS_ONLY']
                if not reviews:continue
                review = reviews[-1]
                worker['reviewed_profile']=evidence(review['reviewed_at'],review['valid_until'],review['evidence_ref'],
                    worker_id=worker['worker_id'],skills=record['data']['skills'])
        if canonical(snapshot)!=before:
            self._save_intake_snapshot(db,snapshot,row['revision'])
            self.audit(db,'system','upgrade_admission_flow',dict(policy='REVIEWED_PROFILE'))

    def upload_certificate(self, payload, actor):
        name = text(payload, 'name', 120)
        encoded = text(payload, 'content', 1_400_000)
        try:
            content = base64.b64decode(encoded, validate=True)
        except ValueError:
            require(False, '证书照片内容无效')
        require(0 < len(content) <= 1_000_000, '每张证书照片不能超过 1 MB')
        mime = ('image/png' if content.startswith(b'\x89PNG\r\n\x1a\n') else
                'image/jpeg' if content.startswith(b'\xff\xd8\xff') else
                'image/webp' if content.startswith(b'RIFF') and content[8:12] == b'WEBP' else None)
        require(mime is not None, '仅支持 JPG、PNG、WebP 证书照片')
        photo_id = sha256(content).hexdigest()
        def operation(db):
            db.execute('INSERT OR IGNORE INTO worker_certificates VALUES(?,?,?,?)', (photo_id, mime, content, self.now()))
            db.execute('INSERT OR IGNORE INTO worker_certificate_owners VALUES(?,?)',(photo_id,actor))
            return dict(id=photo_id, name=name, url='/intake/certificates/'+photo_id)
        return self.mutate('intake_submit', dict(request_id=payload.get('request_id'), photo_id=photo_id, name=name), actor, operation)

    def certificate(self, photo_id, actor):
        self.allow(actor, 'read')
        with self.connect() as db:
            account=self.account(actor)
            if account and account['role']=='CAREGIVER':
                owned=db.execute('SELECT 1 FROM worker_certificate_owners WHERE photo_id=? AND account_id=?',(photo_id,actor)).fetchone()
                records=[json.loads(r['body']) for r in db.execute('SELECT body FROM worker_profile_versions')]
                if not owned and not any(r['entity_id']==account['worker_id'] and any(p['id']==photo_id for p in r['data'].get('certificate_photos',[])) for r in records):return None
            row = db.execute('SELECT mime,content FROM worker_certificates WHERE id=?', (photo_id,)).fetchone()
            return (row['content'], row['mime']) if row else None

    def profile_history(self, sid, actor):
        self.allow(actor, 'read')
        with self.connect() as db:
            self.check_profile_owner(db,actor,sid)
            return [json.loads(row['body']) for row in db.execute('SELECT body FROM worker_profile_versions WHERE submission_id=? ORDER BY version DESC', (sid,))]

    def submit_intake(self, payload, actor, kind, *, db=None, elder_id=None, agent_origin=None):
        require(kind in ('WORKER', 'TASK'), '无效的登记类型')
        data = payload.get('data')
        require(isinstance(data, dict), '请填写登记资料')
        require(data.get('declaration') is True, '请确认提交资料真实且已获得必要授权')
        clean = dict(phone=text(data, 'phone', 40), notes=text(data, 'notes', 2000, True), declaration=True)
        if kind == 'WORKER':
            clean.update(name=text(data, 'name', 80), base_location=text(data, 'base_location', 300),
                         skills=lines(data, 'skills', optional=True))
            clean['skill_exclusions'] = lines(data, 'skill_exclusions', optional=True)
            require(set(clean['skill_exclusions']) <= SKILLS, '请从清单中选择不能做或不接的服务')
            require(re.fullmatch(r'1[3-9][0-9]{9}', clean['phone']) is not None, '联系电话须为 11 位大陆手机号码（以 13–19 开头）')
            clean.update(gender=text(data, 'gender', 20), address_type=text(data, 'address_type', 20),
                         experience_years=integer(data, 'experience_years', 0, 80), languages=lines(data, 'languages'),
                         personality=text(data, 'personality', 1000), habits=text(data, 'habits', 1000))
            require(clean['gender'] in ('男', '女', '不便透露'), '请选择性别')
            require(clean['address_type'] in ('HOME', 'INSTITUTION'), '请选择家庭住址或工作机构地址')
            for key,limit in [('organization',120), ('skill_details',1000), ('service_preferences',1000),
                              ('emergency_name',80), ('emergency_phone',40)]:
                clean[key] = text(data, key, limit, True)
            require(clean['address_type'] != 'INSTITUTION' or clean['organization'], '使用工作机构地址时请填写机构名称')
            require(bool(clean['emergency_name']) == bool(clean['emergency_phone']), '紧急联系人姓名与电话请一起填写')
            require(not clean['emergency_phone'] or re.fullmatch(r'1[3-9][0-9]{9}', clean['emergency_phone']), '紧急联系人电话须为 11 位大陆手机号码')
            photos = data.get('certificate_photos', [])
            require(isinstance(photos, list) and len(photos) <= 3, '最多上传 3 张证书照片')
            clean['certificate_photos'] = []
            for photo in photos:
                require(isinstance(photo, dict), '照片资料格式无效')
                pid = text(photo, 'id', 64)
                require(re.fullmatch('[a-f0-9]{64}', pid), '照片编号无效')
                clean['certificate_photos'].append(dict(id=pid, name=text(photo, 'name', 120), url='/intake/certificates/'+pid))
            require(set(clean['skills']) <= SERVICE_TYPES, '服务能力类型不支持')
            windows = data.get('availability', [])
            require(isinstance(windows, list) and len(windows) <= 30, '可服务时段格式不正确')
            clean['availability'] = []
            for window in windows:
                start, end = interval(window)
                require(start >= timestamp(self.now()), '可服务时段不能早于当前时间')
                clean['availability'].append(dict(start=start.isoformat(), end=end.isoformat(), start_location=clean['base_location'], end_location=clean['base_location']))
            spans = sorted(interval(w) for w in clean['availability'])
            require(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])), '可服务时段不能重叠')
            cert = data.get('qualification')
            require(cert is None or isinstance(cert, dict), '资质格式不正确')
            if cert:
                occupation = text(cert, 'occupation', 80)
                require(occupation in ('养老护理员', '长期照护师'), '资质职业不支持')
                level = integer(cert, 'level', 1 if occupation == '养老护理员' else 3, 5)
                clean['qualification'] = dict(occupation=occupation, level=level, number=text(cert, 'number', 120))
            else:
                clean['qualification'] = None
        else:
            clean.update(elder_name=text(data, 'elder_name', 80), contact_name=text(data, 'contact_name', 80),
                         submitted_by=text(data, 'submitted_by', 20), relationship=text(data, 'relationship', 80, True),
                         location=text(data, 'location', 300), service_type=text(data, 'service_type', 40),
                         items=lines(data, 'items'), duration_minutes=integer(data, 'duration_minutes', 15, 1440))
            require(clean['submitted_by'] in ('SELF', 'FAMILY'), '请选择提交人身份')
            require(clean['submitted_by'] != 'FAMILY' or clean['relationship'], '家属提交时请填写与老人的关系')
            require(clean['service_type'] in SERVICE_TYPES, '服务类型不支持')
            if agent_origin is not None or data.get('skill_matching') is True:
                clean['skill_matching'] = True
            start, end = interval(data)
            require(start > timestamp(self.now()), '服务时间必须晚于当前时间')
            require((end-start).total_seconds() >= clean['duration_minutes']*60, '服务时间窗口短于服务时长')
            clean.update(start=start.isoformat(), end=end.isoformat())

        def operation(db):
            account=self.account(actor)
            if account and account['role']=='FAMILY':
                require(kind=='TASK','老人及家属账号只能提交护理需求')
                if payload.get('submission_id') and agent_origin is None:
                    row=db.execute('SELECT body FROM intake_submissions WHERE id=?',(payload['submission_id'],)).fetchone()
                    if not row or json.loads(row['body']).get('owner_account_id')!=actor:
                        raise WorkflowError('FORBIDDEN','只能修改自己提交的护理需求',403)
            if account and account['role']=='CAREGIVER':
                require(kind=='WORKER','护工账号只能维护本人档案')
                if payload.get('submission_id'):self.check_profile_owner(db,actor,payload['submission_id'])
                else:require(not db.execute("SELECT 1 FROM intake_submissions WHERE kind='WORKER' AND json_extract(body,'$.entity_id')=?",(account['worker_id'],)).fetchone(),'已有个人档案，请修改原档案')
            if kind == 'WORKER':
                for photo in clean['certificate_photos']:
                    require(db.execute('SELECT id FROM worker_certificates WHERE id=?', (photo['id'],)).fetchone() is not None, '证书照片不存在，请重新上传')
                    if account and account['role']=='CAREGIVER':require(self.certificate(photo['id'],actor) is not None,'不能使用其他人员的证书照片')
            sid = payload.get('submission_id')
            if sid:
                old = self._intake_record(db, sid, payload.get('expected_version'))
                require(old['kind'] == kind and (kind == 'WORKER' or old['status'] == 'RETURNED'), '仅退回的需求可以修改后重新提交')
                require(not old.get('agent_origin') or agent_origin is not None,
                        '对话受理的申请请通过需求助手补充，以保留完整来源')
                record = dict(old, data=clean, status='PENDING', version=old['version']+1, updated_at=self.now())
            else:
                record = dict(submission_id='intake-'+uuid4().hex, kind=kind, status='PENDING', version=1,
                              entity_id=('W-' if kind == 'WORKER' else 'T-')+uuid4().hex[:10],
                              submitted_at=self.now(), updated_at=self.now(), data=clean, reviews=[])
                if kind == 'TASK':record['elder_id']=elder_id or 'E-'+uuid4().hex[:10]
                if account and account['role']=='CAREGIVER':record['entity_id']=account['worker_id']
            if account and account['role']=='FAMILY':record['owner_account_id']=actor
            if agent_origin is not None:
                if record.get('agent_origin'):
                    record.setdefault('agent_origin_history',[]).append(record['agent_origin'])
                record['agent_origin']=agent_origin
                record['automatic_preferences']=automatic_preferences(record)
            self._store_intake(db, record)
            return record
        if db is not None:
            # Internal Agent submit shares its audited transaction with this existing intake operation.
            require(kind == 'TASK' and elder_id and agent_origin is not None, '缺少受控对话提交依据')
            return operation(db)
        action='family_submit' if (self.account(actor) or {}).get('role')=='FAMILY' else 'intake_submit'
        return self.mutate(action, payload, actor, operation)

    def delete_returned_task(self, payload, actor):
        sid = text(payload, 'submission_id', 100)
        version = payload.get('expected_version')

        def operation(db):
            row = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'", (sid,)).fetchone()
            if row is None:
                raise WorkflowError('FORBIDDEN', '只能删除自己提交的护理需求', 403)
            record = json.loads(row['body'])
            if record.get('owner_account_id') != actor or record.get('agent_origin'):
                raise WorkflowError('FORBIDDEN', '只能删除自己提交的护理需求', 403)
            if type(version) is not int or version != record['version'] or record['status'] != 'RETURNED':
                raise WorkflowError('VERSION_CONFLICT', '请刷新后选择仍处于已退回状态的需求', 409)
            db.execute('DELETE FROM intake_submissions WHERE id=?', (sid,))
            return dict(submission_id=sid, status='DELETED')

        return self.mutate('family_delete_task', payload, actor, operation)

    def _intake_record(self, db, sid, version):
        row = db.execute('SELECT body FROM intake_submissions WHERE id=?', (sid,)).fetchone()
        require(row is not None, '找不到该申请')
        record = json.loads(row['body'])
        require(type(version) is int and version == record['version'], '申请已更新，请刷新后重新操作')
        return record

    def _store_intake(self, db, record):
        db.execute('INSERT OR REPLACE INTO intake_submissions VALUES(?,?,?,?)',
                   (record['submission_id'], record['kind'], record['status'], canonical(record)))
        if record['kind'] == 'WORKER':
            db.execute('INSERT INTO worker_profile_versions VALUES(?,?,?)', (record['submission_id'], record['version'], canonical(record)))

    def _intake_snapshot(self, db, payload):
        revision, snapshot = self.state(db)
        require(type(payload.get('expected_revision')) is int and payload['expected_revision'] == revision, '站点资料已更新，请刷新后重新操作')
        return revision, snapshot

    def _save_intake_snapshot(self, db, snapshot, revision):
        check_snapshot(snapshot)
        for entry in snapshot['tasks']:evaluate(entry['fit_input'])
        db.execute('UPDATE workflow_state SET snapshot=? WHERE id=1', (canonical(snapshot),))
        self.bump(db)
        active = [r['id'] for r in db.execute("SELECT id FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED')")]
        if active:self.enqueue(db, 'NOTICE', dict(message='资料审核或通勤时间变更后，请复核已有安排', assignment_ids=active))
        return revision+1

    def setup_intake(self, payload, actor):
        require(payload.get('verified') is True, '请先核实并确认站点规则')
        ref = text(payload, 'evidence_ref', 300)
        rules = {key: integer(payload, key, 1 if key in ('grid_minutes', 'max_continuous_minutes') else 0, 1440)
                 for key in ('grid_minutes', 'buffer_minutes', 'rest_minutes', 'max_continuous_minutes')}
        require(type(payload.get('travel_counts_as_work')) is bool, '请确认通勤是否计入工时')
        charge_mode = payload.get('charge_mode', 'DEMO_FREE')
        require(charge_mode in ('DEMO_FREE', 'QUOTE_REQUIRED'), '请选择站点费用规则')
        rules.update(travel_counts_as_work=payload['travel_counts_as_work'], confirmed_by=actor, evidence_ref=ref,
                     charge_mode=charge_mode)
        if payload.get('synthetic_demo') is True:
            rules['synthetic_demo'] = True
        if 'active_task_limit' in payload:
            rules['active_task_limit'] = integer(payload, 'active_task_limit', 1, 100)
        snapshot = dict(site_id=text(payload, 'site_id', 80), rules_version=text(payload, 'rules_version', 80), rules=rules, tasks=[], workers={}, travel={})
        check_snapshot(snapshot)
        def operation(db):
            require(db.execute('SELECT id FROM workflow_state WHERE id=1').fetchone() is None, '站点已经初始化，无需重复设置')
            db.execute('INSERT INTO workflow_state VALUES(1,1,?)', (canonical(snapshot),))
            return dict(status='INITIALIZED', revision=1)
        return self.mutate('intake_review', payload, actor, operation)

    def review_intake(self, payload, actor):
        if payload.get('review_mode') == 'SKILLS_ONLY':
            return self._review_existing_worker_skills(payload, actor)
        decision = payload.get('decision')
        require(decision in ('APPROVE', 'RETURN'), '请选择通过或退回')
        reason = text(payload, 'reason', 2000, optional=decision=='APPROVE') or '同意受理'
        def operation(db):
            record = self._intake_record(db, payload.get('submission_id'), payload.get('expected_version'))
            require(record['status'] == 'PENDING', '该申请已处理，请刷新列表')
            decision_only = record['kind']=='TASK' and payload.get('review_mode')=='DECISION_ONLY'
            effective = payload
            resolution_basis = None
            item_review_basis = None
            if decision_only and decision=='APPROVE':
                from .task_automation import compile_task
                summary=compile_task(record,self.now())
                require(not summary['input_issues'], '任务尚未通过系统校验：'+'；'.join(summary['input_issues']))
                effective=dict(payload, **summary['defaults'], verified_items=record['data']['items'],
                               language_requirements=summary['language_requirements'], professional_requirements=summary['professional_requirements'],
                               evidence_ref='review-'+record['submission_id']+'-'+str(record['version']), requirements_verified=True,
                               requirements_resolution='RESOLVED', expression_mode='SELF')
                if summary['item_review'] or (record['data'].get('skill_matching') and 'item_review_basis' in payload):
                    item_review_basis = text(payload,'item_review_basis',1000)
                    effective['verified_items'] = lines(payload,'verified_items')
                if summary['unresolved_requirements']:
                    require(payload.get('requirements_resolution')=='RESOLVED',
                            '仍有必要条件需要核对，请填写处理结果或退回补充')
                    resolution_basis = text(payload,'requirements_resolution_basis',1000)
                    for key in ('language_requirements','professional_requirements'):
                        if key in payload:
                            effective[key] = list(dict.fromkeys(effective[key]+lines(payload,key,True)))
            review = dict(decision=decision, reason=reason, reviewed_by=actor, reviewed_at=self.now())
            if resolution_basis:
                review.update(requirements_resolution='RESOLVED',requirements_resolution_basis=resolution_basis)
            if item_review_basis:
                review.update(item_review_basis=item_review_basis,verified_items=effective['verified_items'])
            if decision == 'APPROVE':
                revision, snapshot = self._intake_snapshot(db, payload)
                ref = text(effective, 'evidence_ref', 300)
                until = text(payload, 'valid_until', 50, optional=True) or PERMANENT_VALID_UNTIL
                require(timestamp(until) > timestamp(self.now()), '核实有效期必须晚于当前时间')
                require(decision_only or (payload.get('identity_verified') is True and payload.get('details_verified') is True), '请逐项核实身份与提交资料')
                if record['kind'] == 'WORKER':
                    wid = record['entity_id']
                    self._approve_worker(snapshot, record, payload, ref, until)
                    impacts = self._personnel_impacts(db, wid, availability=snapshot['workers'][wid]['availability'],
                                                      valid_until=until)
                    require(not impacts or payload.get('route_affected_for_review') is True,
                            '该人员仍有正式安排，请核对受影响列表并转人工复核')
                    review['affected_assignments'] = impacts
                    self._schedule_personnel_recompute(db, record['worker_evidence'], snapshot['workers'][wid], self.now())
                else:
                    self._approve_task(db, snapshot, record, effective, actor, ref, until)
                    if decision_only:
                        task=snapshot['tasks'][-1]['fit_input']['task']
                        task['review_mode']='DECISION_ONLY'
                        task['request_review']=evidence(self.now(),until,ref,value=True)
                        for role in task['roles']:
                            for requirement in role['preferences']+role['hard_preferences']:
                                requirement['source']='REVIEWED_REQUEST'
                        task['expression']={}  # Actual expression/proxy evidence is collected at arrangement confirmation.
                        record['automation']=dict(status='QUEUED',version=record['version']+1)
                        review['review_mode']='DECISION_ONLY'
                revision = self._save_intake_snapshot(db, snapshot, revision)
                review.update(evidence_ref=ref, valid_until=until, revision=revision)
                record['status'] = 'APPROVED'
            else:
                record['status'] = 'RETURNED'
                origin=record.get('agent_origin') or {}
                if origin.get('session_id'):
                    self._agent_add_message(db,origin['session_id'],'ASSISTANT',
                        '站点暂未通过这次申请。退回原因：'+reason+'。请点击补充原申请，我们会根据这个原因一起修改，再提交审核。')
            record['reviews'].append(review)
            record.update(version=record['version']+1, updated_at=self.now())
            self._store_intake(db, record)
            return record
        result=self.mutate('intake_review', payload, actor, operation)
        if result.get('automation') and result['status']=='APPROVED':
            return self.run_task_automation(dict(submission_id=result['submission_id']),actor)
        return result

    def _review_existing_worker_skills(self, payload, actor):
        def operation(db):
            record = self._intake_record(db, payload.get('submission_id'), payload.get('expected_version'))
            require(record['kind']=='WORKER' and record['status']=='APPROVED', '请选择已通过审核的护理人员档案')
            revision, snapshot = self._intake_snapshot(db, payload)
            wid, now = record['entity_id'], self.now()
            resource = snapshot['workers'].get(wid)
            worker = record.get('worker_evidence', {})
            profile = worker.get('reviewed_profile', {})
            require(resource and worker.get('version') == resource['version'] and profile.get('worker_id') == wid
                    and valid(profile, timestamp(now)), '人员档案审核证据无效或已到期，请先更新档案')
            ref = text(payload, 'evidence_ref', 300)
            require(payload.get('skills_verified') is True, '请确认已核实护工技能，以及哪些服务不能做或不接')
            impacts = self._personnel_impacts(db, wid)
            require(not impacts or payload.get('route_affected_for_review') is True,
                    '该人员仍有正式安排，请核对受影响列表并转人工复核')
            until = profile['valid_until']
            review = reviewed_care_skills(record['data'], payload, profile.get('care_skill_review', {}), now, until, ref)
            profile['care_skill_review'] = review
            resource['version'] += 1
            worker['version'] = resource['version']
            for entry in snapshot['tasks']:
                for candidate in entry['fit_input']['workers']:
                    if candidate['worker_id'] == wid:
                        candidate['reviewed_profile'] = deepcopy(profile)
                        candidate['version'] = max(candidate['version']+1, resource['version'])
                        entry['fit_input']['as_of'] = now
            self._schedule_personnel_recompute(db, worker, resource, now)
            revision = self._save_intake_snapshot(db, snapshot, revision)
            record['reviews'].append(dict(decision='APPROVE', review_mode='SKILLS_ONLY', reason='已更新护工技能，以及不能做或不接的服务',
                reviewed_by=actor, reviewed_at=now, evidence_ref=ref, valid_until=until, revision=revision,
                affected_assignments=impacts))
            record.update(version=record['version']+1, updated_at=now)
            self._store_intake(db, record)
            return record
        return self.mutate('intake_review', payload, actor, operation)

    def _approve_worker(self, snapshot, record, payload, ref, until):
        data, wid = record['data'], record['entity_id']
        require(payload.get('qualification_verified') is True and payload.get('ledger_verified') is True, '请核对护工证书、工作和休息记录')
        require(all(timestamp(w['start']) >= timestamp(self.now()) for w in data['availability']), '可服务时段已过期，请退回更新')
        require(all(timestamp(until) >= timestamp(w['end']) for w in data['availability']), '核实有效期须覆盖全部可服务时段')
        ledger = payload.get('ledger', [])
        require(isinstance(ledger, list) and len(ledger) <= 100, '请检查工作和休息记录的填写格式')
        clean_ledger=[]
        for entry in ledger:
            start,end=interval(entry)
            kind=entry.get('kind')
            require(kind in ('WORK','REST'), '请选择这条记录是工作还是休息')
            clean_ledger.append(dict(activity_id='ledger-'+uuid4().hex,kind=kind,start=start.isoformat(),end=end.isoformat(),location=text(entry,'location',300)))
        version = snapshot['workers'].get(wid, {}).get('version', 0) + 1
        dispatch_state = deepcopy(snapshot['workers'].get(wid, {}).get('dispatch_state'))
        snapshot['workers'][wid] = dict(version=version, name=data['name'], ledger_complete=True,
            daily_limit_minutes=integer(payload, 'daily_limit_minutes', 1, 1440),
            weekly_limit_minutes=integer(payload, 'weekly_limit_minutes'), ledger=clean_ledger,
            supervision_grants=[], availability=deepcopy(data['availability']))
        if dispatch_state is not None:snapshot['workers'][wid]['dispatch_state']=dispatch_state
        worker = dict(worker_id=wid, name=data['name'], version=version, admission={}, certificates=[], traits={})
        cert=data['qualification']; now=self.now()
        worker['traits']=reviewed_traits(payload,now,until,ref,evidence)
        prior = record.get('worker_evidence', {}).get('reviewed_profile', {}).get('care_skill_review', {})
        skill_review = reviewed_care_skills(data, payload, prior, now, until, ref)
        worker['reviewed_profile']=evidence(now,until,ref,worker_id=wid,skills=deepcopy(data['skills']),
                                           care_skill_review=skill_review)
        worker['language_evidence']=evidence(now,until,ref,worker_id=wid,values=normalize_languages(data['languages']),
            source='REVIEWED_WORKER_PROFILE',source_submission_id=record['submission_id'],source_profile_version=record['version']+1)
        snapshot['workers'][wid]['language_evidence']=deepcopy(worker['language_evidence'])
        if cert:worker['certificates']=[evidence(now,until,ref,**cert,roles=['care'])]
        else:worker['no_care_certificate']=evidence(now,until,ref,value=True)
        record['worker_evidence']=deepcopy(worker)
        for entry in snapshot['tasks']:
            previous = next((w for w in entry['fit_input']['workers'] if w['worker_id'] == wid), None)
            replacement = deepcopy(worker)
            if previous:
                replacement['version'] = max(version, previous['version']+1)
                # A routine profile refresh must not erase an explicit restriction.
                for rid,facts in previous.get('admission',{}).items():
                    restrictions={k:deepcopy(v) for k,v in facts.items() if
                        (k=='authorization' and v.get('value')=='DENIED') or
                        (k in ('willingness','elder_acceptance') and v.get('value') is False) or
                        (k=='protection' and v.get('value') is True)}
                    for category in ('capabilities','professional','language'):
                        preserved={k:deepcopy(v) for k,v in facts.get(category,{}).items()
                                   if v.get('value') is False or (category=='capabilities' and
                                       entry['fit_input']['task'].get('skill_matching'))}
                        if preserved:restrictions[category]=preserved
                    if restrictions:replacement['admission'][rid]=restrictions
            entry['fit_input']['workers'] = [w for w in entry['fit_input']['workers'] if w['worker_id'] != wid]
            entry['fit_input']['workers'].append(replacement)
            if wid not in entry['expected_worker_ids']:entry['expected_worker_ids'].append(wid)
            entry['fit_input']['as_of']=now

    def _approve_task(self, db, snapshot, record, payload, actor, ref, until):
        data, tid = record['data'], record['entity_id']; now=self.now()
        require(not any(e['fit_input']['task']['task_id']==tid for e in snapshot['tasks']), '任务编号已存在')
        require(timestamp(data['start']) > timestamp(now), '任务时间已过期，请退回修改')
        require(timestamp(until) >= timestamp(data['end']), '核实有效期须覆盖服务窗口')
        require(payload.get('requirements_verified') is True, '请核实服务项目、特殊需求和执行条件')
        # Older API integrations already attest requirements_verified. The web
        # review also records an explicit resolution for submitted free text.
        require(payload.get('requirements_resolution','RESOLVED')=='RESOLVED', '仍有必要条件无法落实，请退回补充，不能审核通过')
        mode=payload.get('expression_mode');require(mode in ('SELF','PROXY'), '请选择本人表达或有效代理')
        professional,languages=split_requirements(lines(payload,'professional_requirements',True),lines(payload,'language_requirements',True))
        items = lines(payload, 'verified_items')
        item_matching = data.get('skill_matching') is True
        capabilities = list(item_requirements(items)) if item_matching else [data['service_type']]
        role=dict(role_id='care',count=integer(payload,'worker_count',1,5), requirements_confirmed=True,
                  capabilities=capabilities,professional_requirements=professional,language_requirements=languages,
                  allow_supervised=False,preferences=[],hard_preferences=[],preference_collection_status='NOT_COLLECTED')
        task=dict(task_id=tid,plan_version=1,current_plan_version=1,elder_id=record['elder_id'],elder_name=data['elder_name'],
            service_type=data['service_type'],items=items,time_window=dict(start=data['start'],end=data['end']),
            duration_minutes=data['duration_minutes'],location=data['location'],status='CONFIRMED',confirmed_by=actor,confirmed_at=now,
            intake_notes=data['notes'],admission_policy='REVIEWED_PROFILE',expression=evidence(now,until,ref,value='CAN_EXPRESS' if mode=='SELF' else 'CANNOT_EXPRESS'),roles=[role])
        if item_matching:
            task['skill_matching'] = True
        preferred_worker = payload.get('preferred_worker_id')
        if preferred_worker:
            require(isinstance(preferred_worker,str) and preferred_worker in snapshot['workers'] and role['count']==1,
                    '指定人员的软偏好须引用当前站点的一名已核实护工，且适用于单人服务')
            task['preferred_worker_id'] = preferred_worker
            task['preferred_worker_source'] = evidence(now,until,text(payload,'preferred_worker_evidence',500),
                                                       value=preferred_worker)
        if mode=='PROXY':task['proxy']=evidence(now,until,ref,value=True,identity=text(payload,'proxy_identity',120),basis=text(payload,'proxy_basis',500))
        automatic = automatic_preferences(record)
        if any(r.get('kind') in ('HARD', 'UNSPECIFIED') for r in automatic['pending']):
            require(payload.get('requirements_resolution') == 'RESOLVED', '系统发现尚未落实的条件，请补充处理或退回澄清')
        preference_payload = payload
        if 'verified_preferences' not in payload:
            preference_payload = dict(payload, verified_preferences=automatic['choices'], preferences_verified=True)
        role['preferences'],role['hard_preferences']=reviewed_preferences(preference_payload,task,now,until,ref,evidence)
        task['matching_requirement_sources'] = dict(automatic=automatic, mode='MANUAL' if 'verified_preferences' in payload else 'AUTOMATIC')
        if role['preferences'] or role['hard_preferences']:role['preference_collection_status']='COLLECTED'
        task['requirements_resolution']=payload.get('requirements_resolution','RESOLVED')
        workers=[]
        # Copy only general, already evidenced attributes; never copy another task's admission.
        approved={r['entity_id']:r.get('worker_evidence',{}) for r in (json.loads(row['body']) for row in db.execute("SELECT body FROM intake_submissions WHERE kind='WORKER'"))}
        for wid, resource in snapshot['workers'].items():
            source=next((w for e in snapshot['tasks'] for w in e['fit_input']['workers'] if w['worker_id']==wid),None)
            if source is None:
                # Newly registered workers may exist before the first task.
                source=approved.get(wid,{})
            w={k:deepcopy(v) for k,v in (source or {}).items() if k in ('certificates','traits','no_care_certificate','reviewed_profile','language_evidence')}
            if 'reviewed_profile' not in w and approved.get(wid,{}).get('reviewed_profile'):
                w['reviewed_profile']=deepcopy(approved[wid]['reviewed_profile'])
            if 'language_evidence' not in w and resource.get('language_evidence'):
                w['language_evidence']=deepcopy(resource['language_evidence'])
            w.update(worker_id=wid,name=resource.get('name',wid),version=resource['version'],admission={})
            workers.append(w)
        for key in ('payment_status','equipment_status'):require(payload.get(key) in ('PASS','NOT_REQUIRED','REVIEW'), '请核实支付和设备条件')
        payment_status = 'REVIEW' if snapshot['rules'].get('charge_mode') == 'QUOTE_REQUIRED' else payload['payment_status']
        snapshot['tasks'].append(dict(fit_input=dict(request_id='intake-'+tid,snapshot_id='intake-'+tid,as_of=now,task=task,workers=workers,feedback=[],fulfillment=[]),
            priority=integer(payload,'priority',0,100),priority_confirmed_by=actor,payment_status=payment_status,equipment_status=payload['equipment_status'],
            structure='SYNCHRONOUS_DISTINCT',candidate_scope_complete=True,expected_worker_ids=list(snapshot['workers'])))

    def review_admission(self, payload, actor):
        def operation(db):
            revision,snapshot=self._intake_snapshot(db,payload)
            entry=next((e for e in snapshot['tasks'] if e['fit_input']['task']['task_id']==payload.get('task_id')),None)
            require(entry is not None, '请选择已审核任务')
            task=entry['fit_input']['task']
            require(len(task['roles'])==1 and task['roles'][0]['role_id']=='care', '此入口仅处理单一护理角色任务')
            worker=next((w for w in entry['fit_input']['workers'] if w['worker_id']==payload.get('worker_id')),None)
            require(worker is not None, '请选择候选人员')
            require(payload.get('verified') is True, '请确认已核实该任务所需能力与资格、授权及保护条件')
            ref=text(payload,'evidence_ref',300);until=text(payload,'valid_until',50);now=self.now()
            require(timestamp(until)>=timestamp(task['time_window']['end']) and timestamp(until)>timestamp(now), '核实有效期须覆盖任务窗口')
            require(payload.get('decision') in ('PASS','BLOCK'), '请选择这位护工能否承担这项任务')
            require(not any(r['task_id']==task['task_id'] for r in db.execute("SELECT task_id FROM assignments WHERE status IN ('COMMITTED','IN_PROGRESS','PAUSED')")), '该任务已有正式安排，请先处理原安排')
            passed=payload['decision']=='PASS'
            scoped=lambda **kw:evidence(now,until,ref,task_id=task['task_id'],plan_version=task['plan_version'],role_id='care',**kw)
            facts={}
            if passed:
                if task.get('skill_matching'):
                    profile = worker.get('reviewed_profile', {})
                    require(not any(profile_skill_value(profile, skill) is False for skill in task['roles'][0]['capabilities']),
                            '人员档案已登记相关项目不能做或不接，请先核对并更新人员档案')
                values=[('protection',False)] if task.get('admission_policy')=='REVIEWED_PROFILE' else [('willingness',True),('elder_acceptance',True),('protection',False)]
                facts={name:scoped(value=value) for name,value in values}
                if task.get('admission_policy')=='REVIEWED_PROFILE':
                    for name in ('willingness','elder_acceptance'):
                        if name in worker['admission'].get('care',{}):facts[name]=deepcopy(worker['admission']['care'][name])
                for category,requirements in [('capabilities',task['roles'][0]['capabilities']),('professional',task['roles'][0]['professional_requirements']),('language',task['roles'][0].get('language_requirements',[]))]:facts[category]={r:scoped(value=True) for r in requirements}
            facts['authorization']=scoped(value='INDEPENDENT' if passed else 'DENIED')
            worker['admission']['care']=facts;worker['version']+=1;entry['fit_input']['as_of']=now
            return dict(status='REVIEWED',revision=self._save_intake_snapshot(db,snapshot,revision))
        return self.mutate('intake_review',payload,actor,operation)

    def set_travel(self, payload, actor):
        def operation(db):
            revision,snapshot=self._intake_snapshot(db,payload)
            require(payload.get('verified') is True, '请确认通勤时间已经核实')
            source=text(payload,'from',300);target=text(payload,'to',300);duration=integer(payload,'minutes',0,1440)
            ref=text(payload,'evidence_ref',300)
            require(source!=target, '同一地点无需填写通勤时间')
            snapshot['travel'].setdefault(source,{})[target]=duration
            if payload.get('both') is True:snapshot['travel'].setdefault(target,{})[source]=duration
            snapshot.setdefault('travel_evidence',[]).append(dict(source=source,target=target,minutes=duration,both=payload.get('both') is True,evidence_ref=ref,confirmed_by=actor,at=self.now()))
            return dict(status='SAVED',revision=self._save_intake_snapshot(db,snapshot,revision))
        return self.mutate('intake_review',payload,actor,operation)
