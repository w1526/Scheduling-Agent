"""P0/P1 conversation orchestration with a closed, permission-checked tool surface."""
from datetime import timedelta
import json
from uuid import uuid4
from .agent_store import AgentStoreMixin
from .agent_progress import AgentProgressMixin
from .agent_model import ModelUnavailable
from .agent_contracts import (DATE_CORRECTION, SCHEDULE_FIELDS, ExtractionFieldError, fail, field_value, readiness,
                              service_type_from_items, validate_extraction)
from .agent_privacy import IntakePrivacy, PRIVATE_FIELDS, PrivacyBlocked, local_phone, original_source
from .engine import canonical, timestamp
from .intake import text
from .workflow_contracts import WorkflowError


class AgentMixin(AgentStoreMixin, AgentProgressMixin):
    def create_agent_session(self, payload, actor):
        def operation(db):
            profile = self._agent_profile(db, payload.get('elder_id'), actor)
            fields = {k: profile[k] for k in ('location', 'contact_name', 'phone')}
            sources = {k: dict(kind='PROFILE_SELF_REPORTED', profile_id=profile['elder_id'],
                               version=profile['version'], recorded_at=profile.get('created_at'))
                       for k in fields}
            revision_id = payload.get('revise_submission_id')
            if revision_id and payload.get('reuse_submission_id'):
                fail('请选择复用历史内容或补充退回申请中的一种。')
            previous = revision_id or payload.get('reuse_submission_id')
            requirements = []
            if previous:
                row = db.execute("SELECT body FROM intake_submissions WHERE id=? AND kind='TASK'", (previous,)).fetchone()
                record = json.loads(row['body']) if row else {}
                if record.get('elder_id') != profile['elder_id']:
                    fail('只能明确复用这位服务对象的历史需求。', 'AGENT_FORBIDDEN', 403)
                if revision_id:
                    staff = actor=='local-admin' or (self.account(actor) or {}).get('role')=='ADMIN'
                    if record.get('status')!='RETURNED' or (not staff and record.get('agent_origin',{}).get('actor')!=actor):
                        fail('只能补充本人提交且已退回的申请。', 'AGENT_FORBIDDEN', 403)
                for key in ('service_type', 'items', 'duration_minutes', 'location', 'notes'):
                    if key in record['data']:
                        fields[key] = field_value(key, record['data'][key])
                        sources[key] = dict(kind='PREVIOUS_REQUEST', submission_id=previous)
                if revision_id:
                    original_fields = record.get('agent_origin', {}).get('fields', record['data'])
                    for key in ('start','latest_start','end','contact_name','phone','worker_count'):
                        if original_fields.get(key):
                            fields[key] = field_value(key, original_fields[key])
                            sources[key] = dict(kind='RETURNED_REQUEST', submission_id=previous)
                    requirements = record.get('agent_origin',{}).get('requirements',[])
                # New recurring requests never inherit dates or consent. Revisions retain dates for explicit review.
            session = dict(session_id='session-'+uuid4().hex, elder_id=profile['elder_id'],
                           version=1, status='DRAFT', fields=fields, sources=sources,
                           requirements=requirements, clarifications=[], created_at=self.now(), pending=None)
            if revision_id:
                session.update(revision_submission_id=revision_id,revision_version=record['version'],return_reason=record['reviews'][-1]['reason'],inherited_messages=record.get('agent_origin',{}).get('messages',[]))
            db.execute('INSERT INTO agent_sessions VALUES(?,?,?,?,?,?)',
                       (session['session_id'], actor, session['elder_id'], 1, 'DRAFT', canonical(session)))
            self._agent_add_message(db, session['session_id'], 'ASSISTANT',
                                   '请告诉我需要什么服务，以及可接受的日期、时间和时长。我们先整理需求，提交后由站点审核。')
            if revision_id:
                self._agent_add_message(db,session['session_id'],'ASSISTANT','这次需要补充的原因是：'+session['return_reason']+'。请告诉我相关的补充信息，我会更新原申请。')
            return dict(session_id=session['session_id'])
        result = self.mutate('agent_write', payload, actor, operation)
        return self.agent_session_state(result['session_id'], actor)

    def _agent_editable(self, session, version):
        if session['status'] in ('SUBMITTED', 'WITHDRAWN'):
            fail('这段需求已提交或撤回，请新建需求对话。', 'AGENT_CLOSED', 409)
        if session['version'] != version:
            fail('草稿已更新，请先刷新再继续。', 'VERSION_CONFLICT', 409)

    def save_agent_draft(self, payload, actor):
        patches = payload.get('fields', {})
        if not isinstance(patches, dict) or len(patches) > 12:
            fail('草稿字段格式不正确。')
        cleaned = {k: field_value(k, v) for k, v in patches.items()}
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            self._agent_editable(session, payload.get('expected_version'))
            if session.get('pending') and payload.get('cancel_processing') is not True:
                fail('正在整理原话，请稍候；也可停止整理后手动补全。', 'AGENT_BUSY', 409)
            session['pending'] = None
            msg = self._agent_add_message(db, session['session_id'], 'USER',
                                         text(payload, 'note', 1000, True) or '我已手动核对并修改需求草稿。',
                                         input_kind='FORM_EDIT')
            for key, value in cleaned.items():
                if value is None or value == '':
                    session['fields'].pop(key, None)
                    session['sources'].pop(key, None)
                else:
                    session['fields'][key] = value
                    session['sources'][key] = dict(kind='USER_INPUT', message_id=msg['message_id'], value=value)
            if payload.get('resolve_clarifications') is True:
                session['clarifications'] = []
            if cleaned.get('service_type'):
                session.pop('service_type_review',None)
            session['version'] += 1
            session['status'] = 'DRAFT'
            self._save_agent_session(db, session)
            return dict(session_id=session['session_id'])
        result = self.mutate('agent_draft', payload, actor, operation)
        return self.agent_session_state(result['session_id'], actor)

    def send_agent_message(self, payload, actor):
        text(payload, 'text', 4000)
        content = payload['text']
        if len(content) > 4000:
            fail('原话过长，请拆成较短的消息。')
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            self._agent_editable(session, payload.get('expected_version'))
            if session.get('pending'):
                fail('上一条原话正在整理，请先等待或停止整理。', 'AGENT_BUSY', 409)
            count = db.execute("SELECT COUNT(*) FROM agent_messages WHERE session_id=? AND role='USER'",
                               (session['session_id'],)).fetchone()[0]
            if count >= 80:
                fail('本段对话已达到保存上限，请保存草稿并联系站点协助。')
            message = self._agent_add_message(db, session['session_id'], 'USER', content)
            if DATE_CORRECTION.search(content):
                for key in SCHEDULE_FIELDS:
                    session['fields'].pop(key, None)
                    session['sources'].pop(key, None)
                session['schedule_correction_message_id'] = message['message_id']
            contact = local_phone(message)
            if contact:
                session['fields']['phone'], session['sources']['phone'] = contact
            session['pending'] = dict(message_id=message['message_id'])
            session['version'] += 1
            session['status'] = 'PROCESSING'
            self._save_agent_session(db, session)
            return dict(session_id=session['session_id'], message_id=message['message_id'])
        result = self.mutate('agent_message', payload, actor, operation)
        return self._run_agent_model(result['session_id'], result['message_id'], actor)

    def resume_agent_message(self, payload, actor):
        self.allow(actor, 'agent_write')
        with self.connect() as db:
            session = self._agent_session(db, payload.get('session_id'), actor)
            pending = session.get('pending')
        if pending:
            return self._run_agent_model(session['session_id'], pending['message_id'], actor)
        return self.agent_session_state(session['session_id'], actor)

    def _run_agent_model(self, session_id, message_id, actor):
        # Only a bounded lease is held during model inference; never a SQLite write transaction.
        lease_id = uuid4().hex
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            session = self._agent_session(db, session_id, actor)
            job = session.get('pending')
            if not job or job['message_id'] != message_id:
                return self.agent_session_state(session_id, actor)
            if job.get('expires_at') and timestamp(job['expires_at']) > timestamp(self.now()):
                return self.agent_session_state(session_id, actor)
            job.update(lease_id=lease_id, expires_at=(timestamp(self.now())+timedelta(seconds=45)).isoformat())
            self._save_agent_session(db, session)
            messages = self._agent_messages(db, session_id)
            profile = self._agent_profile(db, session['elder_id'], actor)
            ready = readiness(session['fields'], self.now(), session.get('clarifications', []))
            snapshot_row = db.execute('SELECT snapshot FROM workflow_state WHERE id=1').fetchone()
            workers = json.loads(snapshot_row['snapshot']).get('workers', {}) if snapshot_row else {}
        model = self._agent_model
        privacy = IntakePrivacy(profile, session['fields'], [w.get('name') for _, w in sorted(workers.items())])
        originals = {m['message_id']: m for m in messages}
        outcome, result = 'MODEL', None
        rejection = None
        identity = {}
        try:
            if not model.public_status()['configured']:
                raise ModelUnavailable('NOT_CONFIGURED')
            context, mappings = privacy.prepare(
                profile=profile, draft=session['fields'], messages=messages[-24:],
                pending_message_id=message_id, now=self.now(),
                question='' if ready['ready'] else ready['question'],
                return_reason=session.get('return_reason', ''))
            metadata = privacy.metadata(context, getattr(model, 'provider', 'injected'))
            identify = getattr(model, 'extraction_identity', None)
            if identify is not None:
                identity = identify()
            metadata.update(session_id=session_id,message_id=message_id,**identity)
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._agent_session(db, session_id, actor)
                if (current.get('pending') or {}).get('lease_id') != lease_id:
                    return self.agent_session_state(session_id, actor)
                db.executemany('INSERT OR IGNORE INTO agent_message_privacy VALUES(?,?,?,?)',
                               [(mid, mapping['map_version'], metadata['payload_sha256'], canonical(mapping))
                                for mid, mapping in mappings.items()])
                self.audit(db, actor, 'agent_model_outbound', metadata)

            def source(mid, excerpt):
                return original_source(excerpt, originals[mid], mappings[mid])

            patches, requirements, questions = validate_extraction(
                model.extract(context), context['messages'], resolve_source=source)
            correction = session.get('schedule_correction_message_id')
            if correction:
                position = next(i for i, message in enumerate(messages) if message['message_id']==correction)
                recent_sources = {message['message_id'] for message in messages[position:]}
                patches = [(key,value,ref) for key,value,ref in patches
                           if key not in SCHEDULE_FIELDS or ref['message_id'] in recent_sources]
            if any(key in PRIVATE_FIELDS for key, _, _ in patches):
                fail('联系信息须在本地填写。', 'AGENT_MODEL_OUTPUT')
            if len(session['requirements']) + len(requirements) > 120:
                fail('候选条件较多，请保留原话并联系站点协助核对。')
            if any(span['token'] in privacy.ambiguous for span in mappings[message_id]['token_spans']):
                questions.insert(0, '有多位护工符合您的称呼，请向站点确认您指的是哪一位。')
            result = patches, requirements, questions
        except ModelUnavailable as exc:
            outcome = 'NOT_CONFIGURED' if str(exc) == 'NOT_CONFIGURED' else 'UNAVAILABLE'
        except PrivacyBlocked:
            outcome = 'LOCAL_REVIEW'
        except ExtractionFieldError as exc:
            outcome, rejection = 'INVALID_OUTPUT', exc.rejection
        except Exception:
            outcome = 'INVALID_OUTPUT'
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = self._agent_session(db, session_id, actor)
            job = current.get('pending')
            if not job or job.get('lease_id') != lease_id:
                return self.agent_session_state(session_id, actor)
            if result is not None:
                patches, requirements, questions = result
                items_patch = next(((value,source) for key,value,source in patches if key=='items'),None)
                type_patch = next(((value,source) for key,value,source in patches if key=='service_type'),None)
                category = None
                type_source = current['sources'].get('service_type',{})
                if items_patch or type_patch:
                    items, item_source = items_patch or (current['fields'].get('items'),current['sources'].get('items',{}))
                    original = originals.get(item_source.get('message_id'))
                    if items and original and item_source.get('excerpt'):
                        category = service_type_from_items(items,item_source['excerpt'],original['text'])
                    category_to_check = type_patch[0] if type_patch else current['fields'].get('service_type')
                    locally_derived = not type_patch and type_source.get('kind')=='LOCAL_ITEM_CLASSIFICATION'
                    if category and category_to_check and category_to_check!=category and not locally_derived:
                        current['service_type_review'] = dict(model_category=category_to_check,item_category=category)
                for key, value, source in patches:
                    if key=='service_type' and current.get('service_type_review'):
                        continue
                    if value is None or value == '':
                        current['fields'].pop(key, None)
                        current['sources'].pop(key, None)
                    else:
                        current['fields'][key], current['sources'][key] = value, source
                review_category = current.get('service_type_review')
                if review_category or (items_patch and not type_patch):
                    if review_category or current['sources'].get('service_type',{}).get('kind')=='LOCAL_ITEM_CLASSIFICATION':
                        current['fields'].pop('service_type',None)
                        current['sources'].pop('service_type',None)
                    if (category and not review_category and 'service_type' not in current['fields']
                            and item_source['message_id']==message_id):
                        current['fields']['service_type'] = category
                        current['sources']['service_type'] = dict(item_source,kind='LOCAL_ITEM_CLASSIFICATION')
                # Keep previous hard requirements until explicitly reviewed; never silently drop them.
                existing = {(r['category'], r['kind'], r['value'], r['source']['message_id'])
                            for r in current['requirements']}
                for r in requirements:
                    key = (r['category'], r['kind'], r['value'], r['source']['message_id'])
                    if key not in existing:
                        current['requirements'].append(r)
                        existing.add(key)
                current['clarifications'] = questions
                ready = readiness(current['fields'], self.now(), questions)
                reply = ('已根据您的回答更新需求草稿。' + ready['question'] +
                         ('' if ready['ready'] else ' 您可以直接回复，我会继续补进草稿。'))
                if review_category:
                    reply = '已保存服务项目。草稿中的服务类别与具体项目可能不一致，请到“草稿与提交”选择服务类型并保存。'
            else:
                reply = ('原话已保存。模型尚未配置，请手动补全右侧需求草稿。' if outcome=='NOT_CONFIGURED' else
                         '原话已保存在本机。请在右侧核对需求草稿，或联系站点协助整理。' if outcome=='LOCAL_REVIEW' else
                         '原话已保存，本次自动整理未完成。已保留原草稿，请稍后重试或手动补全。')
                if current.get('schedule_correction_message_id') and not current['fields'].get('start'):
                    reply += ' 请重新填写更正后的服务日期和时间。'
            self._agent_add_message(db, session_id, 'ASSISTANT', reply, outcome=outcome)
            current.update(pending=None, version=current['version']+1, status='DRAFT', model_outcome=outcome)
            self._save_agent_session(db, current)
            audit = dict(session_id=session_id, message_id=message_id, outcome=outcome, **identity)
            if rejection:
                audit['validation_rejection'] = rejection
            self.audit(db, actor, 'agent_model_result', audit)
        return self.agent_session_state(session_id, actor)

    def submit_agent_request(self, payload, actor):
        if payload.get('declaration') is not True:
            fail('请明确确认本次需求资料及提交权限，再提交审核。')
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            if session.get('submission_id'):
                return dict(session_id=session['session_id'])
            self._agent_editable(session, payload.get('expected_version'))
            if session.get('pending'):
                fail('请等待整理完成，或停止整理并手动核对后再提交。', 'AGENT_BUSY', 409)
            ready = readiness(session['fields'], self.now(), session.get('clarifications', []))
            if not ready['ready']:
                fail('需求还有缺项或需要核对的内容，请先补全草稿。')
            profile = self._agent_profile(db, session['elder_id'], actor)
            fields = session['fields']
            messages = self._agent_messages(db, session['session_id'])
            message = self._agent_add_message(db, session['session_id'], 'USER',
                                             '我已核对本次需求，确认资料及提交权限，明确提交站点审核。',
                                             input_kind='EXPLICIT_SUBMIT')
            origin = dict(session_id=session['session_id'], draft_version=session['version'],
                          actor=actor, submission_message_id=message['message_id'],
                          fields=fields, sources=session['sources'], requirements=session['requirements'],
                          messages=session.get('inherited_messages',[])+[m for m in messages if m['role']=='USER'])
            data = dict(elder_name=profile['name'], contact_name=fields['contact_name'], phone=fields['phone'],
                        submitted_by=profile['submitted_by'], relationship=profile['relationship'],
                        service_type=fields['service_type'], items=fields['items'], start=ready['intake_start'],
                        end=ready['intake_end'], duration_minutes=ready['duration_minutes'],
                        location=fields['location'], declaration=True,
                        notes=fields.get('notes') or '对话受理需求：请核对关联原话、必要条件和字段来源。')
            intake_payload = dict(data=data)
            if session.get('revision_submission_id'):
                intake_payload.update(submission_id=session['revision_submission_id'],expected_version=session['revision_version'])
            record = self.submit_intake(intake_payload, actor, 'TASK', db=db,
                                        elder_id=profile['elder_id'], agent_origin=origin)
            session.update(submission_id=record['submission_id'], version=session['version']+1, status='SUBMITTED')
            self._save_agent_session(db, session)
            self._agent_add_message(db, session['session_id'], 'ASSISTANT',
                                   '需求申请已保存，正在等待站点审核。这还不是正式服务安排。')
            return dict(session_id=session['session_id'])
        result = self.mutate('agent_submit', payload, actor, operation)
        return self.agent_session_state(result['session_id'], actor)

    def withdraw_agent_draft(self, payload, actor):
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            if session['status'] == 'WITHDRAWN':
                return dict(session_id=session['session_id'])
            if session['status'] == 'SUBMITTED':
                fail('申请已经提交，请联系站点处理撤回或变更。')
            self._agent_editable(session, payload.get('expected_version'))
            self._agent_add_message(db, session['session_id'], 'USER', '明确撤回本次需求草稿。', input_kind='WITHDRAW')
            session.update(pending=None, status='WITHDRAWN', version=session['version']+1)
            self._save_agent_session(db, session)
            self._agent_add_message(db, session['session_id'], 'ASSISTANT', '本次草稿已撤回，将不再提交。原话与修改记录保留。')
            return dict(session_id=session['session_id'])
        result = self.mutate('agent_draft', payload, actor, operation)
        return self.agent_session_state(result['session_id'], actor)
