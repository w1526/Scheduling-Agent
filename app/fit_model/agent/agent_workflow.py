"""P0/P1 conversation orchestration with a closed, permission-checked tool surface."""
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4
from .agent_store import AgentStoreMixin, has_derived_submission_end
from .agent_progress import AgentProgressMixin
from .agent_history import AgentHistoryMixin, recall_mode
from .agent_model import ModelUnavailable
from .agent_contracts import (DATE_CORRECTION, FIELD_LABELS, OPTIONAL_TASK_FIELDS, SCHEDULE_FIELDS, ExtractionFieldError,
                              agent_form_state, fail, field_value, service_type_from_items, validate_extraction,
                              validate_service_review)
from ..admission.intake_preferences import task_form_options
from ..matching.engine import canonical, timestamp
from ..admission.intake import text
from ..core.workflow_contracts import WorkflowError


class AgentMixin(AgentStoreMixin, AgentProgressMixin, AgentHistoryMixin):
    # 为老人档案开启一次需求收集会话。在 agent_post 中注册为路由目标。
    def create_agent_session(self, payload, actor):
        # 在数据库事务内为老人档案开启一次需求收集会话。供 create_agent_session 在写事务中执行。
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
                    for key in (*SCHEDULE_FIELDS, 'contact_name', 'phone', *OPTIONAL_TASK_FIELDS):
                        if key == 'end' and has_derived_submission_end(record):
                            continue
                        value = original_fields.get(key, record['data'].get(key))
                        if value is not None:
                            fields[key] = field_value(key, value)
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

    # 检查草稿当前是否允许编辑。供 save_agent_draft.operation、send_agent_message.operation 调用。
    def _agent_editable(self, session, version):
        if session['status'] in ('SUBMITTED', 'WITHDRAWN'):
            fail('这段需求已提交或撤回，请新建需求对话。', 'AGENT_CLOSED', 409)
        if session['version'] != version:
            fail('草稿已更新，请先刷新再继续。', 'VERSION_CONFLICT', 409)

    # 保存经用户修改的需求草稿。在 agent_post 中注册为路由目标。
    def save_agent_draft(self, payload, actor):
        from ..travel.location_points import confirmed_selection
        patches = payload.get('fields', {})
        if not isinstance(patches, dict) or len(patches) > len(FIELD_LABELS):
            fail('草稿字段格式不正确。')
        cleaned = {k: field_value(k, v) for k, v in patches.items()}
        # 在数据库事务内保存经用户修改的需求草稿。供 save_agent_draft 在写事务中执行。
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            self._agent_editable(session, payload.get('expected_version'))
            if session.get('pending') and payload.get('cancel_processing') is not True:
                fail('正在整理原话，请稍候；也可停止整理后手动补全。', 'AGENT_BUSY', 409)
            session['pending'] = None
            session.pop('history_recall', None)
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
            address = session['fields'].get('location')
            if 'location_selection' in payload:
                selection = confirmed_selection(payload['location_selection'],address)
                session.pop('location_selection',None)
                if selection:
                    session['location_selection'] = selection
            elif session.get('location_selection',{}).get('address') != address:
                session.pop('location_selection',None)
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

    # 记录新消息并推进需求收集。在 agent_post 中注册为路由目标。
    def send_agent_message(self, payload, actor):
        text(payload, 'text', 4000)
        content = payload['text']
        if len(content) > 4000:
            fail('原话过长，请拆成较短的消息。')
        history_mode = recall_mode(content)
        # 记录用户消息并保存会话状态。供 send_agent_message 在写事务中执行。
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
            if history_mode or DATE_CORRECTION.search(content):
                for key in SCHEDULE_FIELDS:
                    session['fields'].pop(key, None)
                    session['sources'].pop(key, None)
                session['schedule_correction_message_id'] = message['message_id']
            reply = self._answer_history_recall(db, session, actor, message)
            if reply is not None:
                self._agent_add_message(db, session['session_id'], 'ASSISTANT', reply, outcome='HISTORY')
                session.update(version=session['version']+1, status='DRAFT', model_outcome='HISTORY')
                self._save_agent_session(db, session)
                return dict(session_id=session['session_id'], message_id=message['message_id'])
            session['pending'] = dict(message_id=message['message_id'])
            session['version'] += 1
            session['status'] = 'PROCESSING'
            self._save_agent_session(db, session)
            return dict(session_id=session['session_id'], message_id=message['message_id'])
        result = self.mutate('agent_message', payload, actor, operation)
        return self._run_agent_model(result['session_id'], result['message_id'], actor)

    # 恢复中断的需求消息处理。在 agent_post 中注册为路由目标。
    def resume_agent_message(self, payload, actor):
        self.allow(actor, 'agent_write')
        with self.connect() as db:
            session = self._agent_session(db, payload.get('session_id'), actor)
            pending = session.get('pending')
        if pending:
            return self._run_agent_model(session['session_id'], pending['message_id'], actor)
        return self.agent_session_state(session['session_id'], actor)

    # 执行需求提取与复核并将结果写回会话。供 send_agent_message、resume_agent_message 调用。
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
            messages = self._agent_messages(db, session_id)
            latest = next(message for message in reversed(messages) if message['message_id'] == message_id)
            history_mode = recall_mode(latest['text'])
            job.update(lease_id=lease_id, expires_at=(timestamp(self.now())+timedelta(seconds=75)).isoformat())
            self._save_agent_session(db, session)
            fields, ready = agent_form_state(session, messages, self.now())
        model = self._agent_model
        originals = {m['message_id']: m for m in messages}
        outcome, result = 'MODEL', None
        rejection = None
        identity = {}
        history_items = []
        try:
            if not model.public_status()['configured']:
                raise ModelUnavailable('NOT_CONFIGURED')
            contacts = ('contact_name', 'phone', 'location')
            context = dict(
                timezone='Asia/Shanghai', now=self.now(),
                profile={f'has_{key}': bool(fields.get(key)) for key in contacts},
                draft={key: value for key, value in fields.items() if key not in contacts},
                messages=[{key: msg[key] for key in ('message_id', 'role', 'sent_at', 'text')}
                          for msg in messages[-24:] if msg.get('outcome') != 'HISTORY'],
                pending_questions=[] if ready['ready'] or session.get('history_recall') else [ready['question']],
                return_reason=session.get('return_reason', ''))
            if hasattr(model, 'extraction_identity'):
                identity = model.extraction_identity()
            metadata = dict(
                session_id=session_id, message_id=message_id,
                provider=getattr(model, 'provider', 'injected'), purpose='INTAKE_EXTRACT',
                field_categories=sorted(context),
                payload_sha256=sha256(canonical(context).encode()).hexdigest(), **identity)
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._agent_session(db, session_id, actor)
                if (current.get('pending') or {}).get('lease_id') != lease_id:
                    return self.agent_session_state(session_id, actor)
                self.audit(db, actor, 'agent_model_outbound', metadata)

            if history_mode and hasattr(model, 'history_query'):
                try:
                    history_items = model.history_query(dict(text=latest['text'], items=fields.get('items', [])))
                except ModelUnavailable:
                    pass
            extracted = model.extract(context)
            if ((history_mode or session.get('history_recall')) and isinstance(extracted, dict)
                    and isinstance(extracted.get('fields'), list)):
                extracted = dict(extracted, fields=[
                    field for field in extracted['fields'] if not isinstance(field, dict)
                    or field.get('field') not in (*SCHEDULE_FIELDS, 'duration_minutes')])
            patches, requirements, questions = validate_extraction(extracted, context['messages'])
            correction = session.get('schedule_correction_message_id')
            if correction:
                position = next(i for i, message in enumerate(messages) if message['message_id']==correction)
                recent_sources = {message['message_id'] for message in messages[position:]}
                patches = [(key,value,ref) for key,value,ref in patches
                           if key not in SCHEDULE_FIELDS or ref['message_id'] in recent_sources]
            if len(session['requirements']) + len(requirements) > 120:
                fail('候选条件较多，请保留原话并联系站点协助核对。')
            result = patches, requirements, questions
        except ModelUnavailable as exc:
            outcome = 'NOT_CONFIGURED' if str(exc) == 'NOT_CONFIGURED' else 'UNAVAILABLE'
        except ExtractionFieldError as exc:
            outcome, rejection = 'INVALID_OUTPUT', exc.rejection
        except Exception:
            outcome = 'INVALID_OUTPUT'
        patches, requirements, questions = result or ([], [], session.get('clarifications', []))
        patched = {key for key, _, _ in patches}
        missing_service = [key for key in ('items', 'service_type') if not fields.get(key) and key not in patched]
        service_review = None
        if (missing_service and (result is not None or rejection) and not history_mode
                and not session.get('history_recall') and not session.get('service_type_review')):
            review_draft = dict(context['draft'])
            for key, value, _ in patches:
                if key in ('items', 'service_type'):
                    review_draft[key] = value
            review_context = dict(context, draft=review_draft, service_review=missing_service)
            review_identity = model.service_review_identity() if hasattr(model, 'service_review_identity') else {}
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._agent_session(db, session_id, actor)
                if (current.get('pending') or {}).get('lease_id') != lease_id:
                    return self.agent_session_state(session_id, actor)
                self.audit(db, actor, 'agent_model_review_outbound', dict(
                    dict(metadata, **review_identity), purpose='INTAKE_SERVICE_REVIEW', field_categories=sorted(review_context),
                    payload_sha256=sha256(canonical(review_context).encode()).hexdigest()))
            try:
                additions = validate_service_review(model.extract(review_context), context['messages'], missing_service)
                service_review = 'RECOVERED' if additions else 'NO_SUPPORTED_FIELDS'
                if additions:
                    result = [*patches, *additions], requirements, questions
                    outcome = 'MODEL'
            except ModelUnavailable:
                service_review = 'UNAVAILABLE'
            except Exception:
                service_review = 'INVALID_OUTPUT'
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
                if items_patch or type_patch:
                    items, item_source = items_patch or (current['fields'].get('items'),current['sources'].get('items',{}))
                    original = originals.get(item_source.get('message_id'))
                    if items and original and item_source.get('excerpt'):
                        category = service_type_from_items(items,item_source['excerpt'],original['text'])
                    category_to_check = type_patch[0] if type_patch else current['fields'].get('service_type')
                    if category and category_to_check and category_to_check!=category:
                        current['service_type_review'] = dict(model_category=category_to_check,item_category=category)
                for key, value, source in patches:
                    if key=='service_type' and current.get('service_type_review'):
                        continue
                    if value is None or value == '':
                        current['fields'].pop(key, None)
                        current['sources'].pop(key, None)
                    else:
                        current['fields'][key], current['sources'][key] = value, source
                if current.get('location_selection',{}).get('address') != current['fields'].get('location'):
                    current.pop('location_selection',None)
                review_category = current.get('service_type_review')
                if review_category:
                    current['fields'].pop('service_type',None)
                    current['sources'].pop('service_type',None)
                # Keep previous hard requirements until explicitly reviewed; never silently drop them.
                existing = {(r['category'], r['kind'], r['value'], r['source']['message_id'])
                            for r in current['requirements']}
                for r in requirements:
                    key = (r['category'], r['kind'], r['value'], r['source']['message_id'])
                    if key not in existing:
                        current['requirements'].append(r)
                        existing.add(key)
                updated = [r for r in requirements if r['source']['message_id'] == message_id]
                if updated:
                    entered = current['fields']
                    options, _ = task_form_options(dict(data={}, agent_origin=dict(requirements=updated, messages=messages)))
                    for key in ('language_requirements', 'professional_requirements'):
                        if key in entered and options[key]:
                            entered[key] = list(dict.fromkeys(entered[key] + options[key]))
                    if 'preferences' in entered and options['preferences']:
                        preferences = {p['dimension_id']: p for p in entered['preferences'] + options['preferences']}
                        entered['preferences'] = list(preferences.values())
                current['clarifications'] = questions
                _, ready = agent_form_state(current, messages, self.now())
                if ready['ready']:
                    current['clarifications'] = []
                introduction = '已根据您的回答更新需求草稿。'
                if items_patch and items_patch[0]:
                    introduction = '已记下您的服务需求：'+'、'.join(items_patch[0])+'。'
                if any(key in (*SCHEDULE_FIELDS, 'duration_minutes') for key, _, _ in patches):
                    introduction += ready.get('default_end_summary', '')
                reply = (introduction + ready['question'] +
                         ('' if ready['ready'] else ' 您可以直接回复，我会继续补进草稿。'))
                if review_category:
                    reply = '已保存服务项目。草稿中的服务类别与具体项目可能不一致，请到“草稿与提交”选择服务类型并保存。'
            else:
                reply = ('原话已保存。模型尚未配置，请手动补全右侧需求草稿。' if outcome=='NOT_CONFIGURED' else
                         '原话已保存，本次自动整理未完成。您可以继续回复或手动补全草稿。')
                _, ready = agent_form_state(current, messages, self.now())
                if not ready['ready']:
                    reply += ' ' + ready['question']
            if history_mode:
                reply = self._start_history_recall(db, current, actor, latest, history_mode, history_items)
            elif current.get('history_recall'):
                reply = current['history_recall']['question']
            self._agent_add_message(db, session_id, 'ASSISTANT', reply,
                                    outcome='HISTORY' if history_mode or current.get('history_recall') else outcome)
            current.update(pending=None, version=current['version']+1, status='DRAFT', model_outcome=outcome)
            self._save_agent_session(db, current)
            audit = dict(session_id=session_id, message_id=message_id, outcome=outcome, **identity)
            if service_review:
                audit['service_review'] = service_review
            if rejection:
                audit['validation_rejection'] = rejection
            self.audit(db, actor, 'agent_model_result', audit)
        return self.agent_session_state(session_id, actor)

    # 把确认后的会话草稿提交为正式待审核申请。在 agent_post 中注册为路由目标。
    def submit_agent_request(self, payload, actor):
        if payload.get('declaration') is not True:
            fail('请明确确认本次需求资料及提交权限，再提交审核。')
        # 在数据库事务内把确认后的会话草稿提交为正式待审核申请。供 submit_agent_request 在写事务中执行。
        def operation(db):
            session = self._agent_session(db, payload.get('session_id'), actor)
            if session.get('submission_id'):
                return dict(session_id=session['session_id'])
            self._agent_editable(session, payload.get('expected_version'))
            if session.get('pending'):
                fail('请等待整理完成，或停止整理并手动核对后再提交。', 'AGENT_BUSY', 409)
            messages = self._agent_messages(db, session['session_id'])
            fields, ready = agent_form_state(session, messages, self.now())
            if not ready['ready']:
                fail('需求还有缺项或需要核对的内容，请先补全草稿。')
            profile = self._agent_profile(db, session['elder_id'], actor)
            message = self._agent_add_message(db, session['session_id'], 'USER',
                                             '我已核对本次需求，确认资料及提交权限，明确提交站点审核。',
                                             input_kind='EXPLICIT_SUBMIT')
            if not fields.get('end') and not fields.get('latest_start'):
                # Record the default the applicant saw when confirming the draft.
                fields['end'] = session['fields']['end'] = ready['intake_end']
                session['sources']['end'] = dict(kind='DEFAULT_END', message_id=message['message_id'])
            origin = dict(session_id=session['session_id'], draft_version=session['version'],
                          actor=actor, submission_message_id=message['message_id'],
                          fields=fields, sources=session['sources'], requirements=session['requirements'],
                          messages=session.get('inherited_messages',[])+[m for m in messages if m['role']=='USER'])
            data = dict(elder_name=profile['name'], contact_name=fields['contact_name'], phone=fields['phone'],
                        submitted_by=profile['submitted_by'], relationship=profile['relationship'],
                        service_type=fields['service_type'], items=fields['items'], start=ready['intake_start'],
                        end=ready['intake_end'], duration_minutes=ready['duration_minutes'],
                        location=fields['location'], declaration=True, skill_matching=True,
                        notes=fields.get('notes', ''))
            for key in ('latest_start', *OPTIONAL_TASK_FIELDS):
                if key in fields:
                    data[key] = fields[key]
            selection = session.get('location_selection')
            if selection and selection['address']==data['location']:
                data['location_selection'] = selection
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

    # 撤回仍可编辑的需求草稿。在 agent_post 中注册为路由目标。
    def withdraw_agent_draft(self, payload, actor):
        # 在数据库事务内撤回仍可编辑的需求草稿。供 withdraw_agent_draft 在写事务中执行。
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
